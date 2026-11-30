// Deterministic regression for preview polling and same-session reconnect.
// Executes the actual gate.html functions; no browser or camera required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '..', 'gate.html'), 'utf8');
function section(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + 1);
  assert(a >= 0 && b > a, `Missing Gate source section: ${start}`);
  return source.slice(a, b);
}
let clock = 1700000000000, requests = 0, aborts = 0;
let activeTimer, timerId = 0;
const handlers = {};
const img = {
  hidden: true, value: null,
  hasAttribute: name => name === 'src' && img.value !== null,
  removeAttribute(name) { if (name === 'src' && img.value !== null) { aborts++; img.value = null; } },
  set src(value) { requests++; this.value = value; },
  get src() { return this.value; },
  addEventListener(name, fn) { handlers[name] = fn; },
};
const elements = new Map([['cameraPreview', img]]);
const el = id => {
  if (!elements.has(id)) elements.set(id, { hidden: false, textContent: '', disabled: false, style: {} });
  return elements.get(id);
};
const context = vm.createContext({
  Date: { now: () => clock }, URL, location: { href: 'http://127.0.0.1:3000/gate', host: '127.0.0.1:3000' },
  el, state: {lane: 'entrance'}, setText: (id, value) => { el(id).textContent = value; },
  cameraPhaseLabel: s => s.state, cameraStamp: value => value, cameraCount: value => value,
  cameraConfidence: value => value, cameraInstant: value => value ?? null,
  setCameraError: value => { el('cameraError').textContent = value; }, scheduleCameraPoll() {},
  setTimeout(fn, delay) { const id = ++timerId; activeTimer = { fn, delay, id }; return id; },
  clearTimeout(id) { if (activeTimer?.id === id) activeTimer = null; },
});
vm.runInContext(section('const CAMERA_POLL_RUNNING_MS', 'function node(') +
  section('function cameraPreviewUrl(', 'function scheduleCameraPoll(') +
  section("el('cameraPreview').addEventListener('load'", "el('authorizeBtn').addEventListener"), context);
const url = 'http://127.0.0.1:3000/api/gate/camera/preview.mjpg?token=session-a';
const status = () => ({ running: true, state: 'scanning', lane: 'entrance', streamUrl: url, lastFrameAt: clock, paperRoi: [0,0,1,1] });
const render = (s = status()) => context.renderCamera(s);
render();
assert.equal(el('cameraStreamState').textContent, 'Connecting…');
for (let i = 0; i < 3; i++) { clock += 700; render(); }
assert.equal(requests, 1, 'Status polling must preserve the in-flight request');
assert.equal(aborts, 0);
handlers.error();
assert.equal(el('cameraStreamState').textContent, 'Disconnected');
assert(activeTimer, 'A failed preview must schedule reconnection');
const reconnect = activeTimer; activeTimer = null; clock += reconnect.delay; reconnect.fn();
assert.equal(requests, 2);
clock += 700; render(); clock += 700; render();
assert.equal(requests, 2);
handlers.load();
assert.equal(el('cameraStreamState').textContent, 'Connected');
assert.equal(img.hidden, false);
render({ running: false, state: 'stopped' });
assert.equal(img.value, null);
assert.equal(el('cameraStreamState').textContent, 'Offline');
render();
clock += 11000; render();
assert.equal(el('cameraStreamState').textContent, 'Disconnected', 'A stalled request must time out');
assert(activeTimer, 'A timed-out preview must schedule recovery');
console.log('PASS Gate preview: delayed first frame, same-token error/reconnect, stop, bounded connection timeout');
