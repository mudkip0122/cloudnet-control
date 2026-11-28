const nativeHost = "com.cloudnet_control.exam_tabs";
const cameraLabels = {
  starting: "카메라 권한 확인 중",
  on: "카메라 켜짐",
  permission_denied: "카메라 권한 거부",
  unavailable: "카메라 사용 불가",
  off: "카메라 꺼짐",
};
const replyTimeout = 7000;
const armingTimeout = 10 * 60 * 1000;
const webDomain = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
let watch = null;

function display(text, title) {
  void chrome.action.setBadgeText({ text });
  void chrome.action.setTitle({ title: `CloudNet Control · ${title}` });
}

function stop(current, text, title) {
  if (watch !== current) return;
  watch = null;
  clearInterval(current.timer);
  closeCamera(current);
  current.port.disconnect();
  display(text, title);
}

function closeCamera(current) {
  const tabId = current.cameraTabId;
  current.cameraPort?.disconnect();
  if (Number.isInteger(tabId)) void chrome.tabs.remove(tabId).catch(() => {});
}

function displayMonitoring(current) {
  const tabs = current.away ? "다른 탭 활성화" : "시험 탭 감시 중";
  display(current.away ? "AWAY" : "ON", `${tabs} · ${cameraLabels[current.cameraState]}`);
}

function reportCamera(current, state) {
  if (watch !== current || current.closing || current.cameraState === state) return;
  current.cameraState = state;
  displayMonitoring(current);
  send(current, { kind: "camera", state });
}

async function openCamera(current) {
  current.cameraUrl = chrome.runtime.getURL(`camera.html?session=${crypto.randomUUID()}`);
  try {
    // Use a regular Chrome window so its camera permission prompt is visible.
    await chrome.windows.create({ url: current.cameraUrl, type: "normal",
      width: 615, height: 690, focused: true });
  } catch {
    reportCamera(current, "unavailable");
  }
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "cloudnet-exam-camera") return;
  const current = watch;
  if (!current?.trusted || current.closing || current.cameraPort || !current.cameraUrl
      || port.sender?.url !== current.cameraUrl) {
    port.disconnect();
    return;
  }

  current.cameraPort = port;
  current.cameraTabId = port.sender.tab?.id;
  port.onMessage.addListener(({ state, kind, data }) => {
    if (typeof state === "string" && state !== "starting" && Object.hasOwn(cameraLabels, state)) {
      reportCamera(current, state);
    } else if (kind === "camera_frame" && watch === current && !current.closing
        && current.cameraPort === port && current.shareCamera && current.cameraState === "on"
        && typeof data === "string" && data.length <= 32768) {
      send(current, { kind, data });
    }
  });
  port.onDisconnect.addListener(() => {
    if (current.cameraPort !== port) return;
    current.cameraPort = null;
    current.cameraUrl = null;
    current.cameraTabId = null;
    reportCamera(current, "off");
  });
  port.postMessage(current.shareCamera ? { kind: "start", shareCamera: true } : { kind: "start" });
});

function send(current, message) {
  try {
    current.port.postMessage(message);
  } catch {
    stop(current, "ERR", "Agent와 연결이 끊겼습니다");
  }
}

chrome.action.onClicked.addListener((tab) => {
  if (watch) {
    stop(watch, "", "사용자가 감시 중지 · 클릭해서 시험 탭 다시 지정");
    return;
  }
  if (!Number.isInteger(tab.id) || !Number.isInteger(tab.windowId)) return;

  const port = chrome.runtime.connectNative(nativeHost);
  const current = { port, tabId: tab.id, windowId: tab.windowId, activeId: tab.id,
    trusted: false, away: false, closing: false, timer: null, lastReply: performance.now(), armedAt: performance.now(),
    cameraState: "starting", cameraUrl: null, cameraPort: null, cameraTabId: null,
    siteTracking: false, departureTracking: false, tabsPermission: false, pendingSite: null };
  watch = current;
  display("…", "Agent 연결 중");
  void chrome.permissions.request({ permissions: ["tabs"] }).then((granted) => {
    current.tabsPermission = granted;
    if (granted) void readActiveSite(current, current.pendingSite);
  }).catch(() => {});

  port.onDisconnect.addListener(() => {
    const error = chrome.runtime.lastError;
    stop(current, "ERR", error ? "Agent 연결 실패 · Native Messaging 등록 확인" : "Agent 연결 종료");
  });
  port.onMessage.addListener(({ status, share_camera, tab_site_tracking, tab_departure_tracking }) => {
    if (watch !== current) return;
    current.lastReply = performance.now();
    if (status === "waiting_for_exam" && !current.trusted) {
      display("WAIT", "시험 시작 대기 중 · 시작하면 카메라 권한을 확인합니다");
      return;
    }
    if (status !== "monitoring") {
      const labels = {
        exam_off: ["OFF", "Agent 시험 모드가 꺼져 있거나 연결이 갱신되었습니다"],
        tab_closed: ["OFF", "시험 탭이 닫혔습니다 · 클릭해서 다시 지정"],
        tab_already_selected: ["OFF", "다른 Chrome 세션에서 이미 시험 탭을 지정했습니다"],
      };
      stop(current, ...(labels[status] || ["ERR", "Agent 응답을 처리할 수 없습니다"]));
      return;
    }
    if (current.trusted) return;
    current.trusted = true;
    current.shareCamera = share_camera === true;
    current.siteTracking = tab_site_tracking === true;
    current.departureTracking = current.siteTracking && tab_departure_tracking === true;
    displayMonitoring(current);
    activate(current, current.activeId, true);
    if (watch === current) void openCamera(current);
  });
  const attach = { kind: "attach", wait: true };
  current.timer = setInterval(() => {
    const now = performance.now();
    if (now - current.lastReply >= replyTimeout) {
      stop(current, "ERR", "Agent 응답이 끊겨 탭과 카메라 감시를 종료했습니다");
    } else if (!current.trusted && now - current.armedAt >= armingTimeout) {
      stop(current, "OFF", "시험 시작 대기가 만료됐습니다 · 시험 탭을 다시 지정해 주세요");
    } else {
      send(current, current.trusted ? { kind: "heartbeat" } : attach);
    }
  }, 2000);
  send(current, attach);
});

function canReadSite(current, pending) {
  return !!(pending && watch === current && !current.closing && current.trusted
    && current.siteTracking && current.tabsPermission && current.pendingSite === pending);
}

async function readActiveSite(current, pending, updatedTab) {
  if (!canReadSite(current, pending)) return;
  try {
    const tab = updatedTab || await chrome.tabs.get(pending.tabId);
    if (!canReadSite(current, pending) || tab.windowId !== current.windowId
        || tab.status !== "complete" || !tab.url) return;
    const url = new URL(tab.url);
    if (url.protocol === "chrome:" && ["newtab", "new-tab-page"].includes(url.hostname)) return;
    current.pendingSite = null;
    if (url.protocol !== "http:" && url.protocol !== "https:") return;
    const domain = url.hostname.toLowerCase().replace(/\.$/, "");
    if (domain.length > 253 || !webDomain.test(domain)) return;
    const message = { kind: "site", domain };
    if (pending.departureId) message.departure_id = pending.departureId;
    send(current, message);
  } catch {
    // A tab can close while its address is being read.
  }
}

function activate(current, tabId, starting = false) {
  const changed = current.activeId !== tabId;
  current.activeId = tabId;
  if (!current.trusted || current.closing || (!changed && !starting)) return;
  const away = tabId !== current.tabId;
  const departureId = away && !current.away && current.departureTracking ? crypto.randomUUID() : undefined;
  current.pendingSite = away ? { tabId, departureId } : null;
  if (current.away !== away) {
    current.away = away;
    displayMonitoring(current);
    const message = { kind: "transition", transition: away ? "left" : "returned" };
    if (departureId) message.departure_id = departureId;
    send(current, message);
  }
  void readActiveSite(current, current.pendingSite);
}

chrome.tabs.onActivated.addListener(({ tabId, windowId }) => {
  if (watch && windowId === watch.windowId) activate(watch, tabId);
});

chrome.tabs.onUpdated.addListener((tabId, change, tab) => {
  const pending = watch?.pendingSite;
  if (pending?.tabId === tabId && change.status === "complete") {
    void readActiveSite(watch, pending, tab);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (!watch || tabId !== watch.tabId) return;
  if (!watch.trusted) {
    stop(watch, "OFF", "지정한 시험 탭이 닫혔습니다");
    return;
  }
  watch.closing = true;
  closeCamera(watch);
  send(watch, { kind: "transition", transition: "closed" });
});

chrome.tabs.onDetached.addListener((tabId) => {
  if (watch && tabId === watch.tabId) {
    stop(watch, "OFF", "시험 탭이 다른 창으로 이동했습니다 · 클릭해서 다시 지정");
  }
});

chrome.tabs.onReplaced.addListener((addedTabId, removedTabId) => {
  if (!watch) return;
  if (watch.tabId === removedTabId) watch.tabId = addedTabId;
  if (watch.activeId === removedTabId) watch.activeId = addedTabId;
  if (watch.pendingSite?.tabId === removedTabId) {
    watch.pendingSite = { ...watch.pendingSite, tabId: addedTabId };
    void readActiveSite(watch, watch.pendingSite);
  }
});
