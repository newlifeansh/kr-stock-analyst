"""SIG-PUSH-CONSENT-001: exercise the shipped UI with isolated push boundaries."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(params=["/dashboard", "/us"])
def push_page(request):
    playwright = pytest.importorskip("playwright.sync_api")
    client = TestClient(app)
    server = {"enabled": True, "posts": 0, "deletes": 0, "status_error": False}
    path = request.param

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "stock.test":
            return route.abort()
        if url.path == path or url.path.startswith(("/assets/", "/dashboard-app-")):
            response = client.get(url.path, params=url.query)
            return route.fulfill(body=response.content, content_type=response.headers["content-type"])
        if url.path == "/push/config":
            return route.fulfill(json={"enabled": True, "public_key": "AQID"})
        if url.path == "/session/invite-status":
            return route.fulfill(json={"required": False})
        if url.path == "/session/write-token":
            return route.fulfill(json={"write_token": "test-only"})
        if url.path.startswith("/push/subscriptions/"):
            if route.request.method == "DELETE":
                server["deletes"] += 1
                server["enabled"] = False
            elif route.request.method == "POST":
                server["posts"] += 1
                server["enabled"] = True
            elif server["status_error"]:
                return route.fulfill(status=503, json={"detail": "unavailable"})
            return route.fulfill(json={"enabled": server["enabled"]})
        return route.fulfill(json={"items": []})

    with playwright.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip("Browser QA requires Playwright Chromium")
        browser = runtime.chromium.launch()
        page = browser.new_page(
            **runtime.devices["iPhone 13"], service_workers="block", reduced_motion="reduce"
        )
        page.route("**/*", serve)
        page.route_web_socket("**/*", lambda socket: None)
        page.clock.set_fixed_time("2026-12-04T03:00:00Z")
        page.add_init_script("""
            localStorage.setItem('analyst.watchlistId', 'push-qa');
            localStorage.setItem('analyst.pushEntryPromptWeek.v1.push-qa', '2026-11-30');
            localStorage.setItem('analyst.recommendationPushPromptDecision.v1.push-qa', 'confirmed');
            if (localStorage.getItem('qa.pushSubscribed') === null) {
              localStorage.setItem('qa.pushSubscribed', 'true');
            }
            Object.defineProperty(Notification, 'permission', {value: 'granted'});
            Object.defineProperty(navigator, 'standalone', {value: true});
            window.pushSubscribeCalls = 0;
            window.pushUnsubscribeCalls = 0;
            const subscription = {
              endpoint: 'https://push.example.test/device-1',
              options: {applicationServerKey: new Uint8Array([1, 2, 3]).buffer},
              toJSON: () => ({endpoint: subscription.endpoint,
                             keys: {p256dh: 'p'.repeat(64), auth: 'a'.repeat(24)}}),
              unsubscribe: async () => {
                window.pushUnsubscribeCalls++;
                localStorage.setItem('qa.pushSubscribed', 'false');
                return true;
              }
            };
            Object.defineProperty(navigator.serviceWorker, 'ready', {
              value: Promise.resolve({pushManager: {
                getSubscription: async () => localStorage.getItem('qa.pushSubscribed') === 'true'
                  ? subscription : null,
                subscribe: async () => {
                  window.pushSubscribeCalls++;
                  localStorage.setItem('qa.pushSubscribed', 'true');
                  return subscription;
                }
              }})
            });
        """)
        page.goto(f"https://stock.test{path}?view=home")
        page.wait_for_function("typeof refreshPushNotificationState === 'function'")
        page.wait_for_function("state.pushNotificationEntryPromptChecked && elements.loginGate.hidden")
        # Finish startup identity/prompt refreshes before injecting delayed
        # responses; otherwise they can consume the test's pending response.
        page.evaluate("refreshPushNotificationState()")
        yield page, server, playwright.expect
        browser.close()


@pytest.mark.qa_e2e
def test_opt_out_survives_refresh_reentry_and_explicit_reenable(push_page):
    page, server, expect = push_page
    page.evaluate("openPushNotificationSheet()")
    off = page.locator("#push-notification-sheet-disable-button")
    expect(off).to_be_visible()
    off.click()
    page.wait_for_function("!state.pushNotificationBusy && !state.pushNotificationEnabled")
    assert server["deletes"] == 1
    assert not server["enabled"]

    # Permission stays granted after unsubscribe; this must not imply consent.
    page.evaluate("refreshPushNotificationState({syncServer: true})")
    assert not page.evaluate("state.pushNotificationEnabled")
    assert page.evaluate("window.pushSubscribeCalls") == 0
    assert page.evaluate("state.pushNotificationUnreadTimer") is None
    page.reload()
    page.evaluate("refreshPushNotificationState()")
    page.evaluate("openPushNotificationCenter()")
    page.evaluate("openPushNotificationSheet()")
    expect(page.locator(".push-notification-core-state")).to_have_text("현재 꺼짐")
    assert not page.evaluate("state.pushNotificationEnabled")
    assert server["posts"] == 0
    assert page.evaluate("window.pushSubscribeCalls") == 0

    page.locator("#push-notification-sheet-save-button").click()
    page.wait_for_function("!state.pushNotificationBusy && state.pushNotificationEnabled")
    assert server["posts"] == 1
    assert server["enabled"]
    assert page.evaluate("window.pushSubscribeCalls") == 1


@pytest.mark.qa_e2e
@pytest.mark.parametrize("status_error", [False, True])
def test_refresh_never_reenables_a_disabled_or_unreachable_subscription(push_page, status_error):
    page, server, _ = push_page
    server["enabled"] = False
    server["status_error"] = status_error
    page.evaluate("refreshPushNotificationState({syncServer: true})")
    assert server["posts"] == 0
    assert not server["enabled"]
    assert not page.evaluate("state.pushNotificationEnabled")
    assert page.evaluate("window.pushSubscribeCalls") == 0


@pytest.mark.qa_e2e
@pytest.mark.parametrize("late_error", [False, True])
def test_status_response_started_before_opt_out_cannot_restore_enabled(push_page, late_error):
    page, server, _ = push_page
    page.evaluate("openPushNotificationSheet()")
    page.evaluate("""() => {
        const original = fetchPushSubscriptionStatus;
        window.pendingPushStatus = new Promise((resolve, reject) => {
          window.releasePushStatus = resolve;
          window.rejectPushStatus = reject;
        });
        fetchPushSubscriptionStatus = () => {
          window.pushStatusPendingStarted = true;
          return window.pendingPushStatus;
        };
        window.refreshBeforeOptOut = refreshPushNotificationState();
        window.restorePushStatus = () => {fetchPushSubscriptionStatus = original;};
    }""")
    page.wait_for_function("window.pushStatusPendingStarted === true")
    page.locator("#push-notification-sheet-disable-button").click()
    page.wait_for_function("!state.pushNotificationBusy && !state.pushNotificationEnabled")
    off_status = page.locator("#push-notification-status").text_content()
    page.evaluate("""async lateError => {
        if (lateError) window.rejectPushStatus(new Error('delayed network error'));
        else window.releasePushStatus({enabled: true});
        await window.refreshBeforeOptOut;
        window.restorePushStatus();
    }""", late_error)
    assert not page.evaluate("state.pushNotificationEnabled")
    assert page.locator("#push-notification-status").text_content() == off_status
    assert page.evaluate("state.pushNotificationUnreadTimer") is None
    assert server["posts"] == 0
    assert not server["enabled"]


@pytest.mark.qa_e2e
@pytest.mark.parametrize("late_error", [False, True])
def test_status_response_started_before_explicit_enable_cannot_override_save(push_page, late_error):
    page, server, _ = push_page
    server["enabled"] = False
    page.evaluate("openPushNotificationSheet()")
    page.evaluate("""() => {
        window.pendingPushStatus = new Promise((resolve, reject) => {
          window.releasePushStatus = resolve;
          window.rejectPushStatus = reject;
        });
        const originalStatus = fetchPushSubscriptionStatus;
        fetchPushSubscriptionStatus = (...args) => {
          if (window.pushStatusPendingStarted) return originalStatus(...args);
          window.pushStatusPendingStarted = true;
          return window.pendingPushStatus;
        };
        window.refreshBeforeEnable = refreshPushNotificationState();
    }""")
    page.wait_for_function("window.pushStatusPendingStarted === true")
    page.locator("#push-notification-sheet-save-button").click()
    page.wait_for_function("!state.pushNotificationBusy && state.pushNotificationEnabled")
    page.evaluate("""async lateError => {
        if (lateError) window.rejectPushStatus(new Error('delayed network error'));
        else window.releasePushStatus({enabled: false});
        await window.refreshBeforeEnable;
    }""", late_error)
    assert page.evaluate("state.pushNotificationEnabled")
    assert server["enabled"]
    assert server["posts"] == 1
