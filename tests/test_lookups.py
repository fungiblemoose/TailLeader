import json
import os
import tempfile
import time
import unittest
from unittest import mock

from tailleader import aircraft_db, db, lookups, poller


class FakeADSBdb:
    """Stands in for httpx.AsyncClient. `answers` maps hex to a tail, None (unknown) or an error."""

    answers: dict = {}
    asked: list = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def get(self, url, **kwargs):
        hex_code = url.rsplit("/", 1)[1].upper()
        self.asked.append(hex_code)
        answer = self.answers[hex_code]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return mock.Mock(status_code=answer)
        if answer is None:
            return mock.Mock(status_code=404, json=lambda: {"response": "unknown aircraft"})
        plane = {"registration": answer, "type": "172 S", "manufacturer": "Cessna", "icao_type": "C172"}
        return mock.Mock(status_code=200, json=lambda: {"response": {"aircraft": plane}})


class LookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "t.sqlite")
        self.feed = os.path.join(tmp.name, "aircraft.json")
        await db.ensure_db(self.db)
        for state in (aircraft_db._cache, lookups._overhead, lookups._backlog, lookups._missed, poller.seen_aircraft):
            state.clear()
        FakeADSBdb.answers, FakeADSBdb.asked = {}, []
        patch = mock.patch.object(aircraft_db.httpx, "AsyncClient", FakeADSBdb)
        patch.start()
        self.addCleanup(patch.stop)

    async def poll(self, *aircraft):
        with open(self.feed, "w") as f:
            json.dump({"aircraft": list(aircraft)}, f)
        await poller.poll_once({"feeder": {"mode": "file", "path": self.feed}}, self.db)

    async def drain(self):
        while await lookups.lookup_next(self.db):
            pass

    async def leaderboard(self):
        return [r["registration"] for r in await db.top_registrations(self.db, "24h")]

    async def log_event(self, hex_code, times=1):
        for _ in range(times):
            await db.insert_event(self.db, {"observed_at": int(time.time()), "hex": hex_code, "registration": "AAL1"})

    async def test_plane_first_seen_with_a_callsign_reaches_the_leaderboard(self):
        FakeADSBdb.answers = {"A00001": "N1"}
        await self.poll({"hex": "a00001", "flight": "AAL123  "})
        await self.drain()
        self.assertEqual(await self.leaderboard(), ["N1"])

    async def test_failed_lookup_is_tried_again(self):
        for failure in (TimeoutError(), 429, 503):
            with self.subTest(failure=failure):
                aircraft_db._cache.clear()
                FakeADSBdb.answers = {"A00001": failure}
                await self.poll({"hex": "a00001"})
                with self.assertRaises(aircraft_db.LookupFailed):
                    await lookups.lookup_next(self.db)
                self.assertEqual(lookups.waiting(), 1)
                FakeADSBdb.answers = {"A00001": "N1"}
                await self.drain()
                self.assertEqual(await self.leaderboard(), ["N1"])

    async def test_unknown_plane_is_not_asked_about_on_every_poll(self):
        FakeADSBdb.answers = {"A00001": None}
        for _ in range(3):
            await self.poll({"hex": "a00001", "flight": "AAL123"})
            await self.drain()
        self.assertEqual(FakeADSBdb.asked, ["A00001"])
        self.assertEqual([h for h, _ in await db.recent_lookup_misses(self.db, 0)], ["A00001"])

    async def test_unknown_plane_is_asked_about_again_after_a_month(self):
        lookups._missed["A00001"] = time.time() - lookups.RETRY_MISS_AFTER - 1
        FakeADSBdb.answers = {"A00001": "N1"}
        await self.poll({"hex": "a00001"})
        await self.drain()
        self.assertEqual(await self.leaderboard(), ["N1"])

    async def test_backlog_is_most_seen_first_and_skips_what_needs_no_lookup(self):
        await self.log_event("A00001")
        await self.log_event("A00002", times=3)
        await self.log_event("A00003")
        await self.log_event("~A00004")
        await self.log_event("A00005")
        await db.store_registration(self.db, "A00003", "N3")
        lookups._missed["A00005"] = time.time()
        FakeADSBdb.answers = {"A00001": "N1", "A00002": "N2"}
        await lookups.fill_backlog(self.db)
        await self.drain()
        self.assertEqual(FakeADSBdb.asked, ["A00002", "A00001"])
        self.assertCountEqual(await self.leaderboard(), ["N2", "N1", "N3"])

    async def test_planes_overhead_go_before_the_backlog(self):
        await self.log_event("A00001")
        await lookups.fill_backlog(self.db)
        FakeADSBdb.answers = {"A00001": "N1", "A00002": "N2"}
        await self.poll({"hex": "a00002", "flight": "AAL2"})
        await self.drain()
        self.assertEqual(FakeADSBdb.asked, ["A00002", "A00001"])

    async def test_answer_survives_a_failed_save(self):
        FakeADSBdb.answers = {"A00001": "N1"}
        await self.poll({"hex": "a00001"})
        with mock.patch.object(lookups, "store_registration", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await lookups.lookup_next(self.db)
        await self.drain()
        self.assertEqual(await self.leaderboard(), ["N1"])

    async def test_loop_backs_off_while_the_service_is_down(self):
        class Stop(Exception):
            pass

        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                FakeADSBdb.answers = {"A00001": "N1"}
            if len(waits) == 4:
                raise Stop

        await self.log_event("A00001")
        FakeADSBdb.answers = {"A00001": TimeoutError()}
        with mock.patch.object(lookups.asyncio, "sleep", sleep), self.assertLogs(lookups.logger, "WARNING"):
            with self.assertRaises(Stop):
                await lookups.run_lookups(self.db)
        self.assertEqual(waits, [60.0, 120.0, 240.0, lookups.PACE])
        self.assertEqual(await self.leaderboard(), ["N1"])


if __name__ == "__main__":
    unittest.main()
