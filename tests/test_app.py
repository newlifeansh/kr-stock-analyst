import asyncio
from contextlib import nullcontext
import json
import logging
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.db import SessionLocal, get_db, init_db
from app.main import (
    DASHBOARD_CLIENT_VERSION,
    US_DASHBOARD_CLIENT_VERSION,
    _page_summary_client_requests,
    _page_summary_global_requests,
    _page_summary_rate_lock,
    api_cache,
    app,
    rate_limit_lock,
    rate_limit_windows,
)
from app.models import (
    DashboardAccessIdentity,
    DashboardAccessQuota,
    PushNotificationHistory,
    RecommendationTrackState,
    WatchlistGroupState,
    WatchlistItem,
)


def test_health():
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["strategy_version"] == "position-lifecycle-v8.1"
    assert response.json()["execution_model"] == "close-confirmed-intraday-trigger-v1"
    assert response.json()["intraday_execution_effective_date"] == "2026-10-03"
    assert response.json()["dashboard_version"] == "20261204v605"
    assert response.json()["kr_initial_quant_entry_rule"] == "kr-initial-quant-entry-v1"
    assert response.json()["kr_initial_quant_entry_effective_date"] == "2026-11-20"
    assert response.json()["canonical_base_url"] == "https://secretnote.cloud"

    healthz = client.get("/healthz")
    assert healthz.status_code == 200
    assert healthz.json()["status"] == "ok"

    readyz = client.get("/readyz")
    assert readyz.status_code == 200
    assert readyz.json()["database_ok"] is True
    assert readyz.json()["execution_model"] == "close-confirmed-intraday-trigger-v1"
    assert readyz.json()["us_strategy_version"] == "position-lifecycle-us-v3-hybrid1"


def test_market_recommendations_do_not_keep_empty_payload_for_full_cache_window(monkeypatch):
    calls = []

    def empty_recommendations(_db, **_kwargs):
        calls.append(True)
        return {
            "as_of": datetime(2026, 9, 4, 9, 20, tzinfo=timezone(timedelta(hours=9))),
            "universe_count": 100,
            "screened_count": 100,
            "candidate_count": 0,
            "qualified_count": 0,
            "pending_count": 0,
            "entered_today_count": 0,
            "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
            "methodology": [],
            "items": [],
        }

    api_cache.clear()
    with rate_limit_lock:
        rate_limit_windows.clear()
    monkeypatch.setattr("app.main.build_recommendations", empty_recommendations)
    client = TestClient(app)

    try:
        first = client.get("/market/recommendations?limit=8&candidate_limit=45")
        second = client.get("/market/recommendations?limit=8&candidate_limit=45")
    finally:
        api_cache.clear()

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(calls) == 2
    assert first.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert second.headers["pragma"] == "no-cache"


def test_market_recommendations_do_not_serve_non_empty_in_process_cache(monkeypatch):
    from fastapi import Response
    from app import main as main_module

    calls = []

    def recommendations(_db, **_kwargs):
        calls.append(True)
        return {
            "as_of": datetime(2026, 9, 4, 15, 30, tzinfo=timezone(timedelta(hours=9))),
            "universe_count": 100,
            "screened_count": 1,
            "candidate_count": 1,
            "qualified_count": 1,
            "pending_count": 1,
            "entered_today_count": 0,
            "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
            "methodology": [],
            "items": [{"code": f"00593{len(calls)}"}],
        }

    api_cache.clear()
    with rate_limit_lock:
        rate_limit_windows.clear()
    monkeypatch.setattr("app.main.build_recommendations", recommendations)
    monkeypatch.setattr("app.main._enforce_rate_limit", lambda *_args, **_kwargs: None)

    try:
        first = main_module.market_recommendations(
            request=object(),
            response=Response(),
            limit=8,
            candidate_limit=45,
            refresh=False,
            db=object(),
        )
        second = main_module.market_recommendations(
            request=object(),
            response=Response(),
            limit=8,
            candidate_limit=45,
            refresh=False,
            db=object(),
        )
    finally:
        api_cache.clear()

    assert first["items"][0]["code"] != second["items"][0]["code"]
    assert len(calls) == 2


def test_production_page_summary_endpoint_keeps_holding_unknown_as_input_only():
    with _page_summary_rate_lock:
        _page_summary_client_requests.clear()
        _page_summary_global_requests.clear()
    response = TestClient(app).post(
        "/ai/page-summary",
        json={
            "page_type": "stock_response",
            "facts": {
                "code": "005930",
                "investor_state": "holding",
                "position_mode": "holding_unknown",
                "average_buy_price": None,
                "sources": [{"id": "metric-research", "label": "증권사 리포트"}],
            },
            "fallback": {
                "headline": "평균 매수가를 입력하면 내 보유 전략을 볼 수 있어요",
                "summary": "아직 내 수익·손실을 계산하지 않았어요. 위에서 평균 매수가를 입력해 주세요.",
                "reason": "평균 매수가가 없으면 현재가와 비교할 기준이 없어 수익권·손실권을 구분할 수 없어요.",
                "action_title": "평균 매수가를 입력할 단계예요",
                "next_check": "평균 매수가와 현재가를 비교해요.",
                "evidence_refs": ["metric-research"],
            },
        },
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["generation_mode"] == "rules"
    assert payload["model_name"] is None
    assert payload["headline"] == "평균 매수가를 입력하면 내 보유 전략을 볼 수 있어요"
    assert "현재 손실권" not in " ".join(str(value) for value in payload.values())


def test_production_page_summary_endpoint_rejects_cross_site_requests():
    response = TestClient(app).post(
        "/ai/page-summary",
        headers={"sec-fetch-site": "cross-site"},
        json={"page_type": "stock_response", "facts": {}, "fallback": {}},
    )

    assert response.status_code == 403


def test_signal_data_quality_endpoint_can_probe_sources_without_caching(monkeypatch):
    quality_time = datetime(2026, 12, 1, 6, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    monkeypatch.setattr(
        "app.main.signal_data_quality_status",
        lambda _db, _settings: {
            "status": "ready",
            "strategy_version": "position-lifecycle-v7.4",
            "as_of": quality_time,
        },
    )
    monkeypatch.setattr(
        "app.main.probe_signal_source_apis",
        lambda _settings, sample_code: {
            "status": "ready",
            "sample_code": sample_code,
            "items": [
                {"key": "price", "state": "ready"},
                {"key": "kis_historical_intraday", "state": "invalid"},
            ],
        },
    )

    def stored_probe(_db, code, *, now):
        assert now == quality_time
        return {"code": code, "state": "ready", "trade_date": "2026-11-30"}

    monkeypatch.setattr("app.main.completed_regular_session_probe", stored_probe)
    response = TestClient(app).get(
        "/meta/signal-data-quality?probe=true&sample_code=005930"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "ready"
    assert response.json()["strategy_version"] == "position-lifecycle-v7.4"
    assert response.json()["api_probe"]["sample_code"] == "005930"
    assert response.json()["api_probe"]["items"][0]["state"] == "ready"
    assert response.json()["completed_regular_session"]["trade_date"] == "2026-11-30"


def test_root_redirects_to_korea_dashboard():
    client = TestClient(app)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/dashboard?view=home"


def test_us_and_dashboard_paths_serve_independently_versioned_products():
    client = TestClient(app, base_url="https://secretnote.cloud")

    root = client.get("/", follow_redirects=False)
    response = client.get("/us", follow_redirects=False)
    dashboard = client.get("/dashboard?view=home", follow_redirects=False)
    source = client.get("/dashboard-app-v170.js").text
    us_version = client.get("/us-version")
    health = client.get("/health")
    readyz = client.get("/readyz")

    assert root.status_code == 307
    assert root.headers["location"] == "/dashboard?view=home"
    assert response.status_code == 200
    assert dashboard.status_code == 200
    assert dashboard.text != response.text
    assert '<html lang="ko" data-market-universe="kr">' in dashboard.text
    assert '<html lang="ko" data-market-universe="us">' in response.text
    assert '<meta name="secret-note-market-universe" content="us" />' in response.text
    assert '<title>비밀노트 | 미국증시</title>' in response.text
    assert 'id="home-view" class="app-page app-home"' in response.text
    assert 'id="search-view" class="app-page app-search"' in response.text
    assert 'id="bottom-nav" aria-label="주요 메뉴"' in response.text
    assert us_version.json() == {"version": US_DASHBOARD_CLIENT_VERSION}
    assert health.json()["us_dashboard_version"] == US_DASHBOARD_CLIENT_VERSION
    assert readyz.json()["us_dashboard_version"] == US_DASHBOARD_CLIENT_VERSION
    assert f'src="/dashboard-app-v170.js?v={US_DASHBOARD_CLIENT_VERSION}"' in response.text
    assert (
        f'href="/assets/dashboard/styles.css?v={US_DASHBOARD_CLIENT_VERSION}'
        f'&amp;build={US_DASHBOARD_CLIENT_VERSION}"'
    ) in response.text
    assert 'setCopy("home-market-signal-title", "미국 시그널 감시 후보")' in source
    assert 'setCopy("home-ai-signals-title", "시그널 감시 후보")' in source
    assert 'signalPageTitle.textContent = "시그널 감시 후보"' in source
    assert 'document.getElementById("home-ai-response")?.remove();' in source
    assert 'if (IS_US_ONLY_PRODUCT || state.view !== "home")' in source
    assert 'id="home-ai-response"' in dashboard.text
    assert 'score: item.score ?? item.recommendation_score ?? null' in source
    assert 'function formatMarketNewsDate(item = {})' in source
    assert 'timeZone: "Asia/Seoul"' in source
    assert '최신 미국 시장 뉴스를 확인하지 못했습니다.' in source

    normalized_us = (
        response.text.replace('data-market-universe="us"', 'data-market-universe="kr"')
        .replace('content="us"', 'content="kr"')
        .replace("비밀노트 | 미국증시", "비밀노트 | 국내증시")
        .replace("/us.webmanifest", "/dashboard.webmanifest")
        .replace("127.0.0.1:8001/us", "127.0.0.1:8001/dashboard")
        .replace('href="/us?view=ai-signals"', 'href="/dashboard?view=ai-signals"')
        .replace(US_DASHBOARD_CLIENT_VERSION, DASHBOARD_CLIENT_VERSION)
    )
    assert normalized_us == dashboard.text


def test_us_standalone_mobile_controls_preserve_a_live_trend_tab_during_render():
    client = TestClient(app)
    source = client.get("/assets/nasdaq/app.js").text
    styles = client.get("/assets/nasdaq/styles.css").text

    assert 'activeTrendTab: new URLSearchParams(window.location.search).get("view") === "trend-past" ? "past" : "events"' in source
    assert "state.activeTrendTab = active;" in source
    assert "setTrendTab(state.activeTrendTab || activeTab);" in source
    assert 'loadTrends(state.view === "trend-past" ? "past" : state.activeTrendTab, { force: true });' in source
    assert ".mobile-menu-button {\n    width: 44px;\n    height: 44px;" in styles


def test_us_watchlist_uses_the_empty_state_as_the_only_add_entry_point():
    client = TestClient(app)
    shell = client.get("/us?view=portfolio&market_scope=us").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert '<section class="watch-group-shell watch-hub-shell" aria-label="관심종목">' in shell
    assert 'html[data-market-universe="us"] #portfolio-view[data-watchlist-layout="compact"] .watch-hub-toolbar h1' in styles
    assert 'html[data-market-universe="us"] #portfolio-view[data-watchlist-layout="compact"] .watch-group-selection' in styles
    assert 'html[data-market-universe="us"] #portfolio-view[data-watchlist-layout="compact"] .watchlist-search' in styles
    assert 'data-us-watchlist-has-items="false"' not in shell
    assert 'elements.portfolioView.dataset.usWatchlistHasItems = String(hasVisibleWatchlistItems);' in source
    assert 'if (IS_US_ONLY_PRODUCT) state.activeWatchGroup = "default";' in source
    assert 'if (IS_US_ONLY_PRODUCT) return "관심 종목";' in source
    assert 'elements.watchGroupEdit.hidden = IS_US_ONLY_PRODUCT && !hasVisibleWatchlistItems;' in source
    assert 'display: none !important;' in styles.split('/* US watchlist v519:', 1)[1]


def test_us_market_trends_refresh_exposes_only_linked_live_articles(monkeypatch):
    calls = []

    def fake_build_us_trends(days: int):
        calls.append(days)
        return {
            "status": "ready",
            "data_state": "live",
            "as_of": datetime(2026, 9, 23, 13, 0, tzinfo=timezone.utc),
            "window_start": datetime(2026, 9, 16, 13, 0, tzinfo=timezone.utc),
            "window_end": datetime(2026, 9, 23, 13, 0, tzinfo=timezone.utc),
            "events": [],
            "past_events": [],
            "timeline": [{
                "id": "us-news-live",
                "published_at": datetime(2026, 9, 23, 12, 30, tzinfo=timezone.utc),
                "title": "뉴욕증시, 반도체 랠리에 강세",
                "source": "Reuters",
                "url": "https://news.example/live",
                "category": "반도체",
                "impact": "호재",
                "leader_stocks": ["NVDA"],
            }],
        }

    monkeypatch.setattr("app.main.build_us_trends", fake_build_us_trends)
    api_cache.clear()
    try:
        response = TestClient(app).get("/us/market/trends?days=7&refresh=true")
    finally:
        api_cache.clear()

    assert response.status_code == 200
    assert calls == [7]
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["data_state"] == "live"
    assert payload["events"] == []
    assert payload["timeline"][0]["url"] == "https://news.example/live"
    assert payload["timeline"][0]["source"] not in {"NASDAQ Brief", "Macro Brief"}


def test_legacy_nasdaq_routes_redirect_to_canonical_us_paths_with_query_preserved():
    client = TestClient(app, base_url="https://secretnote.cloud")

    root = client.get("/nasdaq?view=trend", follow_redirects=False)
    stock = client.get("/nasdaq/BRK.B?panel=news", follow_redirects=False)

    assert root.status_code == 307
    assert root.headers["location"] == "/us?view=trend"
    assert stock.status_code == 307
    assert stock.headers["location"] == "/us/stock/BRK.B?panel=news"


def test_domestic_surface_disables_unified_runtime_and_preserves_dormant_us_implementation():
    client = TestClient(app, base_url="https://secretnote.cloud")
    dashboard_shell = client.get("/dashboard?view=home").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert '<h1 id="login-title">한국증시 비밀노트</h1>' in dashboard_shell
    assert '<html lang="ko" data-market-universe="kr">' in dashboard_shell
    assert '<meta name="secret-note-market-universe" content="kr" />' in dashboard_shell
    assert 'window.location.replace(serverUrl.toString());' in dashboard_shell
    assert 'const IS_US_ONLY_PRODUCT = PRODUCT_MARKET_UNIVERSE === "us";' in source
    assert 'const US_MARKET_ENABLED = PRODUCT_MARKET_UNIVERSE !== "kr";' in source
    assert 'const isDashboardRootPath = /^\\/dashboard\\/?$/.test(window.location.pathname);' in source
    assert "const isUnifiedRootPath = isUsRootPath || isDashboardRootPath;" in source
    assert "const isUsHubContext = isUnifiedRootPath || Boolean(usStockPathMatch);" in source
    assert "const isUsHubContext = US_MARKET_ENABLED && (isUnifiedRootPath || Boolean(usStockPathMatch));" in source
    assert 'const root = isDashboardRootPath || !isUsHubContext ? "/dashboard" : "/us";' in source
    assert 'const requestedMarketScopeValue = IS_US_ONLY_PRODUCT' in source
    assert 'PRODUCT_MARKET_UNIVERSE === "kr"\n    ? "kr"' in source
    assert 'function applyDomesticMarketStructure()' in source
    assert 'return isUsMarketContext ? `${prefix}.us` : prefix;' in source
    assert 'function ensureUnifiedHomeTop50()' in source
    assert 'domesticTitle.textContent = "한국 TOP 50";' in source
    assert 'title.textContent = "미국 TOP 50";' in source
    assert 'function fetchUnifiedStockSearch(query, limit, signal, marketScope = state.marketScope)' in source
    assert 'const endpoint = scope === "us" ? "/us/stocks/search" : "/stocks/search";' in source
    assert 'const searchScope = IS_US_ONLY_PRODUCT\n      ? "us"' in source
    assert 'const matches = await fetchUnifiedStockSearch(query, 12, undefined, searchScope);' in source
    assert 'await load(selected.name || selected.code, { resolvedStock: selected });' in source
    assert 'elements.unifiedMarketScope.hidden = !["news", "portfolio", "chart"].includes(state.view);' in source
    assert 'elements.recommendMarketScope.hidden = state.view !== "search";' in source
    assert 'elements.discoverySearchInput.setAttribute("aria-label", "한국·미국 전체 종목 검색");' in source
    assert 'const base = marketScope === "us" ? "/us/watchlists" : "/watchlists";' in source
    assert '`/us/market/quant-signals?limit=20&recent_days=${recentDays}`' in source
    assert 'const settled = await Promise.allSettled([fetchScope("kr"), fetchScope("us")]);' in source
    assert 'async function fetchRecommendationsForScope(options = {})' in source
    assert 'async function fetchTrendsForScope(options = {})' in source
    assert 'const url = marketStockDashboardUrl(selected.code, { item: selected });' in source
    assert 'marketStockDashboardUrl(track.code, { item: track })' in source
    assert 'connectWatchlistQuoteStream(item.code, item);' in source
    assert 'elements.morningMoneyPopover.hidden = true;' in source
    assert 'label: "미국 시장 소식"' in source
    assert '.filter((option) => option.id !== "morning_briefing")' not in source
    assert 'label: "미국장 시작·마감"' in source
    assert '? { key: "confirmation", label: "다음 확인", value: "미국 정규장 종가" }' in source
    assert 'if (domesticSource) domesticSource.hidden = false;' in source
    assert 'if (usSource) usSource.hidden = false;' in source
    assert source.count('if (!code || marketScopeForItem(item) === "us") return;') >= 2
    assert 'return `/dashboard/${encodeURIComponent(name)}`;' in source
    unified_scope_styles = styles[styles.index("/* /us country scope") :]
    assert unified_scope_styles.count("min-height: 44px;") >= 2
    assert ".unified-market-scope-toggle > button:focus-visible" in unified_scope_styles
    assert 'html[data-market-universe="kr"] :is(' in styles


def test_us_first_login_uses_us_write_scope_for_recommendation_track_initialization():
    init_db()
    client = TestClient(app, base_url="https://secretnote.cloud")
    share_id = f"codex-us-login-{time.time_ns()}"
    scoped_share_id = f"us.{share_id}"

    try:
        wrong_scope = client.get(f"/session/write-token?share_id={share_id}")
        assert wrong_scope.status_code == 200
        denied = client.put(
            f"/watchlists/{scoped_share_id}/recommendation-tracks",
            json={"items": []},
            headers={"X-Write-Token": wrong_scope.json()["write_token"]},
        )
        assert denied.status_code == 403

        us_scope = client.get(
            "/session/write-token",
            params={"share_id": share_id, "market": "us"},
        )
        assert us_scope.status_code == 200
        assert us_scope.json()["share_id"] == scoped_share_id
        initialized = client.put(
            f"/watchlists/{scoped_share_id}/recommendation-tracks",
            json={"items": []},
            headers={"X-Write-Token": us_scope.json()["write_token"]},
        )
        assert initialized.status_code == 200
        assert initialized.json()["initialized"] is True

        source = client.get("/dashboard-app-v170.js").text
        recommendation_scope = source[
            source.index("async function saveRemoteRecommendationTracks"):
            source.index("function queueRemoteRecommendationTrackSync")
        ]
        assert 'const tokenOptions = { marketScope: isUsMarketContext ? "us" : "kr" };' in recommendation_scope
        assert "ensureWriteToken(normalizedId, tokenOptions)" in recommendation_scope
        assert "ensureWriteToken(normalizedId, { ...tokenOptions, force: true })" in recommendation_scope
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(RecommendationTrackState).where(
                    RecommendationTrackState.share_id == scoped_share_id
                )
            )
            db.commit()


def test_us_surface_keeps_shared_staging_shell_and_market_scope_routes():
    source = TestClient(app).get("/assets/staging/toss-ia.js").text

    assert 'const stagingDashboardRootContext = /^\\/dashboard\\/?$/.test(window.location.pathname);' in source
    assert 'const stagingUsHubContext = /^\\/us(?:\\/|$)/.test(window.location.pathname)' in source
    assert '|| stagingDashboardRootContext;' in source
    assert 'const stagingRootPath = stagingDashboardRootContext ? "/dashboard" : (stagingUsHubContext ? "/us" : "/dashboard");' in source
    assert 'const stagingRequestedMarketScope = stagingQueryParams.get("market_scope");' in source
    assert 'stagingRequestedMarketScope === "us" ? "us" : "kr"' in source
    assert '? `/us/stock/${encodeURIComponent(code || "")}?market_scope=${/^\\d{6}$/.test' in source
    assert 'signalChevron.href = stagingUsHubContext' in source
    assert '? `${stagingRootPath}?view=ai-signals&market_scope=${stagingMarketScope}`' in source
    assert 'if (homeResponse && !stagingUsMarketContext)' in source
    assert '"/us/market/quant-signals?limit=20&recent_days=30"' in source
    assert '"/us/market/trends?days=14"' in source
    assert '`/us/market/rankings?category=${hotCommunityState.mode}${modeQuery}&market=NASDAQ&limit=15`' in source
    assert '`/us/stocks/${encodeURIComponent(normalizedCode)}/community-feed?limit=5`' in source
    assert '"secret-note-staging-recent-stocks-us-v1"' in source
    assert 'const unsupportedUsdWatch = currency === "USD" && !stagingUsHubContext;' in source
    assert 'const upgradeHomeUsRankingRows = () => {' in source
    assert 'rail.querySelector(\'[data-staging-view="morning-briefing"]\')?.remove();' in source
    assert 'if (!stagingUsMarketContext) decorateStagingBriefingArticle();' in source


def test_us_stock_quotes_endpoint_batches_signal_list_prices(monkeypatch):
    from app import main as main_module

    calls = []
    monkeypatch.setattr(
        main_module,
        "us_quote_snapshots",
        lambda symbols, refresh=False: calls.append((symbols, refresh)) or {
            "type": "quotes",
            "market_scope": "us",
            "items": [{
                "type": "quote",
                "code": "MU",
                "source": "yahoo_quote_batch",
                "quote": {"price": "1100.00", "market_session": "regular", "is_live": True},
            }],
        },
    )

    response = TestClient(app).get("/us/stocks/quotes?symbols=mu,JNJ,MU&refresh=true")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert calls == [(["MU", "JNJ"], True)]
    assert response.json()["items"][0]["quote"]["price"] == "1100.00"


def test_us_stock_quotes_endpoint_rejects_more_than_twenty_symbols():
    symbols = ",".join(f"US{index}" for index in range(21))

    response = TestClient(app).get(f"/us/stocks/quotes?symbols={symbols}")

    assert response.status_code == 422


def test_us_market_quant_signals_endpoint_returns_preliminary_us_candidates(monkeypatch):
    from app import main as main_module

    calls = []
    rate_limit_calls = []
    monkeypatch.setattr(
        main_module,
        "_enforce_rate_limit",
        lambda _request, bucket, **kwargs: rate_limit_calls.append((bucket, kwargs)),
    )
    canonical = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "snapshot_id": "us-rc1-snapshot",
        "snapshot_checksum": "feed-checksum",
        "refresh_required": False,
        "items": [],
    }
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: canonical,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "build_us_quant_signals",
        lambda limit, recent_days, feed=None: calls.append(
            (limit, recent_days, feed.get("snapshot_id"))
        ) or {
            "status": "ready",
            "data_state": "ready",
            "strategy_version": "position-lifecycle-us-v1-rc1",
            "methodology": ["1.5ATR private threshold"],
            "snapshot_id": feed.get("snapshot_id"),
            "snapshot_checksum": "feed-checksum",
            "new_entries_allowed": True,
            "confirmed_count": 0,
            "preliminary_count": 1,
            "items": [{
                "code": "NVDA",
                "name": "NVIDIA",
                "currency": "USD",
                "status": "preliminary",
                "score": 72,
                "entry_score_threshold": 65,
                "entry_setup": "trend_continuation",
                "chase_veto": None,
                "flow_semantics": "dollar_volume_participation_proxy",
                "current": {"action": "entry_watch", "position_open": False},
            }],
        },
    )

    response = TestClient(app).get("/us/market/quant-signals?limit=7&recent_days=21")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert calls == [(7, 21, "us-rc1-snapshot")]
    assert rate_limit_calls == [
        (
            "us_market_quant_signals",
            {
                "limit": main_module.US_MARKET_QUANT_SIGNAL_RATE_LIMIT_PER_MINUTE,
                "window_seconds": 60,
            },
        )
    ]
    assert main_module.US_MARKET_QUANT_SIGNAL_RATE_LIMIT_PER_MINUTE == 30
    assert response.json()["snapshot_id"] == "us-rc1-snapshot"
    assert response.json()["items"][0]["currency"] == "USD"
    assert response.json()["items"][0]["current"]["position_open"] is False
    assert "score" not in response.json()["items"][0]
    assert "entry_score_threshold" not in response.json()["items"][0]
    assert "entry_setup" not in response.json()["items"][0]
    assert "chase_veto" not in response.json()["items"][0]
    assert all(
        token in response.json()["methodology"][0]
        for token in ("수정 OHLC", "SPY·QQQ", "거래대금")
    )
    assert "1.5ATR" not in response.text


def test_us_market_recommendations_endpoint_exposes_independent_score_and_hides_signal_score(
    monkeypatch,
):
    from app import main as main_module

    canonical = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "snapshot_id": "us-rc1-snapshot",
        "snapshot_checksum": "feed-checksum",
        "items": [],
    }
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: canonical,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "build_us_recommendations",
        lambda **_kwargs: {
            "status": "ready",
            "data_state": "ready",
            "strategy_version": "position-lifecycle-us-v1-rc1",
            "methodology": ["1.5ATR private threshold"],
            "snapshot_id": "us-rc1-snapshot",
            "snapshot_checksum": "feed-checksum",
            "new_entries_allowed": True,
            "universe_members": [{"code": "PRIVATE", "cik": "private-cik"}],
            "items": [
                {
                    "code": "NVDA",
                    "score": 72,
                    "recommendation_score": 86.5,
                    "recommendation_model_version": "us-independent-recommendation-v1",
                    "recommendation_components": {"price_momentum": 91},
                    "entry_score_threshold": 65,
                    "entry_setup": "trend_continuation",
                    "chase_veto": None,
                    "ai_trade_signal": {
                        "code": "NVDA",
                        "strategy_version": "position-lifecycle-us-v1-rc1",
                        "score": 72,
                        "entry_score_threshold": 65,
                        "entry_setup": "trend_continuation",
                        "chase_veto": None,
                        "flow_semantics": "dollar_volume_participation_proxy",
                        "current": {
                            "action": "entry_watch",
                            "position_open": False,
                        },
                    },
                }
            ],
        },
    )

    response = TestClient(app).get("/us/market/recommendations")

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert "score" not in item
    assert item["recommendation_score"] == 86.5
    assert item["recommendation_components"] == {"price_momentum": 91}
    assert "entry_score_threshold" not in item
    assert "entry_setup" not in item
    assert "chase_veto" not in item
    assert "score" not in item["ai_trade_signal"]
    assert "entry_score_threshold" not in item["ai_trade_signal"]
    assert "entry_setup" not in item["ai_trade_signal"]
    assert "chase_veto" not in item["ai_trade_signal"]
    assert "universe_members" not in response.json()
    assert "1.5ATR" not in response.text


def test_us_stock_ai_analysis_endpoint_labels_dollar_volume_proxy(monkeypatch):
    # Keep historical v2 evidence regression; v3 projection has separate tests.
    monkeypatch.setattr("app.main.project_us_hybrid_feed", lambda db, feed, **kwargs: feed)
    from app import main as main_module

    canonical = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v2-rc1",
        "rollout_mode": "model_replay",
        "execution_enabled": False,
        "snapshot_id": "us-rc1-snapshot",
        "snapshot_checksum": "feed-checksum",
        "new_entries_allowed": True,
        "universe_as_of": "2026-09-09",
        "universe_members": [{"code": "NVDA"}],
        "items": [
            {
                "code": "NVDA",
                "data_state": "ready",
                "signal_at": "2026-09-09T20:00:00+00:00",
                "flow_semantics": "dollar_volume_participation_proxy",
                "public_reasons": [
                    {"key": "trend_20d", "state": "positive", "available": True},
                    {"key": "trend_60d", "state": "positive", "available": True},
                    {"key": "flow", "state": "positive", "available": True},
                ],
                "current": {
                    "action": "entry_pending",
                    "label": "예비 매수",
                    "score": 72,
                    "private_threshold": 65,
                },
            }
        ],
    }
    dashboard = {
        "code": "NVDA",
        "name": "NVIDIA",
        "market": "NASDAQ",
        "currency": "USD",
        "flow_semantics": "dollar_volume_participation_proxy",
        "momentum": {
            "one_month_return": -50.0,
            "three_month_return": -60.0,
            "trading_value_change": -80.0,
        },
    }
    monkeypatch.setattr(
        main_module,
        "us_stock_dashboard",
        lambda *_args, **_kwargs: dashboard,
    )
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: canonical,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "build_stock_ai_analysis",
        lambda _dashboard: {
            "code": "NVDA",
            "name": "NVIDIA",
            "market": "NASDAQ",
            "as_of": "2026-09-09T20:00:00+00:00",
            "generated_at": "2026-09-09T20:01:00+00:00",
            "stance": "watch",
            "confidence": 72,
            "score": 72,
            "summary": "private US analysis",
            "key_points": ["private flow detail"],
            "strategy": ["private strategy"],
            "risks": ["private risk"],
        },
    )

    response = TestClient(app).get("/us/stocks/NVDA/ai-analysis")

    assert response.status_code == 200
    payload = response.json()
    flow = payload["public_reasons"][2]
    assert [reason["label"] for reason in payload["public_reasons"]] == [
        "20일 가격",
        "60일 가격",
        "거래대금 참여도",
    ]
    assert flow["label"] == "거래대금 참여도"
    assert [reason["state"] for reason in payload["public_reasons"]] == [
        "positive",
        "positive",
        "positive",
    ]
    assert "가격×거래량" in flow["summary"]
    assert "투자자 순매수나 ETF 순유입이 아닙니다" in flow["note"]
    assert payload["strategy_version"] == "position-lifecycle-us-v2-rc1"
    assert payload["rollout_mode"] == "model_replay"
    assert payload["execution_enabled"] is False
    assert payload["snapshot_id"] == "us-rc1-snapshot"
    assert payload["snapshot_checksum"] == "feed-checksum"
    assert payload["new_entries_allowed"] is True
    assert payload["is_current_universe_member"] is True
    assert payload["public_evidence_status"] == "ready"
    assert payload["evidence_session_date"] == "2026-09-09"
    assert payload["confidence"] is None
    assert (payload["data_covered"], payload["data_total"]) == (3, 3)
    assert payload["stance"] == "예비 매수"
    assert payload["current"] == {
        "action": "entry_pending",
        "label": "예비 매수",
        "position_open": False,
        "model_exposure_percent": 0,
        "live_observation": False,
        "as_of": "2026-09-09",
    }
    assert "수급" not in payload["summary"]
    assert "수급" not in payload["strategy"][0]
    assert "투자자 순매수나 ETF 순유입이 아닙니다" in payload["generation_note"]
    assert "private_threshold" not in response.text
    assert "private" not in response.text


@pytest.mark.parametrize("case", ["preparing", "missing_identity", "outside_top100"])
def test_us_stock_ai_analysis_fails_closed_without_canonical_candidate(
    monkeypatch,
    case,
):
    monkeypatch.setattr("app.main.project_us_hybrid_feed", lambda db, feed, **kwargs: feed)
    from app import main as main_module

    feed = {
        "status": "preparing" if case == "preparing" else "ready",
        "data_state": "preparing" if case == "preparing" else "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "rollout_mode": "shadow",
        "execution_enabled": False,
        "snapshot_id": None if case in {"preparing", "missing_identity"} else "us-rc1-snapshot",
        "snapshot_checksum": None if case in {"preparing", "missing_identity"} else "feed-checksum",
        "new_entries_allowed": case != "preparing",
        "universe_as_of": None if case == "preparing" else "2026-09-09",
        "universe_members": (
            []
            if case == "preparing"
            else [{"code": "TSLA" if case == "missing_identity" else "NVDA"}]
        ),
        "items": [],
    }
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: feed,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "us_stock_dashboard",
        lambda *_args, **_kwargs: {
            "code": "TSLA",
            "name": "Tesla",
            "market": "NASDAQ",
            "currency": "USD",
            "flow_semantics": "dollar_volume_participation_proxy",
            "momentum": {
                "one_month_return": 30.0,
                "three_month_return": 50.0,
                "trading_value_change": 80.0,
            },
        },
    )
    monkeypatch.setattr(
        main_module,
        "build_stock_ai_analysis",
        lambda _dashboard: {
            "code": "TSLA",
            "name": "Tesla",
            "market": "NASDAQ",
            "as_of": "2026-09-09T20:00:00+00:00",
            "generated_at": "2026-09-09T20:01:00+00:00",
            "stance": "관심 매수 후보",
            "confidence": 99,
            "summary": "private buy now",
            "key_points": ["private live evidence"],
            "strategy": ["private actionable entry"],
            "risks": [],
        },
    )

    response = TestClient(app).get("/us/stocks/TSLA/ai-analysis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["stance"] == "관망 우선"
    assert payload["new_entries_allowed"] is False
    assert payload["is_current_universe_member"] is (
        None if case in {"preparing", "missing_identity"} else False
    )
    assert payload["confidence"] is None
    assert (payload["data_covered"], payload["data_total"]) == (0, 3)
    assert payload["current"]["action"] == "no_signal"
    if case == "outside_top100":
        assert payload["public_evidence_status"] == "not_applicable"
        assert payload["evidence_session_date"] == "2026-09-09"
        assert payload["public_reasons"] == []
    else:
        assert payload["public_evidence_status"] == "preparing"
        assert payload["evidence_session_date"] is None
        assert all(
            reason["available"] is False
            for reason in payload["public_reasons"]
        )
    assert "관망" in payload["summary"]
    if case in {"preparing", "missing_identity"}:
        assert "준비" in payload["summary"]
    assert "private" not in response.text
    assert "관심 매수 후보" not in response.text


@pytest.mark.parametrize(
    ("request_symbol", "member_code", "dashboard_code"),
    [
        ("BRK-B", "BRK.B", "BRK-B"),
        ("NVDA", "NVDA", "NVDA"),
    ],
    ids=["share_class_alias", "exact_symbol"],
)
def test_us_stock_ai_analysis_keeps_top100_member_ready_without_signal(
    monkeypatch,
    request_symbol,
    member_code,
    dashboard_code,
):
    monkeypatch.setattr("app.main.project_us_hybrid_feed", lambda db, feed, **kwargs: feed)
    from app import main as main_module

    feed = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "rollout_mode": "shadow",
        "execution_enabled": False,
        "snapshot_id": "us-rc1-snapshot",
        "snapshot_checksum": "feed-checksum",
        "new_entries_allowed": True,
        "universe_as_of": "2026-09-09",
        "universe_members": [
            {"code": member_code, "name": "Top 100 Company", "market": "NYSE"}
        ],
        "public_member_signals": [
            {
                "code": member_code,
                "data_state": "ready",
                "signal_at": "2026-09-09T20:00:00+00:00",
                "public_reasons": [
                    {"key": "trend_20d", "state": "positive", "available": True},
                    {"key": "trend_60d", "state": "neutral", "available": True},
                    {"key": "flow", "state": "negative", "available": True},
                ],
                "current": {"action": "no_signal", "label": "관망"},
            }
        ],
        "items": [],
    }
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: feed,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "us_stock_dashboard",
        lambda *_args, **_kwargs: {
            "code": dashboard_code,
            "name": "Top 100 Company",
            "market": "NYSE",
            "currency": "USD",
            "flow_semantics": "dollar_volume_participation_proxy",
        },
    )
    monkeypatch.setattr(
        main_module,
        "build_stock_ai_analysis",
        lambda _dashboard: {
            "code": dashboard_code,
            "name": "Top 100 Company",
            "market": "NYSE",
            "as_of": "2026-09-09T20:00:00+00:00",
            "generated_at": "2026-09-09T20:01:00+00:00",
            "stance": "관심 매수 후보",
            "confidence": 99,
            "summary": "private live buy case",
            "key_points": [],
            "strategy": [],
            "risks": [],
        },
    )

    response = TestClient(app).get(
        f"/us/stocks/{request_symbol}/ai-analysis"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == member_code
    assert payload["is_current_universe_member"] is True
    assert payload["new_entries_allowed"] is True
    assert payload["public_evidence_status"] == "ready"
    assert payload["evidence_session_date"] == "2026-09-09"
    assert payload["current"]["action"] == "no_signal"
    assert payload["current"]["as_of"] == "2026-09-09"
    assert payload["stance"] == "관망 우선"
    assert (payload["data_covered"], payload["data_total"]) == (3, 3)
    assert [reason["state"] for reason in payload["public_reasons"]] == [
        "positive",
        "neutral",
        "negative",
    ]
    assert all(reason["available"] is True for reason in payload["public_reasons"])
    assert [reason["label"] for reason in payload["public_reasons"]] == [
        "20일 가격",
        "60일 가격",
        "거래대금 참여도",
    ]
    assert str(payload["as_of"]).startswith("2026-09-09T20:00:00")
    assert "private" not in response.text


@pytest.mark.parametrize(
    ("action", "in_top100", "expected_action", "expected_evidence"),
    [
        ("holding", True, "holding", "ready"),
        ("exited", True, "exited", "ready"),
        ("holding", False, "holding", "ready"),
        ("entry_pending", True, "no_signal", "ready"),
        ("entry_pending", False, "no_signal", "not_applicable"),
    ],
)
def test_us_stock_ai_analysis_stale_daily_setup_preserves_only_verified_ledger(
    monkeypatch, action, in_top100, expected_action, expected_evidence,
):
    from app import main as main_module

    signal = {
        "code": "KO", "name": "Coca-Cola", "market": "NYSE",
        "data_state": "ready", "signal_date": "2026-11-04",
        "public_reasons": [
            {"key": key, "state": "positive", "available": True,
             "summary": "확인된 공개 근거", "as_of": "2026-11-04"}
            for key in ("trend_20d", "trend_60d", "flow")
        ],
        "current": {
            "action": action, "label": action,
            "position_open": action == "holding",
            "entry_date": "2026-11-02" if action in {"holding", "exited"} else None,
        },
    }
    feed = {
        "status": "ready", "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v3-hybrid1",
        "rollout_mode": "hybrid_forward", "hybrid_ledger_ready": True,
        "execution_enabled": False, "snapshot_id": "hybrid-ledger-1",
        "snapshot_checksum": "ledger-checksum", "new_entries_allowed": False,
        "universe_as_of": "2026-11-04",
        "universe_members": ([{"code": "KO", "name": "Coca-Cola", "market": "NYSE"}]
                             if in_top100 else []),
        "items": [signal],
    }
    monkeypatch.setattr(main_module, "load_us_position_lifecycle_snapshot",
                        lambda *_args, **_kwargs: feed)
    monkeypatch.setattr(main_module, "project_us_hybrid_feed",
                        lambda _db, payload, **_kwargs: payload)
    monkeypatch.setattr(main_module, "us_position_lifecycle_refresh_due",
                        lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main_module, "_us_position_lifecycle_refresh_allowed",
                        lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main_module, "us_stock_dashboard", lambda *_args, **_kwargs: {
        "code": "KO", "name": "Coca-Cola", "market": "NYSE", "currency": "USD",
        "flow_semantics": "dollar_volume_participation_proxy",
    })
    monkeypatch.setattr(main_module, "build_stock_ai_analysis", lambda _dashboard: {
        "code": "KO", "name": "Coca-Cola", "market": "NYSE",
        "generated_at": "2026-11-04T21:00:00+00:00",
        "stance": "관망 우선", "strategy": [], "risks": [],
    })

    response = TestClient(app).get("/us/stocks/KO/ai-analysis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["new_entries_allowed"] is False
    assert payload["is_current_universe_member"] is in_top100
    assert payload["public_evidence_status"] == expected_evidence
    assert payload["current"]["action"] == expected_action
    assert payload["current"]["position_open"] is (expected_action == "holding")
    if expected_evidence == "ready":
        assert all(reason["available"] for reason in payload["public_reasons"])
    else:
        assert payload["public_reasons"] == []


def test_us_stock_ai_analysis_repairs_legacy_member_evidence_without_full_scan(
    monkeypatch,
):
    monkeypatch.setattr("app.main.project_us_hybrid_feed", lambda db, feed, **kwargs: feed)
    from app import main as main_module

    feed = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "rollout_mode": "shadow",
        "execution_enabled": False,
        "snapshot_id": "legacy-us-rc1-snapshot",
        "snapshot_checksum": "legacy-feed-checksum",
        "new_entries_allowed": True,
        "universe_as_of": "2026-09-09",
        "universe_members": [
            {"code": "LEGACY", "name": "Legacy Member", "market": "NASDAQ"}
        ],
        "items": [],
    }
    recovered = []
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: feed,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "build_us_member_public_evidence",
        lambda symbol, **kwargs: recovered.append((symbol, kwargs["universe_date"]))
        or {
            "code": symbol,
            "data_state": "ready",
            "signal_at": "2026-09-09T20:00:00+00:00",
            "public_reasons": [
                {
                    "key": "trend_20d",
                    "state": "positive",
                    "available": True,
                    "as_of": "2026-09-09T20:00:00+00:00",
                },
                {
                    "key": "trend_60d",
                    "state": "neutral",
                    "available": True,
                    "as_of": "2026-09-09T20:00:00+00:00",
                },
                {
                    "key": "flow",
                    "state": "positive",
                    "available": True,
                    "as_of": "2026-09-09T20:00:00+00:00",
                },
            ],
            "current": {"action": "no_signal", "label": "관망"},
        },
    )
    monkeypatch.setattr(
        main_module,
        "us_stock_dashboard",
        lambda *_args, **_kwargs: {
            "code": "LEGACY",
            "name": "Legacy Member",
            "market": "NASDAQ",
            "currency": "USD",
            "flow_semantics": "dollar_volume_participation_proxy",
        },
    )
    monkeypatch.setattr(
        main_module,
        "build_stock_ai_analysis",
        lambda _dashboard: {
            "code": "LEGACY",
            "name": "Legacy Member",
            "market": "NASDAQ",
            "as_of": "2026-09-09T20:00:00+00:00",
            "generated_at": "2026-09-09T20:01:00+00:00",
            "stance": "private",
            "confidence": 99,
            "summary": "private",
            "key_points": [],
            "strategy": [],
            "risks": [],
        },
    )

    response = TestClient(app).get("/us/stocks/LEGACY/ai-analysis")

    assert response.status_code == 200
    payload = response.json()
    assert recovered == [("LEGACY", date(2026, 9, 9))]
    assert payload["snapshot_id"] == "legacy-us-rc1-snapshot"
    assert payload["data_covered"] == 3
    assert payload["new_entries_allowed"] is True
    assert payload["public_evidence_status"] == "ready"
    assert payload["evidence_session_date"] == "2026-09-09"
    assert payload["current"]["action"] == "no_signal"
    assert all(reason["available"] is True for reason in payload["public_reasons"])
    assert [reason["label"] for reason in payload["public_reasons"]] == [
        "20일 가격",
        "60일 가격",
        "거래대금 참여도",
    ]


def test_us_market_cold_request_returns_preparing_and_only_enqueues_refresh(monkeypatch):
    from app import main as main_module
    from app.services import us_position_lifecycle

    enqueued = []
    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_refresh_allowed",
        lambda _now: True,
    )
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        main_module,
        "_enqueue_us_position_lifecycle_refresh",
        lambda _tasks: enqueued.append(True) or True,
    )
    monkeypatch.setattr(
        us_position_lifecycle,
        "build_us_position_lifecycle_feed",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("GET must not run the 100-name upstream scan")
        ),
    )

    response = TestClient(app).get("/us/market/quant-signals?limit=7")

    assert response.status_code == 200
    assert response.json()["status"] == "preparing"
    assert response.json()["data_state"] == "preparing"
    assert response.json()["items"] == []
    assert response.json()["refresh_enqueued"] is True
    assert enqueued == [True]


def test_us_market_refresh_query_serves_fresh_snapshot_while_enqueuing(monkeypatch):
    from app import main as main_module

    canonical = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "snapshot_id": "us-rc1-snapshot",
        "snapshot_checksum": "feed-checksum",
        "refresh_required": False,
        "items": [],
    }
    enqueued = []
    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_refresh_allowed",
        lambda _now: True,
    )
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: canonical,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        main_module,
        "_enqueue_us_position_lifecycle_refresh",
        lambda _tasks: enqueued.append(True) or True,
    )

    response = TestClient(app).get("/us/market/recommendations?refresh=true")

    assert response.status_code == 200
    assert response.json()["snapshot_id"] == "us-rc1-snapshot"
    assert response.json()["refresh_requested"] is True
    assert response.json()["refresh_enqueued"] is True
    assert enqueued == [True]


def test_us_market_regular_session_request_never_enqueues_publication(monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_refresh_allowed",
        lambda _now: False,
    )
    monkeypatch.setattr(
        main_module,
        "_enqueue_us_position_lifecycle_refresh",
        lambda _tasks: (_ for _ in ()).throw(
            AssertionError("regular-session GET must not enqueue publication")
        ),
    )

    response = TestClient(app).get("/us/market/quant-signals?refresh=true")

    assert response.status_code == 200
    assert response.json()["status"] == "preparing"
    assert response.json()["refresh_requested"] is True
    assert response.json()["refresh_enqueued"] is False
    assert response.json()["entry_pending_count"] == 0


def test_us_market_regular_session_request_enqueues_one_time_schema_upgrade(
    monkeypatch,
):
    from app import main as main_module

    canonical = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": "position-lifecycle-us-v1-rc1",
        "snapshot_id": "legacy-us-rc1-snapshot",
        "snapshot_checksum": "legacy-feed-checksum",
        "refresh_required": False,
        "universe_count": 100,
        "universe_members": [
            {"code": f"A{index:03d}"} for index in range(100)
        ],
        "items": [],
    }
    enqueued = []
    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_module,
        "load_us_position_lifecycle_snapshot",
        lambda *_args, **_kwargs: canonical,
    )
    monkeypatch.setattr(
        main_module,
        "us_position_lifecycle_refresh_due",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_refresh_allowed",
        lambda _now: False,
    )
    monkeypatch.setattr(
        main_module,
        "_enqueue_us_position_lifecycle_refresh",
        lambda _tasks, *, allow_schema_upgrade=False: (
            enqueued.append(allow_schema_upgrade) or True
        ),
    )

    response = TestClient(app).get("/us/market/quant-signals")

    assert response.status_code == 200
    assert response.json()["snapshot_id"] == "legacy-us-rc1-snapshot"
    assert response.json()["refresh_enqueued"] is True
    assert enqueued == [True]


def test_us_collector_backfills_legacy_member_evidence_during_regular_session(
    monkeypatch,
):
    from app import main as main_module

    calls = []

    class RefreshLock:
        @staticmethod
        def acquire(*, blocking):
            assert blocking is False
            return True

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_first_iteration(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_snapshot_due",
        lambda _now: True,
    )
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_schema_upgrade_due",
        lambda _now: True,
    )
    monkeypatch.setattr(
        main_module,
        "_us_position_lifecycle_refresh_allowed",
        lambda _now: False,
    )
    monkeypatch.setattr(
        main_module,
        "_run_reserved_us_position_lifecycle_refresh",
        lambda *, allow_schema_upgrade=False: calls.append(allow_schema_upgrade),
    )
    monkeypatch.setattr(main_module, "us_position_lifecycle_refresh_lock", RefreshLock())
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_first_iteration)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_us_position_lifecycle_refresh_loop())

    assert calls == [True]


@pytest.mark.qa_gate
@pytest.mark.parametrize("first_result", ["exception", "unavailable"])
def test_market_quant_signal_refresh_loop_retries_without_dying(
    monkeypatch, caplog, first_result
):
    from app import main as main_module

    assert main_module.logger.level == logging.INFO
    caplog.set_level(logging.INFO)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 9, 10, tzinfo=tz)

    attempts = []
    intervals = []

    def refresh(**kwargs):
        attempts.append(kwargs["reuse_regular_preflight"])
        if len(attempts) == 1:
            if first_result == "exception":
                raise RuntimeError("transient refresh failure")
            return None
        return {"status": "ready"}

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_recovery(seconds):
        intervals.append(seconds)
        if len(intervals) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda _now: True)
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_views_snapshot", refresh)
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_recovery)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop())

    assert attempts == [False, False]
    assert intervals == [30, 5]
    assert "retrying in 30s" in caplog.text
    assert "Market quant signal refresh loop started" in caplog.text
    assert "Market quant signal refresh started" in caplog.text
    assert "Market quant signal refresh completed" in caplog.text


@pytest.mark.qa_gate
def test_closing_auction_capture_runs_independently_of_top150_scan(monkeypatch):
    from app import main as main_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 15, 34, tzinfo=tz)

    calls = []

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_first_iteration(seconds):
        calls.append(("sleep", seconds))
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module, "is_korea_market_session_date", lambda *_args: True)
    monkeypatch.setattr(main_module.kis_rest_provider, "is_configured", lambda: True)
    monkeypatch.setattr(
        main_module, "_capture_market_closing_auction_trades",
        lambda: calls.append(("capture", None)) or {
            "candidates": 1, "captured": 1, "unverified": 0,
        },
    )
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_first_iteration)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_closing_auction_capture_loop())

    assert calls == [("capture", None), ("sleep", 30)]


@pytest.mark.qa_gate
def test_market_quant_signal_views_share_one_live_quote_scan(monkeypatch):
    from app import main as main_module

    quotes = {"005930": {"price": 100_000}}
    scans = []
    scopes = []
    monkeypatch.setattr(
        main_module,
        "settings",
        type("Settings", (), {"market_quant_signal_source_url": ""})(),
    )
    monkeypatch.setattr(main_module, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(
        main_module,
        "_market_quant_signal_live_quotes",
        lambda _db, universe_limit, _now: scans.append(universe_limit) or quotes,
    )

    def refresh(**kwargs):
        scopes.append((
            kwargs.get("universe_limit", main_module.MARKET_SIGNAL_UNIVERSE_LIMIT),
            kwargs.get("limit", 0), kwargs.get("recent_days", 30), kwargs["live_quotes"],
            kwargs.get("reuse_regular_preflight", False),
        ))
        return {"status": "ready"}

    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_snapshot", refresh)

    assert main_module._refresh_market_quant_signal_views_snapshot() == {"status": "ready"}
    assert scans == [main_module.MARKET_SIGNAL_UNIVERSE_LIMIT]
    assert scopes == [
        (main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 30, quotes, False),
        (100, 100, 30, quotes, True),
        (main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 90, quotes, True),
    ]
    assert all(scope[3] is quotes for scope in scopes)

    scopes.clear()
    scans.clear()
    assert main_module._refresh_market_quant_signal_views_snapshot(
        refresh_detail=False
    ) == {"status": "ready"}
    assert scans == [main_module.MARKET_SIGNAL_UNIVERSE_LIMIT]
    assert scopes == [
        (main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 30, quotes, False),
        (100, 100, 30, quotes, True),
    ]

    scopes.clear()
    scans.clear()
    quote_sink = []
    assert main_module._refresh_market_quant_signal_views_snapshot(
        refresh_detail=False, quote_sink=quote_sink
    ) == {"status": "ready"}
    assert scans == [main_module.MARKET_SIGNAL_UNIVERSE_LIMIT]
    assert scopes == [(main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 30, quotes, False)]
    assert quote_sink == [quotes]

    monkeypatch.setattr(
        main_module,
        "_refresh_market_quant_signal_snapshot",
        lambda **kwargs: None if kwargs.get("recent_days") == 90 else {"status": "ready"},
    )
    assert main_module._refresh_market_quant_signal_views_snapshot() is None


@pytest.mark.qa_gate
def test_market_quant_signal_refresh_loop_prioritizes_candidate_scans(monkeypatch):
    from app import main as main_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 10, 10, tzinfo=tz)

    elapsed = [0.0]
    scan_scopes = []
    sleep_intervals = []

    def refresh(*, refresh_detail, reuse_regular_preflight):
        scan_scopes.append((refresh_detail, reuse_regular_preflight))
        elapsed[0] += 70
        return {"status": "ready", "snapshot_generated_at": "2026-10-08T01:10:00+00:00"}

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_six_scans(seconds):
        sleep_intervals.append(seconds)
        elapsed[0] += seconds
        if len(sleep_intervals) == 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module.time_module, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda _now: True)
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_views_snapshot", refresh)
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_six_scans)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop())

    assert scan_scopes == [
        (True, False), (False, True), (False, True),
        (False, True), (False, True), (True, True),
    ]
    assert sleep_intervals == [5] * 6


@pytest.mark.qa_gate
def test_market_quant_signal_detail_queue_does_not_hold_candidate_loop(monkeypatch):
    from app import main as main_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 10, 10, tzinfo=tz)

    calls = []
    intervals = []
    detail_quotes = asyncio.Queue(maxsize=1)

    def refresh(*, refresh_detail, reuse_regular_preflight, quote_sink):
        calls.append((refresh_detail, reuse_regular_preflight))
        quote_sink.append({"scan": len(calls)})
        return {"status": "ready"}

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_three_scans(seconds):
        intervals.append(seconds)
        if len(intervals) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda _now: True)
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_views_snapshot", refresh)
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_three_scans)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop(
            detail_quotes=detail_quotes
        ))

    assert calls == [(False, False), (False, True), (False, True)]
    assert intervals == [5, 5, 5]
    assert detail_quotes.get_nowait() == {"scan": 3}


@pytest.mark.qa_gate
def test_market_signal_refreshes_completed_close_once_before_open(monkeypatch):
    from app import main as main_module

    kst = ZoneInfo("Asia/Seoul")
    phase = [datetime(2026, 11, 13, 8, 49, tzinfo=kst)]
    next_phases = [
        datetime(2026, 11, 13, 8, 51, tzinfo=kst),
        datetime(2026, 11, 13, 8, 56, tzinfo=kst),
        datetime(2026, 11, 13, 9, 0, tzinfo=kst),
    ]
    scans = []

    class PhaseDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return phase[0].astimezone(tz) if tz else phase[0]

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def advance(_seconds):
        if next_phases:
            phase[0] = next_phases.pop(0)
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", PhaseDatetime)
    monkeypatch.setattr(
        main_module, "is_korea_market_session_date", lambda *_args: True
    )
    monkeypatch.setattr(
        main_module, "_quant_signal_quote_refresh_active",
        lambda now: now.time() >= main_module.time(9, 0),
    )
    monkeypatch.setattr(
        main_module, "_refresh_market_quant_signal_views_snapshot",
        lambda **_kwargs: scans.append(phase[0].strftime("%H:%M"))
        or {"status": "ready", "snapshot_generated_at": phase[0].isoformat()},
    )
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", advance)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop())

    assert scans == ["08:49", "08:51", "09:00"]


@pytest.mark.qa_gate
def test_market_signal_refresh_recovers_only_missing_completed_session_on_weekend(monkeypatch):
    from app import main as main_module

    weekend = datetime(2026, 12, 6, 12, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    dates = {main_module.MARKET_SIGNAL_UNIVERSE_LIMIT: "2026-12-04", 100: "2026-12-03"}
    scans = []
    pauses = []

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return weekend.astimezone(tz) if tz else weekend.replace(tzinfo=None)

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def advance(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            raise asyncio.CancelledError

    def refresh(**kwargs):
        scans.append(kwargs)
        dates[100] = "2026-12-04"
        return {"status": "ready", "snapshot_generated_at": weekend.isoformat()}

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(
        main_module, "load_market_quant_signal_snapshot",
        lambda _db, *, universe_limit, **_kwargs: {
            "execution_model": main_module.EXECUTION_MODEL,
            "universe_as_of": dates[universe_limit],
        },
    )
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_views_snapshot", refresh)
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", advance)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop())

    assert scans == [{"refresh_detail": True, "reuse_regular_preflight": False}]
    assert pauses == [300, 300]


@pytest.mark.qa_gate
def test_market_quant_signal_detail_worker_uses_separate_scope(monkeypatch):
    from app import main as main_module

    calls = []
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait({"005930": {"price": 100}})

    async def run_inline(function, *args, **kwargs):
        calls.append((function, kwargs))
        if len(calls) == 2:
            raise asyncio.CancelledError
        return {"status": "ready"}

    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_detail_refresh_loop(queue))

    assert calls == [
        (
            main_module._refresh_market_quant_signal_snapshot,
            {"universe_limit": 100, "limit": 100, "recent_days": 30,
             "live_quotes": {"005930": {"price": 100}}, "reuse_regular_preflight": True},
        ),
        (
            main_module._refresh_market_quant_signal_snapshot,
            {"recent_days": 90, "live_quotes": {"005930": {"price": 100}},
             "reuse_regular_preflight": True},
        ),
    ]
    assert calls[0][1]["live_quotes"] is calls[1][1]["live_quotes"]
    assert main_module._market_quant_signal_scope_lock(100, 100, 30) is not (
        main_module._market_quant_signal_scope_lock(150, 0, 30)
    )


@pytest.mark.qa_gate
def test_market_signal_reuses_published_same_phase_preflight_after_restart(monkeypatch):
    from app import main as main_module

    published = {
        "execution_model": main_module.EXECUTION_MODEL,
        "snapshot_generated_at": "2026-10-08T00:05:00+00:00",
    }
    monkeypatch.setattr(main_module, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(
        main_module, "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: published,
    )
    now = datetime(2026, 10, 8, 10, 10, tzinfo=ZoneInfo("Asia/Seoul"))
    assert main_module._market_signal_reusable_preflight_key(now) == (now.date(), "regular")
    published["snapshot_generated_at"] = "2026-10-08T06:41:00+00:00"
    assert main_module._market_signal_reusable_preflight_key(now) is None
    published["snapshot_generated_at"] = "2026-10-07T00:05:00+00:00"
    assert main_module._market_signal_reusable_preflight_key(now) is None


@pytest.mark.qa_gate
def test_market_signal_restart_skips_redundant_preflight_and_starts_retry(monkeypatch):
    from app import main as main_module

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 10, 10, tzinfo=tz)

    calls = []
    ready = asyncio.Event()

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def stop_after_publication(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda _now: True)
    monkeypatch.setattr(main_module, "is_korea_regular_market_session", lambda _now: True)
    monkeypatch.setattr(
        main_module, "_market_signal_reusable_preflight_key",
        lambda now: (now.date(), "regular"),
    )
    monkeypatch.setattr(
        main_module, "_refresh_market_quant_signal_views_snapshot",
        lambda **kwargs: calls.append(kwargs["reuse_regular_preflight"]) or {"status": "ready"},
    )
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", stop_after_publication)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop(ready))

    assert calls == [True]
    assert ready.is_set()


@pytest.mark.qa_gate
def test_regular_price_preflight_restarts_at_close(monkeypatch):
    from app import main as main_module

    phase = [datetime(2026, 10, 8, 15, 29, tzinfo=ZoneInfo("Asia/Seoul"))]
    scans = []

    class PhaseDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return phase[0].astimezone(tz) if tz else phase[0]

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def advance(seconds):
        if len(scans) == 1:
            phase[0] = datetime(2026, 10, 8, 15, 40, tzinfo=ZoneInfo("Asia/Seoul"))
        elif len(scans) == 2:
            phase[0] = datetime(2026, 10, 8, 15, 41, tzinfo=ZoneInfo("Asia/Seoul"))
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "datetime", PhaseDatetime)
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda _now: True)
    monkeypatch.setattr(
        main_module, "_refresh_market_quant_signal_views_snapshot",
        lambda **kwargs: scans.append(kwargs["reuse_regular_preflight"]) or {"status": "ready"},
    )
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module.asyncio, "sleep", advance)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main_module._run_market_quant_signal_refresh_loop())

    assert scans == [False, False, True]


@pytest.mark.qa_gate
def test_regular_price_retry_waits_for_first_publication(monkeypatch):
    from app import main as main_module

    calls = []
    ready = asyncio.Event()
    original_sleep = asyncio.sleep

    async def sleep_once(seconds):
        assert seconds == main_module.MARKET_SIGNAL_REGULAR_EVIDENCE_RETRY_SECONDS
        calls.append("waited")

    async def run_inline(function, *args, **kwargs):
        calls.append("retry")
        function(*args, **kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module.asyncio, "sleep", sleep_once)
    monkeypatch.setattr(main_module.asyncio, "to_thread", run_inline)
    monkeypatch.setattr(main_module, "is_korea_regular_market_session", lambda _now: True)
    monkeypatch.setattr(main_module, "_regular_evidence_retry_window", lambda _now: True)
    monkeypatch.setattr(
        main_module, "_retry_market_quant_signal_regular_evidence",
        lambda: calls.append("collected"),
    )

    async def exercise():
        task = asyncio.create_task(
            main_module._run_market_quant_signal_regular_evidence_retry_loop(ready)
        )
        await original_sleep(0)
        assert calls == []
        ready.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert calls == ["waited", "retry", "collected"]


@pytest.mark.qa_gate
def test_regular_evidence_retry_window_includes_premarket_but_not_closed_market():
    from app import main as main_module

    tz = ZoneInfo("Asia/Seoul")
    assert not main_module._regular_evidence_retry_window(datetime(2026, 11, 11, 5, 59, tzinfo=tz))
    assert main_module._regular_evidence_retry_window(datetime(2026, 11, 11, 6, 0, tzinfo=tz))
    assert main_module._regular_evidence_retry_window(datetime(2026, 11, 11, 8, 30, tzinfo=tz))
    assert main_module._regular_evidence_retry_window(datetime(2026, 11, 11, 9, 0, tzinfo=tz))
    assert not main_module._regular_evidence_retry_window(datetime(2026, 11, 11, 15, 31, tzinfo=tz))
    assert not main_module._regular_evidence_retry_window(datetime(2026, 11, 15, 8, 30, tzinfo=tz))


@pytest.mark.qa_gate
@pytest.mark.parametrize(
    ("regular_session", "valid_quotes", "published"),
    [(True, 53, False), (True, 142, False), (True, 143, True), (False, 53, True)],
)
def test_market_signal_refresh_preserves_snapshot_when_live_quote_coverage_collapses(
    monkeypatch, caplog, regular_session, valid_quotes, published,
):
    from app import main as main_module

    caplog.set_level("WARNING", logger=main_module.logger.name)
    quotes = main_module.MarketQuoteFanout(expected_symbols=150)
    quotes.update({f"{index:06d}": {"price": 100} for index in range(valid_quotes)})
    calls = []
    monkeypatch.setattr(
        main_module, "settings",
        type("Settings", (), {"market_quant_signal_source_url": ""})(),
    )
    monkeypatch.setattr(main_module, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(
        main_module, "is_korea_regular_market_session", lambda *_: regular_session,
    )
    monkeypatch.setattr(
        main_module, "_market_quant_signal_live_quotes", lambda *_args: quotes,
    )
    monkeypatch.setattr(
        main_module, "_refresh_market_quant_signal_snapshot",
        lambda **kwargs: calls.append(kwargs) or {"status": "ready"},
    )

    result = main_module._refresh_market_quant_signal_views_snapshot()

    assert (result is not None) is published
    assert [
        (
            call.get("universe_limit", main_module.MARKET_SIGNAL_UNIVERSE_LIMIT),
            call.get("limit", 0),
            call.get("recent_days", 30),
        )
        for call in calls
    ] == (
        [
            (main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 30),
            (100, 100, 30),
            (main_module.MARKET_SIGNAL_UNIVERSE_LIMIT, 0, 90),
        ]
        if published
        else []
    )
    if published:
        assert all(call["live_quotes"] is quotes for call in calls)
    else:
        assert "preserving snapshot" in caplog.text
        assert "valid_quotes=53" in caplog.text or "valid_quotes=142" in caplog.text


@pytest.mark.qa_gate
def test_market_signal_direct_refresh_cannot_publish_incomplete_live_quote_fanout(monkeypatch):
    from app import main as main_module

    quotes = main_module.MarketQuoteFanout(expected_symbols=150)
    quotes.update({f"{index:06d}": {"price": 100} for index in range(53)})
    monkeypatch.setattr(
        main_module, "settings",
        type("Settings", (), {"market_quant_signal_source_url": ""})(),
    )
    monkeypatch.setattr(main_module, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(main_module, "_market_quant_signal_live_quotes", lambda *_: quotes)
    monkeypatch.setattr(main_module, "is_korea_regular_market_session", lambda *_: True)
    monkeypatch.setattr(
        main_module, "_repair_market_quant_signal_ohlc",
        lambda *_args, **_kwargs: pytest.fail("incomplete quotes reached payload build"),
    )

    assert main_module._refresh_market_quant_signal_snapshot() is None


@pytest.mark.qa_gate
def test_market_signal_cold_api_reports_preparing_instead_of_publishing_missing_quotes(monkeypatch):
    from fastapi import BackgroundTasks, Request, Response
    from types import SimpleNamespace
    from app import main as main_module

    quotes = main_module.MarketQuoteFanout(expected_symbols=100)
    quotes.update({f"{index:06d}": {"price": 100} for index in range(20)})
    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main_module, "settings",
        type("Settings", (), {"market_quant_signal_source_url": ""})(),
    )
    monkeypatch.setattr(main_module, "market_quant_signal_cache", SimpleNamespace(get=lambda *_: None))
    monkeypatch.setattr(main_module, "load_market_quant_signal_snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_module, "_market_quant_signal_live_quotes", lambda *_args: quotes)
    monkeypatch.setattr(main_module, "is_korea_regular_market_session", lambda *_: True)
    monkeypatch.setattr(
        main_module, "_build_market_quant_signal_payload",
        lambda *_args, **_kwargs: pytest.fail("incomplete quotes reached payload build"),
    )
    request = Request({"type": "http", "method": "GET", "path": "/market/quant-signals",
                       "headers": [], "query_string": b"", "client": ("test", 1)})
    tasks = BackgroundTasks()
    payload = main_module.get_market_quant_signals(
        request, Response(), tasks, universe_limit=100, limit=1, recent_days=30,
        db=object(),
    )

    assert payload["status"] == "preparing"
    assert payload["items"] == []
    assert len(tasks.tasks) == 1


def test_us_market_refresh_queue_is_process_single_flight(monkeypatch):
    from fastapi import BackgroundTasks
    from app import main as main_module

    completed = []
    monkeypatch.setattr(
        main_module,
        "_refresh_us_position_lifecycle_snapshot",
        lambda **_kwargs: completed.append(True) or {"status": "ready"},
    )
    first = BackgroundTasks()
    second = BackgroundTasks()

    assert main_module._enqueue_us_position_lifecycle_refresh(first) is True
    try:
        assert main_module._enqueue_us_position_lifecycle_refresh(second) is False
        result = main_module._run_reserved_us_position_lifecycle_refresh()
        assert result == {"status": "ready"}
        assert completed == [True]
        assert main_module._enqueue_us_position_lifecycle_refresh(second) is True
    finally:
        if main_module.us_position_lifecycle_refresh_lock.locked():
            main_module.us_position_lifecycle_refresh_lock.release()


def test_us_stock_path_serves_shell_without_shadowing_us_api_routes():
    client = TestClient(app, base_url="https://secretnote.cloud")

    stock_shell = client.get("/us/stock/AAPL")
    search_api = client.get("/us/stocks/search", params={"query": "AAPL"})

    assert stock_shell.status_code == 200
    assert 'id="stock-view"' in stock_shell.text
    assert 'id="ai-analysis-panel"' in stock_shell.text
    assert 'src="/dashboard-app-v170.js?v=20261204us175"' in stock_shell.text
    assert 'href="/assets/dashboard/styles.css?v=20261204us175&amp;build=20261204us175"' in stock_shell.text
    assert '<meta name="secret-note-market-universe" content="us" />' in stock_shell.text
    assert search_api.status_code == 200
    assert search_api.headers["content-type"].startswith("application/json")


def test_us_stock_detail_frontend_uses_us_contract_without_domestic_quote_subscription():
    client = TestClient(app, base_url="https://secretnote.cloud")
    stock_shell = client.get("/dashboard/NVDA")
    source = client.get("/dashboard-app-v170.js").text
    toss = client.get("/assets/staging/toss-ia.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    load_source = source[source.index("async function loadStockRequest"):source.index("function load(query")]
    stream_source = source[source.index("function connectQuoteStream"):source.index("function closeWatchlistQuoteStreams")]

    assert 'const usStockPathMatch = window.location.pathname.match(/^\\/us\\/stock\\/([^/]+)\\/?$/);' in source
    assert 'const isUsRootPath = /^\\/us\\/?$/.test(window.location.pathname);' in source
    assert 'const isDashboardRootPath = /^\\/dashboard\\/?$/.test(window.location.pathname);' in source
    assert 'const isUnifiedRootPath = isUsRootPath || isDashboardRootPath;' in source
    assert 'const isUsHubContext = isUnifiedRootPath || Boolean(usStockPathMatch);' in source
    assert 'const isUsStockDetailPath = Boolean(usStockPathMatch) && !/^\\d{6}$/.test(usStockPathCode);' in source
    assert 'const dashboardUrl = usStockRequest' in load_source
    assert '`/us/stocks/${encodeURIComponent(stock.code)}/dashboard`' in load_source
    assert 'const initialQuoteRequest = usStockRequest ? Promise.resolve(null)' in load_source
    assert "if (!stock?.code || stockDashboardIsUs())" in stream_source
    assert 'function fetchUnifiedStockSearch(query, limit, signal, marketScope = state.marketScope)' in source
    assert 'const endpoint = scope === "us" ? "/us/stocks/search" : "/stocks/search";' in source
    assert 'const analysisBase = stockDashboardIsUs() ? "/us/stocks" : "/stocks";' in source
    assert "function setStockSignalPresentation(isUs)" in source
    assert "function renderUsAIAnalysis(payload)" in source
    assert 'if (stockDashboardIsUs() && state.stockAIAnalysis) {\n      renderUsAIAnalysis(state.stockAIAnalysis);\n    }' in source
    assert '최근 1년 가격 흐름' in source
    assert '최근 1년 핵심 지표' in source
    assert 'AI 판단 근거와 대응 기준 보기' in source
    assert 'if (stockDashboardIsUs()) {\n    return loadAIAnalysis(options);\n  }' in source
    assert 'url.searchParams.set("market", "us");' in source
    assert 'formatUsdPrice' in source
    assert '미국 동부시간 기준' in source
    assert 'stagingStockPriceText' in toss
    assert '20261010-ai-response-visual-v118' in toss
    assert 'body[data-stock-market="us"] [data-stock-tab="community"]' not in styles
    assert 'body[data-stock-market="us"] #stock-summary-section > .stock-v3-two-column' not in styles
    assert 'body[data-stock-market="us"] #stock-view [data-staging-chart-period="1D"]' not in styles
    assert 'body[data-stock-market="us"] #stock-view [data-staging-chart-period="1W"]' not in styles
    assert 'body[data-stock-market="us"] #quant-signal-content' not in styles
    assert 'body[data-stock-market="us"] #stock-view .staging-toss-chart-session-icon {\n  /* Keep the zero-width grid item so the first period button stays visible. */\n  display: inline-flex !important;\n}' in styles
    assert '`/us/stocks/${encodeURIComponent(code)}/intraday?range=1d&interval=1m`' in source
    assert '`/us/stocks/${encodeURIComponent(code)}/community-feed?limit=12`' in source
    assert '`/us/stocks/${encodeURIComponent(code)}/prices?limit=2000&range=10y`' in source
    assert 'function usStockCommunityPayload(data)' in source
    assert 'label: "네이버 미국증시"' in source
    assert 'formatStockPrice(value, state.currentDashboard)' in source
    assert '원문 커뮤니티로 이동해요' in source
    assert 'button.hidden = false' in toss
    assert '/intraday?range=5d&interval=5m' in toss
    assert '.stock-list-logo.is-us-stock-logo' in styles
    assert '/* US logo edge-fit v479:' in styles
    assert 'body[data-stock-market="us"] #stock-view :is(.stock-list-logo, .staging-stock-logo)' in styles
    assert '.stock-list-logo.is-us-stock-logo > .stock-list-logo-image' in styles
    assert 'object-fit: cover !important;' in styles
    assert 'transform: scale(1.052);' in styles
    assert '.stock-list-logo.is-us-stock-logo.has-stock-logo > .stock-list-logo-fallback' in styles
    assert 'body[data-stock-market="us"] #stock-view .staging-stock-logo.has-stock-logo > .staging-stock-logo-fallback' in styles
    assert 'id="service-source-kr"' in stock_shell.text
    assert 'id="service-source-us"' in stock_shell.text


def test_us_stock_intraday_endpoint_limits_supported_chart_contract(monkeypatch):
    from app import main as main_module

    calls = []

    def fake_intraday(symbol, range_, interval, refresh):
        calls.append((symbol, range_, interval, refresh))
        return {
            "code": symbol,
            "market_state": "closed",
            "market_session": "closed",
            "points": [{
                "trade_date": "2026-09-04",
                "trade_time": "093000",
                "price": 170.25,
            }],
        }

    monkeypatch.setattr(main_module, "us_intraday_prices", fake_intraday)
    client = TestClient(app)

    response = client.get("/us/stocks/NVDA/intraday?range=5d&interval=5m")
    invalid = client.get("/us/stocks/NVDA/intraday?range=1y&interval=1d")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, max-age=180"
    assert response.json()["points"][0]["trade_time"] == "093000"
    assert calls == [("NVDA", "5d", "5m", False)]
    assert invalid.status_code == 422


def test_canonical_dashboard_sets_browser_security_headers():
    client = TestClient(app, base_url="https://secretnote.cloud")

    response = client.get(
        "/dashboard?view=ai-signals",
        headers={"accept": "text/html"},
    )

    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == (
        "max-age=31536000; includeSubDomains"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert response.headers["permissions-policy"] == (
        "camera=(), microphone=(), geolocation=()"
    )
    policy = response.headers["content-security-policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert "https://cdn.jsdelivr.net" in policy

    api_response = client.get("/dashboard-version", headers={"accept": "application/json"})
    assert api_response.status_code == 200
    assert api_response.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in api_response.headers


def test_legacy_railway_host_redirects_to_canonical_service():
    client = TestClient(
        app,
        base_url="https://insight-mcp-production-945f.up.railway.app",
    )

    response = client.get(
        "/market/quant-signals?universe_limit=100&limit=0&recent_days=30",
        follow_redirects=False,
    )

    assert response.status_code == 308
    assert response.headers["location"] == (
        "https://secretnote.cloud/market/quant-signals"
        "?universe_limit=100&limit=0&recent_days=30"
    )

    stock_api = client.get(
        "/stocks/010060/quant-signals?refresh=true",
        headers={"accept": "application/json"},
        follow_redirects=False,
    )
    assert stock_api.status_code == 308
    assert stock_api.headers["location"] == (
        "https://secretnote.cloud/stocks/010060/quant-signals?refresh=true"
    )
    assert client.get("/health", follow_redirects=False).status_code == 200


def test_legacy_railway_browser_visit_shows_migration_bottom_sheet():
    client = TestClient(
        app,
        base_url="https://insight-mcp-production-945f.up.railway.app",
    )

    response = client.get(
        "/dashboard?view=ai-signals&source=legacy",
        headers={"accept": "text/html,application/xhtml+xml"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("no-store")
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["link"] == '<https://secretnote.cloud>; rel="canonical"'
    shell = response.text
    assert 'class="migration-sheet"' in shell
    assert 'role="dialog"' in shell
    assert 'aria-modal="true"' in shell
    assert "secretnote.cloud로<br />접속해 주세요!" in shell
    assert "KORNOTE2026" in shell
    assert "코드 복사하고 새 주소로 이동" in shell
    assert "15초 후 새 공식 주소로 자동 이동합니다." in shell
    assert "자동 이동 멈추기" in shell
    assert (
        'href="https://secretnote.cloud/dashboard?view=ai-signals&amp;source=legacy"'
        in shell
    )
    assert (
        'const destination = "https://secretnote.cloud/dashboard?view=ai-signals&source=legacy";'
        in shell
    )
    assert "navigator.clipboard.writeText(inviteCode)" in shell
    assert "window.location.replace(destination)" in shell
    assert 'if (event.key === "Tab")' in shell
    assert "last.focus()" in shell
    assert "@media (prefers-reduced-motion: reduce)" in shell
    assert ":focus-visible" in shell

    stock_api_visit = client.get(
        "/stocks/010060/quant-signals?refresh=true",
        headers={"accept": "text/html,application/xhtml+xml"},
        follow_redirects=False,
    )
    assert stock_api_visit.status_code == 200
    assert 'href="https://secretnote.cloud/dashboard/010060"' in stock_api_visit.text
    assert (
        'const destination = "https://secretnote.cloud/dashboard/010060";'
        in stock_api_visit.text
    )
    assert "secretnote.cloud/stocks/010060/quant-signals" not in stock_api_visit.text

    canonical_stock_ui = TestClient(
        app,
        base_url="https://secretnote.cloud",
    ).get(
        "/dashboard/010060",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert canonical_stock_ui.status_code == 200
    assert canonical_stock_ui.headers["content-type"].startswith("text/html")

    market_signal_visit = client.get(
        "/market/quant-signals?limit=1",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert 'href="https://secretnote.cloud/dashboard?view=ai-signals"' in (
        market_signal_visit.text
    )

    unknown_browser_visit = client.get(
        "/stocks/search?query=OCI",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert 'href="https://secretnote.cloud/dashboard?view=home"' in (
        unknown_browser_visit.text
    )

    root = client.get(
        "/",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert root.status_code == 200
    assert 'href="https://secretnote.cloud/dashboard?view=home"' in root.text

    current_railway = TestClient(
        app,
        base_url="https://insight-mcp-production-b297.up.railway.app",
    )
    current_response = current_railway.get(
        "/dashboard?view=home",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert current_response.status_code == 200
    assert "KORNOTE2026" in current_response.text
    assert "secretnote.cloud로<br />접속해 주세요!" in current_response.text


def test_dashboard_refresh_removes_only_dashboard_cache_and_normalizes_to_domestic_scope():
    client = TestClient(app)

    version = client.get("/dashboard-version")
    assert version.status_code == 200
    assert version.json() == {"version": "20261204v605"}
    assert version.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"

    refresh = client.get("/dashboard-refresh?view=search&market_scope=us")
    assert refresh.status_code == 200
    assert refresh.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert 'pathname === "/dashboard-sw.js"' in refresh.text
    assert 'pathname === "/us-sw.js"' not in refresh.text
    assert 'key.startsWith("secret-note-static-")' in refresh.text
    assert '["kr", "us"].includes(params.get("market_scope"))' not in refresh.text
    assert "/dashboard?view=${encodeURIComponent(view)}&market_scope=kr&app_build=20261204v605" in refresh.text
    assert 'params.get("market") === "us"' not in refresh.text
    assert "/us/stock/${encodeURIComponent(code)}?app_build=20261204v605" not in refresh.text
    assert "localStorage.clear" not in refresh.text
    assert "sessionStorage.clear" not in refresh.text


def test_next_open_release_changes_immutable_dashboard_asset_urls():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    assert 'src="/dashboard-app-v170.js?v=20261204v605"' in shell
    assert "20261204v605" in client.get("/dashboard-sw.js").text
    assert client.get("/us-version").json() == {"version": "20261204us175"}
    assert "20261204us175" in client.get("/us-sw.js").text

    current = client.get("/dashboard-app-v170.js?v=20261204v605")
    previous = client.get("/dashboard-app-v170.js?v=20261111v594")
    us_current = client.get("/dashboard-app-v170.js?v=20261204us175")
    us_previous = client.get("/dashboard-app-v170.js?v=20261111us166")
    assert "다음 거래일 매수 후보" in current.text
    assert current.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert us_current.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "immutable" not in previous.headers["cache-control"]
    assert "immutable" not in us_previous.headers["cache-control"]


def test_us_refresh_and_version_are_isolated_from_the_domestic_product_cache():
    client = TestClient(app)

    version = client.get("/us-version")
    assert version.status_code == 200
    assert version.json() == {"version": "20261204us175"}
    assert version.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"

    refresh = client.get("/us-refresh?view=trend&code=NVDA")
    assert refresh.status_code == 200
    assert 'pathname === "/us-sw.js"' in refresh.text
    assert 'pathname === "/dashboard-sw.js"' not in refresh.text
    assert 'key.startsWith("secret-note-us-static-")' in refresh.text
    assert 'key.startsWith("secret-note-static-")' not in refresh.text
    assert "/us/stock/${encodeURIComponent(code)}?app_build=20261204us175" in refresh.text

    versioned_script = client.get("/dashboard-app-v170.js?v=20261204us175")
    mutable_script = client.get("/dashboard-app-v170.js")
    assert versioned_script.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert mutable_script.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"


def test_us_service_worker_owns_only_the_us_scope_and_caches_versioned_us_assets():
    client = TestClient(app)

    worker = client.get("/us-sw.js")

    assert worker.status_code == 200
    assert worker.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert worker.headers["service-worker-allowed"] == "/us"
    assert 'DASHBOARD_SW_VERSION = "20261204us175"' in worker.text
    assert "secret-note-us-static-${DASHBOARD_SW_VERSION}" in worker.text
    assert ".map((key) => caches.delete(key))" in worker.text
    assert '"/us?view=home"' in worker.text
    assert '"/assets/dashboard/styles.css?v=20261204us175' in worker.text
    assert '"/dashboard-app-v170.js?v=20261204us175"' in worker.text
    assert 'url.pathname.startsWith("/assets/dashboard/")' in worker.text
    assert 'url.pathname.startsWith("/assets/staging/")' in worker.text
    assert 'url.pathname = "/dashboard"' not in worker.text
    assert 'self.addEventListener("push"' in worker.text
    assert 'self.addEventListener("notificationclick"' in worker.text
    assert 'requestedUrl.pathname.startsWith("/us")' in worker.text
    assert 'data: { url: targetUrl, kind: payload.kind || "general", market_scope: "us" }' in worker.text

    legacy_worker = client.get("/nasdaq-sw.js")
    assert legacy_worker.status_code == 200
    assert legacy_worker.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert legacy_worker.headers["service-worker-allowed"] == "/nasdaq"
    assert legacy_worker.text == worker.text


def test_android_back_navigation_restores_history_and_confirms_exit_at_home():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="app-exit-dialog"' in shell
    assert 'role="alertdialog"' in shell
    assert 'id="app-exit-dialog-title">서비스를 종료할까요?</h2>' in shell
    assert 'id="app-exit-dialog-cancel" type="button">취소</button>' in shell
    assert 'id="app-exit-dialog-confirm" type="button">종료</button>' in shell
    for expected in (
        'const DASHBOARD_HISTORY_MARKER = "secret-note-dashboard";',
        "function initializeDashboardHistory()",
        "function writeDashboardHistory(route, url, mode = \"push\"",
        "function restoreDashboardScroll(historyState)",
        "async function handleDashboardPopState(event)",
        "if (isAndroidDevice() && target.rootBase && previous?.rootGuard)",
        "showAppExitDialog();",
        'new CustomEvent("secret-note:exit-requested"',
        'typeof bridge?.exitApp === "function"',
        'setView(routeView, { historyMode: "none" });',
        "navigateBackOrFallback(\"home\")",
    ):
        assert expected in source
    assert "window.history.pushState(guard" in source
    assert "window.history.back();" in source
    assert ".app-exit-dialog-actions button" in styles
    assert "min-height: 48px;" in styles
    assert "@media (prefers-reduced-motion: reduce)" in styles


def test_us_ai_signal_back_returns_home_without_relying_on_browser_history():
    source = TestClient(app).get("/dashboard-app-v170.js").text
    start = source.index("function returnFromAiSignals()")
    end = source.index("function openChartStudyPage", start)
    helper = source[start:end]
    helper_script = json.dumps(f"{helper}\nreturnFromAiSignals();")
    script = f"""
const vm = require("node:vm");
function run(isUsOnlyProduct) {{
  const calls = [];
  const context = {{
    IS_US_ONLY_PRODUCT: isUsOnlyProduct,
    setView: (view, options) => calls.push({{ action: "setView", view, options }}),
    navigateBackOrFallback: (view) => calls.push({{ action: "history", view }}),
    window: {{ scrollTo: (options) => calls.push({{ action: "scroll", options }}) }},
  }};
  vm.runInNewContext({helper_script}, context);
  return calls;
}}
process.stdout.write(JSON.stringify({{ us: run(true), dashboard: run(false) }}));
"""
    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "us": [
            {
                "action": "setView",
                "view": "home",
                "options": {"historyMode": "replace"},
            },
            {
                "action": "scroll",
                "options": {"top": 0, "behavior": "auto"},
            },
        ],
        "dashboard": [{"action": "history", "view": "home"}],
    }
    contextual_start = source.index(
        'document.querySelector("[data-staging-contextual-back]")'
    )
    contextual_back = source[
        contextual_start:
        source.index("for (const tab of elements.aiSignalModeTabs)", contextual_start)
    ]
    assert 'state.view !== "ai-signals"' in contextual_back
    assert "event.stopImmediatePropagation();" in contextual_back
    assert "returnFromAiSignals();" in contextual_back
    assert "{ capture: true }" in contextual_back


def test_stock_detail_back_restores_a_same_origin_source_route_without_history_back():
    source = TestClient(app).get("/dashboard-app-v170.js").text
    helper_start = source.index("function dashboardLocationRouteForUrl(rawUrl, options = {})")
    helper_end = source.index("function dashboardRouteUrl(routeName", helper_start)
    helpers = source[helper_start:helper_end]
    script = f"""
const vm = require("node:vm");
const context = {{
  URL,
  decodeURIComponent,
  window: {{ location: {{ origin: "https://secretnote.cloud" }} }},
}};
vm.runInNewContext({json.dumps(helpers)}, context);
const resolve = context.resolveStockDetailReturnDestination;
const cases = [
  resolve({{
    currentView: "stock",
    rootPath: "/us",
    visibleUrl: "/us?view=search&market_scope=us",
    historyReturnUrl: "",
    referrer: "",
    fallbackUrl: "/us?view=home&market_scope=us",
  }}),
  resolve({{
    currentView: "stock",
    rootPath: "/us",
    visibleUrl: "/us/stock/PANW?market_scope=us",
    historyReturnUrl: "/us?view=portfolio&market_scope=us",
    referrer: "",
    fallbackUrl: "/us?view=home&market_scope=us",
  }}),
  resolve({{
    currentView: "stock",
    rootPath: "/us",
    visibleUrl: "/us/stock/PANW?market_scope=us",
    historyReturnUrl: "https://outside.example/ignore",
    referrer: "https://secretnote.cloud/us?view=news&market_scope=us",
    fallbackUrl: "/us?view=home&market_scope=us",
  }}),
  resolve({{
    currentView: "stock",
    rootPath: "/us",
    visibleUrl: "/us/stock/PANW?market_scope=us",
    historyReturnUrl: "",
    referrer: "",
    fallbackUrl: "/us?view=home&market_scope=us",
  }}),
  resolve({{
    currentView: "stock",
    rootPath: "/us",
    visibleUrl: "/us/stock/PANW?market_scope=us",
    historyReturnUrl: "https://secretnote.cloud/dashboard?view=search",
    referrer: "",
    fallbackUrl: "/us?view=home&market_scope=us",
  }}),
];
process.stdout.write(JSON.stringify(cases));
"""
    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == [
        {"route": "search", "stockQuery": "", "url": "/us?view=search&market_scope=us"},
        {"route": "portfolio", "stockQuery": "", "url": "/us?view=portfolio&market_scope=us"},
        {"route": "news", "stockQuery": "", "url": "/us?view=news&market_scope=us"},
        {"route": "home", "stockQuery": "", "url": "/us?view=home&market_scope=us"},
        {"route": "home", "stockQuery": "", "url": "/us?view=home&market_scope=us"},
    ]

    stock_loader = source[source.index("async function loadStockRequest(query, options = {})"):source.index("function load(query, options = {})")]
    assert "returnUrl:" in stock_loader
    assert "returnScrollY:" in stock_loader
    stock_back = source[source.index('elements.stockDetailBack?.addEventListener("click"'):source.index("elements.stockEtfDividendMore", source.index('elements.stockDetailBack?.addEventListener("click"'))]
    assert "returnFromStockDetail();" in stock_back
    assert "navigateBackOrFallback" not in stock_back
    assert "window.history.back" not in stock_back


def test_dashboard_invite_code_is_validated_server_side_and_remembered(monkeypatch):
    monkeypatch.setattr("app.main.settings.dashboard_invite_code", "KORNOTE2026")
    monkeypatch.setattr("app.main.settings.dashboard_invite_hosts", "secretnote.cloud,www.secretnote.cloud")
    client = TestClient(app, base_url="https://secretnote.cloud")

    initial = client.get("/session/invite-status")
    assert initial.status_code == 200
    assert initial.json() == {"required": True, "authorized": False}

    rejected = client.post("/session/invite-access", json={"invite_code": "NOTE2026"})
    assert rejected.status_code == 401

    accepted = client.post("/session/invite-access", json={"invite_code": "kornote2026"})
    assert accepted.status_code == 200
    assert accepted.json()["required"] is True
    assert accepted.json()["authorized"] is True
    assert accepted.cookies.get("sn_invite_access")

    remembered = client.get("/session/invite-status")
    assert remembered.status_code == 200
    assert remembered.json() == {"required": True, "authorized": True}


def test_dashboard_access_rate_limit_returns_retry_after_and_request_id(monkeypatch):
    monkeypatch.setattr("app.main.settings.dashboard_invite_code", "KORNOTE2026")
    monkeypatch.setattr("app.main.settings.dashboard_invite_hosts", "secretnote.cloud,www.secretnote.cloud")
    client = TestClient(app, base_url="https://secretnote.cloud")
    client_ip = "203.0.113.42"
    key = ("dashboard-access", client_ip)

    accepted = client.post("/session/invite-access", json={"invite_code": "KORNOTE2026"})
    assert accepted.status_code == 200
    with rate_limit_lock:
        rate_limit_windows[key] = [time.monotonic()] * 30
    try:
        response = client.post(
            "/session/dashboard-access",
            json={"share_id": "rate-limit-check"},
            headers={"x-forwarded-for": client_ip},
        )
    finally:
        with rate_limit_lock:
            rate_limit_windows.pop(key, None)

    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 15 * 60
    assert response.headers["x-request-id"]
    assert response.json()["detail"] == "요청이 많습니다. 잠시 후 다시 시도해주세요."


def test_dashboard_access_db_failure_returns_retryable_503(monkeypatch):
    monkeypatch.setattr("app.main.settings.dashboard_invite_code", "KORNOTE2026")
    monkeypatch.setattr("app.main.settings.dashboard_invite_hosts", "secretnote.cloud,www.secretnote.cloud")
    client = TestClient(app, base_url="https://secretnote.cloud")

    class FailingSession:
        def get(self, *_args, **_kwargs):
            raise RuntimeError("database unavailable")

        def rollback(self):
            return None

    def failing_db():
        yield FailingSession()

    accepted = client.post("/session/invite-access", json={"invite_code": "KORNOTE2026"})
    assert accepted.status_code == 200
    app.dependency_overrides[get_db] = failing_db
    try:
        response = client.post(
            "/session/dashboard-access",
            json={"share_id": "db-failure-check"},
            headers={"x-forwarded-for": "203.0.113.43"},
        )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-request-id"]
    assert response.json()["detail"]["code"] == "access_unavailable"


def test_railway_domain_session_api_redirects_to_canonical_host():
    client = TestClient(app, base_url="https://insight-mcp-production-b297.up.railway.app")

    status = client.get("/session/invite-status", follow_redirects=False)
    assert status.status_code == 308
    assert status.headers["location"] == "https://secretnote.cloud/session/invite-status"

    invite = client.post(
        "/session/invite-access",
        json={"invite_code": "KORNOTE2026"},
        follow_redirects=False,
    )
    assert invite.status_code == 308
    assert invite.headers["location"] == "https://secretnote.cloud/session/invite-access"


def test_dashboard_identity_limit_rejects_only_new_custom_domain_ids(monkeypatch):
    init_db()
    test_ids = ["codex-capacity-a", "codex-capacity-b", "codex-capacity-full"]
    with SessionLocal() as db:
        db.execute(delete(DashboardAccessIdentity).where(DashboardAccessIdentity.share_id.in_(test_ids)))
        base_count = int(db.scalar(select(func.count()).select_from(DashboardAccessIdentity)) or 0)
        quota = db.get(DashboardAccessQuota, 1)
        quota.admitted_count = base_count
        db.commit()

    monkeypatch.setattr("app.main.settings.dashboard_invite_code", "KORNOTE2026")
    monkeypatch.setattr("app.main.settings.dashboard_invite_hosts", "secretnote.cloud,www.secretnote.cloud")
    monkeypatch.setattr("app.main.settings.dashboard_identity_limit", base_count + 2)
    client = TestClient(app, base_url="https://secretnote.cloud")

    try:
        unverified = client.post("/session/dashboard-access", json={"share_id": test_ids[0]})
        assert unverified.status_code == 403

        invited = client.post("/session/invite-access", json={"invite_code": "KORNOTE2026"})
        assert invited.status_code == 200

        first = client.post("/session/dashboard-access", json={"share_id": test_ids[0]})
        second = client.post("/session/dashboard-access", json={"share_id": test_ids[1]})
        assert first.status_code == 200
        assert first.json()["newly_registered"] is True
        assert second.status_code == 200
        assert second.json()["registered_count"] == base_count + 2

        full = client.post("/session/dashboard-access", json={"share_id": test_ids[2]})
        assert full.status_code == 409
        assert full.json()["detail"]["code"] == "capacity_full"
        assert full.json()["detail"]["limit"] == base_count + 2

        existing = client.post("/session/dashboard-access", json={"share_id": test_ids[0]})
        assert existing.status_code == 200
        assert existing.json()["newly_registered"] is False
    finally:
        with SessionLocal() as db:
            db.execute(delete(DashboardAccessIdentity).where(DashboardAccessIdentity.share_id.in_(test_ids)))
            quota = db.get(DashboardAccessQuota, 1)
            quota.admitted_count = int(db.scalar(select(func.count()).select_from(DashboardAccessIdentity)) or 0)
            db.commit()


def test_push_notification_history_keeps_only_recent_three_days():
    init_db()
    client = TestClient(app)
    share_id = "codex-push-history"
    token_response = client.get(f"/session/write-token?share_id={share_id}")
    assert token_response.status_code == 200
    write_token = token_response.json()["write_token"]
    now = datetime.utcnow()
    received_at = now - timedelta(hours=2)
    received_event_date = (
        received_at.replace(tzinfo=timezone.utc)
        .astimezone(ZoneInfo("Asia/Seoul"))
        .date()
    )
    while received_event_date.weekday() >= 5:
        received_at -= timedelta(days=1)
        received_event_date = (
            received_at.replace(tzinfo=timezone.utc)
            .astimezone(ZoneInfo("Asia/Seoul"))
            .date()
        )
    stale_event_date = received_event_date - timedelta(days=8)
    with SessionLocal() as db:
        db.execute(delete(PushNotificationHistory).where(PushNotificationHistory.share_id == share_id))
        db.add_all(
            [
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"market-ai-signal:005930:buy:{received_event_date.isoformat()}",
                    notification_kind="market_ai_signal",
                    title="최근 알림",
                    body=f"{received_event_date.isoformat()} 매수 신호가 새로 확정됐습니다.",
                    url="/dashboard/삼성전자",
                    created_at=received_at,
                ),
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"market-ai-signal:000660:sell:{stale_event_date.isoformat()}",
                    notification_kind="market_ai_signal",
                    title="과거 신호 재적재 알림",
                    body=f"{stale_event_date.isoformat()} 매도 신호가 뒤늦게 재적재됐습니다.",
                    url="/dashboard/SK하이닉스",
                    created_at=now - timedelta(hours=1),
                ),
                PushNotificationHistory(
                    share_id=share_id,
                    event_key="expired:event",
                    notification_kind="report",
                    title="지난 알림",
                    body="보관 기간을 지났습니다.",
                    url="/dashboard/삼성전자",
                    created_at=now - timedelta(days=4),
                ),
            ]
        )
        db.commit()
    try:
        denied = client.get(f"/push/notifications/{share_id}")
        assert denied.status_code == 403

        response = client.get(
            f"/push/notifications/{share_id}",
            headers={"X-Write-Token": write_token},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["retention_days"] == 3
        assert [item["title"] for item in payload["items"]] == ["최근 알림"]
        assert payload["items"][0]["event_date"] == received_event_date.isoformat()
        assert payload["items"][0]["created_at"].endswith("Z")
        with SessionLocal() as db:
            remaining = list(
                db.scalars(
                    PushNotificationHistory.__table__.select().where(
                        PushNotificationHistory.share_id == share_id
                    )
                )
            )
            assert len(remaining) == 1
    finally:
        with SessionLocal() as db:
            db.execute(delete(PushNotificationHistory).where(PushNotificationHistory.share_id == share_id))
            db.commit()


def test_market_signal_feed_includes_delivered_preliminary_history(monkeypatch):
    init_db()
    client = TestClient(app)
    kst = ZoneInfo("Asia/Seoul")
    signal_date = datetime.now(kst).date()
    previous_signal_date = signal_date - timedelta(days=1)
    delivered_at = datetime(
        signal_date.year,
        signal_date.month,
        signal_date.day,
        0,
        12,
    )
    signal_as_of = datetime(
        signal_date.year,
        signal_date.month,
        signal_date.day,
        13,
        28,
        tzinfo=kst,
    )
    share_id = "codex-market-preliminary-history"
    payload = {
        "status": "ready",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": signal_as_of,
        "universe_count": 100,
        "preliminary_count": 1,
        "confirmed_count": 0,
        "entry_outcomes_completed_through": previous_signal_date,
        "_entry_outcomes_by_code": {"035420": {previous_signal_date.isoformat(): "data_pending"}},
        "preliminary_history": [
            {
                "code": "003550",
                "name": "LG",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": signal_date,
                "first_seen_at": signal_as_of,
                "last_seen_at": signal_as_of,
                "active": True,
            },
            {
                "code": "035420",
                "name": "NAVER",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": previous_signal_date,
                "first_seen_at": datetime(
                    previous_signal_date.year,
                    previous_signal_date.month,
                    previous_signal_date.day,
                    10,
                    15,
                    tzinfo=kst,
                ),
                "last_seen_at": datetime(
                    previous_signal_date.year,
                    previous_signal_date.month,
                    previous_signal_date.day,
                    10,
                    20,
                    tzinfo=kst,
                ),
                "active": False,
            },
        ],
        "items": [
            {
                "code": "003550",
                "name": "LG",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": signal_date,
                "status": "preliminary",
                "is_preliminary": True,
            }
        ],
    }
    with SessionLocal() as db:
        db.execute(delete(PushNotificationHistory).where(PushNotificationHistory.share_id == share_id))
        db.add_all(
            [
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"market-ai-preliminary:003550:buy:{signal_date.isoformat()}",
                    notification_kind="market_ai_signal",
                    title="✨ [예비 매수] LG",
                    body="장중 조건입니다.",
                    url="/dashboard/LG",
                    created_at=delivered_at,
                ),
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"market-ai-preliminary:078930:sell:{signal_date.isoformat()}",
                    notification_kind="market_ai_signal",
                    title="⚠️ [예비 매도] GS",
                    body="장중 조건입니다.",
                    url="/dashboard/GS",
                    created_at=delivered_at,
                ),
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"us-market-ai-preliminary:NVDA:buy:{signal_date.isoformat()}",
                    notification_kind="market_ai_signal",
                    title="✨ [미국장 예비 매수] NVIDIA",
                    body="미국장 마감 기준 예비 신호입니다.",
                    url="/us/stock/NVDA?market_scope=us",
                    created_at=delivered_at,
                ),
                PushNotificationHistory(
                    share_id=share_id,
                    event_key=f"ai-preliminary:005930:buy:{signal_date.isoformat()}",
                    notification_kind="ai_signal",
                    title="삼성전자 AI 시그널 · 예비 매수",
                    body="이 계정의 관심종목에서만 발생했습니다.",
                    url="/dashboard/005930",
                    created_at=delivered_at,
                ),
            ]
        )
        db.commit()
    from app import main as main_module

    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(main_module, "load_market_quant_signal_snapshot", lambda *_args, **_kwargs: payload)
    try:
        response = client.get("/market/quant-signals?universe_limit=100&limit=0&recent_days=30")
        assert response.status_code == 200
        history = {item["code"]: item for item in response.json()["preliminary_history"]}
        assert history["003550"]["active"] is True
        assert history["003550"]["first_seen_at"] == f"{signal_date.isoformat()}T09:12:00+09:00"
        assert history["003550"]["last_seen_at"] == f"{signal_date.isoformat()}T13:28:00+09:00"
        assert "NVDA" not in history
        assert history["078930"]["active"] is False
        assert history["078930"]["name"] == "GS"
        assert history["078930"]["signal"] == "예비 매도"
        assert history["035420"]["signal_date"] == previous_signal_date.isoformat()
        assert history["035420"]["active"] is False
        assert history["035420"]["entry_outcome"] == "data_pending"
        assert response.json()["preliminary_buy_outcomes"]["resolved_count"] == 0
        assert "_entry_outcomes_by_code" not in response.json()
        assert "005930" not in history
    finally:
        main_module.market_quant_signal_cache.clear()
        with SessionLocal() as db:
            db.execute(delete(PushNotificationHistory).where(PushNotificationHistory.share_id == share_id))
            db.commit()


def test_market_feed_web_waits_for_collector_on_managed_scopes(monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module.settings, "process_role", "web")
    monkeypatch.setattr(main_module, "_quant_signal_quote_refresh_active", lambda *_args: True)
    monkeypatch.setattr(main_module, "_enforce_rate_limit", lambda *_args, **_kwargs: None)

    def unexpected_refresh(*_args, **_kwargs):
        pytest.fail("A web request started a collector-owned full scan")

    for name in ("_market_quant_signal_live_quotes", "_refresh_market_quant_signal_snapshot",
                 "_refresh_entry_filter_shadow_snapshot"):
        monkeypatch.setattr(main_module, name, unexpected_refresh)

    client = TestClient(app)
    for payload, expected in (
        (None, "preparing"),
        ({
            "status": "ready",
            "strategy_version": main_module.STRATEGY_VERSION,
            "snapshot_generated_at": datetime(2026, 10, 8, tzinfo=timezone.utc),
            "items": [],
        }, "refreshing"),
    ):
        monkeypatch.setattr(main_module, "load_market_quant_signal_snapshot",
                            lambda *_args, **_kwargs: payload)
        for scope in (
            "universe_limit=150&limit=0&recent_days=30",
            "universe_limit=150&limit=0&recent_days=90",
            "universe_limit=100&limit=100&recent_days=30",
        ):
            result = client.get(f"/market/quant-signals?{scope}")
            assert result.status_code == 200
            assert result.json()["status"] == expected


def test_stale_market_signal_snapshot_hides_preliminary_rows_and_refreshes(monkeypatch):
    from app import main as main_module

    refresh_calls = []
    monkeypatch.setattr(
        main_module,
        "is_korea_market_session_date",
        lambda *_args, **_kwargs: True,
    )
    stale_age = timedelta(
        seconds=main_module.MARKET_QUANT_SIGNAL_CLOSED_MAX_AGE_SECONDS + 60
    )
    payload = {
        "status": "ready",
        "strategy_version": "position-lifecycle-v7.4",
        "snapshot_generated_at": datetime.now(timezone.utc) - stale_age,
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")) - stale_age,
        "universe_count": 100,
        "recent_days": 29,
        "preliminary_count": 1,
        "confirmed_count": 1,
        "items": [
            {
                "code": "035420",
                "name": "NAVER",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": datetime.now(ZoneInfo("Asia/Seoul")).date(),
                "status": "preliminary",
                "is_preliminary": True,
            },
            {
                "code": "090430",
                "name": "아모레퍼시픽",
                "side": "buy",
                "signal": "확정 매수",
                "signal_date": "2026-07-29",
                "execution_date": "2026-07-30",
                "price": 121_900,
                "entry_price": 121_900,
                "status": "confirmed",
                "is_preliminary": False,
            },
        ],
    }
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "_refresh_market_quant_signal_snapshot",
        lambda *args, **kwargs: refresh_calls.append((args, kwargs)),
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=100&limit=0&recent_days=29"
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "refreshing"
        assert body["snapshot_state"] == "stale"
        assert body["stale_preliminary_count"] == 1
        assert body["preliminary_count"] == 0
        assert all(item["status"] == "confirmed" for item in body["items"])
        assert "035420" not in {item["code"] for item in body["items"]}
        assert "090430" in {item["code"] for item in body["items"]}
        assert refresh_calls
    finally:
        main_module.market_quant_signal_cache.clear()


def test_market_signal_snapshot_freshness_uses_session_specific_limits(monkeypatch):
    from app import main as main_module

    active_now = datetime(2026, 8, 21, 14, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    monkeypatch.setattr(
        main_module,
        "is_korea_market_session_date",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        main_module,
        "is_korea_regular_market_session",
        lambda value: value == active_now,
    )
    active_payload = {
        "snapshot_generated_at": (
            active_now
            - timedelta(seconds=main_module.MARKET_QUANT_SIGNAL_ACTIVE_MAX_AGE_SECONDS + 1)
        ).isoformat()
    }
    closed_now = datetime(2026, 8, 21, 20, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    closed_fresh_payload = {
        "snapshot_generated_at": (closed_now - timedelta(hours=1)).isoformat()
    }
    closed_stale_payload = {
        "snapshot_generated_at": (
            closed_now
            - timedelta(seconds=main_module.MARKET_QUANT_SIGNAL_CLOSED_MAX_AGE_SECONDS + 1)
        ).isoformat()
    }

    assert main_module._market_quant_signal_snapshot_freshness(
        active_payload, active_now
    )["snapshot_state"] == "stale"
    assert main_module._market_quant_signal_snapshot_freshness(
        closed_fresh_payload, closed_now
    )["snapshot_state"] == "fresh"
    assert main_module._market_quant_signal_snapshot_freshness(
        closed_stale_payload, closed_now
    )["snapshot_state"] == "stale"
    future_payload = {
        "snapshot_generated_at": (closed_now + timedelta(hours=1)).isoformat()
    }
    future_freshness = main_module._market_quant_signal_snapshot_freshness(
        future_payload, closed_now
    )
    assert future_freshness["snapshot_state"] == "stale"
    assert future_freshness["snapshot_age_seconds"] == 0
    assert future_freshness["snapshot_future_skew_seconds"] == 3600

    holiday_now = datetime(2026, 8, 23, 12, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    monkeypatch.setattr(
        main_module,
        "is_korea_market_session_date",
        lambda *_args, **_kwargs: False,
    )
    holiday_fresh_payload = {
        "snapshot_generated_at": (holiday_now - timedelta(days=2)).isoformat(),
        "universe_as_of": "2026-08-21",
    }
    holiday_stale_payload = {
        "snapshot_generated_at": (
            holiday_now
            - timedelta(
                seconds=main_module.MARKET_QUANT_SIGNAL_NON_SESSION_MAX_AGE_SECONDS + 1
            )
        ).isoformat(),
        "universe_as_of": "2026-08-21",
    }
    holiday_freshness = main_module._market_quant_signal_snapshot_freshness(
        holiday_fresh_payload, holiday_now
    )
    assert holiday_freshness["snapshot_state"] == "fresh"
    assert (
        holiday_freshness["snapshot_max_age_seconds"]
        == main_module.MARKET_QUANT_SIGNAL_NON_SESSION_MAX_AGE_SECONDS
    )
    assert main_module._market_quant_signal_snapshot_freshness(
        holiday_stale_payload, holiday_now
    )["snapshot_state"] == "stale"
    assert main_module._market_quant_signal_snapshot_freshness(
        {**holiday_fresh_payload, "universe_as_of": "2026-08-20"}, holiday_now
    )["snapshot_state"] == "stale"


def test_market_signal_snapshot_keeps_completed_close_until_premarket_refresh(monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(
        main_module,
        "is_korea_market_session_date",
        lambda target, _now=None: target.weekday() < 5,
    )
    monkeypatch.setattr(
        main_module,
        "is_scheduled_korea_market_session_date",
        lambda target: target.weekday() < 5,
    )
    kst = ZoneInfo("Asia/Seoul")
    prior_close = datetime(2026, 11, 6, 18, 0, tzinfo=kst)
    payload = {
        "snapshot_generated_at": prior_close.isoformat(),
        "universe_as_of": "2026-11-06",
    }
    monday = datetime(2026, 11, 9, 5, 59, tzinfo=kst)
    before_refresh = main_module._market_quant_signal_snapshot_freshness(payload, monday)
    assert before_refresh["snapshot_state"] == "fresh"
    assert before_refresh["snapshot_max_age_seconds"] == (
        main_module.MARKET_QUANT_SIGNAL_NON_SESSION_MAX_AGE_SECONDS
    )
    assert main_module._market_quant_signal_snapshot_freshness(
        payload, monday.replace(hour=6, minute=0)
    )["snapshot_state"] == "stale"

    tuesday = datetime(2026, 11, 10, 0, 5, tzinfo=kst)
    monday_close = {
        "snapshot_generated_at": datetime(2026, 11, 9, 18, 0, tzinfo=kst).isoformat(),
        "universe_as_of": "2026-11-09",
    }
    assert main_module._market_quant_signal_snapshot_freshness(
        monday_close, tuesday
    )["snapshot_state"] == "fresh"
    for invalid in (
        {**monday_close, "universe_as_of": "2026-11-06"},
        {**monday_close, "snapshot_generated_at": datetime(2026, 11, 9, 14, 0, tzinfo=kst).isoformat()},
        payload,
    ):
        assert main_module._market_quant_signal_snapshot_freshness(
            invalid, tuesday
        )["snapshot_state"] == "stale"


@pytest.mark.qa_gate
def test_next_open_market_feed_keeps_only_verified_prior_close_candidate_during_slow_scan(monkeypatch):
    from app import main as main_module

    kst = ZoneInfo("Asia/Seoul")
    current = [datetime(2026, 11, 16, 8, 0, tzinfo=kst)]

    class PhaseDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz else current[0]

    def candidate(code, signal_date="2026-11-13", **extra):
        return {
            "code": code,
            "name": code,
            "side": "buy",
            "signal_date": signal_date,
            "status": "preliminary",
            "is_preliminary": True,
            "entry_execution_policy_version": main_module.NEXT_OPEN_ENTRY_POLICY_VERSION,
            **extra,
        }

    payload = {
        "status": "ready",
        "data_state": "ready",
        "strategy_version": main_module.STRATEGY_VERSION,
        "entry_execution_policy_version": main_module.NEXT_OPEN_ENTRY_POLICY_VERSION,
        "snapshot_generated_at": "2026-11-16T06:30:00+09:00",
        "universe_as_of": "2026-11-13",
        "universe_count": 150,
        "recent_days": 30,
        "price_basis": {"version": "krx-regular-forward-v1"},
        "execution_replay_unverified_count": 1,
        "execution_replay_unverified_codes": ["122630"],
        "unverified_codes_isolated": True,
        "preliminary_count": 4,
        "confirmed_count": 1,
        "items": [
            candidate("005930"),
            candidate("122630"),
            candidate("035420", signal_date="2026-11-12"),
            {"code": "000660", "side": "buy", "signal_date": "2026-11-13",
             "status": "preliminary", "is_preliminary": True},
            {"code": "090430", "side": "sell", "signal_date": "2026-11-12",
             "status": "confirmed", "is_preliminary": False},
        ],
    }
    refresh_calls = []
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(main_module, "datetime", PhaseDatetime)
    monkeypatch.setattr(
        main_module, "is_korea_market_session_date", lambda target, *_args: target.weekday() < 5
    )
    monkeypatch.setattr(
        main_module, "is_scheduled_korea_market_session_date", lambda target: target.weekday() < 5
    )
    monkeypatch.setattr(main_module, "load_market_quant_signal_snapshot", lambda *_a, **_kw: payload)
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_snapshot", lambda *_a, **_kw: refresh_calls.append(True))
    monkeypatch.setattr(main_module, "enrich_market_quant_signal_sectors", lambda _db, value: value)
    monkeypatch.setattr(main_module, "_merge_market_preliminary_notification_history", lambda _db, value: value)
    monkeypatch.setattr(
        main_module, "_record_ai_signal_revision", lambda *_a, **_kw: {"revision": 1, "as_of": None}
    )
    assert main_module._verified_next_open_market_candidate(payload, payload["items"][0], current[0])
    assert "005930" in {
        item["code"] for item in main_module._suppress_out_of_session_preliminary_market_signals(payload, current[0])["items"]
    }
    client = TestClient(app)
    try:
        for phase, status in (("08:00", "ready"), ("09:02", "refreshing"), ("09:10", "refreshing")):
            hour, minute = map(int, phase.split(":"))
            current[0] = datetime(2026, 11, 16, hour, minute, tzinfo=kst)
            body = client.get("/market/quant-signals?limit=0&recent_days=30").json()
            assert body["status"] == status
            codes = {item["code"] for item in body["items"]}
            assert codes == ({"005930", "090430"} if phase != "09:10" else {"090430"})
            assert body["preliminary_count"] == (1 if phase != "09:10" else 0)
            if phase != "09:10":
                retained = next(item for item in body["items"] if item["code"] == "005930")
                assert retained["next_open_candidate_verified"] is True
        assert refresh_calls
    finally:
        main_module.market_quant_signal_cache.clear()


@pytest.mark.qa_gate
def test_next_open_market_candidate_rejects_unverified_old_or_predated_snapshots(monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(
        main_module, "is_scheduled_korea_market_session_date", lambda target: target.weekday() < 5
    )
    now = datetime(2026, 11, 16, 9, 2, tzinfo=ZoneInfo("Asia/Seoul"))
    item = {"code": "005930", "side": "buy", "signal_date": "2026-11-13",
            "status": "preliminary", "is_preliminary": True,
            "entry_execution_policy_version": main_module.NEXT_OPEN_ENTRY_POLICY_VERSION}
    payload = {"status": "ready", "data_state": "ready",
               "strategy_version": main_module.STRATEGY_VERSION,
               "entry_execution_policy_version": main_module.NEXT_OPEN_ENTRY_POLICY_VERSION,
               "price_basis": {"version": "krx-regular-forward-v1"},
               "snapshot_generated_at": "2026-11-16T06:30:00+09:00",
               "universe_as_of": "2026-11-13",
               "execution_replay_unverified_count": 0}
    assert main_module._verified_next_open_market_candidate(payload, item, now)
    for invalid_payload, invalid_item in (
        ({**payload, "snapshot_generated_at": "2026-11-13T14:00:00+09:00"}, item),
        ({**payload, "snapshot_generated_at": "2026-11-13T18:00:00+09:00"}, item),
        ({**payload, "snapshot_generated_at": "2026-11-16T03:30:00+09:00"}, item),
        ({**payload, "universe_as_of": "2026-11-12"}, item),
        ({**payload, "price_basis": {"version": "legacy-close-v1"}}, item),
        ({**payload, "price_basis": "krx-regular-forward-v1"}, item),
        ({**payload, "data_state": "degraded"}, item),
        ({**payload, "execution_replay_unverified_count": "invalid"}, item),
        ({**payload, "execution_replay_unverified_codes": "005930"}, item),
        ({**payload, "execution_replay_unverified_count": 1}, item),
        ({**payload, "execution_replay_unverified_count": 1,
          "unverified_codes_isolated": True,
          "execution_replay_unverified_codes": ["005930"]}, item),
        (payload, {**item, "alert_eligible": False}),
        (payload, {**item, "execution_replay_state": "unverified"}),
    ):
        assert not main_module._verified_next_open_market_candidate(
            invalid_payload, invalid_item, now
        )


def test_market_signal_revision_removes_prior_session_preliminary(monkeypatch):
    from app import main as main_module

    today = datetime.now(ZoneInfo("Asia/Seoul"))
    payload = {
        "status": "ready",
        "snapshot_generated_at": today.isoformat(),
        "preliminary_count": 1,
        "confirmed_count": 1,
        "items": [
            {"code": "035720", "signal_date": today.date() - timedelta(days=1),
             "status": "preliminary", "is_preliminary": True},
            {"code": "005930", "signal_date": today.date() - timedelta(days=1),
             "status": "confirmed", "is_preliminary": False},
        ],
    }
    monkeypatch.setattr(
        main_module, "apply_market_signal_reconciliations",
        lambda value, **_kwargs: value,
    )
    monkeypatch.setattr(
        main_module, "enrich_market_quant_signal_sectors",
        lambda _db, value: value,
    )
    monkeypatch.setattr(
        main_module, "_merge_market_preliminary_notification_history",
        lambda _db, value: value,
    )
    result = main_module._canonical_ai_signal_revision_payload(None, payload, now=today)
    assert result["status"] == "ready"
    assert result["preliminary_count"] == 0
    assert result["confirmed_count"] == 1
    assert result["stale_preliminary_count"] == 1
    assert [item["code"] for item in result["items"]] == ["005930"]


def test_fresh_market_signal_snapshot_keeps_current_preliminary_rows(monkeypatch):
    from app import main as main_module

    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    payload = {
        "status": "ready",
        "strategy_version": "position-lifecycle-v7.4",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")),
        "universe_count": 100,
        "recent_days": 28,
        "preliminary_count": 2,
        "confirmed_count": 1,
        "items": [
            {
                "code": "035420",
                "name": "NAVER",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": today,
                "status": "preliminary",
                "is_preliminary": True,
            },
            {
                "code": "035720",
                "name": "카카오",
                "side": "buy",
                "signal_date": today - timedelta(days=1),
                "status": "preliminary",
                "is_preliminary": True,
            },
            {
                "code": "005930",
                "name": "삼성전자",
                "side": "buy",
                "signal_date": today - timedelta(days=1),
                "execution_date": today,
                "status": "confirmed",
                "is_preliminary": False,
            },
        ],
    }
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "_refresh_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected refresh")),
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=100&limit=0&recent_days=28"
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["snapshot_state"] == "fresh"
        assert body["preliminary_count"] == 1
        assert body["confirmed_count"] == 1
        assert body["stale_preliminary_count"] == 1
        assert any(item["code"] == "035420" for item in body["items"])
        assert "035720" not in {item["code"] for item in body["items"]}
        assert "005930" in {item["code"] for item in body["items"]}
    finally:
        main_module.market_quant_signal_cache.clear()


def test_fresh_market_signal_snapshot_retries_incomplete_forward_evidence(monkeypatch):
    from app import main as main_module

    refresh_calls = []
    payload = {
        "status": "ready",
        "strategy_version": "position-lifecycle-v8.1",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")),
        "universe_count": 100,
        "recent_days": 27,
        "preliminary_count": 1,
        "confirmed_count": 0,
        "execution_replay_unverified_count": 1,
        "items": [
            {
                "code": "035420",
                "name": "NAVER",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": datetime.now(ZoneInfo("Asia/Seoul")).date(),
                "status": "preliminary",
                "is_preliminary": True,
            }
        ],
    }
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "_refresh_market_quant_signal_snapshot",
        lambda *args, **kwargs: refresh_calls.append((args, kwargs)),
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=100&limit=0&recent_days=27"
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "refreshing"
        assert body["snapshot_state"] == "fresh"
        assert body["stale_preliminary_count"] == 1
        assert body["preliminary_count"] == 0
        assert refresh_calls
    finally:
        main_module.market_quant_signal_cache.clear()


def test_fresh_market_signal_snapshot_keeps_isolated_healthy_candidates_without_read_retry(
    monkeypatch,
):
    from app import main as main_module

    refresh_calls = []
    payload = {
        "status": "ready",
        "data_state": "ready",
        "evidence_state": "degraded",
        "strategy_version": "position-lifecycle-v8.1",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")),
        "universe_count": 100,
        "recent_days": 26,
        "preliminary_count": 1,
        "confirmed_count": 0,
        "execution_replay_unverified_count": 2,
        "execution_replay_unverified_codes": ["122630", "310970"],
        "unverified_codes_isolated": True,
        "items": [
            {
                "code": "035420",
                "name": "NAVER",
                "side": "buy",
                "signal": "예비 매수",
                "signal_date": datetime.now(ZoneInfo("Asia/Seoul")).date(),
                "status": "preliminary",
                "is_preliminary": True,
            }
        ],
    }
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "_refresh_market_quant_signal_snapshot",
        lambda *args, **kwargs: refresh_calls.append((args, kwargs)),
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=100&limit=0&recent_days=26"
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["data_state"] == "ready"
        assert body["evidence_state"] == "degraded"
        assert body["snapshot_state"] == "fresh"
        assert body["preliminary_count"] == 1
        assert body["items"][0]["code"] == "035420"
        assert refresh_calls == []
    finally:
        main_module.market_quant_signal_cache.clear()


def test_cached_market_signal_snapshot_attaches_latest_filter_forward_comparison(
    monkeypatch,
):
    from app import main as main_module

    payload = {
        "status": "ready",
        "strategy_version": "position-lifecycle-v8.1",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")),
        "universe_count": 100,
        "recent_days": 90,
        "preliminary_count": 0,
        "confirmed_count": 0,
        "items": [],
    }
    comparison = {
        "version": "entry-filter-fixed-cohort-forward-v1",
        "cohort_market_cap_date": "2026-09-02",
        "filters": {"buy-filter-h3": {"completed_trades": 9}},
        "promotion_assessment": {
            "current_active": "buy-filter-h1",
            "automatic_promotion": False,
        },
    }
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "load_entry_filter_shadow_snapshot",
        lambda *_args, **_kwargs: {"forward_comparison": comparison},
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=150&limit=0&recent_days=90"
        )

        assert response.status_code == 200
        assert response.json()["filter_forward_comparison"] == comparison
    finally:
        main_module.market_quant_signal_cache.clear()


def test_missing_filter_forward_comparison_schedules_guarded_refresh(monkeypatch):
    from app import main as main_module

    payload = {
        "status": "ready",
        "strategy_version": "position-lifecycle-v8.1",
        "snapshot_generated_at": datetime.now(timezone.utc),
        "as_of": datetime.now(ZoneInfo("Asia/Seoul")),
        "universe_count": 100,
        "recent_days": 30,
        "preliminary_count": 0,
        "confirmed_count": 0,
        "items": [],
    }
    scheduled = []
    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(
        main_module,
        "load_market_quant_signal_snapshot",
        lambda *_args, **_kwargs: payload,
    )
    monkeypatch.setattr(
        main_module,
        "load_entry_filter_shadow_snapshot",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        main_module,
        "_refresh_entry_filter_shadow_snapshot",
        lambda: scheduled.append(True),
    )
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=150&limit=0&recent_days=30"
        )

        assert response.status_code == 200
        assert scheduled == [True]
        assert "filter_forward_comparison" not in response.json()
    finally:
        main_module.market_quant_signal_cache.clear()


def test_market_quant_signal_preparing_payload_includes_active_reconciliation(monkeypatch):
    from app import main as main_module

    # Keep the historical 2026-08-20 reconciliation inside the requested window.
    # Wall-clock time otherwise expires the fixture during scheduled QA.
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 9, 18, 12, tzinfo=ZoneInfo("Asia/Seoul"))
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(main_module, "datetime", FixedDatetime)

    class BusyRefreshLock:
        @staticmethod
        def acquire(*, blocking):
            assert blocking is False
            return False

    main_module.market_quant_signal_cache.clear()
    monkeypatch.setattr(main_module, "market_quant_signal_refresh_lock", BusyRefreshLock())
    monkeypatch.setattr(main_module, "load_market_quant_signal_snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main_module, "_refresh_market_quant_signal_snapshot", lambda *_args, **_kwargs: None)
    try:
        response = TestClient(app).get(
            "/market/quant-signals?universe_limit=100&limit=0&recent_days=31"
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "preparing"
        assert payload["strategy_version"] == "position-lifecycle-v8.1"
        oci = next(item for item in payload["items"] if item["code"] == "010060")
        assert oci["status"] == "confirmed"
        assert oci["side"] == "sell"
        assert oci["signal_date"] == "2026-08-20"
        assert oci["execution_date"] == "2026-08-20"
        assert oci["reconciliation_id"] == "legacy-v2-oci-010060-close-20260820"
    finally:
        main_module.market_quant_signal_cache.clear()


def test_dashboard_notification_button_opens_notification_page_before_settings():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    source = client.get("/assets/dashboard/app.js").text

    for expected in (
        'id="notifications-view"',
        'id="push-history-tabs"',
        'data-notification-tab="all"',
        'data-notification-tab="ai_signal"',
        'data-notification-tab="watchlist"',
        'data-notification-tab="major_event"',
        'id="push-history-settings"',
        'id="push-history-list"',
        'id="push-notification-unread-dot"',
        'class="secondary-commandbar notifications-commandbar"',
    ):
        assert expected in shell
    for expected in (
        "async function openPushNotificationCenter()",
        "const likelyEnabled = state.pushNotificationEnabled",
        "function setPushNotificationUnread(unread)",
        "function hydratePushNotificationHistory()",
        "function pushHistoryEventDate(item, formattedTime = \"\")",
        'elements.pushHistoryMeta.textContent = `${items.length}건 · 최근 3일 수신`;',
        'setView("notifications");',
        'if (view === "notifications")',
        'writeDashboardHistory(',
        'const nextTab = tab.dataset.notificationTab || "all";',
        "pushNotificationHistoryScrollTop: new Map()",
        "renderPushNotificationHistory({ restoreScroll: true });",
        'fetch(`/push/notifications/${encodeURIComponent(state.watchlistId)}?market_scope=${marketScope}`',
        'elements.pushHistorySettings?.addEventListener("click", openPushSettingsFromHistory)',
    ):
        assert expected in source
    notification_center = source[
        source.index("async function openPushNotificationCenter()"):
        source.index("async function openPushSettingsFromHistory()")
    ]
    unsupported_state = source[
        source.index("async function refreshPushNotificationState()"):
        source.index("async function savePushNotificationSettings(options = {})")
    ]
    assert "if (!state.watchlistId)" in notification_center
    assert "if (!state.watchlistId || state.pushNotificationBusy)" not in notification_center
    assert 'label: "알림 안내", buttonText: "알림", disabled: false' in unsupported_state


def test_push_config_includes_briefing_and_domestic_market_signal_alerts():
    client = TestClient(app)

    response = client.get("/push/config")

    assert response.status_code == 200
    payload = response.json()
    options = {item["id"]: item for item in payload["condition_options"]}
    assert options["morning_briefing"] == {
        "id": "morning_briefing",
        "label": "돈이 되는 소식",
        "description": "매일 오전 8시·낮 12시·오후 4시에 새 소식을 알려드립니다.",
        "required": True,
    }
    assert "morning_briefing" in payload["conditions"]
    assert options["market_session"] == {
        "id": "market_session",
        "label": "국내장 시작·마감",
        "description": "국내 정규장 시작과 마감 5분 전에 알려드립니다.",
    }
    assert options["ai_signal"]["description"] == (
        "관심종목의 전일 장마감 매수 후보와 매도·수익확정 신호를 알려드립니다."
    )
    assert options["market_ai_signal"] == {
        "id": "market_ai_signal",
        "label": "시장 AI 시그널",
        "description": "국내장 전일 종가로 확인한 다음 거래일 매수 후보와 검증된 매도·수익확정 신호를 알려드립니다.",
    }
    assert options["recommendation_update"] == {
        "id": "recommendation_update",
        "label": "추천 업데이트",
        "description": "상위 10 신규 진입과 추천 종목의 매수·매도 단계 변경을 알려드립니다.",
    }
    assert "community_popular" not in options
    assert "recommendation_update" in payload["conditions"]
    assert "community_popular" not in payload["conditions"]
    from app import main as main_module
    assert main_module._normalize_push_conditions(["community_popular"]) == [
        "morning_briefing", "ai_signal"
    ]
    assert main_module._normalize_push_conditions(
        ["community_popular", "recommendation_update"]
    ) == ["morning_briefing", "ai_signal", "recommendation_update"]
    source = client.get("/dashboard-app-v170.js").text
    assert 'id: "morning_briefing"' in source
    assert 'label: "돈이 되는 소식"' in source
    assert "국내 시장 시그널" in source
    assert "매일 오전 8시·낮 12시·오후 4시" in source
    assert 'morning_briefing: "돈이 되는 소식"' in source
    assert 'id: "recommendation_update"' in source
    assert 'recommendation_update: "추천 업데이트"' in source
    assert 'id: "community_popular"' not in source
    assert 'community_popular: "커뮤니티 인기글"' in source
    assert '"community_popular", "stock_news",' in source
    assert 'stock_news: "종목 뉴스"' in source
    assert 'stockParams.get("tab") === "community"' in source
    assert 'stockParams.get("tab") === "news"' in source
    assert 'loadStockCommunityMode("popular")' in source
    assert 'state.stockActiveTab = "community";' in source
    assert 'state.stockActiveTab = "news";' in source
    assert 'elements.stockCommunitySection?.scrollIntoView({' in source
    assert 'elements.stockNewsSection?.scrollIntoView({' in source
    assert 'setActiveStockTab("community", { preserveScroll: true, instant: true });' in source
    assert 'setActiveStockTab("news", { preserveScroll: true, instant: true });' in source
    shell = client.get("/dashboard?view=notifications").text
    assert 'data-notification-tab="recommendation_update">추천<' in shell


def test_us_push_config_keeps_the_same_conditions_with_us_market_copy():
    client = TestClient(app)

    response = client.get("/push/config?market_scope=us")

    assert response.status_code == 200
    payload = response.json()
    assert payload["market_scope"] == "us"
    assert payload["conditions"] == [item["id"] for item in payload["condition_options"]]
    options = {item["id"]: item for item in payload["condition_options"]}
    assert options["morning_briefing"]["required"] is True
    assert options["morning_briefing"]["label"] == "미국 시장 소식"
    assert options["market_session"]["label"] == "미국장 시작·마감"
    assert options["ai_signal"]["required"] is True
    assert "미국 관심종목" in options["ai_signal"]["description"]
    assert "미국 대표 종목" in options["market_ai_signal"]["description"]
    assert "community_popular" not in options
    assert "SEC" in options["disclosure_report"]["description"]

    source = client.get("/dashboard-app-v170.js").text
    assert "function pushMarketScope()" in source
    assert 'body: JSON.stringify({ ...subscription.toJSON(), conditions, market_scope: marketScope })' in source
    assert 'ensureWriteToken(shareId, { marketScope })' in source


def test_secondary_pages_use_stock_detail_navigation_contract():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    styles = client.get("/assets/dashboard/styles.css").text

    for expected in (
        'class="secondary-commandbar notifications-commandbar"',
        'class="secondary-commandbar ai-signals-commandbar"',
        'class="secondary-commandbar market-ranking-commandbar"',
        'class="secondary-commandbar recommend-detail-topbar"',
        'class="secondary-commandbar chart-history-commandbar"',
        'class="secondary-commandbar-back notifications-back"',
        'id="ai-signals-back"',
        'class="secondary-commandbar-back market-ranking-back"',
        'id="chart-history-back-button"',
    ):
        assert expected in shell

    assert '<header class="app-page-intro"><span>저장 기록</span>' not in shell
    assert "Secondary navigation 6.0" in styles
    for view in ("notifications", "ai-signals", "movers", "recommend-detail", "chart-history"):
        assert f'[data-view="{view}"]' in styles
    secondary_rules = styles.split("/* Secondary navigation 6.0", 1)[1].split(
        ".secondary-commandbar",
        1,
    )[0]
    assert '[data-view="news"]' not in secondary_rules
    assert ":is(.app-topbar, .bottom-nav)" in styles
    assert "grid-template-columns: 42px minmax(0, 1fr) 42px" in styles

    source = client.get("/dashboard-app-v170.js").text
    active_view_rules = source[source.index("const activeView ="):source.index("for (const item of elements.appNavItems)")]
    assert '"news"' not in active_view_rules


def test_watchlist_share_id_roundtrip():
    init_db()
    client = TestClient(app)
    share_id = f"codex-test-watchlist-{time.time_ns()}"
    payload = {"items": [{"code": "005930", "name": "삼성전자", "market": "KOSPI"}]}
    token_response = client.get(f"/session/write-token?share_id={share_id}")
    assert token_response.status_code == 200
    write_token = token_response.json()["write_token"]

    saved = client.put(f"/watchlists/{share_id}", json=payload, headers={"X-Write-Token": write_token})
    assert saved.status_code == 200
    saved_body = saved.json()
    assert saved_body["share_id"] == share_id
    assert saved_body["items"] == [
        {
            **payload["items"][0],
            "investor_state": "not_holding",
            "average_buy_price": None,
        }
    ]

    loaded = client.get(f"/watchlists/{share_id}")
    assert loaded.status_code == 200
    assert loaded.json()["items"] == [
        {
            **payload["items"][0],
            "investor_state": "not_holding",
            "average_buy_price": None,
        }
    ]
    assert "no-store" in loaded.headers["cache-control"]

    legacy_alias = client.put(
        f"/watchlists/{share_id}",
        json={
            "items": [
                {
                    **payload["items"][0],
                    "investor_state": "before_buy",
                    "average_buy_price": 70_000,
                }
            ]
        },
        headers={"X-Write-Token": write_token},
    )
    assert legacy_alias.status_code == 200
    assert legacy_alias.json()["items"][0]["investor_state"] == "not_holding"
    assert legacy_alias.json()["items"][0]["average_buy_price"] is None

    holding_payload = {
        "items": [
            {
                **payload["items"][0],
                "investor_state": "holding",
                "average_buy_price": 71_500,
            }
        ]
    }
    holding = client.put(
        f"/watchlists/{share_id}",
        json=holding_payload,
        headers={"X-Write-Token": write_token},
    )
    assert holding.status_code == 200
    assert holding.json()["items"][0]["investor_state"] == "holding"
    assert holding.json()["items"][0]["average_buy_price"] == "71500.00"

    legacy_update = client.put(
        f"/watchlists/{share_id}",
        json=payload,
        headers={"X-Write-Token": write_token},
    )
    assert legacy_update.status_code == 200
    assert legacy_update.json()["items"][0]["investor_state"] == "holding"
    assert legacy_update.json()["items"][0]["average_buy_price"] == "71500.00"

    cleared = client.put(
        f"/watchlists/{share_id}",
        json={
            "items": [
                {**payload["items"][0], "investor_state": "not_holding"}
            ]
        },
        headers={"X-Write-Token": write_token},
    )
    assert cleared.status_code == 200
    assert cleared.json()["items"][0]["investor_state"] == "not_holding"
    assert cleared.json()["items"][0]["average_buy_price"] is None


def test_watchlists_remain_isolated_per_user_and_preserve_each_users_order():
    init_db()
    share_id_a = "codex-isolated-watchlist-a"
    share_id_b = "codex-isolated-watchlist-b"
    client_a = TestClient(app)
    client_b = TestClient(app)
    payload_a = {
        "items": [
            {"code": "005930", "name": "삼성전자", "market": "KOSPI"},
            {"code": "000660", "name": "SK하이닉스", "market": "KOSPI"},
        ]
    }
    payload_b = {
        "items": [
            {"code": "035420", "name": "NAVER", "market": "KOSPI"},
            {"code": "035720", "name": "카카오", "market": "KOSPI"},
        ]
    }
    try:
        token_a = client_a.get(f"/session/write-token?share_id={share_id_a}").json()["write_token"]
        token_b = client_b.get(f"/session/write-token?share_id={share_id_b}").json()["write_token"]

        assert client_a.put(
            f"/watchlists/{share_id_a}",
            json=payload_a,
            headers={"X-Write-Token": token_a},
        ).status_code == 200
        assert client_b.put(
            f"/watchlists/{share_id_b}",
            json=payload_b,
            headers={"X-Write-Token": token_b},
        ).status_code == 200

        loaded_a = client_a.get(f"/watchlists/{share_id_a}").json()
        loaded_b = client_b.get(f"/watchlists/{share_id_b}").json()
        assert [item["code"] for item in loaded_a["items"]] == ["005930", "000660"]
        assert [item["code"] for item in loaded_b["items"]] == ["035420", "035720"]
        assert set(item["code"] for item in loaded_a["items"]).isdisjoint(
            item["code"] for item in loaded_b["items"]
        )

        cross_user_write = client_a.put(
            f"/watchlists/{share_id_b}",
            json=payload_a,
            headers={"X-Write-Token": token_a},
        )
        assert cross_user_write.status_code == 403
        assert [
            item["code"] for item in client_b.get(f"/watchlists/{share_id_b}").json()["items"]
        ] == ["035420", "035720"]
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(WatchlistItem).where(
                    WatchlistItem.share_id.in_([share_id_a, share_id_b])
                )
            )
            db.commit()


def test_recommendation_tracks_sync_and_keep_initialized_empty_state():
    init_db()
    client = TestClient(app)
    share_id = "codex-recommendation-tracks"
    token_response = client.get(f"/session/write-token?share_id={share_id}")
    assert token_response.status_code == 200
    headers = {"X-Write-Token": token_response.json()["write_token"]}
    payload = {
        "items": [
            {
                "id": "005930-1",
                "code": "005930",
                "name": "삼성전자",
                "market": "KOSPI",
                "tracked_at": "2026-07-30T00:00:00.000Z",
                "tracked_price": 120000,
                "item": {"score": 72, "reasons": ["수급 개선"]},
            }
        ]
    }
    try:
        initial = client.get(f"/watchlists/{share_id}/recommendation-tracks")
        assert initial.status_code == 200
        assert initial.json()["initialized"] is False
        assert initial.json()["items"] == []
        assert "no-store" in initial.headers["cache-control"]

        saved = client.put(
            f"/watchlists/{share_id}/recommendation-tracks",
            json=payload,
            headers=headers,
        )
        assert saved.status_code == 200
        assert saved.json()["initialized"] is True
        assert saved.json()["items"] == payload["items"]

        cleared = client.put(
            f"/watchlists/{share_id}/recommendation-tracks",
            json={"items": []},
            headers=headers,
        )
        assert cleared.status_code == 200
        assert cleared.json()["initialized"] is True
        assert cleared.json()["items"] == []

        loaded = client.get(f"/watchlists/{share_id}/recommendation-tracks")
        assert loaded.status_code == 200
        assert loaded.json()["initialized"] is True
        assert loaded.json()["items"] == []
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(RecommendationTrackState).where(
                    RecommendationTrackState.share_id == share_id
                )
            )
            db.commit()


def test_watchlist_groups_sync_normalizes_and_keeps_initialized_empty_state():
    init_db()
    client = TestClient(app)
    share_id = "codex-watchlist-groups"
    token_response = client.get(f"/session/write-token?share_id={share_id}")
    assert token_response.status_code == 200
    headers = {"X-Write-Token": token_response.json()["write_token"]}
    payload = {
        "groups": [
            {
                "id": "group-tech",
                "name": "  반도체   성장  ",
                "codes": ["005930", "005930", "A005930", "NVDA"],
            },
            {"id": "default", "name": "기본", "codes": ["000660"]},
            {"id": "group-duplicate", "name": "반도체 성장", "codes": ["000660"]},
            {"id": "bad id!", "name": "배당", "codes": ["AAPL"]},
        ]
    }
    expected = [
        {"id": "group-tech", "name": "반도체 성장", "codes": ["005930", "NVDA"]},
        {"id": "badid", "name": "배당", "codes": ["AAPL"]},
    ]
    try:
        initial = client.get(f"/watchlists/{share_id}/groups")
        assert initial.status_code == 200
        assert initial.json()["initialized"] is False
        assert initial.json()["groups"] == []
        assert "no-store" in initial.headers["cache-control"]

        saved = client.put(
            f"/watchlists/{share_id}/groups",
            json=payload,
            headers=headers,
        )
        assert saved.status_code == 200
        assert saved.json()["initialized"] is True
        assert saved.json()["groups"] == expected

        loaded = client.get(f"/watchlists/{share_id}/groups")
        assert loaded.status_code == 200
        assert loaded.json()["groups"] == expected

        cleared = client.put(
            f"/watchlists/{share_id}/groups",
            json={"groups": []},
            headers=headers,
        )
        assert cleared.status_code == 200
        assert cleared.json()["initialized"] is True
        assert cleared.json()["groups"] == []
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(WatchlistGroupState).where(
                    WatchlistGroupState.share_id == share_id
                )
            )
            db.commit()


def test_dashboard_identity_uses_server_as_source_of_truth_and_syncs_pins():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text

    for expected in (
        'cache: "no-store"',
        "fetchRemoteRecommendationTracks(normalizedId)",
        "fetchRemoteWatchlistGroups(normalizedId)",
        "remoteTrackPayload.initialized !== true",
        "remoteGroupPayload.initialized !== true",
        "saveRemoteRecommendationTracks(localTrackItems, normalizedId)",
        "saveRemoteWatchlistGroups(localGroups, normalizedId)",
        "writeWatchlist(remoteItems, { sync: false, replaceAll: true });",
        "writeRecommendationTracks(remoteTrackItems, { sync: false, shareId: normalizedId });",
        "writeWatchlistGroups(remoteGroups, { sync: false, shareId: normalizedId });",
        "watchlistSyncPending: false",
        "watchlistGroupSyncPending: false",
        "recommendationTrackSyncPending: false",
        "queueRemoteRecommendationTrackSync();",
        "queueRemoteWatchlistGroupSync();",
        "recommendationTrackStorageKey(currentId)",
        "watchlistGroupStorageKey(currentId)",
    ):
        assert expected in source

    assert "merge: true" not in source
    assert "[...localItems, ...remoteItems]" not in source


def test_watchlist_update_preserves_existing_item_added_at():
    init_db()
    client = TestClient(app)
    share_id = "codex-watchlist-added-at"
    token_response = client.get(f"/session/write-token?share_id={share_id}")
    write_token = token_response.json()["write_token"]
    headers = {"X-Write-Token": write_token}
    first_payload = {
        "items": [{"code": "005930", "name": "삼성전자", "market": "KOSPI"}]
    }
    second_payload = {
        "items": [
            {"code": "005930", "name": "삼성전자", "market": "KOSPI"},
            {"code": "000660", "name": "SK하이닉스", "market": "KOSPI"},
        ]
    }
    try:
        assert client.put(f"/watchlists/{share_id}", json=first_payload, headers=headers).status_code == 200
        with SessionLocal() as db:
            first_added_at = db.scalar(
                WatchlistItem.__table__.select()
                .with_only_columns(WatchlistItem.created_at)
                .where(
                    WatchlistItem.share_id == share_id,
                    WatchlistItem.code == "005930",
                )
            )

        assert client.put(f"/watchlists/{share_id}", json=second_payload, headers=headers).status_code == 200
        with SessionLocal() as db:
            rows = list(
                db.scalars(
                    WatchlistItem.__table__.select()
                    .with_only_columns(WatchlistItem.created_at)
                    .where(
                        WatchlistItem.share_id == share_id,
                        WatchlistItem.code == "005930",
                    )
                )
            )
        assert rows == [first_added_at]
    finally:
        with SessionLocal() as db:
            db.execute(delete(WatchlistItem).where(WatchlistItem.share_id == share_id))
            db.commit()


def test_briefing_status():
    client = TestClient(app)
    response = client.get("/briefings/status")
    assert response.status_code == 200
    body = response.json()
    assert "enabled" in body
    assert "poll_seconds" in body
    assert "research_enabled" in body
    assert "research_poll_seconds" in body
    assert "disclosure_enabled" in body
    assert "news_enabled" in body
    assert "price_enabled" in body
    assert "toss_enabled" not in body
    assert "toss_sync_holdings_enabled" not in body
    assert "disclosure_poll_seconds" in body
    assert "news_poll_seconds" in body
    assert "price_poll_seconds" in body
    assert "investor_flow_enabled" in body
    assert "investor_flow_poll_seconds" in body
    assert "financials_enabled" in body
    assert "financials_poll_seconds" in body
    assert "fundamental_snapshot_enabled" in body
    assert "fundamental_snapshot_poll_seconds" in body
    assert body["fundamental_snapshot_effective_poll_seconds"] == 86400
    assert body["fundamental_snapshot_refresh_days"] == 2
    assert body["fundamental_snapshot_collection_refresh_days"] == 1
    assert "macro_enabled" in body
    assert "macro_poll_seconds" in body
    assert "toss_poll_seconds" not in body
    assert "toss_order_poll_seconds" not in body
    assert "last_price_at" in body
    assert "last_investor_flow_at" in body
    assert "last_financials_at" in body
    assert "last_fundamental_snapshot_at" in body
    assert body["last_fundamental_snapshot_state"] in {"idle", "ready", "degraded", "error"}
    assert "last_fundamental_snapshot_priority_failed" in body
    assert "last_fundamental_snapshot_full_failed" in body
    assert "next_fundamental_snapshot_retry_at" in body
    assert "last_macro_at" in body
    assert "source_errors" in body


def test_insight_shell_and_feed():
    client = TestClient(app)

    shell = client.get("/insight")
    assert shell.status_code == 200
    assert "text/html" in shell.headers["content-type"]
    assert "<title>인사이트</title>" in shell.text

    dashboard_shell = client.get("/dashboard")
    assert dashboard_shell.status_code == 200
    assert "text/html" in dashboard_shell.headers["content-type"]
    assert "비밀노트" in dashboard_shell.text

    nasdaq_shell = client.get("/nasdaq")
    assert nasdaq_shell.status_code == 200
    assert "text/html" in nasdaq_shell.headers["content-type"]
    assert "미국증시" in nasdaq_shell.text

    portfolio_shell = client.get("/portfolio")
    assert portfolio_shell.status_code == 200
    assert "AI 주식 정보 서비스 제품 사례" in portfolio_shell.text
    assert "AI 사용" in portfolio_shell.text
    assert "데이터가 기준을 만들고, AI가 확인 순서를 만듭니다." in portfolio_shell.text
    assert "가격과 시장 조건은 계산 레이어에서 확인하고" in portfolio_shell.text
    assert "핵심 기능" in portfolio_shell.text
    assert "현재 프로덕션 화면을 기준으로" in portfolio_shell.text
    assert portfolio_shell.text.count('<article class="feature-story') == 5
    feature_ids = [
        "feature-ai-signals",
        "feature-feed-content",
        "feature-company-health",
        "feature-report-analysis",
        "feature-chart-study",
    ]
    feature_assets = [
        "feature-ai-signals-production.jpg",
        "feature-feed-content-production.jpg",
        "feature-sk-hynix-company-health-production.jpg",
        "feature-sk-hynix-report-analysis-production.jpg",
        "feature-sk-hynix-chart-study-production.jpg",
    ]
    feature_positions = [portfolio_shell.text.index(f'id="{feature_id}"') for feature_id in feature_ids]
    assert feature_positions == sorted(feature_positions)
    assert "AI 시그널" in portfolio_shell.text
    assert "피드 콘텐츠" in portfolio_shell.text
    assert "기업 체력" in portfolio_shell.text
    assert "리포트 분석" in portfolio_shell.text
    assert "차트 공부" in portfolio_shell.text
    assert "SK하이닉스" in portfolio_shell.text
    assert "iPhone 13 Pro · 390×844" in portfolio_shell.text
    assert "매수 확정 필터와 종목별 신호 이후 수익률" in portfolio_shell.text
    image_dir = Path(__file__).parents[1] / "app" / "static" / "portfolio" / "images"
    for asset in feature_assets:
        assert asset in portfolio_shell.text
        assert (image_dir / asset).stat().st_size > 0
    assert "feature-home" not in portfolio_shell.text
    assert "portfolio-home-current.png" not in portfolio_shell.text
    assert "https://secretnote.cloud/dashboard?view=home" in portfolio_shell.text
    assert "insight-mcp-production-945f.up.railway.app" not in portfolio_shell.text

    concepts_shell = client.get("/concepts")
    assert concepts_shell.status_code == 200
    assert "주식 정보 서비스 디자인 탐색" in concepts_shell.text
    assert "Market Pulse" in concepts_shell.text
    assert "Equity Lens" in concepts_shell.text
    assert "My Signals" in concepts_shell.text

    feed = client.get("/insight/feed")
    assert feed.status_code == 200
    body = feed.json()
    assert "research_reports" in body
    assert "disclosures" in body
    assert "news_items" in body
    assert "company_briefs" in body
    assert "briefing_quotes" in body
    assert "watch_codes" in body
    assert "latest_prices" in body
    assert "toss_status" not in body
    assert "toss_accounts" not in body
    assert "toss_holdings" not in body
    assert "toss_orders" not in body


def test_watch_point_expansion_survives_market_data_refresh():
    client = TestClient(app)

    for asset_path in ("/assets/dashboard/app.js", "/assets/nasdaq/app.js"):
        response = client.get(asset_path)
        assert response.status_code == 200
        source = response.text
        assert 'const keepExpanded = itemCode ? state.watchPreopenExpanded.has(itemCode) : false;' in source
        assert 'section.dataset.mode !== "regular"' not in source
        assert "state.watchPreopenExpanded.delete(itemCode)" not in source

    dashboard_source = client.get("/assets/dashboard/app.js").text
    assert "이벤트·뉴스·거시·수급·미국 섹터를 종합해 우선순위를 계산합니다." not in dashboard_source


def test_stock_research_links_open_in_current_view_and_tab_survives_refresh():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text

    assert 'title.target = "_blank"' not in source
    assert 'title.setAttribute("aria-label", `${report.title || "리포트"} 원문 보기`);' in source
    assert "function naverResearchDetailUrl(row)" in source
    assert 'row?.source !== "naver_finance" || row?.source_category !== "company"' in source
    assert "return naverResearchDetailUrl(row) || naverNewsArticleUrl(row) || row?.pdf_url || row?.detail_url || row?.url || null;" in source
    assert 'const sameStock = previousStock?.code === stock.code && stockDashboardIsUs(previousStock) === usStockRequest;' in source
    assert 'if (previousStock?.code && !sameStock)' in source
    assert 'setActiveStockTab(state.stockActiveTab || "summary", {' in source
    assert "preserveScroll: true," in source
    assert "deferDataLoads: true," in source


def test_dashboard_shows_shared_loading_state_for_navigation_and_stock_lookup():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text

    assert 'id="page-loading"' in shell
    assert 'id="page-loading-label"' in shell
    assert "function runPageLoading" in source
    assert "function launchPageLoading" in source
    assert "function clearPageLoading" in source
    assert "return runPageLoading(PAGE_LOADING_LABELS.stock" in source
    assert "function launchBriefPageLoading" in source
    for view in ("market", "watchlist", "recommend", "trend", "chart"):
        assert f"PAGE_LOADING_LABELS.{view.replace('-', '_')}" in source or f'PAGE_LOADING_LABELS["{view}"]' in source


def test_all_app_loading_surfaces_use_spinners_without_logo_splashes():
    client = TestClient(app)
    dashboard_routes = (
        "/dashboard?view=home",
        "/dashboard?view=news",
        "/dashboard?view=search",
        "/dashboard?view=portfolio",
        "/dashboard?view=movers",
        "/dashboard?view=ai-signals",
        "/dashboard?view=chart",
        "/dashboard/005930",
        "/us?view=home",
        "/us?view=news",
        "/us?view=search",
        "/us?view=portfolio",
        "/us?view=movers",
        "/us?view=ai-signals",
        "/us?view=chart",
        "/us/stock/NVDA",
    )
    for route in dashboard_routes:
        shell = client.get(route)
        assert shell.status_code == 200, route
        assert 'id="login-gate" data-phase="loading"' in shell.text, route
        assert 'class="login-loading" id="login-loading" role="status"' in shell.text, route
        assert 'id="login-loading-label">앱을 준비하는 중</strong>' in shell.text, route
        assert '<div class="loading-spinner" aria-hidden="true"></div>' in shell.text, route
        assert "login-splash" not in shell.text, route
        assert "login-splash-logo" not in shell.text, route

    dashboard_source = client.get("/assets/dashboard/app.js").text
    dashboard_styles = client.get("/assets/dashboard/styles.css").text
    login_gate_source = dashboard_source.split("function showLoginGate", 1)[1].split(
        "function hideLoginGate",
        1,
    )[0]
    assert 'setLoginGatePhase("form");' in login_gate_source
    assert "setTimeout" in login_gate_source
    assert "splash" not in dashboard_source.lower()
    assert ".login-loading .loading-spinner" in dashboard_styles
    assert '.login-gate[data-phase="form"] .login-loading' in dashboard_styles
    assert "@media (prefers-reduced-motion: reduce)" in dashboard_styles

    nasdaq_shell = client.get("/nasdaq")
    nasdaq_source = client.get("/dashboard-app-v170.js").text
    nasdaq_styles = client.get("/assets/dashboard/styles.css").text
    assert nasdaq_shell.status_code == 200
    assert '<html lang="ko" data-market-universe="us">' in nasdaq_shell.text
    assert 'id="login-gate" data-phase="loading"' in nasdaq_shell.text
    assert 'class="login-loading" id="login-loading" role="status"' in nasdaq_shell.text
    assert 'class="page-loading" id="page-loading" role="status"' in nasdaq_shell.text
    assert nasdaq_shell.text.count('class="loading-spinner" aria-hidden="true"') >= 2
    assert 'src="/dashboard-app-v170.js?v=20261204us175"' in nasdaq_shell.text
    assert 'href="/assets/dashboard/styles.css?v=20261204us175&amp;build=20261204us175"' in nasdaq_shell.text
    assert "splash" not in nasdaq_shell.text.lower()
    assert "splash" not in nasdaq_source.lower()
    assert "splash" not in nasdaq_styles.lower()
    assert "function runPageLoading" in nasdaq_source
    assert ".sr-only {" in nasdaq_styles
    assert "@media (prefers-reduced-motion: reduce)" in nasdaq_styles


def test_home_market_indices_move_left_continuously_and_respect_user_motion_preferences():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    for contract in (
        "const HOME_MARKET_CAROUSEL_SPEED_PX_PER_SECOND = 10;",
        "const HOME_MARKET_CAROUSEL_INTERACTION_HOLD_MS = 4_000;",
        "function homeMarketCarouselTrack(carousel = elements.homeMarketCarousel)",
        "function normalizeHomeMarketCarouselPosition(position, loopWidth = state.homeMarketCarouselLoopWidth)",
        'window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true',
        "function useNativeHomeMarketCarouselScroll()",
        'carousel.classList.add("is-user-scrolling");',
        "const animation = track.animate(",
        '{ transform: `translate3d(${-loopWidth}px, 0, 0)` },',
        "animation.currentTime = (position / HOME_MARKET_CAROUSEL_SPEED_PX_PER_SECOND) * 1_000;",
        "state.homeMarketCarouselUsesNativeScroll = false;",
        "carousel.scrollLeft = 0;",
        'clone.setAttribute("aria-hidden", "true");',
        "clone.inert = true;",
        "const previousProgress = homeMarketCarouselProgress();",
        'const track = el("div", "home-market-track");',
        "prepareHomeMarketCarouselMotion(previousProgress);",
        'carousel.addEventListener("pointerdown", beginInteraction, { passive: true });',
        "holdHomeMarketCarouselMotion();",
        "stopHomeMarketCarouselMotion();",
    ):
        assert contract in source

    motion_styles = styles[styles.index("/* Home market strip 7.4") :]
    assert ".home-market-carousel > .home-market-track" in motion_styles
    assert ".home-market-carousel.is-auto-scrolling" in motion_styles
    assert "scroll-snap-type: none;" in motion_styles
    assert "will-change: transform;" in motion_styles
    assert "-webkit-font-smoothing: antialiased;" in motion_styles
    assert "backface-visibility: hidden;" in motion_styles
    assert "overflow-x: hidden;" in motion_styles
    assert ".home-market-carousel.is-auto-scrolling.is-user-scrolling" in motion_styles
    assert "will-change: scroll-position;" not in motion_styles
    assert "transform: translateZ(0);" not in motion_styles
    assert "[data-market-carousel-clone=\"true\"]" in motion_styles
    assert "@media (prefers-reduced-motion: reduce)" in motion_styles

    staging_source = client.get("/assets/staging/toss-ia.js").text
    assert '!carousel.classList.contains("is-auto-scrolling")' in staging_source
    assert '!carousel.querySelector(":scope > .home-market-track")' in staging_source
    assert 'if (carousel.classList.contains("is-auto-scrolling") || mainTrack) {' in staging_source
    assert 'carousel.querySelectorAll(":scope > [data-marquee-clone]").forEach((clone) => clone.remove());' in staging_source
    assert "existingClones.length === originals.length" in staging_source
    assert "clones[0].offsetLeft - originals[0].offsetLeft" in staging_source
    assert "homeMarketMarquee.position += elapsed * 0.018;" in staging_source
    assert "carousel.scrollLeft = homeMarketMarquee.position;" in staging_source
    assert "Math.round(homeMarketMarquee.position * devicePixelRatio)" not in staging_source


def test_dashboard_v3_uses_stacked_news_and_event_cards():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    live_index = shell.index('data-trend-tab="live"')
    events_index = shell.index('data-trend-tab="events"')
    impact_index = shell.index('data-trend-tab="impact"')
    assert live_index < events_index < impact_index
    assert '>뉴스</button>' in shell
    assert '>주요 이벤트</button>' in shell
    assert 'id="trend-view" class="home-market-sections" aria-label="증시 캘린더와 뉴스"' in shell
    assert 'id="trend-tabs" role="tablist" aria-label="시장 정보 보기" data-archived="section-switcher" aria-hidden="true" hidden' in shell
    assert 'class="trend-panel home-market-card home-news-card" id="trend-live-panel" role="region"' in shell
    assert 'class="trend-panel home-market-card home-events-card" id="trend-events-panel" role="region"' in shell
    events_card_index = shell.index('class="trend-panel home-market-card home-events-card"')
    news_card_index = shell.index('class="trend-panel home-market-card home-news-card"')
    assert events_card_index < news_card_index
    assert 'id="trend-events-panel" role="region" aria-labelledby="trend-events-title" hidden' not in shell
    assert 'data-trend-tab="impact" data-archived="true" aria-hidden="true" tabindex="-1" hidden>시장 영향</button>' in shell
    assert 'elements.trendEventsPanel.hidden = false;' in source
    assert 'elements.trendLivePanel.hidden = false;' in source
    assert 'elements.trendTabsWrap.hidden = true;' in source
    assert '/* Home market cards 7.1: news and calendar are independent stacked sections. */' in styles
    home_market_card_styles = styles[styles.index("/* Home market cards 7.1"):]
    assert '--home-market-section-title-size: 23px;' in home_market_card_styles
    assert '--home-market-title-control-gap: 10px;' in home_market_card_styles
    assert 'min-width: 0;\n  display: grid;\n  gap: 5px;' in home_market_card_styles
    assert 'font-size: var(--home-market-section-title-size) !important;' in home_market_card_styles
    assert 'line-height: 1.25 !important;' in home_market_card_styles
    assert 'gap: var(--home-market-title-control-gap);' in home_market_card_styles
    assert '.home-events-card .trend-calendar-head {\n  margin-bottom: var(--home-market-title-control-gap);' in home_market_card_styles
    assert "margin: 8px 0;" not in home_market_card_styles
    assert "border-top: 8px solid" not in home_market_card_styles
    assert 'class="trend-summary"' not in shell
    assert 'id="trend-headline"' not in shell
    assert 'id="home-view"' in shell
    assert 'id="search-view"' in shell
    assert 'id="portfolio-view"' in shell
    assert 'id="chart-view"' in shell
    assert 'id="discovery-search-form"' in shell
    assert 'id="recommend-button"' not in shell
    assert '>추천받기<' not in shell
    assert 'loadRecommendations({ auto: true, force: true, recompute: false })' in source
    assert 'loadRecommendations({ auto: true, force: true, recompute: true })' not in source
    assert '추천 종목을 불러오는 중입니다.' in source
    assert 'const liveRefreshPromise = recompute' in source
    assert 'const initialPayload = await fetchLatestRecommendations();' in source
    assert 'id="portfolio-watchlist-panel"' in shell
    assert 'id="chart-stock-search-form"' in shell
    assert 'id="trend-watch-stock-rail"' in shell
    assert 'id="trend-watch-news-board"' in shell
    assert 'id="trend-topbar" hidden' in shell
    assert 'id="home-market-indices"' in shell
    assert 'id="home-market-signal-ticker"' in shell
    assert '<h2 class="home-market-signal-title" id="home-market-signal-title">AI는 무엇을 사고팔까?</h2>' in shell
    assert "최근 30일 시장 신호" in shell
    assert "최근 14일 시장 신호" not in shell
    assert 'id="home-market-snapshot"' not in shell
    assert '>시장 상태<' not in shell
    assert 'id="home-ai-signals"' in shell
    assert 'id="home-ai-signals-more"' in shell
    assert 'id="home-ai-signals-meta">최근 30일 시장 신호 확인 중<' in shell
    assert "최근 30일 시장 전체 AI 시그널을 불러오는 중입니다." in shell
    assert 'id="ai-signals-view" class="app-page app-ai-signals"' in shell
    assert 'id="ai-signals-meta"' not in shell
    assert "최근 30일 시장 AI 시그널을 불러오는 중입니다." in shell
    assert 'id="home-market-carousel"' in shell
    assert "function homeMarketAssetOrder(now = new Date())" in source
    assert 'return ["KOSPI", "KOSDAQ", "SP500", "NASDAQ", "SOX", "DOW", "GOLD", "OIL"];' in source
    assert 'return ["SP500", "NASDAQ", "SOX", "DOW", "KOSPI", "KOSDAQ", "GOLD", "OIL"];' in source
    assert "function formatDateOnlyBasis(value, fallback = \"기준 정보 확인 중\")" in source
    assert "function homeMarketIndexDisplayPhase(item = {}, now = new Date())" in source
    assert "function formatHomeMarketCardDate(value, fallback = \"날짜 확인 중\")" in source
    assert 'const sessionLabel = isPreopen ? "개장전"' in source
    assert 'card.classList.toggle("is-preopen", isPreopen);' in source
    assert "const change = toNumber(item?.change);" in source
    assert "const changeRate = toNumber(item?.change_rate);" in source
    assert 'el("span", "home-index-change-rate", `(${formatPercent(0)})`)' not in source
    assert "function openHomeAttentionWatchlist()" in source
    assert 'id="home-ai-response-watch"' in shell
    assert 'liveUrl("/market/global-assets?limit=30")' in source
    assert 'id="home-index-shared-asof"' in shell
    assert 'id="home-kospi-asof"' not in shell
    assert 'id="home-kosdaq-asof"' not in shell
    assert "/market/indices?limit=30" in source
    assert "const HOME_MARKET_SIGNAL_RECENT_DAYS = 30;" in source
    assert "const AI_SIGNAL_HISTORY_DAYS = 30;" in source
    assert '`/market/quant-signals?universe_limit=150&limit=0&recent_days=${recentDays}`' in source
    assert "function marketAiSignalItems" in source
    assert "function combineAiSignalPayloads" in source
    assert "function fetchCombinedAiSignals" in source
    assert "function isAiSignalWithinDays" in source
    assert "const signalDate = view?.preliminary" in source
    assert "? item.signal_date || view.signalDate || view.signalAt" in source
    assert "cutoff.setDate(cutoff.getDate() - normalizedDays);" in source
    assert "const recentDays = AI_SIGNAL_HISTORY_DAYS;" in source
    assert "marketItems.filter((item) => isAiSignalWithinDays(item, HOME_MARKET_SIGNAL_RECENT_DAYS))" in source
    assert "function fetchMarketAiSignals(options = {})" in source
    assert "const retryDelays = options.requireCompleteMarkets === true ? [0] : [0, 1200, 2500];" in source
    assert 'if (!isAiSignalMarketUpdating(payload?.status))' in source
    assert 'state.aiSignalMarketStatus = payload.market_status || "ready";' in source
    assert '["preparing", "refreshing"].includes(String(status || ""))' in source
    home_signal_render = source[source.index("function renderHomeAiSignals"):source.index("function renderPendingHomeAiSignals")]
    pending_home_signal_render = source[source.index("function renderPendingHomeAiSignals"):source.index("function aiSignalStageCounts")]
    assert 'classList.remove("show-public-history")' in home_signal_render
    assert "showPublicHistory" not in home_signal_render
    assert "최근 1개월 · 시장 신호" not in home_signal_render
    assert 'classList.remove("show-public-history")' in pending_home_signal_render
    assert '"최근 30일 시장 신호 확인 중"' in pending_home_signal_render
    assert "최근 30일 시장 전체 AI 시그널을 불러오고 있습니다." in pending_home_signal_render
    assert '최근 30일 ${sectorLabel} ${formatNumber(sectorItems.length)}개' not in source
    assert ".home-ai-signals.show-public-history" not in styles
    assert 'signal_scope: "market"' in source
    assert "renderHomeAiResponse(watchlistItems, state.homeAiSignalsAsOf);" in source
    assert "renderHomeMarketSignalTicker({" in source
    assert "const includeHistorical = options.includeHistorical === true;" in source
    assert "function homeInterestMarketContextCandidates" in source
    assert "function homeSignalOpeningPriorityMarket" in source
    assert "function prioritizeHomeMarketSignalItems" in source
    assert 'elements.homeMarketSignalTicker.dataset.priorityMarket = state.marketSignalTickerPriorityMarket || "feed";' in source
    assert "function homeMarketSignalItems" in source
    assert 'label: view?.label || (isSell ? "확정 매도" : "확정 매수")' in source
    home_ticker_source = source[source.index("function homeMarketSignalItems"):source.index("function homeHoldingSignalItems")]
    assert 'const isSell = view\n          ? view.key === "recent-sell"' in home_ticker_source
    assert "const signalDate = view?.preliminary" in home_ticker_source
    assert "? item.signal_date || view.signalDate || view.signalAt || current.as_of || item.as_of" in home_ticker_source
    archive_row_source = source[source.index("function createHomeAiSignalRow"):source.index("function renderHomeAiSignals")]
    assert "aiSignalReleasedDateLine(item, view)" in archive_row_source
    assert "aiSignalDateLine(item, view)" in archive_row_source
    assert 'signalMeta.dataset.field = "ai_signal_date";' in archive_row_source
    assert 'metrics.dataset.field = "ai_signal_metrics";' in archive_row_source
    assert "renderAiSignalReleasedMetrics(metrics, item, view)" in archive_row_source
    assert "renderAiSignalMetrics(metrics, item, view)" in archive_row_source
    assert '`${item.code || ""} · ${item.market || ""}`' not in archive_row_source
    assert "grid-template-columns: minmax(0, 1fr) max-content;" in styles
    assert "font-variant-numeric: tabular-nums;" in styles
    signal_metric_styles = styles[
        styles.index("#ai-signals-view .home-ai-signal-metrics {") :
        styles.index("#ai-signals-view .home-ai-signal-metric-label,")
    ]
    assert "justify-self: start;" in signal_metric_styles
    assert "justify-content: start;" in signal_metric_styles
    assert signal_metric_styles.count("text-align: left;") >= 2
    assert "justify-content: end;" not in signal_metric_styles
    assert "#ai-signals-view .home-ai-signal-headline," in styles
    assert "#ai-signals-view .home-ai-signal-status {" in styles
    assert 'return formatDottedDate(value, "날짜 확인 중");' in source
    assert '`${signal.label} (${signal.date})`' in source
    assert 'formatPercent(returnRate)' not in source[source.index("function createHomeMarketSignalTickerRow"):source.index("function showHomeMarketSignalTickerItem")]
    assert "추세 유지 · 수익확정·전량 매도 기준 미도달" in source
    assert "function startHomeMarketSignalTicker" in source
    home_shell = shell[
        shell.index('<section id="home-view"') : shell.index(
            '<section id="search-view"'
        )
    ]
    assert "시총 상위 100" not in home_shell
    assert "시총 상위 종목의 최근 신호" not in home_shell
    assert 'class="home-flat-section-head"' in shell
    assert 'Home market briefing 7.2: reference-matched market strip and briefing rows.' in styles
    assert 'styles.css?v=20261204v605' in shell
    home_ai_styles = styles[styles.index("/* Home market briefing 7.2"):]
    for expected in (
        "padding: 0 20px 20px;",
        "margin: 24px 0 0;",
        "margin: 12px 0 16px;",
        "gap: 12px;\n  padding: 16px 18px;",
        "padding-top: 12px;",
        "padding-top: 14px;",
    ):
        assert expected in home_ai_styles
    assert '<h2 id="recommend-stage-title">지금 추천 종목</h2><time id="recommend-meta" hidden></time>' in shell
    assert '추천 후보 · 현재 상태' not in shell
    assert '추천 종목의 AI 시그널 진행상황' not in shell
    assert 'elements.recommendMeta.dateTime = payload.as_of || "";' in source
    assert '#recommend-view #recommend-meta {' in styles
    assert 'function createRecommendationDecisionFlow' in source
    assert '"추천 점수는 후보 평가이며, 아래 AI 시그널은 매수·매도 시점을 독립적으로 계산한 기록입니다."' in source
    assert '"AI 시그널 여정"' in source
    assert '"AI 시그널 보기"' in source
    assert 'class="service-footer"' in shell
    assert 'id="service-guide-title">꼭 알아두세요<' in shell
    assert '<summary>AI 시그널 안내</summary>' in shell
    assert '<summary>데이터 출처</summary>' in shell
    assert '<summary>서비스 및 문의</summary>' in shell
    assert '비상업적 무료 베타 서비스' not in shell
    assert '<li id="service-source-kr">한국거래소(KRX), 한국투자증권 Open API' in shell
    assert '<li id="service-source-us">미국 시장은 Yahoo Finance 시세·기업정보·해외뉴스, SEC EDGAR 공시 및 네이버 뉴스의 한국어 기사를 활용합니다.</li>' in shell
    assert '<li>본 서비스는 현재 광고, 유료 결제 및 제휴 수익 없이' in shell
    assert '광고, 유료 결제 및 제휴 수익 없이 비상업적으로 운영됩니다' in shell
    assert '원문 또는 원시데이터의 재판매나 대량 재배포를 목적으로 하지 않습니다' in shell
    assert '권리자의 정당한 요청이 있는 경우' in shell
    assert 'class="login-caution-notice"' in shell
    assert 'class="login-support-contact"' in shell
    assert '로그인 및 서비스 문의 :' in shell
    assert 'id="login-description"' in shell
    assert 'id="login-description">아이디를 입력해 시작하세요.<' in shell
    assert '첫 접속에는 초대 코드가 필요합니다.' not in shell
    assert '첫 접속에는 초대 코드가 필요합니다.' not in source
    assert 'id="login-invite-code"' in shell
    assert 'id="access-capacity-modal"' in shell
    assert '현재 이용 가능 인원을 초과했어요' in shell
    assert '초기 이용 인원을 제한하고 있습니다' in shell
    assert '100명' not in shell
    assert 'id="access-capacity-contact"' in shell
    assert 'href="https://www.linkedin.com/in/connor-sh"' in shell
    assert '>LinkedIn으로 문의하기<' in shell
    assert '초대 코드는 첫 접속 시 한 번만 확인합니다' in shell
    assert 'fetch("/session/invite-access"' in source
    assert 'invite_code: normalizedCode' in source
    assert 'NOTE2026' not in source
    assert 'KORNOTE2026' not in source
    assert 'state.inviteRequired && !state.inviteAuthorized' in source
    assert '아이디만 입력하면 바로 시작됩니다.' in source
    assert 'fetch("/session/dashboard-access"' in source
    assert 'payload?.detail?.code === "capacity_full"' in source
    assert "DASHBOARD_ACCESS_MAX_ATTEMPTS = 2" in source
    assert "dashboardAccessRetryAfterSeconds(response)" in source
    assert 'response.status === 429' in source
    assert 'response?.headers?.get("x-request-id")' in source
    assert "서버 연결이 불안정해 다시 확인하는 중" in source
    assert "인터넷 연결을 확인한 뒤 다시 시도해주세요." in source
    assert "state.loginSubmitting" in source
    assert 'showAccessCapacityModal()' in source
    assert 'function trapAccessCapacityFocus(event)' in source
    assert 'main.href = rankingStockUrl(item, state.marketRankingMarket);' in source
    assert 'row.href = rankingStockUrl(item, selectedMarket);' in source
    assert 'link.href = viewStockUrl(item.code || item.name, item);' in source
    assert 'aria-label="서비스 유의사항"' in shell
    assert '투자 권유·자문 또는 수익 보장이 아닙니다' in shell
    assert '무료 베타 서비스 안내' not in shell
    assert '>안석환<' in shell
    assert 'href="https://www.linkedin.com/in/connor-sh"' in shell
    assert '>시장 변수<' not in shell
    assert 'id="home-ai-response-factors"' not in shell
    assert '확인 근거' not in shell
    assert '>관심종목 영향도<' in shell
    assert 'id="home-ai-response-asof">업데이트 확인 중<' in shell
    assert 'id="home-ai-response-watch-label"' in shell
    assert 'function homeMarketVolatilitySentence' in source
    assert 'function homeAttentionSentence' in source
    assert '자료 상태 ·' not in source
    assert '상태 → 한 줄 해석 → 실제 지표 → 관련 업종 순서입니다.' not in source
    assert 'function formatElapsedUpdate' in source
    assert 'return `${elapsedMinutes}분 전 업데이트`;' in source
    assert 'return `${elapsedHours}시간 전 업데이트`;' in source
    assert '"market-thread-updated"' in source
    assert 'src="/dashboard-app-v170.js?v=20261204v605"' in shell
    render_trends_source = source[source.index("function renderTrends"):source.index("async function loadTrends")]
    assert "const timeline = payload.timeline || [];" in render_trends_source
    assert ".filter(isFocusedTrendTimelineItem)" not in render_trends_source
    assert 'data-trend-news-filter="all" aria-selected="true"' in shell
    assert 'data-trend-news-filter="positive" aria-selected="false"' in shell
    assert 'data-trend-news-filter="negative" aria-selected="false"' in shell
    assert 'id="trend-live-toggle" type="button" aria-label="뉴스 전체보기" hidden' in shell
    assert "const TREND_LIVE_PAGE_SIZE = 5;" in source
    assert "function renderTrendTimeline()" in source
    assert "filteredItems.slice(0, TREND_LIVE_PAGE_SIZE)" in source
    assert "function renderNewsPage()" in source
    assert 'const node = el("article", "thread-item");' in source
    assert 'const stockLink = el("a", "thread-tag leader-stock-tag", `#${stock}`);' in source
    assert 'stockLink.href = viewStockUrl(stock, item);' in source
    assert '.thread-item-story:focus-visible' in styles
    assert '.thread-item-story > strong {' in styles
    assert 'white-space: normal;' in styles
    assert '-webkit-line-clamp: unset;' in styles
    assert 'setView("news");' in source
    assert 'elements.trendLiveToggle.textContent = "더보기";' in source
    assert "trendNewsExpanded" not in source
    assert 'role="tablist" aria-label="실시간 뉴스 필터"' in shell
    assert 'id="news-view" class="app-page news-page"' in shell
    assert 'data-news-page-filter="all"' in shell
    assert 'data-news-page-filter="positive"' in shell
    assert 'data-news-page-filter="negative"' in shell
    assert 'const root = isDashboardRootPath || !isUsHubContext ? "/dashboard" : "/us";' in source
    assert 'return scopedRoute(`${root}?view=news&filter=${encodeURIComponent(state.trendNewsFilter || "all")}`);' in source
    assert ".trend-live-filter:focus-visible" in styles
    assert "min-height: 44px;" in styles
    assert 'maximum-scale=1, user-scalable=no, viewport-fit=cover' in shell
    assert '/assets/zoom-lock.js?v=20260728z1' in shell
    assert 'env(safe-area-inset-top, 0px)' in styles
    assert 'min-height: calc(62px + env(safe-area-inset-top, 0px));' in styles
    assert 'border-radius: 50%;' in styles
    assert '0 0 12px rgba(32, 205, 105, 0.72)' in styles
    service_worker = client.get("/dashboard-sw.js").text
    assert 'DASHBOARD_SW_VERSION = "20261204v605"' in service_worker
    assert 'const currentBuild = url.searchParams.get("app_build");' in service_worker
    assert "if (!currentBuild || currentBuild === DASHBOARD_BUILD_VERSION)" in service_worker
    assert 'return [-timestamp, view?.preliminary ? 0 : 1' in source
    assert 'url.searchParams.set("app_build", DASHBOARD_BUILD_VERSION)' in service_worker

    dashboard_app = client.get("/dashboard-app-v170.js").text
    assert 'const currentBuild = url.searchParams.get("app_build");' in dashboard_app
    assert "if (currentBuild === DASHBOARD_CLIENT_VERSION)" in dashboard_app
    assert "if (!hadControllerBeforeRegistration || refreshing)" in dashboard_app
    assert 'url.searchParams.set("market_scope", state.marketScope);' in dashboard_app
    assert 'client.navigate(url.href)' in service_worker
    dashboard_app = client.get("/dashboard-app-v170.js")
    assert dashboard_app.status_code == 200
    assert dashboard_app.headers["cache-control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert '.filter((item) => includeHistorical || isCurrentAiSignalHolding(item) || isRecentAiSignal(item))' in dashboard_app.text
    assert "PUSH_HISTORY_SIGNAL_KINDS" in dashboard_app.text
    assert "eventDate === receivedMarketDate" in dashboard_app.text
    assert 'timeZone: "America/New_York"' in dashboard_app.text
    assert "window.setInterval(checkForUpdate, 60000);" in dashboard_app.text
    assert 'fetch(PRODUCT_VERSION_ENDPOINT, { cache: "no-store" })' in dashboard_app.text
    assert "registerDashboardVersionWatchdog();" in dashboard_app.text
    assert '#trend-events-panel .trend-event' in styles
    assert 'padding-right: 0;' in styles
    assert 'padding-left: 0;' in styles
    assert 'id="logout-button"' not in shell
    assert ".app-notification-button svg" in styles
    assert "width: 25px;" in styles
    assert "height: 25px;" in styles
    assert "min-width: 44px;" in styles
    assert "min-height: 44px;" in styles
    assert "touch-action: manipulation;" in styles
    assert "pointer-events: none;" in styles
    assert "renderHomeMarketIndices" in source
    assert 'class="side-nav"' not in shell
    nav_order = [
        shell.index('data-app-view="home"'),
        shell.index('data-app-view="search"'),
        shell.index('data-app-view="portfolio"'),
    ]
    assert nav_order == sorted(nav_order)
    assert 'data-app-view="chart"' not in shell
    bottom_nav_styles = styles[styles.index(".bottom-nav {"):styles.index(".bottom-nav-item {")]
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in bottom_nav_styles
    assert 'trend: "home"' in source


def test_us_stock_news_has_separate_domestic_and_yahoo_overseas_tabs():
    client = TestClient(app)
    shell = client.get("/dashboard/ASML").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="stock-news-tabs" role="tablist" aria-label="종목뉴스 출처"' in shell
    assert 'data-stock-news-tab="domestic"' in shell
    assert 'data-stock-news-tab="overseas"' in shell
    assert 'id="stock-news-source-note"' in shell
    assert "function stockNewsCollections" in source
    assert "function renderStockNewsPanel" in source
    assert 'navigationKeys = ["ArrowLeft", "ArrowRight", "Home", "End"]' in source
    assert "sentiment.overseas_items" in source
    assert "stockNewsTabTouched: false" in source
    assert "collections.domestic.length === 0" in source
    assert "collections.overseas.length > 0" in source
    assert "state.stockNewsTabTouched = true" in source
    assert ".stock-v3-news-tabs button.active::after" in styles


def test_chart_view_is_search_first_and_renders_five_or_ten_day_scenarios():
    client = TestClient(app)
    shell = client.get("/dashboard?view=chart").text
    source = client.get("/assets/dashboard/app.js").text

    assert 'id="chart-view" class="app-page app-chart chart-forecast-host" data-ui-version="4.0"' in shell
    assert 'id="stock-home-chart-analysis"' in shell
    assert 'placeholder="궁금한 종목의 흐름 분석하기"' in shell
    assert "검색하면 이렇게 비교해드려요" in shell
    assert 'class="chart-example-svg"' in shell
    assert "최근 가격 흐름과 5일·10일 예상 범위를 한 차트에서 확인합니다." in shell
    assert 'id="chart-example-search-button"' not in shell
    assert 'id="chart-archive-button"' not in shell
    assert "차트 시나리오" not in shell
    assert 'id="chart-watchlist-picker"' not in shell
    assert "function computeChartForecast" in source
    assert "function renderChartForecastResult" in source
    assert "const CHART_PATTERN_RECENT_DAYS = 10;" in source
    assert "function recentChartPatterns" in source
    assert 'signalAlignment === "mixed"' in source
    assert "신호 엇갈림" in source
    assert "최근 ${CHART_FORECAST_TREND_DAYS}일 추세 분석" in source
    assert 'const CHART_FORECAST_VISIBLE_DAYS = STOCK_PRICE_PERIOD_COUNTS["1M"];' in source
    assert "1개월 일봉 · ${actual.length}거래일" in source
    assert '`1개월 일봉 · ${basis} ${basisPriceType}`' in source
    assert "상단 1개월 차트와 같은 일봉 구간입니다" in source
    assert "당일 현재가도 동일하게 반영했습니다" in source
    assert "최근 패턴 ${forecast.primaryPattern.name}" in source
    assert "function computeWatchChart(prices, quote = null)" in source
    assert "const ordered = stockPriceRowsWithLiveQuote(prices, quote);" in source
    assert "computeWatchChart(state.stockPriceRows, state.currentDashboard?.quote)" in source
    assert "patternPoints.every((point) => point.index >= focusStartIndex)" in source
    assert 'analysis.latest?.is_live_quote ? "현재가" : "종가"' in source
    assert "당일 현재가는 최신 임시 지점에 반영합니다" in source
    assert "캔들 패턴은 완성된 일봉까지만 판정합니다" in source
    assert "최근 패턴 분석" in source
    assert "renderChartPatternAnalysis(analysis, forecast, item)" in source
    assert "function chartPatternBoundaryMarkup" in source
    assert 'chartPatternBoundaryMarkup(pattern, rows, x, y, "chart-study-actual-boundary")' in source
    assert "패턴 적합도 ${confidence}점 · 학습용" in source
    assert "패턴 적합도는 과거 적중 확률이 아니라" in source
    assert '["돌파 거래량", volumeState' in source
    assert "평소 대비 1.15배 이상의 거래량" in source
    assert 'id="chart-study-view" class="app-page chart-study-view"' in shell
    assert 'setView("chart-study", { historyState: { returnView } })' in source
    assert "const CHART_STUDY_GUIDES = Object.freeze" in source
    supported_study_patterns = {
        "double-bottom", "double-top", "head-shoulders", "inverse-head-shoulders",
        "triple-top", "triple-bottom", "ascending-triangle", "descending-triangle",
        "symmetrical-triangle", "rising-wedge", "falling-wedge", "rectangle",
        "rising-channel", "falling-channel", "bull-flag", "bear-flag", "pennant",
        "cup-handle", "rounding-bottom", "rounding-top", "doji", "hammer",
        "shooting-star", "bullish-engulfing", "bearish-engulfing", "bullish-harami",
        "bearish-harami", "piercing-line", "dark-cloud-cover", "morning-star",
        "evening-star", "spinning-top", "bullish-marubozu", "bearish-marubozu",
    }
    study_guides = source.split("const CHART_STUDY_GUIDES = Object.freeze", 1)[1].split(
        "const CHART_STUDY_LINE_SHAPES", 1
    )[0]
    assert len(supported_study_patterns) == 34
    for pattern_key in supported_study_patterns:
        assert f'"{pattern_key}": chartStudyGuide' in study_guides
    assert "function createChartStudyLibrary" in source
    assert "function createChartStudyConceptFigure" in source
    assert "function openChartStudyPage" in source
    assert "function closeChartStudyPage" in source
    assert 'returnView: options.returnView || ""' in source
    assert 'setView("chart-study", { historyState: { returnView } })' in source
    assert 'elements.chartStudyBackButton.addEventListener("click", closeChartStudyPage)' in source
    assert 'setView(safeReturnView, { historyMode: "replace" })' in source
    assert 'el("button", "chart-pattern-row-study", "공부하기")' in source
    assert 'el("aside", "chart-study-disclaimer")' not in source
    assert "공부용 안내" not in source
    assert "가격 기준 구분" not in source
    assert "function renderStockHomeChartAnalysis" in source
    assert "target: elements.stockHomeChartAnalysis" in source
    assert "embedded: true" in source
    assert "for (const days of [5, 10])" in source
    assert "실제 가격은 뉴스와 수급에 따라 예상 범위를 벗어날 수 있습니다." not in source


def test_home_shows_top_five_category_rankings_and_links_to_market_top_fifty_page():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="home-surge"' in shell
    assert 'id="home-surge-more"' in shell
    assert '>더보기</button>' in shell
    assert 'id="home-ranking-market-trigger"' in shell
    assert 'id="home-ranking-market-sheet"' in shell
    assert 'data-home-ranking-market="ALL"' in shell
    assert 'data-home-ranking-market="KOSPI"' in shell
    assert 'data-home-ranking-market="KOSDAQ"' in shell
    assert 'data-home-ranking-market="NASDAQ"' in shell
    assert 'data-home-ranking-market="SP500"' in shell
    assert 'id="home-surge-sector-filters"' in shell
    assert 'aria-label="TOP 50 세부 기준"' in shell
    assert 'data-home-ranking-category="volume">거래량</button>' in shell
    assert 'data-home-ranking-category="surge">수익률</button>' in shell
    assert 'data-home-ranking-category="low52">52주 최저</button>' in shell
    assert 'data-home-ranking-category="high52">52주 최고</button>' in shell
    assert 'AI는 어떤 종목을 사고 팔았을까?' not in shell
    assert 'class="home-market-signal-heading"' not in shell
    assert 'class="home-market-signal-ticker" id="home-market-signal-ticker" aria-label="최근 30일 시장 AI 시그널"' in shell
    assert '<h2 id="recommend-stage-title">지금 추천 종목</h2><time id="recommend-meta" hidden></time>' in shell
    assert 'recommend-stage-caption' not in shell
    assert 'id="market-view" class="app-page app-market-rankings"' in shell
    assert (
        shell.index('id="home-market-indices"')
        < shell.index('id="home-ai-signals"')
        < shell.index('id="home-market-signal-ticker"')
        < shell.index('id="home-surge"')
        < shell.index('id="trend-view"')
    )
    assert shell.index('id="search-view"') > shell.index('id="market-view"')
    assert 'data-market-filter="ALL"' in shell
    assert 'data-market-filter="KOSPI"' in shell
    assert 'data-market-filter="KOSDAQ"' in shell
    assert 'data-market-filter="NASDAQ"' in shell
    assert 'data-market-filter="SP500"' in shell
    assert 'id="market-ranking-back"' in shell
    assert 'class="market-segment market-ranking-tabs"' in shell
    assert 'id="market-view" class="app-page app-market-rankings" data-ui-version="6.0"' in shell
    assert '<h1 id="market-ranking-command-title">TOP 50</h1>' in shell
    assert '<h2 id="market-ranking-title">거래량</h2>' in shell
    for title in ("거래량", "수익률", "시가총액", "ETF", "배당", "저PER", "52주 최저", "52주 최고"):
        assert f'title: "{title}"' in source
        assert f'title: "한국 {title}"' not in source
    assert source.count('column: "시가총액 · 현재 시세"') == 2
    assert '시가총액(억) · 현재 시세' not in source
    assert 'function formatRankingMarketCap(value, currency = "KRW")' in source
    assert "formatMarketCapEok" not in source
    assert "? formatMoney(number)" in source
    assert 'function createMarketLeaderboardMetric' in source
    assert 'navigateBackOrFallback("home")' in source
    assert "function renderHomeSurgeRankings" in source
    assert "function renderHomeSurgeSectorFilters" in source
    assert "function setHomeSurgeSector" in source
    assert 'homeSurgeSector: "all"' in source
    assert "const items = state.homeSurgeItems.slice(0, 5);" in source
    assert 'homeRankingMarket: IS_US_ONLY_PRODUCT\n    ? "NASDAQ"' in source
    assert '|| (IS_US_ONLY_PRODUCT ? "NASDAQ" : isUnifiedRootPath ? "MIXED" : "ALL");' in source
    assert 'const requestedMarketRankingMarket = PRODUCT_MARKET_UNIVERSE === "kr"' in source
    assert 'const MARKET_RANKING_MARKETS = new Set(["MIXED", "ALL", "KOSPI", "KOSDAQ", "NASDAQ", "SP500"]);' in source
    assert 'const US_MARKET_RANKING_MARKETS = new Set(["NASDAQ", "SP500"]);' in source
    assert 'const US_MARKET_RANKING_CATEGORIES = new Set(["volume", "surge", "market_cap", "dividend", "per"]);' in source
    assert 'const url = `${usMarket ? "/us/market/rankings" : "/market/rankings"}?${params.toString()}`;' in source
    assert 'function ensureUnifiedHomeTop50()' in source
    assert 'domesticTitle.textContent = "한국 TOP 50";' in source
    assert 'title.textContent = "미국 TOP 50";' in source
    assert 'async function loadHomeUsRankings(options = {})' in source
    assert 'state.homeUsSurgeItems = tagMarketItems(payload.items, "us");' in source
    assert 'if (market === "MIXED") {' in source
    assert 'return unifiedMarketUrl(`/us/stock/${encodeURIComponent(code)}`, "us");' in source
    assert "const market = homeRankingRequestMarket(category);" in source
    assert "limit: 5" in source
    assert "setMarketFilter(homeRankingRequestMarket(state.rankingCategory));" in source
    assert "limit: 50" in source
    assert "function showHomeRankingMarketSheet()" in source
    assert "function trapHomeRankingMarketSheetFocus(event)" in source
    assert 'elements.homeRankingMarketTrigger?.addEventListener("click", showHomeRankingMarketSheet);' in source
    assert 'elements.homeRankingMarketSheetBackdrop?.addEventListener("click", closeHomeRankingMarketSheet);' in source
    assert 'if (!elements.homeRankingMarketSheet?.hidden && event.key === "Escape")' in source
    assert 'button.dataset.homeRankingMode = option.key;' in source
    assert 'button.setAttribute("aria-selected", String(selected));' in source
    assert 'filters.scrollLeft = previousScrollLeft;' in source
    home_ranking_shell = shell[shell.index('id="home-surge"'):shell.index('id="trend-view"')]
    home_ranking_mobile_styles = styles[
        styles.index('@media (max-width: 480px) {\n  body:not([data-view="stock"]) :is(#home-surge, #home-surge-us).home-top50 {'):
        styles.index("/* TOP 50 6.1: market selector sheet")
    ]
    assert home_ranking_shell.index('id="home-surge-list"') < home_ranking_shell.index('id="home-surge-more"')
    assert "50개 전체보기" not in home_ranking_shell
    assert 'min-height: calc(64px + env(safe-area-inset-top, 0px)) !important;' in styles
    assert "padding-right: 24px;\n    padding-left: 24px;" in home_ranking_mobile_styles
    assert "margin-top: 10px;" in home_ranking_mobile_styles
    assert "margin-right: -24px;" in home_ranking_mobile_styles
    assert "margin-left: 0;" in home_ranking_mobile_styles
    assert "padding-right: 24px;" in home_ranking_mobile_styles
    assert "padding-left: 0;" in home_ranking_mobile_styles
    assert "scroll-padding-left: 0;" in home_ranking_mobile_styles
    assert "@media (prefers-reduced-motion: reduce)" in styles
    assert ".home-ranking-market-sheet:not([hidden]) :is(.home-ranking-market-sheet-backdrop, .home-ranking-market-sheet-card)" in styles
    assert 'formattedBasis.replace(/ 기준$/, " 장 마감 기준")' in source
    assert "function isDomesticMarketClosed" in source
    assert "15:30 장 마감 기준" in source
    assert "const basisValue = item.is_realtime" in source
    assert "? item.updated_at || item.as_of" in source
    assert ": item.as_of || item.updated_at;" in source
    assert "function renderHomeAiSignals" in source
    assert "function startHomeMarketSignalTicker" in source
    assert 'dashboardRouteUrl("ai-signals", marketScopeForItem(item))' in source
    assert 'row.dataset.marketScope = marketScopeForItem(item);' in source
    assert 'identity.append(el("small", "", "시장 신호"));' in source
    assert 'label: usModelReplay ? "전략 매수 확정" : "확정 매수"' in source
    assert 'id="ai-signal-model-disclaimer"' in shell
    assert '["us-next-open-model-replay-v1", "completed-close-fresh-minute-confirmation-v1", "same-session-observed-entry-us-v1"].includes(state.aiSignalLifecycleMode)' in source
    assert '["completed-close-fresh-minute-confirmation-v1", "same-session-observed-entry-us-v1"].includes(state.aiSignalLifecycleMode)' in source
    assert 'state.aiSignalLifecycleMode === "same-session-observed-entry-us-v1"' in source
    assert '거래 참여도 0.75배에서 예비 포착하고 이후 새 완료 분봉의 1.0배 조건에서 매수를 확정합니다.' in source
    assert 'return { key: "holding", label: "보유 중", tone: "hold", signalDate' not in source
    assert '"전량 매도 확정 · 전략 버전 통일" : "전량 매도 확정"' in source
    assert "function aiSignalTransitionKey" in source
    assert "function mergeAiSignalItems" not in source
    combine_source = source[source.index("function combineAiSignalPayloads"):source.index("function preliminaryHistoryAiSignalItems")]
    assert "const items = marketItems;" in combine_source
    assert "watchlist_items: watchlistItems" in combine_source
    assert "function isCurrentAiSignalHolding" in source
    assert "function preliminaryHistoryAiSignalItems" in source
    assert "function mergeAiSignalArchiveItems" in source
    assert "function aiSignalStageKey" in source
    assert "function aiSignalMatchesStage" in source
    assert 'return stageName === "all" ? Boolean(homeAiSignalView(item)) : aiSignalStageKey(item) === stageName;' in source
    assert 'items.slice(0, 5).forEach' in source
    assert 'data-ai-signal-stage="all"' in shell
    assert 'data-ai-signal-stage="buy-holding">확정 매수·보유 <span>0</span>' in shell
    assert 'data-ai-signal-stage="recent-sell">매도 확정 <span>0</span>' in shell
    assert 'data-ai-signal-stage="preliminary-buy">매수 후보 <span>0</span>' in shell
    assert 'data-ai-signal-stage="preliminary-sell">매도 대기 <span>0</span>' in shell
    assert 'data-ai-signal-stage="recent-buy"' not in shell
    assert 'data-ai-signal-stage="holding"' not in shell
    assert 'id="ai-signal-sector-filters"' not in shell
    assert 'data-ai-signal-sector=' not in shell
    assert 'id="ai-signal-today"' not in shell
    assert '>오늘 발생한 예비 신호</h2>' not in shell
    assert 'id="ai-signal-today-list"' not in shell
    assert "function renderAiSignalPreliminaryHistory" not in source
    assert 'value: item.preliminary_active ? "조건 유지" : "조건 해제"' in source
    assert 'function writeDashboardHistory' in source
    assert 'setView("ai-signals")' in source
    assert "/quant-signals`" in source
    assert ".slice(0, 5)" in source
    assert 'limit: 50' in source
    assert 'ttlMs: pageEntryTtlMs("market")' in source
    assert 'force: false' in source
    assert 'view: "movers",' in source
    assert 'category: state.rankingCategory,' in source
    assert 'params.set("mode", state.marketRankingMode);' in source
    assert 'market: "movers"' in source
    assert 'watchlist: "portfolio"' in source
    assert 'const initialView = hasStockDetailPath ? "stock" : (LEGACY_VIEW_MAP[requestedView] || "home");' in source
    surge_filter_styles = styles[styles.index('body:not([data-view="stock"]) .home-surge-sector-filters {'):]
    assert "overflow-x: auto;" in surge_filter_styles
    assert "min-height: 44px;" in surge_filter_styles
    assert "scroll-snap-type: x proximity;" in surge_filter_styles
    assert '.home-surge-sector-filters button:focus-visible' in surge_filter_styles


@pytest.mark.qa_gate
def test_us_hybrid_signal_refresh_runs_every_thirty_seconds_during_session():
    source = (Path(__file__).parents[1] / "app/static/dashboard/app.js").read_text()
    refresh_function = source[source.index("function aiSignalSnapshotRefreshAge("):source.index("function aiSignalSnapshotStaleAge(")]
    script = """
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = process.argv[1];
for (const mode of ['same-session-observed-entry-us-v1', 'completed-close-fresh-minute-confirmation-v1']) {
  const context = { state: { aiSignalLifecycleMode: mode }, aiSignalLifecycleIsActive: () => true,
    AI_SIGNAL_ACTIVE_REFRESH_MS: 60000, AI_SIGNAL_CLOSED_REFRESH_MS: 300000 };
  vm.runInNewContext(source, context);
  assert.equal(context.aiSignalSnapshotRefreshAge(), 30000);
  context.aiSignalLifecycleIsActive = () => false;
  assert.equal(context.aiSignalSnapshotRefreshAge(), 300000);
}
"""
    subprocess.run(["node", "-e", script, refresh_function], check=True)


@pytest.mark.qa_gate
def test_domestic_signal_detail_503_hides_old_content_and_explains_hold():
    source = (Path(__file__).parents[1] / "app/static/dashboard/app.js").read_text()
    reset = source[
        source.index("function resetQuantSignals("):source.index("function quantToneClass(")
    ]
    loader = source[
        source.index("async function loadQuantSignals("):
        source.index("function normalizeUsAIAnalysisForDisplay(")
    ]
    script = """
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = process.argv[1];
async function check(status, previousCode, expectedText, detail) {
  const state = {
    currentStock: { code: '005930' }, stockQuantSignals: { code: previousCode },
    stockQuantRequestedCode: previousCode, stockQuantLoading: false,
    stockQuantLoadingCode: '', stockQuantRequestSequence: 0,
  };
  const elements = {
    quantSignalRefresh: { disabled: false, textContent: '' },
    quantSignalStatus: { hidden: true, textContent: '' },
    quantSignalContent: { hidden: false },
  };
  const context = {
    state, elements, document: { querySelector: () => null },
    stockDashboardIsUs: () => false,
    setStockSignalPresentation: () => {},
    liveUrl: (url) => url,
    fetchJsonCached: () => Promise.reject(Object.assign(new Error('fixture'), { status, detail })),
  };
  vm.runInNewContext(source, context);
  await context.loadQuantSignals();
  assert.equal(elements.quantSignalContent.hidden, true);
  assert.equal(elements.quantSignalRefresh.disabled, false);
  assert.match(elements.quantSignalStatus.textContent, expectedText);
  if (status === 503) assert.equal(state.stockQuantSignals, null);
}
(async () => {
  await check(503, '000660', /재검증 중.*새로고침/);
  await check(503, '005930', /재검증 중.*새로고침/);
  await check(503, '005930', /2026-11-06.*체결 자료.*확정 신호/, '2026-11-06 정규장 체결 자료가 검증되지 않아 확정 신호를 표시하지 않습니다.');
  await check(500, '000660', /잠시 후 다시 시도/);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", script, reset + loader], check=True)


@pytest.mark.qa_gate
def test_domestic_signal_detail_503_reads_safe_server_reason():
    source = (Path(__file__).parents[1] / "app/static/dashboard/app.js").read_text()
    fetcher = source[
        source.index("function isUncachedKoreaMarketDataUrl("):
        source.index("function koreaClockParts(")
    ]
    script = """
const vm = require('node:vm');
const assert = require('node:assert/strict');
const context = {
  state: { responseCache: new Map(), pendingRequests: new Map() },
  UI_CACHE_TTL_MS: 1000,
  clonePayload: (value) => value,
  window: { location: { origin: 'https://example.test' }, setTimeout, clearTimeout },
  URL,
  fetch: async () => ({
    ok: false, status: 503, headers: { get: () => null },
    json: async () => ({ detail: '2026-11-06 정규장 체결 자료가 검증되지 않았습니다.' }),
  }),
};
vm.runInNewContext(process.argv[1], context);
context.fetchJsonCached('/stocks/005930/quant-signals', { force: true, ttlMs: 0 })
  .then(() => { throw new Error('expected 503'); })
  .catch((error) => {
    assert.equal(error.status, 503);
    assert.match(error.detail, /2026-11-06/);
  });
"""
    subprocess.run(["node", "-e", script, fetcher], check=True)


@pytest.mark.qa_gate
def test_domestic_signal_gap_shows_only_verified_sessions_and_hides_ready_panel():
    source = (Path(__file__).parents[1] / "app/static/dashboard/app.js").read_text()
    snippet = source[
        source.index("function renderVerifiedRegularSessions("):
        source.index("async function loadQuantSignals(")
    ]
    shell = (Path(__file__).parents[1] / "app/static/dashboard/index.html").read_text()
    assert 'id="quant-verified-sessions" hidden' in shell
    script = """
const vm = require('node:vm');
const assert = require('node:assert/strict');
function element() {
  return { children: [], append(...items) { this.children.push(...items); } };
}
const panel = { hidden: true };
const list = { children: [], replaceChildren() { this.children = []; }, appendChild(item) { this.children.push(item); } };
const status = { hidden: true, textContent: '', classList: { toggle() {} } };
const content = { hidden: false };
const context = {
  state: { stockQuantSignals: { events: [{ side: 'buy' }] }, stockQuantRequestedCode: 'old', stockPriceRows: [], currentDashboard: {} },
  elements: { quantVerifiedSessions: panel, quantVerifiedList: list, quantSignalStatus: status, quantSignalContent: content },
  document: { createElement: element },
  sanitizePendingEntryAiSignal: (value) => value,
  renderStockMiniChart: () => {},
  formatQuantActionDate: (value) => value,
  formatQuantPrice: (value) => `${value}원`,
  formatNumber: (value) => String(value),
};
vm.runInNewContext(process.argv[1], context);
context.renderQuantSignals({ code: '005930', data_state: 'incomplete', excluded_session_date: '2026-11-06', data_message: '11월 6일 기록 보류', verified_sessions: [
  { trade_date: '2026-11-10', close: 100, volume: 20 },
  { trade_date: '2026-11-09', close: 90, volume: 10 },
] });
assert.equal(panel.hidden, false);
assert.equal(content.hidden, true);
assert.equal(context.state.stockQuantSignals.current, undefined);
assert.equal(context.state.stockQuantRequestedCode, '005930');
assert.match(status.textContent, /11월 6일/);
assert.equal(list.children.length, 2);
assert.equal(list.children[0].children[0].textContent, '2026-11-10');
assert.match(list.children[0].children[1].textContent, /종가 100원.*거래량 20/);
context.renderVerifiedRegularSessions({ data_state: 'ready', verified_sessions: [] });
assert.equal(panel.hidden, true);
assert.equal(list.children.length, 0);
"""
    subprocess.run(["node", "-e", script, snippet], check=True)


def test_ai_signal_home_preview_opens_full_list_before_stock_detail():
    client = TestClient(app)
    shell = client.get("/dashboard?view=home").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'class="home-ai-signals-title-link" href="/dashboard?view=ai-signals"' in shell
    assert 'aria-label="AI 시그널 전체 목록 보기"' in shell
    assert 'data-ai-signal-stage="all">전체 <span>0</span>' in shell
    assert 'aiSignalStage: "all"' in source
    assert "aiSignalSector" not in source
    assert 'items.slice(0, 5).forEach((item) => elements.homeAiSignalsList.appendChild(createHomeAiSignalRow(item, { linkToList: true })))' in source
    assert 'classList.remove("show-public-history")' in source
    assert 'row.dataset.aiSignalListLink = "true";' in source
    assert 'row.setAttribute("aria-label", "AI 시그널 전체 목록 보기");' in source
    assert "nextRows.push(...visible.map((item) => createHomeAiSignalRow(item, { detail: true })));" in source
    assert "elements.aiSignalsPageList.replaceChildren(...nextRows);" in source
    assert 'const modeItems = aiSignalItemsForMode(items, state.aiSignalMode);' in source
    assert "renderAiSignalSectorFilters" not in source
    assert "aiSignalMatchesSector" not in source
    assert 'setAiSignalMode("current", { render: false });' in source
    assert '"semiconductor", label: "반도체"' in source
    assert '"consumer", label: "소비재"' in source
    row_source = source[source.index("function createHomeAiSignalRow"):source.index("function renderHomeAiSignals")]
    assert 'status.append(el("strong", "home-ai-signal-state", view.label));' in row_source
    assert "home-ai-signal-target" not in row_source
    assert 'el("span", "home-ai-signal-metrics")' in row_source
    assert 'renderAiSignalMetrics(metrics, item, view)' in row_source
    assert 'el("span", "home-ai-signal-headline")' in row_source
    assert 'el("span", "home-ai-signal-supporting")' in row_source
    assert "home-ai-signal-sector" not in row_source
    assert 'row.setAttribute("aria-label", `${item.name || item.code || "종목"} 상세 분석 보기`);' in source
    assert 'return { key: "recent-buy", label: "예비 매수"' in source
    assert 'label: usModelReplay ? "전략 매도 대기" : "전량 매도 대기"' in source
    assert 'label: usModelReplay ? "전략 매수 확정" : "확정 매수"' in source
    assert 'label: usModelReplay ? "전략 보유" : "확정 매수"' in source
    assert '"전량 매도 확정 · 전략 버전 통일" : "전량 매도 확정"' in source
    assert "function isPreliminaryAiSignal" in source
    signal_view_source = source[source.index("function homeAiSignalView"):source.index("function aiSignalTransitionKey")]
    assert "const preliminary = isPreliminaryAiSignal(item);" in signal_view_source
    assert "current.live_observation === true" in signal_view_source
    assert "item.price_through || current.signal_date" in signal_view_source
    assert 'is_preliminary: preliminary' in source
    assert '장중 예비 ${formatNumber(preliminaryCount)}개' not in source
    assert 'value: "포착 후 완료 1분봉"' in source
    assert "function aiSignalLiveReturnRate" in source
    assert "current.return_basis || {}" in source
    assert "item.live_return_rate" in source
    assert "?? item.display_return_rate" in source
    outcome_source = source[source.index("function aiSignalOutcomeMetrics"):source.index("function aiSignalOutcomeLine")]
    released_source = source[source.index("function aiSignalReleasedMetrics"):source.index("function aiSignalReleasedOutcomeLine")]
    assert outcome_source.index("item.display_return_rate") < outcome_source.index("item.return_rate")
    assert outcome_source.index("current.unrealized_return") < outcome_source.index("item.return_rate")
    assert 'freshnessState === "realtime"' in outcome_source
    assert '"실시간 평가수익률"' in outcome_source
    assert '"확정 수익률"' in outcome_source
    assert 'key: "score"' not in outcome_source
    assert 'capture-score' not in released_source
    assert 'openPosition ? "다음 수익확정가" : "목표가"' in source
    assert '"매매 수익률"' in source
    assert "function applyStockQuantSignalLiveQuote" in source
    assert "payload.display_return_rate = returnRate;" in source
    assert 'replaceQuoteStreamScope("ai-signals"' in source
    assert 'clearQuoteStreamScope("ai-signals")' in source
    assert 'metrics.dataset.field = "ai_signal_metrics"' in source
    assert 'value.dataset.field = "ai_signal_return"' in source
    assert 'function aiSignalDetailMetrics' in source
    assert "elements.aiSignalsMeta" not in source
    assert '종목을 누르면 상세 분석으로 이동합니다.' not in source
    assert 'const aiSignalListLink = event.target.closest("a[data-ai-signal-list-link]");' in source
    assert 'const targetMarketScope = aiSignalListLink.dataset.marketScope;' in source
    assert 'state.marketScope = targetMarketScope;' in source
    assert 'function openAiSignalsPage()' in source
    assert 'setAiSignalStage("all", { render: false });' in source
    tab_styles = styles[styles.index("#ai-signals-view :is(.ai-signal-stage-tabs, .ai-signal-history-filters) {"):]
    assert "display: flex;" in tab_styles
    assert "overflow-x: auto;" in tab_styles
    assert "scroll-snap-type: x proximity;" in tab_styles
    assert "touch-action: pan-x;" in tab_styles
    assert ":is(.ai-signal-stage-tabs, .ai-signal-history-filters) button:focus-visible" in tab_styles
    assert "#ai-signals-view .ai-signal-sector-filters" not in styles
    assert "min-height: 52px;" in tab_styles
    signal_page_styles = styles[styles.index("#ai-signals-view.app-ai-signals {"):]
    assert "align-content: start;" in signal_page_styles.split("}", 1)[0]
    assert '.home-ai-signal-row.is-live-preliminary .home-ai-signal-status strong::before' in styles
    assert 'content: "장중";' in styles
    assert "#ai-signals-view .ai-signals-page-list {\n  width: 100%;\n  padding: 0 20px;" in styles
    assert "#ai-signals-view .ai-signals-commandbar,\n#ai-signals-view .ai-signal-stage-tabs,\n#ai-signals-view .ai-signal-history-filters {\n  width: 100%;" in styles


def test_ai_signal_preliminary_history_is_separated_from_active_signal_tabs():
    client = TestClient(app)
    shell = client.get("/dashboard?view=ai-signals").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'role="tablist" aria-label="AI 시그널 상태" aria-orientation="horizontal"' in shell
    assert 'id="ai-signals-page-list" role="tabpanel" aria-labelledby="ai-signal-stage-all"' in shell
    assert 'role="tablist" aria-label="AI 시그널 보기"' in shell
    assert 'data-ai-signal-mode="current">현재 신호 <span>0</span>' in shell
    assert 'data-ai-signal-mode="history">예비 이력 <span>0</span>' in shell
    assert 'id="ai-signal-history-filters" role="tablist" aria-label="예비 이력 상태" aria-orientation="horizontal" hidden' in shell
    assert 'data-ai-signal-history-side="all">전체 <span>0</span>' in shell
    assert 'data-ai-signal-history-side="buy">매수 후보 <span>0</span>' in shell
    assert 'data-ai-signal-history-side="sell">매도 후보 <span>0</span>' in shell
    for stage, label in (
        ("all", "전체"),
        ("buy-holding", "확정 매수·보유"),
        ("recent-sell", "매도 확정"),
        ("preliminary-buy", "매수 후보"),
        ("preliminary-sell", "매도 대기"),
    ):
        assert 'aria-controls="ai-signals-page-list"' in shell
        assert f'data-ai-signal-stage="{stage}">{label} <span>0</span>' in shell

    assert 'id="ai-signal-today"' not in shell
    assert "장중 알림 이력" not in shell
    assert "오늘 발생한 예비 신호" not in shell
    assert "aiSignalToday" not in source
    assert "renderAiSignalPreliminaryHistory" not in source
    assert ".ai-signal-today" not in styles
    assert "최근 30일 예비 신호 이력을 준비하고 있습니다." in source
    assert "최근 30일 ${sideLabel}예비 신호 이력이 없습니다." in source

    history_adapter = source[
        source.index("function preliminaryHistoryAiSignalItems"):
        source.index("function mergeAiSignalArchiveItems")
    ]
    assert 'status: "preliminary"' in history_adapter
    assert "is_preliminary: true" in history_adapter
    assert "preliminary_active: active" in history_adapter
    assert "position_open: false" in history_adapter
    assert 'item.action === "entry_watch" ? "entry_watch" : "entry_pending"' in history_adapter
    assert 'entry_outcome: item.entry_outcome || null' in history_adapter

    archive_merge = source[
        source.index("function mergeAiSignalArchiveItems"):
        source.index("function aiSignalSortValue")
    ]
    assert "historyItems.forEach((item) => addItem(item));" in archive_merge
    assert "currentItems.forEach((item) => addItem(item, true));" in archive_merge
    assert "const key = aiSignalTransitionKey(item);" in archive_merge
    assert "preliminary_active: existing.preliminary_active" in archive_merge
    load_page = source[
        source.index("async function loadAiSignalsPage"):
        source.index("async function fetchMarketAiSignals")
    ]
    assert "normalizedAiSignalItems(mergeAiSignalArchiveItems(" in load_page
    assert "payload.preliminary_history || []" in load_page
    assert "setAiSignalMode(state.aiSignalMode);" in load_page

    mode_filter = source[
        source.index("function aiSignalItemsForMode"):
        source.index("function aiSignalStageCounts")
    ]
    assert 'modeName === "history"' in mode_filter
    assert "normalized.filter((item) => isReleasedPreliminaryAiSignal(item))" in mode_filter
    assert "currentAiSignalItems(normalized)" in mode_filter
    assert "current: currentAiSignalItems(normalized).length" in mode_filter
    assert "history: normalized.filter((item) => isReleasedPreliminaryAiSignal(item)).length" in mode_filter

    stage_key = source[
        source.index("function aiSignalStageKey"):
        source.index("function aiSignalStageCounts")
    ]
    assert "if (view.preliminary)" in stage_key
    assert 'return view.key === "recent-sell" ? "preliminary-sell" : "preliminary-buy";' in stage_key
    assert 'return view.key === "recent-sell" ? "recent-sell" : "buy-holding";' in stage_key
    assert "function currentAiSignalItems" in stage_key
    assert "const selectedByStock = new Map();" in stage_key
    assert "candidateTimestamp > existingTimestamp" in stage_key
    stage_counts = source[
        source.index("function aiSignalStageCounts"):
        source.index("function aiSignalMatchesStage")
    ]
    for key in ("all", "buy-holding", "recent-sell", "preliminary-buy", "preliminary-sell"):
        assert f'"{key}": 0' in stage_counts or (key == "all" and "all: 0" in stage_counts)
    assert "counts.all += 1;" in stage_counts
    assert "counts[stageKey] += 1;" in stage_counts
    matches = source[
        source.index("function aiSignalMatchesStage"):
        source.index("function aiSignalScrollBehavior")
    ]
    assert 'stageName === "all" ? Boolean(homeAiSignalView(item)) : aiSignalStageKey(item) === stageName' in matches

    stage_setter = source[
        source.index("function setAiSignalStage"):
        source.index("function renderAiSignalsPage")
    ]
    assert '"preliminary-buy", "preliminary-sell"' in stage_setter
    assert 'tab.setAttribute("aria-selected", String(selected));' in stage_setter
    assert "tab.tabIndex = selected ? 0 : -1;" in stage_setter
    assert 'elements.aiSignalsPageList.setAttribute("aria-labelledby", selectedTab.id);' in stage_setter
    assert 'selectedTab.scrollIntoView({ behavior: aiSignalScrollBehavior(), block: "nearest", inline: "center" });' in stage_setter
    assert 'window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"' in source

    render_page = source[
        source.index("function renderAiSignalsPage"):
        source.index("async function loadAiSignalsPage")
    ]
    assert "const modeCounts = aiSignalModeCounts(items);" in render_page
    assert "const modeItems = aiSignalItemsForMode(items, state.aiSignalMode);" in render_page
    assert "const counts = aiSignalStageCounts(modeItems);" in render_page
    assert 'if (state.aiSignalMode === "history")' in render_page
    assert "const historyCounts = aiSignalHistorySideCounts(modeItems);" in render_page
    assert "const visibleHistory = modeItems.filter((item) => aiSignalMatchesHistorySide(item, state.aiSignalHistorySide));" in render_page
    assert "createHomeAiSignalRow(item, { detail: true, released: true })" in render_page
    assert "const completedTradeItems = hasCompletedTradeLedger" in render_page
    assert 'counts["recent-sell"] = completedTradeItems.length;' in render_page
    assert 'state.aiSignalStage === "recent-sell"' in render_page
    assert 'el("strong", "", "최근 30일 매도 확정")' in render_page
    assert '`${formatNumber(visible.length)}건 · 청산일 최신순`' in render_page
    assert "createHomeAiSignalRow(item, { detail: true })" in render_page
    assert '"preliminary-buy": "매수 후보"' in render_page
    assert '"preliminary-sell": "매도 대기"' in render_page
    assert "활성 신호가 없습니다." in render_page

    released_card = source[
        source.index("function aiSignalReleasedMetrics"):
        source.index("function aiSignalOutcomeMetrics")
    ]
    assert 'label: "포착가"' in released_card
    assert 'label: "전환 결과"' in released_card
    assert "AI_SIGNAL_BUY_OUTCOMES[item.entry_outcome]" in released_card
    assert '"확정 매도 미전환"' in released_card
    row_source = source[source.index("function createHomeAiSignalRow"):source.index("function renderHomeAiSignals")]
    assert '${view.preliminary && !released ? " is-preliminary" : ""}' in row_source
    assert '${livePreliminary ? " is-live-preliminary" : ""}' in row_source
    assert '${released ? " is-released" : ""}' in row_source
    assert "AI_SIGNAL_BUY_OUTCOMES[item.entry_outcome]" in row_source
    assert 'el("span", "home-ai-signal-headline")' in row_source
    assert 'el("span", "home-ai-signal-supporting")' in row_source
    assert "home-ai-signal-sector" not in row_source

    event_bindings_start = source.index("function openAiSignalsPage")
    mode_keyboard_start = source.index("for (const tab of elements.aiSignalModeTabs)", event_bindings_start)
    stage_keyboard_start = source.index("for (const tab of elements.aiSignalStageTabs)", event_bindings_start)
    mode_keyboard = source[mode_keyboard_start:stage_keyboard_start]
    assert '["ArrowLeft", "ArrowRight", "Home", "End"]' in mode_keyboard
    assert 'setAiSignalMode(nextTab.dataset.aiSignalMode, { reveal: true });' in mode_keyboard
    assert "nextTab.focus();" in mode_keyboard
    keyboard = source[stage_keyboard_start:]
    assert '["ArrowLeft", "ArrowRight", "Home", "End"]' in keyboard
    assert "event.preventDefault();" in keyboard
    assert 'setAiSignalStage(nextTab.dataset.aiSignalStage, { reveal: true });' in keyboard
    assert "nextTab.focus();" in keyboard
    history_keyboard = source[source.index("for (const tab of elements.aiSignalHistorySideButtons)", event_bindings_start):]
    assert 'setAiSignalHistorySide(nextTab.dataset.aiSignalHistorySide, { reveal: true });' in history_keyboard
    assert "nextTab.focus();" in history_keyboard
    assert "#ai-signals-view .ai-signal-mode-tabs" in styles
    assert "#ai-signals-view .ai-signal-history-filters" in styles
    assert "#ai-signals-view .home-ai-signal-row.is-released" in styles
    assert "#ai-signals-view .home-ai-signal-metric.is-release-result" in styles


def test_ai_signal_sell_cards_keep_confirmed_entry_price_and_stream_live_returns():
    source = TestClient(app).get("/dashboard-app-v170.js").text

    market_adapter = source[
        source.index("function marketAiSignalItems"):
        source.index("function sanitizePendingEntryAiSignal")
    ]
    assert "const entryPrice = pendingEntry" in market_adapter
    assert "entry_price: entryPrice," in market_adapter
    assert "return sanitizePendingEntryAiSignal(mapped);" in market_adapter
    assert "entry_price: item.entry_price ?? (confirmedBuy ? eventPrice : null)," in market_adapter
    assert "entry_price: item.entry_price ?? null," in market_adapter
    assert "holding_context: holdingContext," in market_adapter
    assert "signal_origin: canonicalCurrent?.signal_origin || item.signal_origin || null," in market_adapter
    assert "reconciliation_id: canonicalCurrent?.reconciliation_id || item.reconciliation_id || null," in market_adapter

    transition_key = source[
        source.index("function aiSignalTransitionKey"):
        source.index("function isCurrentAiSignalHolding")
    ]
    assert transition_key.index('(preliminary ? actionSide : "")') < transition_key.index("|| item.side")

    trade_context = source[
        source.index("function aiSignalTradeContext"):
        source.index("function aiSignalPriceLine")
    ]
    entry_context = source[
        source.index("function aiSignalConfirmedEntry"):
        source.index("function aiSignalTradeContext")
    ]
    for field in (
        "item.entry_price",
        "current.entry_price",
        "matchingEvent?.price",
        "transition.price",
    ):
        assert field in entry_context
    assert "transition.entry_price" in trade_context
    assert "latestEvent.entry_price" in trade_context
    assert trade_context.index('(view.preliminary ? actionSide : "")') < trade_context.index("|| item.side")
    assert "return { side, price: confirmedEntry.price };" in trade_context
    assert "current.partial_exit_price" not in trade_context

    price_metric = source[
        source.index("function aiSignalPriceMetric"):
        source.index("function aiSignalDateLine")
    ]
    assert 'const label = trade.side === "sell"' in price_metric
    assert 'trade.reference === "signal" ? "신호 기준가"' in price_metric
    assert "매도가" not in price_metric
    assert "장중 현재가" not in price_metric

    live_update = source[
        source.index("function updateAiSignalLiveQuote"):
        source.index("function closeAiSignalQuoteStreams")
    ]
    live_rows = source[
        source.index("function refreshAiSignalLiveRows"):
        source.index("function updateAiSignalLiveQuote")
    ]
    assert 'state.view === "home"\n    ? elements.homeAiSignalsList' in source
    assert 'state.view === "ai-signals" ? elements.aiSignalsPageList' in source
    assert "state.aiSignalLiveQuotes.set(normalizedCode" in live_update
    assert "state.aiSignalQuoteStatuses.delete(normalizedCode);" in live_update
    assert "item.live_return_rate = returnRate;" not in live_update
    assert "item.current.price =" not in live_update
    assert "item.holding_context || item.current || {}" in source
    assert "aiSignalItemWithLiveOverlay(snapshotItem)" in live_rows
    assert "flashTextUpdate(returnValue, returnMetric.value, returnMetric.numericValue);" in live_rows
    assert 'row.setAttribute("aria-label", aiSignalDetailAriaLabel(item, view));' in live_rows
    assert "priceMetric" not in live_update
    assert "renderAiSignalsPage()" not in live_update

    home_render = source[
        source.index("function renderHomeAiSignals"):
        source.index("function renderPendingHomeAiSignals")
    ]
    assert "commitAiSignalSnapshot(items, payload" in home_render
    assert 'if (state.view === "home") connectAiSignalQuoteStreams(items);' in home_render
    assert home_render.index("createHomeAiSignalRow") < home_render.rindex("connectAiSignalQuoteStreams")
    assert 'if (!["home", "ai-signals"].includes(view)) {\n    closeAiSignalQuoteStreams();\n  }' in source
    visibility = source[source.index('document.addEventListener("visibilitychange"'):]
    assert "closeAiSignalQuoteStreams();" in visibility
    assert 'connectAiSignalQuoteStreams(state.aiSignalItems);' in visibility
    assert 'reason: "visibility"' in visibility

    page_loader = source[
        source.index("async function loadAiSignalsPage"):
        source.index("async function fetchMarketAiSignals")
    ]
    home_loader = source[
        source.index("async function loadHomeAiSignals"):
        source.index("function scheduleAiSignalRevisionReconcile")
    ]
    for loader in (page_loader, home_loader):
        assert "const requestSequence = ++state.aiSignalLoadSequence;" in loader
        assert "requestSequence !== state.aiSignalLoadSequence" in loader
    assert "commitAiSignalSnapshot(items, payload" in page_loader
    assert "renderHomeAiSignals(payload, { expectedRevision: options.expectedRevision })" in home_loader


def test_dashboard_restores_the_visible_view_on_browser_history_navigation():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text

    assert 'window.addEventListener("popstate"' in source
    assert "syncViewFromLocation" in source


def test_ai_signal_live_trust_status_revision_and_visible_subscription_contract():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text
    shell = client.get("/dashboard").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="ai-signals-live-status"' in shell
    assert (
        'data-state="checking" data-mixed="false" role="status" '
        'aria-live="polite" aria-atomic="false"'
    ) in shell
    assert shell.index('id="ai-signal-stage-tabs"') < shell.index(
        'id="ai-signals-live-status"'
    ) < shell.index('id="ai-signals-page-list"')
    for label in ("실시간", "약 10초 지연", "오프라인", "장 마감", "상태 확인 중"):
        assert f'"{label}"' in source

    revision_handler = source[
        source.index("function handleAiSignalRevisionFrame"):
        source.index("async function reconcileAiSignals")
    ]
    assert "aiSignalRevisionFromPayload(payload)" in revision_handler
    assert "revision === state.aiSignalRevision" in revision_handler
    assert "state.aiSignalLoadSequence += 1;" in revision_handler
    assert "expectedRevision: revision > 0 ? revision : null" in revision_handler
    assert 'reason: payload.initial === true ? "signal_revision_initial" : "signal_revision"' in revision_handler
    assert 'payload.type === "signal_revision"' in source

    commit = source[
        source.index("function commitAiSignalSnapshot"):
        source.index("function aiSignalQuoteUsesActiveSession")
    ]
    assert "Object.freeze" in commit
    assert "state.aiSignalLiveQuotes.delete(code)" in commit
    assert "state.aiSignalQuoteStatuses.delete(code)" in commit
    assert "responseRevision === null || responseRevision === 0" in commit
    assert source.count("state.aiSignalItems =") == 2  # canonical commit plus identity reset

    subscription = source[
        source.index("function connectAiSignalQuoteStreams"):
        source.index("function normalizedAiSignalItems")
    ]
    assert "visibleAiSignalSnapshotItems()" in subscription
    assert 'priority: quoteStreamScopePriority("ai-signals") - index' in subscription
    assert "onStatus: (payload) => updateAiSignalQuoteStatus(code, payload)" in subscription
    assert "rejected_codes" in source
    assert "quoteStreamOverflowCodes" in source

    assert '[data-field="ai_signal_freshness"]' in source
    assert "function aiSignalFreshnessSummary" in source
    assert "function syncAiSignalFreshnessBadgeVisibility" in source
    assert 'badge.hidden = hideAll || ["realtime", "confirmed"].includes(stateName);' in source
    assert 'elements.aiSignalsLiveStatus.hidden = !showStatus;' in source
    assert (
        'body[data-view="ai-signals"] #ai-signals-view.app-ai-signals > '
        ".ai-signals-live-status"
    ) in styles
    assert "background-color: transparent !important;" in styles
    assert "data.returnKind" not in source
    assert "returnValue.dataset.returnKind" in source
    assert "returnValue.dataset.freshnessState" in source
    for contract in (
        ".ai-signals-live-status",
        ".ai-signals-live-status[hidden]",
        ".home-ai-signal-freshness",
        ".home-ai-signal-freshness[hidden]",
        '@media (prefers-reduced-motion: reduce)',
        '@media (forced-colors: active)',
    ):
        assert contract in styles


def test_dashboard_internal_navigation_does_not_render_the_logo_splash():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text

    assert 'id="app-splash"' not in shell
    assert "showAppSplash" not in source
    assert "APP_SPLASH_DURATION_MS" not in source
    assert "a, button, [role='button'], [role='link']" in source


def test_dashboard_uses_one_data_basis_date_format_across_views():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text

    assert 'function formatDataBasis(value, fallback = "기준 정보 확인 중")' in source
    assert 'return `${dateMatch[1]}${dateMatch[2] ? ` ${dateMatch[2]}` : ""} 기준`;' in source
    assert "setText(elements.stockHomeTodayDate, formatDataBasis(summaryDate));" in source
    assert "formatDataBasis(payload.as_of)" in source
    assert "formatDataBasis(model.dataAsOf || model.asOf)" in source
    assert "기준 시간 :" not in source
    assert "기준 시각 확인 중" not in shell
    assert "최근 장 마감 기준" not in shell


def test_watchlist_news_deduplicates_matching_headlines():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text

    assert "const seenTitles = new Set();" in source
    assert "seenTitles.has(normalizedTitle)" in source


def test_trend_watchlist_mobile_layout_stays_inside_viewport():
    client = TestClient(app)
    styles = client.get("/assets/dashboard/styles.css").text

    assert "width: calc(100vw - 28px);" in styles
    assert "width: calc(100vw - 24px);" in styles
    assert "contain: inline-size;" in styles
    assert ".trend-watch-news-item > span" in styles
    assert "overflow-wrap: anywhere !important;" in styles


def test_mobile_stock_evidence_sections_share_one_alignment():
    client = TestClient(app)
    styles = client.get("/assets/dashboard/styles.css").text

    assert "#stock-view #stock-evidence-section > .evidence-core-grid" in styles
    assert "padding-inline: 0 !important;" in styles


def test_push_settings_include_device_test_action():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="push-notification-sheet-test-button"' in shell
    assert 'class="push-notification-sheet-handle"' in shell
    assert 'id="push-notification-sheet-body"' in shell
    assert 'aria-describedby="push-notification-sheet-subtitle push-notification-sheet-status"' in shell
    assert "/push/subscriptions/${encodeURIComponent(state.watchlistId)}/test" in source
    assert 'PUSH_NOTIFICATION_EXAMPLE_TEXT = "알림 예시\\n✅ [매수 확정] SK하이닉스\\n초기 위험선과 1차 수익확정 기준을 확인하세요."' in source
    assert "Safari의 공유 버튼 → 홈 화면에 추가 → 비밀노트 앱에서 알림 받기" not in source
    assert 'label = "홈 화면 추가 방법 보기";' in source
    assert "saveButton.textContent = label;" in source
    assert '"홈 화면 추가 방법 보기"' in source
    assert "function handlePushNotificationPrimaryAction()" in source
    assert "function trapPushNotificationSheetFocus(event)" in source
    assert "grid-template-rows: auto auto minmax(0, 1fr) auto;" in styles
    assert "border-radius: 28px 28px 0 0 !important;" in styles
    assert "overflow-y: auto;" in styles


def test_push_settings_show_unsubscribed_alerts_as_off_until_permission():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text

    assert 'id="push-notification-sheet-status" role="status" aria-live="polite" hidden' in shell
    for contract in (
        'const requiredOptions = options.filter((option) => option.required);',
        'const optionalOptions = options.filter((option) => !option.required);',
        'el("section", "push-notification-core")',
        'el("span", "push-notification-core-kicker", "기본 알림")',
        'const coreStateLabel = coreEnabled ? "켜짐" : "현재 꺼짐";',
        'coreState.dataset.enabled = String(coreEnabled);',
        'el("section", "push-notification-optional")',
        'el("strong", "", "추가 알림")',
        'summary.textContent = `${selectedCount}/${optionalInputs.length} 선택`;',
        'input.hidden = true;',
        'elements.pushNotificationSheetStatus.hidden = !text;',
        'market_session: "장 시작·마감 5분 전"',
        'recommendation_update: "상위 10 진입·매매 단계 변경"',
    ):
        assert contract in source
    assert 'pushNotificationConditions: PUSH_NOTIFICATION_FALLBACK_OPTIONS\n    .filter((item) => item.required)' in source
    assert '"현재 알림은 꺼져 있어요.' in source
    assert '알림 권한 허용하기' in source
    assert 'data-enabled="false"' in client.get("/assets/dashboard/styles.css").text
    assert '"항상 받기"' not in source
    assert '"항상 켜짐"' not in source
    assert 'el("label", "push-notification-condition")' in source


def test_home_install_sheet_stays_above_navigation_and_scrolls_on_short_iphones():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text
    install_styles = styles[
        styles.index("/* Home install guide 6.1"):
        styles.index("/* Alert settings 6.0")
    ]

    assert 'id="install-sheet" aria-hidden="true" hidden' in shell
    assert 'aria-describedby="install-sheet-subtitle"' in shell
    assert 'class="install-sheet-card"' in shell
    assert 'tabindex="-1"' in shell
    assert 'installSheetCard: document.querySelector(".install-sheet-card")' in source
    assert "function trapInstallSheetFocus(event)" in source
    assert 'elements.installSheet.setAttribute("aria-hidden", "false");' in source
    assert 'document.body.classList.add("modal-open");' in source
    assert "z-index: 910;" in install_styles
    assert "max-height: calc(100dvh" in install_styles
    assert "grid-template-rows: auto minmax(0, 1fr);" in install_styles
    assert "overflow-y: auto;" in install_styles
    assert "safe-area-inset-bottom" in install_styles


def test_push_state_refresh_does_not_reactivate_subscriptions():
    client = TestClient(app)
    source = client.get("/assets/dashboard/app.js").text

    refresh = source[
        source.index("async function refreshPushNotificationState()"):
        source.index("async function savePushNotificationSettings(options = {})")
    ]
    assert "savePushSubscription(" not in refresh
    assert "ensureCurrentPushSubscription(" not in refresh
    assert "state.pushNotificationEnabled = status?.enabled === true;" in refresh
    assert "if (!isCurrent())" in refresh
    assert "Boolean(status?.enabled ?? true)" not in source
    assert "ensureCurrentPushSubscription(config, { requestPermission: true })" in source


def test_push_entry_prompt_is_limited_to_one_impression_per_monday_week():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="push-notification-sheet-subtitle"' in shell
    assert 'id="push-notification-sheet-snooze-button"' in shell
    assert "이번 주 보지 않기" in shell
    assert '? "알림을 켜시겠어요?"' in source
    assert '"현재는 꺼져 있어요. 받을 소식을 확인한 뒤 권한을 허용해주세요."' in source
    assert "${PUSH_NOTIFICATION_EXAMPLE_TEXT}" in source
    assert '["morning_briefing", 0]' in source
    assert '["ai_signal", 1]' in source
    assert 'const PUSH_ENTRY_PROMPT_WEEK_PREFIX = "analyst.pushEntryPromptWeek.v1";' in source
    assert "function localMondayWeekKey(" in source
    assert "function pushEntryPromptShownThisWeek(" in source
    assert "function recordPushEntryPromptShown(" in source
    assert "async function maybeShowPushNotificationEntryPrompt()" in source
    assert "const canPrompt = needsIOSHomeInstall || (" in source
    assert 'showPushNotificationSheet({ mode: "entry", recordWeeklyPrompt: true });' in source
    assert "function dismissPushNotificationEntryPromptForWeek()" in source
    assert 'if (!state.pushNotificationEnabled && pushEntryPromptShownThisWeek()) {' in source
    assert '#push-notification-sheet:is([data-mode="entry"], [data-mode="recommendation-entry"]) .push-notification-sheet-actions' in styles
    assert '.push-notification-sheet-snooze:not([hidden])' in styles


def test_service_update_has_priority_over_push_prompt_until_next_home_entry():
    source = TestClient(app).get("/assets/dashboard/app.js").text

    assert "function serviceUpdateBlocksPushNotificationPrompt()" in source
    assert "window.secretNoteServiceUpdateGate?.blocksNotificationPrompt?.() === true" in source
    assert 'window.addEventListener("secret-note:service-update-priority"' in source
    assert 'window.addEventListener("secret-note:service-update-home-reentry"' in source
    assert "state.pushNotificationEntryPromptChecked = false" in source
    assert 'if (view === "home" && previousView && previousView !== "home")' in source


def test_recommendation_push_entry_prompt_reaches_all_customers_with_state_specific_actions():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/assets/dashboard/app.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    for expected in (
        'id="push-recommendation-guide"',
        'class="push-recommendation-feature"',
        "추천 업데이트",
        "상위 10 신규 진입과 매매 단계 변경만 알려드려요.",
        "추천 후보와 AI 매매 신호는 별도로 판단합니다.",
    ):
        assert expected in shell
    for expected in (
        'const RECOMMENDATION_PUSH_PROMPT_DECISION_PREFIX = "analyst.recommendationPushPromptDecision.v1";',
        'const isRecommendationEntryPrompt = nextMode === "recommendation-entry";',
        '"추천 업데이트 알림"',
        'const isExistingPushCustomer = isRecommendationEntryPrompt && state.pushNotificationEnabled;',
        '"기존 설정은 유지하고 추천 업데이트만 추가해요."',
        '"확인했어요"',
        '"추천 알림 권한 허용하기"',
        '"다시 보지 않기"',
        "function recommendationPushPromptHandled()",
        "function recommendationPushNotificationEnabled()",
        "function confirmRecommendationPushAnnouncement()",
        'recordRecommendationPushPromptDecision("dismissed");',
        'recordRecommendationPushPromptDecision("confirmed");',
        'recordRecommendationPushPromptDecision(wasPushNotificationEnabled ? "confirmed" : "enabled");',
        'state.pushNotificationConditions.includes("recommendation_update")',
        'if (!recommendationPushPromptHandled()) {',
        'mode: "recommendation-entry",',
        'recordWeeklyPrompt: !state.pushNotificationEnabled,',
        'if (!state.pushNotificationEnabled && pushEntryPromptShownThisWeek()) {',
        'if (!canPrompt || state.pushNotificationEnabled) {',
        'if (isRecommendationEntryPrompt && recommendationPushNotificationEnabled()) {',
        'return normalizePushNotificationConditions([...existingConditions, "recommendation_update"]);',
        "savePushNotificationSettings({ conditions });",
        'addEventListener("click", dismissPushNotificationEntryPrompt)',
    ):
        assert expected in source
    assert '#push-notification-sheet .push-recommendation-guide[hidden]' in styles
    assert '[data-mode="recommendation-entry"]' in styles
    announcement_check = source.index('if (!recommendationPushPromptHandled()) {')
    capability_check = source.index('if (!canPrompt || state.pushNotificationEnabled')
    assert announcement_check < capability_check


def test_meta_endpoints():
    client = TestClient(app)

    cadence = client.get("/meta/insight-cadence")
    assert cadence.status_code == 200
    cadence_body = cadence.json()
    assert cadence_body["thread_id"] == "019ed577-3961-7f30-b9da-05112758804a"
    assert cadence_body["intraday_loops"]
    assert cadence_body["review_cycles"]

    sources = client.get("/meta/research-sources")
    assert sources.status_code == 200
    source_body = sources.json()
    assert any(item["key"] == "naver_finance" for item in source_body)
    assert any(item["is_active_collector"] for item in source_body)

    integrations = client.get("/meta/integrations")
    assert integrations.status_code == 200
    integration_body = integrations.json()
    assert all(item["key"] != "toss_securities" for item in integration_body)


def test_toss_status_endpoint():
    client = TestClient(app)
    response = client.get("/toss/status")
    assert response.status_code == 404


def test_company_briefs_endpoint():
    client = TestClient(app)
    response = client.get("/company-briefs?limit=5")
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_quant_signal_return_labels_separate_open_position_from_one_year_strategy():
    client = TestClient(app)
    mobile = client.get("/assets/dashboard/app.js").text
    desktop = client.get("/assets/desktop/app.js").text

    current_status = mobile[
        mobile.index("function quantCurrentStatusView"):
        mobile.index("function renderQuantSignalChart")
    ]
    strategy_result = mobile[
        mobile.index("function renderQuantSignals"):
        mobile.index("function renderAIAnalysis")
    ]

    assert '"평가수익률"' in current_status
    assert '"현재 수익률"' not in current_status
    assert 'performancePeriodLabel, formatPercent(performance.strategy_return)' in strategy_result
    assert '["최대 낙폭", formatPercent(performance.max_drawdown)' in strategy_result
    assert '["연환산 변동성", formatPercent(performance.annualized_volatility)' in strategy_result
    assert '"종합 신호"' not in current_status
    assert 'current.score' not in current_status
    assert 'rows: [["현재가", currentPrice, "neutral"]]' in current_status
    assert '"계좌 참고비중"' not in current_status
    assert '"1회 손실예산"' not in current_status
    assert '"매수 후 수익률(%)"' in desktop
    assert '"1년 모의 누적수익률(%)"' in desktop
    assert '"계좌 참고비중"' not in desktop
    assert '"연환산 변동성(%)"' in desktop
    assert '"평균 전략 보유비중(%)"' in desktop


def test_all_web_entrypoints_disable_pinch_zoom():
    client = TestClient(app)

    for path in ("/dashboard", "/insight", "/nasdaq", "/portfolio", "/concepts"):
        response = client.get(path)
        assert response.status_code == 200
        assert 'maximum-scale=1, user-scalable=no, viewport-fit=cover' in response.text
        assert '/assets/zoom-lock.js?v=20260728z1' in response.text

    zoom_lock = client.get("/assets/zoom-lock.js")
    assert zoom_lock.status_code == 200
    assert "event.touches.length > 1" in zoom_lock.text
    assert '"gesturestart", "gesturechange", "gestureend"' in zoom_lock.text


def test_market_rankings_color_only_the_change_rate_by_direction():
    client = TestClient(app)
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    render_start = source.index("function renderRankingMetricBlock")
    render_end = source.index("function rankingMetricLabel", render_start)
    render_source = source[render_start:render_end]

    assert "const changeText = formatPercent(item.change_rate);" in render_source
    assert 'const change = el("span", "ranking-metric-change", changeText);' in render_source
    assert "setTone(change, item.change_rate);" in render_source
    assert "secondary.append(change" in render_source

    for contract in (
        ".ranking-metric-change.positive",
        "color: var(--app-v3-red, #e03131)",
        ".ranking-metric-change.negative",
        "color: var(--app-v3-blue, #3478df)",
        ".ranking-metric-change.muted",
    ):
        assert contract in styles

    hierarchy = styles[styles.index("/* TOP 50 6.5: keep ranking context") :]
    for contract in (
        ".market-ranking-hero h2",
        "order: 1;",
        ".market-ranking-hero p",
        "order: 2;",
        ".market-ranking-hero time",
        "order: 3;",
    ):
        assert contract in hierarchy


def test_ai_signal_performance_overview_contract_is_responsive_and_uses_30_day_source():
    client = TestClient(app)
    shell = client.get("/dashboard").text
    source = client.get("/dashboard-app-v170.js").text
    styles = client.get("/assets/dashboard/styles.css").text

    assert 'id="ai-signal-performance"' in shell
    assert 'id="ai-signal-performance-title">최근 시그널 평균 수익률<' in shell
    assert '<details class="ai-signal-performance" id="ai-signal-performance"' in shell
    assert '<summary class="ai-signal-performance-header">' in shell
    assert shell.index('id="ai-signals-page-list"') < shell.index('id="ai-signal-performance"') < shell.index('id="market-view"')
    assert 'id="ai-signal-performance" aria-labelledby="ai-signal-performance-title" hidden>' in shell
    assert 'view === "ai-signals" && previousView !== view && elements.aiSignalPerformance' in source
    assert 'elements.aiSignalPerformance.open = false;' in source
    assert "const AI_SIGNAL_PERFORMANCE_DAYS = 30;" in source
    page_loader = source[
        source.index("async function loadAiSignalsPage"):
        source.index("async function fetchMarketAiSignals")
    ]
    assert "recentDays: AI_SIGNAL_PERFORMANCE_DAYS" in page_loader
    assert "renderAiSignalPerformance();" in source
    assert 'windows["7d"]' in source
    assert 'windows["15d"]' in source
    assert 'windows["30d"]' in source
    assert 'statusLabel: empty\n      ? "표본 없음"' in source
    assert 'const visibleAverage = windowState.empty || basisIncomplete ? null : average;' in source
    assert 'visibleAverage === null ? "-" : formatPercent(visibleAverage)' in source
    assert 'sameSample ? "same-sample"' in source
    assert '"추가 완료 거래 없음"' in source
    assert 'formatMarketNewsDate({ published_at: summary.as_of, market_scope: "us" })' in source
    assert "완료된 매도 시그널이 없어 아직 수익률 표본이 없습니다." in source
    assert "function aiSignalCompletedTradeItems" in source
    assert "Array.isArray(summary?.completed_trade_items)" in source
    assert 'item.display_return_kind === "closed_trade"' in source
    assert "최근 30일 전량 매도 확정 거래가 없습니다." in source
    assert "청산일 최신순" in source
    assert "매도 ${soldOn}" in source
    assert '(effectiveScope === "us" ? usPayload : krPayload)?.performance_summary' in source
    assert 'summary.return_basis === "completed_trade_gross_price_return"' in source
    assert 'summary.cost_basis === "gross_before_costs_tax_fx"' in source
    assert 'summary.aggregation_basis === "one_share_gross_cash_return"' in source
    assert '최근 ${marketLabel} 시그널 1주 기준 수익률' in source
    assert 'summary.display_aggregation_basis === "one_share_gross_cash_return"' in source
    assert 'windowSummary.one_share_return' in source
    assert '총 매도금액 − 총 매수금액' in source
    assert '1주 기준 확인 ${formatNumber(verifiedCount)}/${formatNumber(completed)}건' in source
    assert '완료된 매도는 있지만 매수가·매도가 확인이 부족해 1주 기준 수익률을 표시할 수 없습니다.' in source
    assert "미국 모델의 비용·세금·환율 반영 전 성과" in source
    assert 'if (!summary || (isUsHubContext' not in source
    assert 'windows["90d"]' not in source[source.index("function renderAiSignalPerformance"):source.index("function renderAiSignalsPage")]
    assert "실제 주문 수익이 아닌 거래비용 반영 모델 체결 성과" in source
    assert "isRecentAiSignal(item)" in source[source.index("function renderAiSignalsPage"):]
    assert "#ai-signals-view .ai-signal-performance-row {" in styles
    assert "#ai-signals-view .ai-signal-performance[open] .ai-signal-performance-header::after" in styles
    assert "font-variant-numeric: tabular-nums;" in styles
    assert "@media (max-width: 420px)" in styles
    assert "grid-template-columns: minmax(0, 1fr);" in styles
    assert "#ai-signals-view .ai-signal-completed-list-header {" in styles


def test_kr_entry_pending_copy_waits_for_next_session_intraday_breakout():
    source = TestClient(app).get("/assets/dashboard/app.js").text

    assert "종가 조건이 확정돼 다음 정규장 장중 돌파를 기다립니다." in source
    assert "종가 조건이 확정돼 다음 시가 체결을 기다립니다." not in source
