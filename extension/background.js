// Splitwise MCP bridge.
//
// Dials the MCP server's WebSocket (same container, loopback only) and runs
// each Splitwise API request from inside a secure.splitwise.com tab, so it
// carries this browser's login cookie and the page's CSRF token. The server
// never sees the user's password or session cookie.

const BRIDGE_URL = 'ws://127.0.0.1:8765';
const ORIGIN = 'https://secure.splitwise.com';
const RECONNECT_MS = 2000;
// Sending a message at least every 30s keeps the MV3 service worker alive
// (Chrome 116+ counts WebSocket traffic as activity).
const PING_MS = 20000;
const TAB_LOAD_TIMEOUT_MS = 30000;

let socket = null;
let reconnectTimer = null;

function setBadge(connected) {
  chrome.action.setBadgeText({ text: connected ? 'on' : 'off' });
  chrome.action.setBadgeBackgroundColor({ color: connected ? '#1cc29f' : '#999999' });
}

function send(ws, message) {
  if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}

function connect() {
  // CONNECTING (0) or OPEN (1): nothing to do.
  if (socket && socket.readyState <= WebSocket.OPEN) return;
  clearTimeout(reconnectTimer);

  const ws = new WebSocket(BRIDGE_URL);
  socket = ws;
  ws.onopen = () => {
    setBadge(true);
    send(ws, {
      type: 'hello',
      version: chrome.runtime.getManifest().version,
      userAgent: navigator.userAgent,
    });
  };
  ws.onmessage = (event) => onMessage(ws, event.data);
  ws.onclose = () => {
    if (socket === ws) socket = null;
    setBadge(false);
    reconnectTimer = setTimeout(connect, RECONNECT_MS);
  };
  // onclose always follows onerror, and handles the reconnect.
  ws.onerror = () => {};
}

async function onMessage(ws, raw) {
  let message;
  try {
    message = JSON.parse(raw);
  } catch {
    return;
  }
  if (message.type !== 'request') return;

  try {
    const result = await runInSplitwiseTab(message);
    send(ws, { type: 'response', id: message.id, ok: true, ...result });
  } catch (err) {
    send(ws, { type: 'response', id: message.id, ok: false, error: String((err && err.message) || err) });
  }
}

function waitForLoad(tabId) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      reject(new Error('Timed out waiting for the Splitwise tab to load'));
    }, TAB_LOAD_TIMEOUT_MS);
    function listener(id, info, tab) {
      if (id !== tabId || info.status !== 'complete') return;
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
      resolve(tab);
    }
    // Listen before checking, so a load that finishes in between isn't missed.
    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.get(tabId).then((tab) => {
      if (tab.status === 'complete') listener(tabId, { status: 'complete' }, tab);
    }, (err) => {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
      reject(err);
    });
  });
}

async function getSplitwiseTab() {
  const tabs = await chrome.tabs.query({ url: `${ORIGIN}/*` });
  const tab = tabs.find((t) => !t.discarded) || tabs[0];
  if (!tab) {
    const created = await chrome.tabs.create({ url: `${ORIGIN}/`, active: true });
    return waitForLoad(created.id);
  }
  if (tab.discarded) await chrome.tabs.reload(tab.id);
  return waitForLoad(tab.id);
}

async function reloadTab(tabId) {
  await chrome.tabs.reload(tabId);
  // Let the reload actually start before waiting for 'complete'.
  await new Promise((r) => setTimeout(r, 250));
  await waitForLoad(tabId);
}

// Runs inside the Splitwise page (isolated world), so fetch() is same-origin.
async function splitwiseFetch(method, path, query, body) {
  const url = new URL(`/api/v3.0/${path}`, location.origin);
  for (const [key, value] of Object.entries(query)) {
    if (value !== null && value !== undefined) url.searchParams.set(key, String(value));
  }
  const headers = { Accept: 'application/json' };
  const init = { method, headers, credentials: 'same-origin' };
  if (method !== 'GET') {
    const token = document.querySelector('meta[name="csrf-token"]');
    if (token) headers['X-CSRF-Token'] = token.content;
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body || {});
  }
  const res = await fetch(url, init);
  const text = await res.text();
  let data = null;
  try {
    data = JSON.parse(text);
  } catch {}
  return { status: res.status, data, text: data === null ? text.slice(0, 500) : null, page: location.pathname };
}

async function runInSplitwiseTab({ method, path, query, body }) {
  let lastError = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    const tab = await getSplitwiseTab();
    try {
      const [injection] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: splitwiseFetch,
        args: [method, path, query || {}, body ?? null],
      });
      const result = injection && injection.result;
      if (!result) {
        lastError = new Error('The Splitwise tab returned no result');
        continue;
      }
      // A 403 on a write usually means the page's CSRF token is stale
      // (e.g. the session was renewed): reload the page and try once more.
      if (result.status === 403 && method !== 'GET' && attempt === 0) {
        await reloadTab(tab.id);
        continue;
      }
      return result;
    } catch (err) {
      lastError = err;
    }
  }
  throw lastError;
}

setInterval(() => {
  if (socket) send(socket, { type: 'ping' });
}, PING_MS);

// Wakes the worker if Chrome stopped it anyway, and reconnects.
chrome.alarms.create('bridge-keepalive', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);

setBadge(false);
connect();
