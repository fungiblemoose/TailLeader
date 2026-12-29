const PAGE = 120;
const params = new URLSearchParams(location.search);
const pick = (key, allowed, fallback) => (allowed.includes(params.get(key)) ? params.get(key) : fallback);

let view = pick('view', ['tails', 'types'], 'tails');
let range = pick('window', ['24h', '30d', 'all'], 'all');
let rows = [];
let shown = PAGE;
let request = 0;

segmented('views', 'view', (v) => { view = v; load(); })(view);
segmented('windows', 'window', (w) => { range = w; load(); })(range);

async function load() {
  const mine = ++request; // a slower, older answer must not replace a newer one
  const query = $('search').value.trim();
  history.replaceState(null, '', `?view=${view}&window=${range}`);
  $('list').setAttribute('aria-busy', 'true');
  try {
    let total, sightings;
    if (view === 'tails') {
      const res = await api(`/api/all_registrations?window=${range}&q=${encodeURIComponent(query)}`);
      const data = await res.json();
      if (mine !== request) return;
      rows = data.map((r) => ({
        rank: r.rank, name: r.registration, type: r.normalized_type || '', count: r.count, href: historyUrl(r.registration),
      }));
      total = +res.headers.get('X-Total-Count');
      sightings = +res.headers.get('X-Total-Sightings');
    } else {
      const data = await getJSON(`/api/all_aircraft_types?window=${range}`);
      if (mine !== request) return;
      rows = data
        .filter((r) => r.aircraft_type.toLowerCase().includes(query.toLowerCase()))
        .map((r) => ({ rank: r.rank, name: r.aircraft_type, count: r.count, href: typeUrl(r.aircraft_type) }));
      total = rows.length;
      sightings = rows.reduce((sum, r) => sum + r.count, 0);
    }
    shown = PAGE;
    const noun = view === 'tails' ? 'tail' : 'type';
    const n = (count, word) => `${count.toLocaleString()} ${word}${count === 1 ? '' : 's'}`;
    const cut = total > rows.length ? `, top ${rows.length.toLocaleString()} listed` : '';
    $('summary').textContent = `${n(total, noun)}, ${n(sightings, 'sighting')}${cut}`;
    render(query ? `Nothing matches ${query}` : 'No sightings in this window');
  } catch (e) {
    if (mine !== request) return;
    rows = [];
    $('summary').textContent = '';
    render("Couldn't load the list. Try again in a minute.");
  } finally {
    if (mine === request) $('list').removeAttribute('aria-busy');
  }
}

function render(empty) {
  const max = Math.max(1, ...rows.map((r) => r.count));
  $('list').replaceChildren(...(rows.length ? rows.slice(0, shown).map((r) => boardRow(r, max)) : [note(empty)]));
  $('more').hidden = rows.length <= shown;
}

$('more').addEventListener('click', () => {
  const first = shown;
  shown += PAGE;
  render();
  $('list').children[first]?.firstChild.focus({ preventScroll: true });
});

let typing;
$('search').addEventListener('input', () => {
  clearTimeout(typing);
  typing = setTimeout(load, 250);
});

load();
