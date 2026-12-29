// ---- Live map ----

const GONE_AFTER = 60; // seconds without a signal before a plane leaves the map
const PLANE = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 1.5 11 7l7 3v1.4l-7-1.2v4.6l2.2 1.7v1L10 16.8l-3.2.7v-1L9 14.8v-4.6l-7 1.2V10l7-3z"/></svg>';
const HOME = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 2.5 2.5 9.2h2V17h4v-4.5h3V17h4V9.2h2z"/></svg>';
const narrow = matchMedia('(max-width: 599px)');

let map;
let framed = false;
let labels = localStorage.getItem('labels') === 'on';
const markers = new Map(); // hex -> Leaflet marker
let station; // undefined until asked, then {latitude, longitude, name}

function startMap() {
  if (map || $('mapArea').classList.contains('map-off')) return;
  if (!window.L) {
    $('map').replaceChildren(note("The map didn't load", 'p'));
    return;
  }
  map = L.map('map', {
    // On a phone one finger scrolls the page and two move the map.
    dragging: !(narrow.matches && matchMedia('(pointer: coarse)').matches),
    scrollWheelZoom: true,
    bounceAtZoomLimits: false,
  }).setView([39.8, -98.6], 4);
  map.attributionControl.setPrefix('<a href="https://leafletjs.com">Leaflet</a>');
  // Needs no key. OpenStreetMap asks for this exact address, a visible credit and a
  // Referer: https://operations.osmfoundation.org/policies/tiles/
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>',
    className: 'streets', // drawn light, turned dark in styles.css
    maxZoom: 19,
    referrerPolicy: 'strict-origin-when-cross-origin',
  }).addTo(map);

  const control = L.control({ position: 'topright' });
  control.onAdd = () => {
    const button = el('button', { className: 'map-button', textContent: 'Labels' });
    button.setAttribute('aria-pressed', labels);
    L.DomEvent.disableClickPropagation(button);
    button.addEventListener('click', () => {
      labels = !labels;
      localStorage.setItem('labels', labels ? 'on' : 'off');
      button.setAttribute('aria-pressed', labels);
      markers.forEach(label);
    });
    return button;
  };
  control.addTo(map);
  new ResizeObserver(() => map.invalidateSize()).observe($('map'));
  if (station) addStation();
}

const text = (s) => document.createTextNode(s);

function addStation() {
  if (!map || station.latitude == null || station.longitude == null) return;
  L.marker([station.latitude, station.longitude], {
    icon: L.divIcon({ className: 'station', html: HOME, iconSize: [22, 22] }),
    title: station.name,
    zIndexOffset: 1000,
  }).bindPopup(text(station.name)).addTo(map);
  if (!framed) map.setView([station.latitude, station.longitude], 8, { animate: false });
}

function label(marker) {
  marker.unbindTooltip();
  if (labels && marker.name) {
    marker.bindTooltip(text(marker.name), { permanent: true, direction: 'right', offset: [10, 0] });
  }
}

function drawPlanes(planes) {
  if (!map) return;
  const here = new Set();
  for (const p of planes) {
    here.add(p.hex);
    let marker = markers.get(p.hex);
    if (!marker) {
      marker = L.marker([p.lat, p.lon], {
        icon: L.divIcon({ className: 'plane', html: PLANE, iconSize: [30, 30] }),
      }).addTo(map);
      marker.on('click', () => { if (marker.name) window.open(liveUrl(marker.name), '_blank', 'noopener'); });
      markers.set(p.hex, marker);
    }
    marker.setLatLng([p.lat, p.lon]);
    marker.getElement().firstChild.style.transform = `rotate(${p.track || 0}deg)`;
    const name = (p.registration || '').trim().toUpperCase();
    if (marker.name !== name) { // a tail can turn up after the plane does
      marker.name = name;
      marker.getElement().title = name || p.hex;
      label(marker);
    }
  }
  markers.forEach((marker, hex) => {
    if (!here.has(hex)) { marker.remove(); markers.delete(hex); }
  });

  // Frame the first planes once, centred on the station when there is one.
  if (framed || !planes.length || station === undefined) return;
  framed = true;
  const points = planes.map((p) => [p.lat, p.lon]);
  if (station?.latitude != null && station.longitude != null) {
    const { latitude: lat, longitude: lon } = station;
    points.push([lat, lon], ...points.map(([a, b]) => [2 * lat - a, 2 * lon - b]));
  }
  map.fitBounds(points, { padding: [16, 16], maxZoom: 11, animate: false });
}

let misses = 0;
function status(kind, message) {
  if ($('status').textContent !== message) $('status').textContent = message;
  $('status').className = `status ${kind}`;
}

async function refreshLive() {
  try {
    const res = await api('/api/live');
    const all = await res.json();
    misses = 0;
    // The server keeps a plane for 10 minutes after its last signal. Judge its age by
    // the server's own clock, since this device's may be off.
    const now = (Date.parse(res.headers.get('Date')) || Date.now()) / 1000;
    const planes = all.filter((p) => now - p.last_seen <= GONE_AFTER);
    drawPlanes(planes);
    if (planes.length) {
      status('ok', `${planes.length} ${planes.length === 1 ? 'plane' : 'planes'} now`);
    } else {
      const last = Math.max(0, ...all.map((p) => p.last_seen));
      status('idle', last ? `No planes since ${clock(last)}` : 'No planes right now');
    }
  } catch (e) {
    if (++misses > 1 || !$('status').textContent) status('bad', "Can't reach TailLeader");
    throw e;
  }
}

async function loadStation() {
  try { station = await getJSON('/api/station'); } catch (e) { station = null; }
  if (station) addStation();
}

// The map can be put away on a phone, and stays that way.
function showMap(on) {
  $('mapArea').classList.toggle('map-off', !on);
  $('mapToggle').textContent = on ? 'Hide map' : 'Show map';
  $('mapToggle').setAttribute('aria-expanded', on);
  if (on) startMap();
}
$('mapToggle').addEventListener('click', () => {
  const on = $('mapArea').classList.contains('map-off');
  localStorage.setItem('map', on ? 'on' : 'off');
  showMap(on);
  if (on) refreshLive().catch(() => {});
});
narrow.addEventListener('change', () => showMap(!narrow.matches || localStorage.getItem('map') !== 'off'));

// ---- Lists ----

const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
function when(t) {
  const d = new Date(t * 1000);
  const today = d.toDateString() === new Date().toDateString();
  return today ? clock(t) : `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })}, ${clock(t)}`;
}

// Redraw a list only when its data changed, so taps, focus and selection survive a refresh.
const drawn = {};
function draw(id, data, build) {
  const key = JSON.stringify(data);
  if (drawn[id] === key) return;
  drawn[id] = key;
  $(id).replaceChildren(...build());
}
function failed(id, ...cell) {
  if (id in drawn) return; // keep showing the last good data
  $(id).replaceChildren(cell[0] || note("Couldn't load this. Retrying."));
}

let range = '24h';
async function refreshBoard() {
  const asked = range;
  try {
    const top = await getJSON(`/api/all_registrations?window=${asked}&limit=20`);
    if (asked !== range) return;
    draw('board', [asked, top], () => (top.length
      ? top.map((r) => boardRow({
        rank: r.rank, name: r.registration, type: r.normalized_type || '', count: r.count, href: historyUrl(r.registration),
      }, top[0].count))
      : [note('No tails in this window yet')]));
  } catch (e) { failed('board'); throw e; }
  finally { if (asked === range) $('board').removeAttribute('aria-busy'); }
}
segmented('windows', 'window', (w) => {
  range = w;
  $('allLink').href = `/all-registrations?window=${w}`;
  $('board').setAttribute('aria-busy', 'true');
  refreshBoard().catch((e) => console.warn(e.message));
});

let allRecent = false;
let recent = [];
const recentNote = (message) => el('tr', { className: 'note' }, el('td', { colSpan: 5, textContent: message }));
function drawRecent() {
  const rows = allRecent ? recent : recent.slice(0, 15);
  $('recentMore').hidden = allRecent || recent.length <= rows.length;
  $('recentMore').textContent = `Show all ${recent.length}`;
  draw('recent', rows, () => (rows.length ? rows.map((r) => {
    const tail = (r.tail || '').trim().toUpperCase();
    const place = r.lat != null && r.lon != null ? `${r.lat.toFixed(3)}, ${r.lon.toFixed(3)}` : '';
    const time = el('time', { textContent: when(r.observed_at), title: new Date(r.observed_at * 1000).toLocaleString() });
    return el('tr', {},
      el('td', { className: 'time' }, time),
      el('td', { className: 'tail' }, tail ? link(isCallsign(tail) ? liveUrl(tail) : historyUrl(tail), { textContent: tail }) : '–'),
      el('td', { className: 'hex', textContent: r.hex || '' }),
      el('td', { className: 'place', textContent: place }),
      el('td', { className: 'num', textContent: r.rssi != null ? `${r.rssi} dB` : '' }));
  }) : [recentNote('No sightings yet')]));
}
async function refreshRecent() {
  try { recent = await getJSON('/api/recent?limit=50'); } catch (e) { failed('recent', recentNote("Couldn't load this. Retrying.")); throw e; }
  drawRecent();
}
$('recentMore').addEventListener('click', () => { allRecent = true; drawRecent(); });

async function refreshRecords() {
  try {
    const data = await getJSON('/api/day_records?limit=10');
    for (const [id, rows] of [['mostPlanes', data.most_planes], ['mostTypes', data.most_types]]) {
      draw(id, rows, () => (rows.length ? rows.map((r) => el('li', {},
        // The day is a plain date, so format it without shifting time zones.
        el('span', { textContent: new Date(`${r.date}T00:00Z`).toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' }) }),
        el('b', { textContent: r.count.toLocaleString() }))) : [note('None yet')]));
    }
  } catch (e) { failed('mostPlanes'); failed('mostTypes'); throw e; }
}

// ---- Station health ----

const FEEDS = { fr24: 'FR24', piaware: 'PiAware', adsbexchange: 'ADSBx' };
async function refreshFeeds() {
  const feeds = await getJSON('/api/feed_status');
  draw('feeds', feeds, () => Object.entries(feeds).map(([key, { online }]) =>
    el('li', { className: online ? 'on' : 'off', textContent: `${FEEDS[key] || key}${online ? '' : ' off'}` })));
}
async function refreshStats() {
  const s = await getJSON('/api/stats');
  $('temp').textContent = s.temp_c != null ? `${Math.round(s.temp_c)}°C` : '–';
  $('cpu').textContent = `${Math.round(s.cpu_percent)}%`;
  $('ram').textContent = `${Math.round(s.memory_percent)}%`;
}
async function refreshLookups() {
  const s = await getJSON('/api/lookup_stats');
  $('known').textContent = s.known.toLocaleString();
  $('pending').textContent = s.pending.toLocaleString();
}

// ---- Restart buttons, shown only when the server allows them ----

async function loadControls() {
  $('controls').hidden = !(await getJSON('/api/system_controls')).enabled;
}
document.querySelectorAll('[data-restart]').forEach((button) => button.addEventListener('click', async () => {
  const name = button.textContent;
  if (!confirm(`${name}?`)) return;
  const key = prompt('Admin key')?.trim();
  if (!key) return;
  button.disabled = true;
  button.textContent = 'Working…';
  try {
    const res = await fetch(button.dataset.restart, { method: 'POST', headers: { 'x-tailleader-admin-key': key } });
    const data = await res.json();
    if (!res.ok || data.status !== 'success') throw new Error(data.detail || data.message || `HTTP ${res.status}`);
    button.textContent = 'Restarting…'; // the status line at the top shows when it is back
    setTimeout(() => { button.disabled = false; button.textContent = name; }, 60000);
  } catch (e) {
    alert(`${name} failed: ${e.message}`);
    button.disabled = false;
    button.textContent = name;
  }
}));

// ---- Start ----

showMap(!narrow.matches || localStorage.getItem('map') !== 'off');
loadStation();
loadControls().catch(() => {});
every(5000, refreshLive);
every(15000, refreshRecent);
every(15000, refreshStats);
every(60000, refreshBoard);
every(60000, refreshFeeds);
every(60000, refreshLookups);
every(300000, refreshRecords);
