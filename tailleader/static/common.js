// Shared by the home page and the all-registrations page.

// An earlier version registered a service worker that never controlled a page.
navigator.serviceWorker?.getRegistrations?.()
  .then((regs) => regs.forEach((r) => r.unregister()))
  .catch(() => {});

const $ = (id) => document.getElementById(id);

// Feed data is only ever written as text, never as markup.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}

async function api(path) {
  const res = await fetch(path, { signal: AbortSignal.timeout?.(30000) });
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
  return res;
}
const getJSON = async (path) => (await api(path)).json();

// Run fn now and every `ms`, one run at a time, and only while the page is on screen.
function every(ms, fn) {
  let timer, last = 0, running = false;
  const schedule = () => {
    clearTimeout(timer);
    if (!document.hidden && !running) timer = setTimeout(run, Math.max(0, last + ms - Date.now()));
  };
  async function run() {
    running = true;
    last = Date.now();
    try { await fn(); } catch (e) { console.warn(e.message); }
    running = false;
    schedule();
  }
  document.addEventListener('visibilitychange', schedule);
  schedule();
}

const FR24 = 'https://www.flightradar24.com/';
// Airline callsigns look like AAL123. Everything else here is a tail number.
const isCallsign = (id) => /^[A-Z]{3}\d/.test(id);
const liveUrl = (id) => FR24 + encodeURIComponent(id.toLowerCase());
const historyUrl = (tail) => `${FR24}data/aircraft/${encodeURIComponent(tail.toLowerCase())}`;
const typeUrl = (type) => `https://www.google.com/search?q=${encodeURIComponent(`${type} aircraft`)}`;

const link = (href, props, ...children) =>
  el('a', { href, target: '_blank', rel: 'noopener', ...props }, ...children);

// One leaderboard line: rank, name, type, count, and a bar for its share of `max`.
function boardRow({ rank, name, type, count, href }, max) {
  const a = link(href, {},
    el('span', { className: 'rank', textContent: rank }),
    el('span', { className: type === undefined ? 'type-name' : 'tail', textContent: name }),
    el('span', { className: 'type', textContent: type || '' }),
    el('span', { className: 'count', textContent: count.toLocaleString() }));
  a.style.setProperty('--share', `${(100 * count) / max}%`);
  return el('li', {}, a);
}

const note = (text, tag = 'li') => el(tag, { className: 'note', textContent: text });

// Wire a segmented control; `key` is the data attribute that holds each value.
function segmented(id, key, onPick) {
  const buttons = [...$(id).querySelectorAll('button')];
  const show = (value) => buttons.forEach((b) => b.setAttribute('aria-pressed', b.dataset[key] === value));
  buttons.forEach((b) => b.addEventListener('click', () => { show(b.dataset[key]); onPick(b.dataset[key]); }));
  return show;
}
