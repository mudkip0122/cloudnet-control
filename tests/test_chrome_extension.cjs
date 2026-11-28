const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function event() {
  return { addListener(listener) { this.fire = listener; } };
}

function extension({ grant = true } = {}) {
  const messages = [];
  const badge = [];
  const windows = [];
  const removed = [];
  const tabs = new Map();
  const lookups = [];
  let tick;
  let now = 0;
  const port = { onMessage: event(), onDisconnect: event(), disconnect() {},
    postMessage(message) { messages.push(JSON.parse(JSON.stringify(message))); } };
  const chrome = {
    tabs: { onActivated: event(), onUpdated: event(), onRemoved: event(), onDetached: event(), onReplaced: event(),
      async get(id) { lookups.push(id); return tabs.get(id); },
      async remove(id) { removed.push(id); } },
    permissions: { async request() { return grant; } },
    action: { onClicked: event(), setBadgeText({ text }) { badge.push(text); }, setTitle() {} },
    runtime: { onConnect: event(), connectNative() { return port; },
      getURL(page) { return `chrome-extension://example/${page}`; } },
    windows: { async create(options) { windows.push(options); return { id: 12 }; } },
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../chrome_extension/background.js"), "utf8"),
    { chrome, URL, performance: { now: () => now }, crypto: { randomUUID },
      setInterval(callback) { tick = callback; return 1; }, clearInterval() {} });
  return { chrome, port, messages, badge, windows, removed, tabs, lookups,
    tick: (time = now) => { now = time; tick(); } };
}

const attach = { kind: "attach", wait: true };
const flush = () => new Promise(setImmediate);

test("keeps the original leave and return flow with an older native host", async () => {
  const { chrome, port, messages, badge, lookups } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10, url: "https://example.com/", title: "Exam" });
  port.onMessage.fire({ status: "monitoring" });
  for (const [tabId, windowId] of [[4, 99], [2, 10], [3, 10], [1, 10]]) {
    chrome.tabs.onActivated.fire({ tabId, windowId });
  }
  await flush();
  assert.deepEqual(messages, [attach, { kind: "transition", transition: "left" },
    { kind: "transition", transition: "returned" }]);
  assert.deepEqual(badge, ["…", "ON", "AWAY", "ON"]);
  assert.deepEqual(lookups, []);
});

test("reports only the hostname of each newly selected outside tab and waits for loading", async () => {
  const { chrome, port, messages, tabs, lookups } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  await flush();
  assert.deepEqual(lookups, []);
  tabs.set(2, { windowId: 10, status: "complete",
    url: "https://user:secret@WWW.Example.COM:8443/private?q=secret#private", title: "Private" });
  port.onMessage.fire({ status: "monitoring", tab_site_tracking: true });
  await flush();
  tabs.set(3, { windowId: 10, status: "complete", url: "chrome://newtab/" });
  chrome.tabs.onActivated.fire({ tabId: 3, windowId: 10 });
  await flush();
  assert.equal(messages.length, 3);
  chrome.tabs.onUpdated.fire(3, { status: "complete" },
    { windowId: 10, status: "complete", url: "https://video.example.org/path" });
  chrome.tabs.onUpdated.fire(3, { status: "complete" },
    { windowId: 10, status: "complete", url: "https://another.example.org/next" });
  chrome.tabs.onActivated.fire({ tabId: 1, windowId: 10 });
  assert.deepEqual(messages, [attach, { kind: "transition", transition: "left" },
    { kind: "site", domain: "www.example.com" }, { kind: "site", domain: "video.example.org" },
    { kind: "transition", transition: "returned" }]);
});

test("permission denial and stale lookups leave the basic transition events intact", async () => {
  for (const grant of [true, false]) {
    const { chrome, port, messages, lookups } = extension({ grant });
    let resolveTab;
    chrome.tabs.get = (id) => {
      lookups.push(id);
      return new Promise((resolve) => { resolveTab = resolve; });
    };
    chrome.action.onClicked.fire({ id: 1, windowId: 10 });
    port.onMessage.fire({ status: "monitoring", tab_site_tracking: true });
    await flush();
    chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
    chrome.tabs.onActivated.fire({ tabId: 1, windowId: 10 });
    resolveTab?.({ windowId: 10, status: "complete", url: "https://example.com" });
    await flush();
    assert.deepEqual(lookups, grant ? [2] : []);
    assert.deepEqual(messages, [attach, { kind: "transition", transition: "left" },
      { kind: "transition", transition: "returned" }]);
  }
});

test("links the first tab's delayed domain without linking a later tab or stale result", async () => {
  const { chrome, port, messages, tabs } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "monitoring", tab_site_tracking: true, tab_departure_tracking: true });
  await flush();

  const loadingTab = { windowId: 10, status: "loading", url: "https://first.example.com" };
  const laterTab = { windowId: 10, status: "complete", url: "https://later.example.com" };
  tabs.set(2, loadingTab);
  tabs.set(3, laterTab);
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  const firstDeparture = messages.at(-1).departure_id;
  await flush();
  chrome.tabs.onReplaced.fire(4, 2);
  chrome.tabs.onUpdated.fire(4, { status: "complete" }, { ...loadingTab, status: "complete" });
  chrome.tabs.onActivated.fire({ tabId: 3, windowId: 10 });
  await flush();
  chrome.tabs.onActivated.fire({ tabId: 1, windowId: 10 });
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  const secondDeparture = messages.at(-1).departure_id;
  chrome.tabs.onActivated.fire({ tabId: 3, windowId: 10 });
  chrome.tabs.onUpdated.fire(2, { status: "complete" }, { ...loadingTab, status: "complete" });
  await flush();

  assert.match(firstDeparture, /^[0-9a-f-]{36}$/);
  assert.match(secondDeparture, /^[0-9a-f-]{36}$/);
  assert.notEqual(firstDeparture, secondDeparture);
  assert.deepEqual(messages, [
    attach,
    { kind: "transition", transition: "left", departure_id: firstDeparture },
    { kind: "site", domain: "first.example.com", departure_id: firstDeparture },
    { kind: "site", domain: "later.example.com" },
    { kind: "transition", transition: "returned" },
    { kind: "transition", transition: "left", departure_id: secondDeparture },
    { kind: "site", domain: "later.example.com" },
  ]);
});

test("replaces tab identity, then reports when the exam tab closes", () => {
  const { chrome, port, messages, badge } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "monitoring" });
  chrome.tabs.onReplaced.fire(2, 1);
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  chrome.tabs.onRemoved.fire(2);
  port.onMessage.fire({ status: "tab_closed" });
  assert.deepEqual(messages, [attach, { kind: "transition", transition: "closed" }]);
  assert.equal(badge.at(-1), "OFF");
});

test("requires Agent confirmation and stops recording on disconnect", () => {
  const { chrome, port, messages, badge } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  assert.deepEqual(messages, [attach]);
  port.onMessage.fire({ status: "exam_off" });
  chrome.tabs.onActivated.fire({ tabId: 1, windowId: 10 });
  assert.equal(badge.at(-1), "OFF");
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "monitoring" });
  port.onDisconnect.fire();
  chrome.tabs.onActivated.fire({ tabId: 2, windowId: 10 });
  assert.deepEqual(messages, [attach, attach]);
  assert.equal(badge.at(-1), "ERR");
});

test("a moved exam tab ends monitoring and can be designated in its new window", () => {
  const { chrome, port, messages, badge } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "monitoring" });
  chrome.tabs.onDetached.fire(1);
  chrome.tabs.onActivated.fire({ tabId: 4, windowId: 10 });
  assert.equal(badge.at(-1), "OFF");
  chrome.action.onClicked.fire({ id: 1, windowId: 20 });
  port.onMessage.fire({ status: "monitoring" });
  chrome.tabs.onActivated.fire({ tabId: 5, windowId: 20 });
  assert.deepEqual(messages, [attach, attach,
    { kind: "transition", transition: "left" }]);
});

test("arming before an exam waits, then opens and closes only the authorized camera tab", () => {
  const { chrome, port, messages, badge, windows, removed, tick } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "waiting_for_exam" });
  assert.equal(badge.at(-1), "WAIT");
  assert.equal(windows.length, 0);
  tick();
  assert.deepEqual(messages, [attach, attach]);
  port.onMessage.fire({ status: "monitoring" });
  assert.equal(windows.length, 1);

  const cameraCommands = [];
  let disconnected = 0;
  const cameraPort = { name: "cloudnet-exam-camera", sender: { url: "bad", tab: { id: 7 } },
    onMessage: event(), onDisconnect: event(), disconnect() { disconnected++; },
    postMessage(message) { cameraCommands.push(message.kind); } };
  chrome.runtime.onConnect.fire(cameraPort);
  assert.equal(disconnected, 1);
  assert.deepEqual(cameraCommands, []);
  cameraPort.sender.url = windows[0].url;
  chrome.runtime.onConnect.fire(cameraPort);
  assert.deepEqual(cameraCommands, ["start"]);
  cameraPort.onMessage.fire({ state: "on" });
  assert.deepEqual(messages.at(-1), { kind: "camera", state: "on" });
  port.onMessage.fire({ status: "exam_off" });
  assert.equal(disconnected, 2);
  assert.deepEqual(removed, [7]);
  assert.equal(badge.at(-1), "OFF");
});

test("a silent Native Messaging connection releases the camera", () => {
  const { chrome, port, badge, windows, removed, tick } = extension();
  chrome.action.onClicked.fire({ id: 1, windowId: 10 });
  port.onMessage.fire({ status: "monitoring" });
  let closed = false;
  chrome.runtime.onConnect.fire({ name: "cloudnet-exam-camera",
    sender: { url: windows[0].url, tab: { id: 7 } }, onMessage: event(), onDisconnect: event(),
    postMessage() {}, disconnect() { closed = true; } });
  tick(8000);
  assert.equal(closed, true);
  assert.deepEqual(removed, [7]);
  assert.equal(badge.at(-1), "ERR");
});
