const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8");
const scenario = process.argv[3];
function extract(start, end) {
  const left = source.indexOf(start);
  const right = source.indexOf(end, left + start.length);
  assert.ok(left >= 0 && right > left, `missing function segment: ${start}`);
  return source.slice(left, right);
}
let serverEnabled = true;
let posts = 0, subscribes = 0, cachedEnabled = true;
let subscription;
const createSubscription = () => ({
  endpoint: "https://push.example/consent-test",
  options: { applicationServerKey: Uint8Array.from([1, 2, 3]).buffer },
  toJSON() { return {endpoint: this.endpoint, keys: {p256dh: "test", auth: "test"}}; },
  async unsubscribe() { subscription = null; return true; },
});
subscription = createSubscription();
const state = {
  watchlistId: "consent-test", pushNotificationEnabled: true,
  pushNotificationBusy: false, pushNotificationRefreshSequence: 0,
  pushNotificationConditions: ["market_ai_signal"], pushNotificationUnreadTimer: 1,
};
let releaseStatus, rejectStatus, statusStarted;
const started = new Promise(resolve => { statusStarted = resolve; });
let delayed = scenario.startsWith("late-");
let statusText = "";
const context = vm.createContext({
  state, elements: {pushNotificationButton: {}}, Uint8Array, encodeURIComponent,
  navigator: {serviceWorker: {ready: Promise.resolve({pushManager: {
    getSubscription: async () => subscription,
    subscribe: async () => { subscribes++; subscription = createSubscription(); return subscription; },
  }})}},
  Notification: {permission: "granted"},
  window: {atob: value => Buffer.from(value, "base64").toString("binary")},
  webPushSupported: () => true, pushMarketScope: () => "kr",
  loadPushConfig: async () => ({enabled: true, public_key: "AQID"}),
  normalizePushNotificationConditions: values => values,
  ensureWriteToken: async () => "test-only",
  writeCachedPushEnabled: value => {cachedEnabled = value;},
  startPushNotificationUnreadRefresh: () => {state.pushNotificationUnreadTimer = 1;},
  stopPushNotificationUnreadRefresh: () => {state.pushNotificationUnreadTimer = null;},
  setPushNotificationStatus: value => {statusText = value;},
  setPushNotificationUnread: () => {}, updatePushNotificationButton: () => {},
  updatePushNotificationDisableButton: () => {}, updatePushNotificationSheet: () => {},
  setPushNotificationSheetStatus: () => {}, closePushNotificationSheet: () => {},
  loadPushNotificationHistory: async () => {},
  fetch: async (_url, options = {}) => {
    if (options.method === "DELETE") {
      serverEnabled = false; return {ok: true};
    }
    if (options.method === "POST") {
      posts++; serverEnabled = true;
      return {ok: true, json: async () => ({enabled: true})};
    }
    if (delayed) {
      delayed = false;
      const response = new Promise((resolve, reject) => {
        releaseStatus = enabled => resolve({ok: true, json: async () => ({enabled})});
        rejectStatus = () => reject(new Error("delayed network failure"));
      });
      statusStarted();
      return response;
    }
    if (scenario === "status-error") throw new Error("unavailable");
    return {ok: true, json: async () => ({enabled: serverEnabled})};
  },
});
const selected = [
  extract("function pushApplicationServerKey(value)", "function setPushNotificationStatus("),
  extract("async function currentPushSubscription()", "async function sendPushTestNotification("),
  extract("async function disablePushNotificationsFromUi()", "function pageEntryTtlMs("),
].join("\n");
vm.runInContext(selected, context);
async function run(code) { return vm.runInContext(code, context); }
(async () => {
  if (scenario === "off-no-subscription") {
    await run("disablePushNotificationsFromUi()");
    assert.equal(subscription, null);
    await run("refreshPushNotificationState({syncServer:true})");
  } else if (scenario === "server-disabled" || scenario === "status-error") {
    serverEnabled = false;
    await run("refreshPushNotificationState({syncServer:true})");
  } else {
    const pending = run("refreshPushNotificationState()");
    await started;
    const enabling = scenario.endsWith("after-enable");
    if (enabling) {
      serverEnabled = false;
      state.pushNotificationEnabled = false;
      await run("savePushNotificationSettings({conditions:state.pushNotificationConditions})");
    } else {
      await run("disablePushNotificationsFromUi()");
    }
    const completedStatus = statusText;
    if (scenario.includes("error")) rejectStatus();
    else releaseStatus(!enabling);
    await pending;
    assert.equal(statusText, completedStatus, "stale response replaced completed action feedback");
    if (enabling) {
      assert.equal(state.pushNotificationEnabled, true);
      assert.equal(cachedEnabled, true);
      assert.equal(serverEnabled, true);
      assert.equal(posts, 1);
      return;
    }
  }
  assert.equal(state.pushNotificationEnabled, false);
  assert.equal(cachedEnabled, false);
  assert.equal(serverEnabled, false);
  assert.equal(state.pushNotificationUnreadTimer, null);
  assert.equal(posts, 0);
  assert.equal(subscribes, 0);
})().catch(error => { console.error(error); process.exitCode = 1; });
