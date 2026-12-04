from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest
import httpx
from bs4 import BeautifulSoup
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def fixed_qa_service_scope(monkeypatch):
    # Operational workflow flags must not disable the fixture's US assertions.
    # Tests of the disabled service explicitly override this default to false.
    monkeypatch.setenv("QA_US_SERVICE_ENABLED", "true")


def test_forward_cohort_qa_accepts_only_version_matched_dates():
    from app.qa.runner import _forward_cohort_dates, QaFailure
    legacy = {"cohort_market_cap_date":"2026-09-02", "period_start":"2026-09-04", "period_end":"2026-10-12"}
    forward = {"price_basis_version":"krx-regular-forward-v1", "cohort_market_cap_date":"2026-10-13",
               "period_start":"2026-10-13", "period_end":"2026-10-13"}
    assert _forward_cohort_dates(legacy) == date(2026,9,2)
    assert _forward_cohort_dates(forward) == date(2026,10,13)
    for invalid in (
        {**legacy, "price_basis_version":"krx-regular-forward-v1"},
        {**forward, "price_basis_version":None},
        {**forward, "price_basis_version":"unknown"},
        {**forward, "cohort_market_cap_date":"2026-10-14"},
        {**forward, "period_start":"2026-10-12"},
        {**forward, "period_end":None},
    ):
        with pytest.raises(QaFailure):
            _forward_cohort_dates(invalid)

from app.cli import app
from app.qa.catalog import load_qa_catalog, render_qa_catalog_markdown
from app.qa.e2e import (
    E2E_CASE_IDS,
    US_HOME_COUNTRY_TOGGLE_SELECTOR,
    _chart_study_payload_with_recent_pattern,
    _http_response_error,
    _navigate_page,
    _page_url,
    _stock_contract,
    _us_completed_signal_quote_state_ready,
    _us_signal_quote_state_ready,
    _us_observed_path,
    _us_product_shell_text,
    _wait_for_ai_signal_list_ready,
)
from app.qa.runner import (
    PYTEST_QA_CASE_TESTS,
    QaFailure,
    ResultCollector,
    _completed_kis_minute_chart_evidence,
    _duplicate_market_signal_keys,
    _public_websocket_check,
    _probe_mobile_external_url,
    _resolve_public_quote_stream_url,
    _validate_public_quote_frame,
    _validate_quote_status_frame,
    _validate_signal_revision_frame,
    redact,
    run_data_signal_qa,
)
from app.services.market_calendar import KST, is_korea_regular_market_session


@pytest.mark.qa_gate
def test_us_live_runtime_contract_requires_current_intraday_execution_model() -> None:
    from app.qa.runner import _valid_us_runtime_contract

    feed = {
        "strategy_version": "position-lifecycle-us-v3-hybrid1",
        "rollout_mode": "hybrid_forward",
        "execution_enabled": False,
        "signal_execution_enabled": True,
        "execution_model": "same-session-observed-entry-us-v1",
        "lifecycle_replay_version": "same-session-observed-entry-us-v1",
        "daily_setup_ready": True,
        "collector_fresh": True,
    }
    version = "position-lifecycle-us-v3-hybrid1"
    assert _valid_us_runtime_contract(feed, version)
    assert not _valid_us_runtime_contract({**feed, "execution_model": "completed-close-fresh-minute-confirmation-v1"}, version)
    assert not _valid_us_runtime_contract({**feed, "lifecycle_replay_version": "completed-close-fresh-minute-confirmation-v1"}, version)
    assert not _valid_us_runtime_contract({**feed, "collector_fresh": False}, version)


@pytest.mark.qa_gate
def test_market_feed_duplicate_check_distinguishes_partial_and_final_sell() -> None:
    partial = {
        "code": "066570",
        "signal_date": "2026-10-06",
        "status": "confirmed",
        "side": "sell",
        "event_side": "partial_sell",
        "profit_stage": 1,
        "action": None,
    }
    final = {**partial, "event_side": "sell", "profit_stage": 2}
    second_partial = {**partial, "profit_stage": 2}

    assert _duplicate_market_signal_keys([partial, final, second_partial]) == []
    assert _duplicate_market_signal_keys([partial, final, dict(partial)]) == [
        ("066570", "2026-10-06", "confirmed", "partial_sell", 1, None)
    ]


@pytest.mark.qa_gate
def test_us_product_copy_check_ignores_only_user_written_community_posts() -> None:
    community = "감좋은코스닥기린 · 12분 전\n코스닥이 아니라 마이크론 얘기"
    shell = f"미국 TOP 50\n핫한 커뮤니티\n{community}\n커뮤니티 더 보기"
    assert "코스닥" not in _us_product_shell_text(shell, community)
    assert "코스닥" in _us_product_shell_text(
        f"코스닥 시장 선택\n{shell}", community
    )
    assert "코스닥" in _us_product_shell_text(shell, "다른 게시물")


@pytest.mark.qa_gate
def test_us_completed_signal_quote_state_accepts_reference_and_closed_rows() -> None:
    assert _us_completed_signal_quote_state_ready(
        {
            "holdingCount": 2,
            "summary": "최근 미국장 종가 1 · 장 마감 1",
            "rows": [
                {
                    "code": "MU",
                    "text": "전략 기준가 $1,044.99 보유 평가수익률 -1.53%",
                    "value": "-1.53%",
                    "freshness": "reference",
                },
                {
                    "code": "AAPL",
                    "text": "전략 기준가 $331.70 보유 평가수익률 +1.49%",
                    "value": "+1.49%",
                    "freshness": "closed",
                },
            ],
        }
    )
    assert _us_completed_signal_quote_state_ready(
        {
            "holdingCount": 1,
            "summary": "장 마감 · 보유 1개",
            "rows": [
                {
                    "code": "MU",
                    "text": "전략 기준가 $1,044.99 보유 평가수익률 -1.53%",
                    "value": "-1.53%",
                    "freshness": "closed",
                }
            ],
        }
    )


@pytest.mark.qa_gate
def test_us_completed_signal_quote_state_rejects_missing_or_live_basis() -> None:
    assert not _us_completed_signal_quote_state_ready(
        {
            "holdingCount": 1,
            "summary": "장 마감 · 보유 1개",
            "rows": [
                {
                    "code": "MU",
                    "text": "전략 기준가 확인 중 현재가 확인 중",
                    "value": "",
                    "freshness": "closed",
                }
            ],
        }
    )


@pytest.mark.qa_gate
@pytest.mark.parametrize("session", ["premarket", "regular", "afterhours"])
def test_us_recent_signal_quote_requires_verified_active_source(session: str) -> None:
    row = {"code": "AAPL", "text": "보유 평가수익률 +1.90%", "value": "+1.90%",
           "freshness": "recent", "source": "yahoo_quote_batch", "isLive": True,
           "marketSession": session, "ageMs": 1000}
    assert _us_signal_quote_state_ready({"holdingCount": 1, "summary": "최근 시세 1", "rows": [row]})
    for bad in ({"ageMs": None}, {"ageMs": 1800001}, {"ageMs": -5001},
                {"ageMs": float("nan")}, {"source": "stored_daily_price"},
                {"isLive": False}, {"marketSession": "closed"},
                {"value": ""}, {"value": "NaN%"}, {"freshness": "realtime"}):
        assert not _us_signal_quote_state_ready({"holdingCount": 1, "summary": "최근 시세 1", "rows": [{**row, **bad}]})


@pytest.mark.qa_gate
def test_us_signal_quotes_allow_explicit_mixed_recent_and_completed_prices() -> None:
    state = {"holdingCount": 2, "summary": "최근 시세 1 · 장 마감 1", "rows": [
        {"value": "+1.90%", "freshness": "recent", "source": "yahoo_quote_batch",
         "isLive": True, "marketSession": "premarket", "ageMs": 1000},
        {"value": "-1.53%", "freshness": "closed"},
    ]}
    assert _us_signal_quote_state_ready(state)
    assert not _us_signal_quote_state_ready({**state, "summary": "모두 실시간"})


@pytest.mark.qa_gate
def test_community_notification_e2e_routes_the_async_history_response() -> None:
    source = Path("app/qa/e2e.py").read_text()
    case = source.split("def community_popular_notification_case(", 1)[1].split("retry_pattern =", 1)[0]
    assert 'page.route(history_pattern' in case
    assert case.index('page.route(history_pattern') < case.index("setView('notifications')")
    assert 'state.pushNotificationHistoryBusy === false' in case


def test_community_retry_e2e_settles_the_failed_request_before_click():
    source = Path("app/qa/e2e.py").read_text().split("def community_popular_notification_case(", 1)[1]
    assert source.index("page.route(retry_pattern") < source.index("row.click()")
    assert source.index("state.stockCommunityPopularLoading === false") < source.index("retry.click()")
    assert source.index("page.unroute(retry_pattern)") < source.index("retry.click()")


@pytest.mark.qa_gate
def test_us_completed_signal_quote_state_rejects_realtime_basis() -> None:
    assert not _us_completed_signal_quote_state_ready(
        {
            "holdingCount": 1,
            "summary": "보유 1개 모두 실시간",
            "rows": [
                {
                    "code": "MU",
                    "text": "전략 기준가 $1,044.99 실시간 평가수익률 -1.20%",
                    "value": "-1.20%",
                    "freshness": "realtime",
                }
            ],
        }
    )


@pytest.mark.qa_gate
def test_us_country_toggle_check_ignores_community_market_scope_metadata() -> None:
    section_only = BeautifulSoup(
        '<section class="staging-hot-community" data-hot-community-market="us"></section>',
        "html.parser",
    )
    assert section_only.select_one(US_HOME_COUNTRY_TOGGLE_SELECTOR) is None
    with_toggle = BeautifulSoup(
        '<section data-hot-community-market="us">'
        '<div class="staging-hot-community-market-toggle"></div></section>',
        "html.parser",
    )
    assert with_toggle.select_one(US_HOME_COUNTRY_TOGGLE_SELECTOR) is not None


@pytest.mark.qa_gate
def test_completed_kis_minute_chart_contract_requires_dated_open_and_close() -> None:
    completed = date(2026, 10, 7)
    rows = [
        {
            "trade_date": "20261007",
            "trade_time": minute,
            "open": 100,
            "high": 101,
            "low": 99,
            "price": 100,
        }
        for minute in ("090000", "090100", "153000")
    ]
    assert _completed_kis_minute_chart_evidence(rows, completed) == {
        "historical_date": "2026-10-07",
        "historical_points": 3,
    }
    for invalid in (
        [],
        rows[:-1],
        [rows[0], rows[0], rows[-1]],
        [rows[-1], *rows[:-1]],
        [{**rows[0], "trade_date": "20261006"}, *rows[1:]],
        [{**rows[0], "high": 0}, *rows[1:]],
    ):
        with pytest.raises(QaFailure):
            _completed_kis_minute_chart_evidence(invalid, completed)


@pytest.mark.qa_gate
def test_mobile_external_probe_retries_transient_timeout_once(monkeypatch) -> None:
    class FakeResponse:
        url = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261007000001"
        status_code = 200
        headers = {"content-type": "text/html"}

    class FakeStream:
        def __enter__(self):
            return FakeResponse()

        def __exit__(self, *args: object) -> None:
            return None

    class FakeClient:
        calls = 0

        def __init__(self, *args: object, **kwargs: object):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def stream(self, *_args: object, **_kwargs: object):
            type(self).calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("fixture timeout")
            return FakeStream()

    monkeypatch.setattr("app.qa.runner.httpx.Client", FakeClient)

    evidence = _probe_mobile_external_url(
        "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261007000001",
        timeout=1,
    )

    assert evidence["http_status"] == 200
    assert evidence["attempts"] == 2


def _write_pytest_junit(
    path: Path,
    testcase_ids: list[str],
    *,
    statuses: dict[str, str] | None = None,
) -> None:
    statuses = statuses or {}
    counts = {
        "failure": sum(statuses.get(item) == "failure" for item in testcase_ids),
        "error": sum(statuses.get(item) == "error" for item in testcase_ids),
        "skip": sum(statuses.get(item) == "skip" for item in testcase_ids),
    }
    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(
        root,
        "testsuite",
        {
            "tests": str(len(testcase_ids)),
            "failures": str(counts["failure"]),
            "errors": str(counts["error"]),
            "skipped": str(counts["skip"]),
        },
    )
    for testcase_id in testcase_ids:
        classname, name = testcase_id.rsplit(".", 1)
        testcase = ElementTree.SubElement(
            suite,
            "testcase",
            {"classname": classname, "name": name},
        )
        status = statuses.get(testcase_id, "pass")
        if status == "failure":
            ElementTree.SubElement(testcase, "failure", {"message": "fixture failure"})
        elif status == "error":
            ElementTree.SubElement(testcase, "error", {"message": "fixture error"})
        elif status == "skip":
            ElementTree.SubElement(testcase, "skipped", {"message": "fixture skip"})
    ElementTree.ElementTree(root).write(path, encoding="unicode")


def _all_mapped_pytest_testcases() -> list[str]:
    return sorted(
        {
            testcase_id
            for testcase_ids in PYTEST_QA_CASE_TESTS.values()
            for testcase_id in testcase_ids
        }
    )


@pytest.mark.qa_gate
def test_data_signal_catalog_is_complete_and_machine_readable() -> None:
    payload = load_qa_catalog()
    ids = [case["id"] for case in payload["cases"]]

    assert payload["strategy_version"] == "position-lifecycle-v8.1"
    assert payload["us_strategy_version"] == "position-lifecycle-us-v3-hybrid1"
    assert len(ids) == 185
    assert len(ids) == len(set(ids))
    assert {
        "DATA-COM-001",
        "DATA-KIS-005",
        "DATA-DART-003",
        "DATA-LOGO-001",
        "DATA-COM-005",
        "DATA-COM-006",
        "DATA-COM-007",
        "DATA-COM-008",
        "DATA-ETF-001",
        "DATA-FUND-ANALYSIS-001",
        "DATA-FUND-ANALYSIS-002",
        "DATA-US-RANKING-LOGO-001",
        "DATA-US-DETAIL-001",
        "DATA-US-UNIVERSE-001",
        "DATA-US-SIGNAL-INPUT-001",
        "DATA-US-EVIDENCE-001",
        "DATA-US-NEWS-001",
        "DATA-US-NEWS-TABS-001",
        "REC-US-INDEPENDENT-001",
        "DATA-CALENDAR-CONTENT-004",
        "DATA-CALENDAR-CONTENT-005",
        "DATA-CALENDAR-CONTENT-006",
        "DATA-CALENDAR-CONTENT-007",
        "SIG-UI-031",
        "SIG-UI-032",
        "SIG-UI-033",
        "SIG-ENTRY-001",
        "SIG-ENTRY-004",
        "SIG-ENTRY-005",
        "SIG-ENTRY-006",
        "SIG-ENTRY-007",
        "SIG-PERF-001",
        "SIG-PERF-US-001",
        "SIG-ENTRY-008",
        "SIG-ENTRY-009",
        "SIG-EXECUTION-005",
        "SIG-US-VERSION-001",
        "SIG-US-LIFECYCLE-001",
        "SIG-US-CHASE-001",
        "SIG-US-REENTRY-001",
        "SIG-US-SHADOW-001",
        "SIG-US-CONTRACT-001",
        "SIG-US-MCP-001",
        "SIG-CONTRACT-008",
        "SIG-PUSH-VAPID-001",
        "SIG-PUSH-INTRADAY-001",
        "SIG-PUSH-COMMUNITY-002",
        "SIG-KR-SNAPSHOT-CACHE-001",
        "SIG-KR-INTRADAY-ORDER-001",
        "SIG-KR-NO-TRADE-MINUTE-001",
        "SIG-KR-FLAT-REPLAY-001",
        "SIG-KR-FLAT-REPLAY-002",
        "DATA-KR-REGULAR-GAP-001",
        "DATA-KR-REGULAR-PRIORITY-001",
        "DATA-KR-REGULAR-TOSS-001",
        "DATA-KR-REGULAR-AUCTION-001",
        "DATA-KR-REGULAR-KIS-REVISION-001",
        "DATA-KR-REGULAR-DELAYED-AUCTION-001",
        "SIG-KR-REGULAR-VALIDATION-CACHE-001",
        "SIG-KR-INTRADAY-REPLAY-001",
        "SIG-KR-INTRADAY-SEAL-001",
        "SIG-KR-FORWARD-001",
        "SIG-EXIT-001",
        "SIG-EXIT-005",
        "SIG-UI-003",
        "SIG-UI-004",
        "SIG-UI-005",
        "SIG-UI-006",
        "SIG-UI-009",
        "SIG-UI-010",
        "SIG-UI-011",
        "SIG-UI-012",
        "SIG-UI-013",
        "SIG-UI-014",
        "SIG-UI-015",
        "SIG-UI-016",
        "SIG-UI-017",
        "SIG-UI-018",
        "SIG-UI-019",
        "SIG-UI-020",
        "SIG-UI-021",
        "SIG-UI-023",
        "SIG-UI-024",
        "SIG-UI-025",
        "SIG-UI-028",
        "SIG-UI-029",
        "SIG-UI-030",
        "SIG-CONTRACT-004",
        "SIG-CONTRACT-007",
    }.issubset(ids)
    service_update = next(case for case in payload["cases"] if case["id"] == "SIG-UI-005")
    assert service_update["priority"] == "P1"
    assert service_update["inputs"]["popup_enabled"] is False
    assert service_update["inputs"]["notification_prompt_blocked"] is False
    watch_timeline = next(case for case in payload["cases"] if case["id"] == "SIG-UI-025")
    assert watch_timeline["priority"] == "P0"
    assert (
        watch_timeline["inputs"]["timeline"]["control"]
        == "semantic_input_range_with_full_track_pointer_scrub"
    )
    assert watch_timeline["inputs"]["timeline"]["pointer"] == [
        "touch_horizontal_drag",
        "mouse_horizontal_drag",
        "full_track_tap",
    ]
    assert watch_timeline["modes"] == ["gate", "live"]
    assert watch_timeline["inputs"]["product_scope"] == {"dashboard": "kr"}
    assert watch_timeline["inputs"]["standalone_us_ui_case"] == "SIG-UI-031"
    assert watch_timeline["inputs"]["market_toggle"] == "hidden_in_domestic_product"
    assert all(case["priority"] in {"P0", "P1", "P2"} for case in payload["cases"])


@pytest.mark.qa_gate
def test_catalog_markdown_is_deterministic_and_traceable() -> None:
    payload = load_qa_catalog()
    first = render_qa_catalog_markdown(payload)
    second = render_qa_catalog_markdown(payload)

    assert first == second
    assert "# 데이터 연동·시그널 판단 QA 카탈로그" in first
    assert "`position-lifecycle-v8.1`" in first
    assert "SIG-CONTRACT-003" in first
    assert "`position-lifecycle-us-v3-hybrid1`" in first
    assert "QA 항목: 185개" in first
    assert Path("docs/qa/data-signal-qa-matrix.md").read_text(encoding="utf-8") == first


@pytest.mark.qa_gate
def test_chart_study_e2e_fixture_pins_live_pattern_without_mutating_api_evidence() -> None:
    payload = {
        "chart_analysis": {
            "patterns": [
                {
                    "key": "rising-wedge",
                    "name": "상승 쐐기",
                    "signal_date": "2026-08-20",
                    "age_days": 14,
                },
                {"key": "doji", "name": "도지", "age_days": 1},
            ]
        }
    }

    routed, selected = _chart_study_payload_with_recent_pattern(
        payload,
        pattern_key="rising-wedge",
        latest_trade_date="2026-09-10",
    )

    assert selected["signal_date"] == "2026-09-10"
    assert selected["age_days"] == 0
    assert routed["chart_analysis"]["patterns"][1]["age_days"] == 1
    assert payload["chart_analysis"]["patterns"][0]["signal_date"] == "2026-08-20"
    assert payload["chart_analysis"]["patterns"][0]["age_days"] == 14


@pytest.mark.qa_gate
def test_signal_filter_e2e_waits_for_a_ready_revision_before_comparing_counts() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    signal_filter_case = source.split("def signal_filter_case", 1)[1].split(
        "mode_tabs = page.locator", 1
    )[0]
    readiness_helper = source.split("def _wait_for_ai_signal_list_ready", 1)[1].split(
        "def _assert_stock_quote_text", 1
    )[0]

    assert "_wait_for_ai_signal_list_ready(page" in signal_filter_case
    assert "const snapshotReady = state.aiSignalMarketStatus === 'ready'" in readiness_helper
    assert "Number.isSafeInteger(state.aiSignalRevision)" in readiness_helper
    assert "state.aiSignalRevision >= 0" in readiness_helper
    assert "return snapshotReady" in readiness_helper


def test_signal_list_readiness_accepts_trade_count_without_weakening_current_counts() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    helper = source.split("def _wait_for_ai_signal_list_ready", 1)[1]
    predicate = helper.split('readiness = """', 1)[1].split('"""', 1)[0]
    script = f"""
const rawCounts = {{ all: 7, 'buy-holding': 0, 'recent-sell': 3,
  'preliminary-buy': 4, 'preliminary-sell': 0 }};
const tabs = Object.entries(rawCounts).map(([stage, value]) => ({{
  dataset: {{aiSignalStage: stage}}, value,
  querySelector() {{ return {{textContent: String(this.value)}}; }},
}}));
tabs[2].value = 4;
const document = {{ querySelectorAll: () => tabs, querySelector: selector =>
  selector.includes('mode-current') ? {{textContent: '7'}} : {{textContent: ''}} }};
const state = {{aiSignalMarketStatus: 'ready', aiSignalRevision: 1, aiSignalItems: [],
  aiSignalPerformanceSummary: {{completed_trade_items: [1,2,3,4]}}}};
const isUsHubContext = false;
const normalizedAiSignalItems = items => items;
const aiSignalItemsForMode = items => items;
const aiSignalStageCounts = () => ({{...rawCounts}});
const aiSignalCompletedTradeItems = () => state.aiSignalPerformanceSummary.completed_trade_items;
const ready = {predicate};
const results = [ready()];
state.aiSignalPerformanceSummary = null;
results.push(ready());
tabs[2].value = 3;
results.push(ready());
tabs[0].value = 8;
results.push(ready());
console.log(JSON.stringify(results));
"""
    result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == [True, False, True, False]


def test_recommendation_renderer_defensively_hides_completed_exit_cards() -> None:
    source = Path("app/static/dashboard/app.js").read_text(encoding="utf-8")
    renderer = source.split("function recommendationIsTerminalExit", 1)[1].split(
        "function setTrendTab", 1
    )[0]

    assert 'String(current.action || "").trim().toLowerCase() === "exited"' in renderer
    assert "current.position_open !== true" in renderer
    assert "current.live_observation !== true" in renderer
    assert "sourceItems.filter((item) => !recommendationIsTerminalExit(item))" in renderer

@pytest.mark.qa_gate
def test_us_v2_catalog_covers_calendar_snapshot_and_model_replay_comparison() -> None:
    cases = {case["id"]: case for case in load_qa_catalog()["cases"]}
    signal_input = json.dumps(cases["DATA-US-SIGNAL-INPUT-001"], ensure_ascii=False)
    evidence = json.dumps(cases["DATA-US-EVIDENCE-001"], ensure_ascii=False)
    shadow = cases["SIG-US-SHADOW-001"]
    contract = json.dumps(cases["SIG-US-CONTRACT-001"], ensure_ascii=False)
    recommendation = json.dumps(cases["REC-US-INDEPENDENT-001"], ensure_ascii=False)

    assert "exchange_calendars XNYS" in signal_input
    assert "조기종료" in signal_input
    assert all(token in evidence for token in ("XLP", "XLY", "XLC", "XLRE"))
    assert "미검토 CIK을 SPY·QQQ나 표시 sector로 대체하지 않는다" in evidence
    assert "전체 new_entries_allowed=false" in evidence
    assert "us-independent-recommendation-v1" in recommendation
    assert "recommendation_score_ranked_with_terminal_exit_exclusion" in recommendation
    assert "시그널 감시 후보" in recommendation
    assert "중립값" in recommendation
    assert shadow["inputs"]["comparison_fields"] == [
        "same_snapshot_evaluated_count",
        "comparison_complete",
        "candidate_actions",
        "candidate_action_counts",
        "baseline_action_counts",
        "candidate_entry_pending_count",
        "lifecycle_no_signal_count",
        "displayed_entry_pending_count",
        "baseline_entry_pending_count",
        "entry_pending_overlap_count",
        "candidate_only_entry_pending_count",
        "baseline_only_entry_pending_count",
        "action_agreement_count",
        "action_agreement_rate",
        "action_disagreement_codes",
    ]
    assert "버전명만" in json.dumps(shadow, ensure_ascii=False)
    assert shadow["inputs"]["rollout_mode"] == "model_replay"
    assert shadow["inputs"]["lifecycle_replay_version"] == "us-next-open-model-replay-v1"
    assert all(
        token in contract
        for token in (
            "snapshot_id",
            "snapshot_checksum",
            "cold",
            "preparing",
            "single-flight",
            "100/100/100",
            "future generated_at",
            "checksum-valid structural incompleteness",
            "stateful_lifecycle_replay_completed_count_equals_eligible",
        )
    )


@pytest.mark.qa_gate
def test_live_ai_signal_cases_trace_order_revision_freeze_and_accessibility() -> None:
    cases = {case["id"]: case for case in load_qa_catalog()["cases"]}
    kis_socket = json.dumps(cases["DATA-KIS-005"], ensure_ascii=False)
    kis_fallback = json.dumps(cases["DATA-KIS-006"], ensure_ascii=False)
    signal_contract = json.dumps(cases["SIG-CONTRACT-003"], ensure_ascii=False)
    signal_ui = json.dumps(cases["SIG-UI-002"], ensure_ascii=False)

    assert cases["DATA-KIS-005"]["modes"] == ["gate", "live"]
    assert "sequence" in kis_socket and "observed_at" in kis_socket
    assert "signal_revision" in kis_socket and "rejected_codes" in kis_socket
    assert "dashboard_meta" in kis_socket
    assert "fallback" in kis_fallback and "status" in kis_fallback
    assert "closed_trade" in signal_contract and "changed_codes" in signal_contract
    assert "aria-live" in signal_ui and "aria-label" in signal_ui
    assert "보유 N개 모두 실시간" in signal_ui
    assert "예외 행만 개별 배지" in signal_ui
    assert "해제 이력에서는 현재 목록 요약을 숨긴다" in signal_ui
    assert "08:00<=Asia/Seoul<10:00" in signal_ui
    assert "08:30<=America/New_York<10:30" in signal_ui
    signal_landing = json.dumps(cases["SIG-UI-010"], ensure_ascii=False)
    assert "entry_scroll_y" in signal_landing
    assert "landing_header_clearance_min_px" in signal_landing


@pytest.mark.qa_gate
def test_websocket_control_and_order_frames_have_deterministic_contracts() -> None:
    revision = _validate_signal_revision_frame(
        {
            "type": "signal_revision",
            "revision": 7,
            "as_of": "2026-08-31T09:00:00+09:00",
            "changed_codes": ["005930"],
            "initial": False,
        },
        require_initial=False,
    )
    quote = _validate_public_quote_frame(
        {
            "type": "quote",
            "code": "005930",
            "source": "kis_realtime",
            "sequence": 11,
            "observed_at": "2026-08-31T09:00:00+09:00",
            "published_at": "2026-08-31T09:00:00.020000+09:00",
            "quote": {"price": 106000},
        },
        expected_code="005930",
    )
    status = _validate_quote_status_frame(
        {
            "type": "status",
            "code": "005930",
            "source": "kis_realtime",
            "status": "fallback",
            "message": "fixture outage",
        }
    )

    assert revision == {
        "revision": 7,
        "as_of": "2026-08-31T09:00:00+09:00",
        "changed_codes": ["005930"],
        "initial": False,
    }
    assert quote["sequence"] == 11
    assert quote["observed_at"] < quote["published_at"]
    assert status["status"] == "fallback"
    assert status["has_message"] is True

    with pytest.raises(QaFailure, match="인증정보"):
        _validate_quote_status_frame(
            {
                "type": "status",
                "code": "005930",
                "source": "kis_realtime",
                "status": "fallback",
                "message": "invalid approval : 9fdcb22a-1111-2222-3333-123456789abc",
            }
        )

    with pytest.raises(QaFailure, match="published_at"):
        _validate_public_quote_frame(
            {
                "type": "quote",
                "code": "005930",
                "sequence": 9,
                "observed_at": "2026-08-31T09:00:01+09:00",
                "published_at": "2026-08-31T09:00:00+09:00",
                "quote": {"price": 105000},
            },
            expected_code="005930",
        )
    with pytest.raises(QaFailure, match="revision"):
        _validate_signal_revision_frame(
            {
                "type": "signal_revision",
                "revision": -1,
                "as_of": "2026-08-31T09:00:00+09:00",
                "changed_codes": [],
                "initial": True,
            },
            require_initial=True,
        )


@pytest.mark.qa_gate
@pytest.mark.qa_live
def test_public_websocket_probe_matches_http_revision_and_ack_contract(monkeypatch) -> None:
    class FakeSocket:
        def __init__(self, frames: list[dict[str, object]]):
            self.frames = [json.dumps(frame) for frame in frames]
            self.sent: list[dict[str, object]] = []

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def recv(self, timeout: float) -> str:
            assert timeout == 1
            return self.frames.pop(0)

        def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

    first = FakeSocket(
        [
            {"type": "ready", "transport": "multiplex", "max_codes": 64},
            {
                "type": "signal_revision",
                "revision": 7,
                "as_of": "2026-08-31T09:00:00+09:00",
                "changed_codes": [],
                "initial": True,
            },
            {
                "type": "subscribed",
                "codes": ["005930"],
                "count": 1,
                "rejected_codes": [],
            },
            {
                "type": "quote",
                "code": "005930",
                "source": "kis_realtime",
                "sequence": 1,
                "observed_at": "2026-08-31T09:00:00+09:00",
                "published_at": "2026-08-31T09:00:00.010000+09:00",
                "quote": {"price": 105000},
            },
            {
                "type": "subscribed",
                "codes": [],
                "count": 0,
                "rejected_codes": [],
            },
        ]
    )
    second = FakeSocket(
        [
            {"type": "ready", "transport": "multiplex", "max_codes": 64},
            {
                "type": "signal_revision",
                "revision": 7,
                "as_of": "2026-08-31T09:00:00+09:00",
                "changed_codes": [],
                "initial": True,
            },
        ]
    )
    sockets = iter([first, second])
    connected_urls: list[str] = []

    def connect(url: str, *args: object, **kwargs: object):
        connected_urls.append(url)
        return next(sockets)

    monkeypatch.setattr("websockets.sync.client.connect", connect)
    monkeypatch.setattr(
        "app.qa.runner._resolve_public_quote_stream_url",
        lambda *_args, **_kwargs: (
            "wss://canonical-fixture.test/ws/quotes",
            "dashboard_meta",
        ),
    )
    collector = ResultCollector(load_qa_catalog())

    _public_websocket_check(
        collector,
        "https://fixture-staging.test",
        1,
        expected_signal_revision=7,
    )

    [result] = collector.results
    assert result.id == "DATA-KIS-005"
    assert result.status == "pass"
    assert result.evidence["signal_revision"]["revision"] == 7
    assert result.evidence["quote"]["sequence"] == 1
    assert result.evidence["stream_resolution"] == "dashboard_meta"
    assert connected_urls == [
        "wss://canonical-fixture.test/ws/quotes",
        "wss://canonical-fixture.test/ws/quotes",
    ]
    assert first.sent == [
        {"type": "set", "codes": ["005930"]},
        {"type": "set", "codes": []},
    ]


@pytest.mark.qa_gate
@pytest.mark.qa_live
def test_public_websocket_probe_rechecks_http_revision_after_publication_race(monkeypatch) -> None:
    class FakeSocket:
        def __init__(self, frames: list[dict[str, object]]):
            self.frames = [json.dumps(frame) for frame in frames]

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def recv(self, timeout: float) -> str:
            return self.frames.pop(0)

        def send(self, payload: str) -> None:
            return None

    opening = [
        {"type": "ready", "transport": "multiplex", "max_codes": 64},
        {
            "type": "signal_revision",
            "revision": 8,
            "as_of": "2026-08-31T09:00:00+09:00",
            "changed_codes": [],
            "initial": True,
        },
    ]
    first = FakeSocket(
        opening
        + [
            {"type": "subscribed", "codes": ["005930"], "count": 1, "rejected_codes": []},
            {
                "type": "quote",
                "code": "005930",
                "source": "kis_realtime",
                "sequence": 1,
                "observed_at": "2026-08-31T09:00:00+09:00",
                "published_at": "2026-08-31T09:00:00.010000+09:00",
                "quote": {"price": 105000},
            },
            {"type": "subscribed", "codes": [], "count": 0, "rejected_codes": []},
        ]
    )
    second = FakeSocket(opening)
    sockets = iter([first, second])
    monkeypatch.setattr("websockets.sync.client.connect", lambda *_args, **_kwargs: next(sockets))
    monkeypatch.setattr(
        "app.qa.runner._resolve_public_quote_stream_url",
        lambda *_args, **_kwargs: ("wss://canonical-fixture.test/ws/quotes", "dashboard_meta"),
    )

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"signal_revision": 8}

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr("app.qa.runner.httpx.Client", FakeClient)
    collector = ResultCollector(load_qa_catalog())

    _public_websocket_check(
        collector,
        "https://fixture-staging.test",
        1,
        expected_signal_revision=7,
    )

    [result] = collector.results
    assert result.status == "pass", result.message
    assert result.evidence["signal_revision"]["revision"] == 8


@pytest.mark.qa_gate
def test_public_quote_stream_resolution_matches_browser_metadata(monkeypatch) -> None:
    class FakeResponse:
        def __init__(self, text: str):
            self.text = text

        def raise_for_status(self) -> None:
            return None

    response_text = (
        '<html><head><meta content="wss://canonical-fixture.test/ws/quotes" '
        'name="secret-note-quote-stream-url" /></head></html>'
    )
    requested: list[str] = []

    def get(url: str, **_kwargs: object) -> FakeResponse:
        requested.append(url)
        return FakeResponse(response_text)

    monkeypatch.setattr("app.qa.runner.httpx.get", get)

    assert _resolve_public_quote_stream_url("https://fixture-staging.test", 2) == (
        "wss://canonical-fixture.test/ws/quotes",
        "dashboard_meta",
    )
    assert requested == ["https://fixture-staging.test/dashboard/005930"]

    response_text = (
        '<meta name="secret-note-quote-stream-url" '
        'content="https://canonical-fixture.test/ws/quotes" />'
    )
    assert _resolve_public_quote_stream_url("https://fixture-staging.test", 2) == (
        "wss://fixture-staging.test/ws/quotes",
        "same_origin",
    )


@pytest.mark.qa_gate
def test_dashboard_quote_order_rejects_lower_sequence_until_stream_epoch_changes() -> None:
    script = r"""
const fs = require("fs");
const source = fs.readFileSync("app/static/dashboard/app.js", "utf8");
const start = source.indexOf("function quoteFrameTimestamp");
const end = source.indexOf("function pauseQuoteStreamConnection", start);
if (start < 0 || end < 0) throw new Error("quote order helpers not found");
const state = { quoteStreamLatestByCode: new Map(), quoteStreamEpoch: 3 };
eval(source.slice(start, end));
const frame = (sequence, observedAt, price, sourceName = "kis_realtime") => ({
  type: "quote",
  code: "005930",
  source: sourceName,
  sequence,
  observed_at: observedAt,
  published_at: observedAt,
  quote: { price, trade_date: "2026-08-31" },
});
const accepted10 = recordQuoteStreamPayload(frame(10, "2026-08-31T09:00:00+09:00", 105000), 1, 3);
const accepted11 = recordQuoteStreamPayload(frame(11, "2026-08-31T09:00:01+09:00", 106000), 2, 3);
const rejected9 = recordQuoteStreamPayload(frame(9, "2026-08-31T09:00:02+09:00", 109000), 3, 3);
const acceptedAfterRestart = recordQuoteStreamPayload(frame(1, "2026-08-31T09:00:03+09:00", 107000), 4, 4);
const rejectedOlderFallback = recordQuoteStreamPayload({
  ...frame(null, "2026-08-31T09:00:02+09:00", 100000, "kis_rest"),
  sequence: undefined,
}, 5, 4);
const rejectedMissingPrice = recordQuoteStreamPayload({
  ...frame(null, "2026-08-31T09:00:04+09:00", null, "stored_daily_price"),
  sequence: undefined,
}, 6, 4);
console.log(JSON.stringify({
  accepted10,
  accepted11,
  rejected9,
  acceptedAfterRestart,
  rejectedOlderFallback,
  rejectedMissingPrice,
  latest: state.quoteStreamLatestByCode.get("005930").payload,
}));
"""

    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "accepted10": True,
        "accepted11": True,
        "rejected9": False,
        "acceptedAfterRestart": True,
        "rejectedOlderFallback": False,
        "rejectedMissingPrice": False,
        "latest": {
            "type": "quote",
            "code": "005930",
            "source": "kis_realtime",
            "sequence": 1,
            "observed_at": "2026-08-31T09:00:03+09:00",
            "published_at": "2026-08-31T09:00:03+09:00",
            "quote": {"price": 107000, "trade_date": "2026-08-31"},
        },
    }


@pytest.mark.qa_gate
def test_dashboard_open_socket_still_falls_back_for_missing_or_stale_prices() -> None:
    source = Path("app/static/dashboard/app.js").read_text(encoding="utf-8")
    usable_start = source.index("function quoteStreamPayloadHasUsablePrice")
    usable_end = source.index("function quoteFrameSequence", usable_start)
    fallback_start = source.index("function quoteStreamFallbackCodes")
    fallback_end = source.index("function scheduleQuoteStreamFallback", fallback_start)
    scheduler_end = source.index("function scheduleQuoteStreamReconnect", fallback_end)
    script = f"""
const QUOTE_STREAM_DETAIL_STALE_MS = 4000;
const QUOTE_STREAM_OTHER_STALE_MS = 15000;
const QUOTE_STREAM_CLOSED_STALE_MS = 60000;
let live = true;
function koreaExtendedQuoteLive() {{ return live; }}
function quoteStreamCodes() {{ return ["005930", "000660", "035420"]; }}
{source[usable_start:usable_end]}
{source[fallback_start:fallback_end]}
const now = 100000;
const state = {{
  quoteStreamScopes: new Map([["detail", new Map([["005930", {{}}]])]]),
  quoteStreamLatestByCode: new Map([
    ["005930", {{ receivedAt: now - 4001, payload: {{ type: "quote", code: "005930", quote: {{ price: 70000 }} }} }}],
    ["000660", {{ receivedAt: now - 14000, payload: {{ type: "quote", code: "000660", quote: {{ price: 200000 }} }} }}],
    ["035420", {{ receivedAt: now, payload: {{ type: "quote", code: "035420", quote: {{ price: null }} }} }}],
  ]),
}};
const duringMarket = quoteStreamFallbackCodes(now);
live = false;
const afterClose = quoteStreamFallbackCodes(now);
console.log(JSON.stringify({{ duringMarket, afterClose }}));
"""

    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "duringMarket": ["005930", "035420"],
        "afterClose": ["035420"],
    }
    scheduler_source = source[fallback_end:scheduler_end]
    assert "readyState === WebSocket.OPEN" not in scheduler_source
    assert "/stocks/quotes?codes=" in scheduler_source


@pytest.mark.qa_gate
def test_dashboard_honors_canonical_quote_websocket_metadata() -> None:
    source = Path("app/static/dashboard/app.js").read_text(encoding="utf-8")
    start = source.index("function socketUrl")
    end = source.index("function selectorEscape", start)
    script = f"""
const window = {{ location: {{ protocol: "https:", host: "staging.example", href: "https://staging.example/dashboard" }} }};
let configured = "wss://secretnote.cloud/ws/quotes";
const document = {{ querySelector() {{ return {{ content: configured }}; }} }};
{source[start:end]}
const upstream = socketUrl("/ws/quotes");
configured = "https://unsafe.example/ws/quotes";
const fallback = socketUrl("/ws/quotes");
console.log(JSON.stringify({{ upstream, fallback }}));
"""

    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "upstream": "wss://secretnote.cloud/ws/quotes",
        "fallback": "wss://staging.example/ws/quotes",
    }


@pytest.mark.qa_gate
def test_nxt_extended_session_quotes_advance_and_accumulate_intraday_chart_minutes() -> None:
    script = r"""
const fs = require("fs");
const source = fs.readFileSync("app/static/staging/toss-ia.js", "utf8");
const start = source.indexOf("  const stagingChartNumeric");
const end = source.indexOf("  const stagingStockWeeklyRows", start);
if (start < 0 || end < 0) throw new Error("staging chart helpers not found");
const STAGING_WEEK_CHART_TTL_MS = 30000;
const stagingWeekChartCache = new Map();
const STAGING_LIVE_INTRADAY_SESSIONS = new Set(["nxt_pre_market", "nxt_after_market"]);
const STAGING_LIVE_INTRADAY_CACHE_KEYS = 8;
const stagingLiveIntradayRows = new Map();
const window = { location: { search: "" }, requestAnimationFrame() {} };
const document = { getElementById() { return null; } };
const state = {
  currentStock: { code: "005930" },
  currentDashboard: { code: "005930" },
  stockIntradayRows: [
    {
      trade_date: "20260901",
      trade_time: "083700",
      price: 259500,
      open: 259500,
      high: 259500,
      low: 259500,
      volume: 10,
    },
  ],
  stockPriceRows: [],
};
const stagingJsonRequest = async () => ({});
const upgradeStagingStockPriceChart = () => {};
const fixture = `
const quote = (price, session = "nxt_pre_market", isLive = true) => ({
  trade_date: "2026-09-01",
  price,
  volume: 100,
  market_session: session,
  is_live: isLive,
});
const at = (time) => ({
  date: "2026-09-01",
  time,
  weekday: "Tue",
  minutes: Number(time.slice(0, 2)) * 60 + Number(time.slice(2, 4)),
});
const pre38 = stagingStockIntradayRows(quote(259000), "preopen", at("083800"));
const pre39 = stagingStockIntradayRows(quote(260000), "preopen", at("083900"));
const same39 = stagingStockIntradayRows(quote(258500), "preopen", at("083900"));
const reference40 = stagingStockIntradayRows(
  quote(260000, "pre_market_reference", false),
  "preopen",
  at("084000"),
);
console.log(JSON.stringify({
  pre38: pre38.map(({ time, price }) => [time, price]),
  pre39: pre39.map(({ time, price }) => [time, price]),
  same39: same39.at(-1),
  reference40: reference40.map(({ time, price }) => [time, price]),
  live: {
    pre: stagingStockChartLiveSession(quote(1), "preopen"),
    reference: stagingStockChartLiveSession(
      quote(1, "pre_market_reference", false),
      "preopen",
    ),
    after: stagingStockChartLiveSession(
      quote(1, "nxt_after_market", true),
      "closed",
    ),
  },
}));
`;
eval(source.slice(start, end) + fixture);
"""

    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "pre38": [["083700", 259500], ["083800", 259000]],
        "pre39": [
            ["083700", 259500],
            ["083800", 259000],
            ["083900", 260000],
        ],
        "same39": {
            "date": "2026-09-01",
            "time": "083900",
            "open": 259000,
            "high": 260000,
            "low": 258500,
            "close": 258500,
            "price": 258500,
            "volume": 100,
        },
        "reference40": [["083700", 259500]],
        "live": {"pre": True, "reference": False, "after": True},
    }


@pytest.mark.qa_gate
def test_ai_signal_live_dom_contract_has_status_and_accessible_return_labels() -> None:
    source = Path("app/static/dashboard/app.js").read_text(encoding="utf-8")
    shell = Path("app/static/dashboard/index.html").read_text(encoding="utf-8")

    assert (
        'id="ai-signals-live-status" data-state="checking" data-mixed="false" role="status" '
        'aria-live="polite" aria-atomic="false"'
    ) in shell
    assert shell.index('id="ai-signal-stage-tabs"') < shell.index(
        'id="ai-signals-live-status"'
    ) < shell.index('id="ai-signals-page-list"')
    assert "function aiSignalItemWithLiveOverlay" in source
    assert "function prepareAiSignalEntrySurface" in source
    assert "live_return_pending: true" in source
    assert 'state.stockQuoteReadyCode = normalizedCode;' in source
    assert "function aiSignalFreshnessSummary" in source
    assert "function syncAiSignalFreshnessBadgeVisibility" in source
    assert 'badge.hidden = hideAll || ["realtime", "confirmed"].includes(stateName);' in source
    assert 'elements.aiSignalsLiveStatus.hidden = !showStatus;' in source
    assert "function updateAiSignalQuoteStatus" in source
    assert "state.aiSignalQuoteStatuses" in source
    assert "onStatus: (payload) => updateAiSignalQuoteStatus(code, payload)" in source
    assert "function handleAiSignalRevisionFrame" in source
    assert "function commitAiSignalSnapshot" in source
    for label in (
        "실시간 평가수익률",
        "보유 평가수익률",
        "최근 확인 수익률",
        "확정 수익률",
        "현재가 확인 중",
        "연결 후 확인",
    ):
        assert label in source
    assert 'value.dataset.returnKind = metric.returnKind || "";' in source
    assert 'value.dataset.freshnessState = metric.freshnessState || "";' in source
    assert 'row.setAttribute("aria-label", aiSignalDetailAriaLabel(item, view));' in source


def test_regular_e2e_cases_record_the_current_prompt_week_but_priority_case_does_not() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")

    assert "if dismiss_service_update:" in source
    assert "analyst.pushEntryPromptWeek.v1.{normalized_share_id}" in source
    assert "prompt_week_start = today_kst - timedelta(days=today_kst.weekday())" in source
    assert "prompt_week_start.isoformat()" in source
    assert "dismiss_service_update=False" in source


@pytest.mark.qa_gate
def test_push_entry_prompt_week_resets_only_at_local_monday_boundary() -> None:
    source = Path("app/static/dashboard/app.js").read_text(encoding="utf-8")
    start = source.index("function localCalendarDate")
    end = source.index("function recommendationPushPromptDecisionStorageKey", start)
    script = f"""
const values = new Map();
const localStorage = {{
  getItem(key) {{ return values.has(key) ? values.get(key) : null; }},
  setItem(key, value) {{ values.set(key, String(value)); }},
}};
const state = {{ watchlistId: "weekly-user" }};
const PUSH_ENTRY_PROMPT_WEEK_PREFIX = "analyst.pushEntryPromptWeek.v1";
function scopedStorageKey(prefix, shareId = state.watchlistId) {{
  return shareId ? `${{prefix}}.${{String(shareId).trim()}}` : "";
}}
{source[start:end]}
const monday = new Date(2026, 7, 31, 12, 0, 0);
const sunday = new Date(2026, 8, 6, 23, 59, 59);
const nextMonday = new Date(2026, 8, 7, 0, 0, 0);
const previousSunday = new Date(2026, 7, 30, 12, 0, 0);
recordPushEntryPromptShown(monday);
const firstWeek = {{
  mondayKey: localMondayWeekKey(monday),
  previousSundayKey: localMondayWeekKey(previousSunday),
  monday: pushEntryPromptShownThisWeek(monday),
  sunday: pushEntryPromptShownThisWeek(sunday),
  nextMonday: pushEntryPromptShownThisWeek(nextMonday),
}};
recordPushEntryPromptShown(nextMonday);
console.log(JSON.stringify({{
  firstWeek,
  nextWeekKey: values.get("analyst.pushEntryPromptWeek.v1.weekly-user"),
  nextMondayAfterRecord: pushEntryPromptShownThisWeek(nextMonday),
}}));
"""

    completed = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "firstWeek": {
            "mondayKey": "2026-08-31",
            "previousSundayKey": "2026-08-24",
            "monday": True,
            "sunday": True,
            "nextMonday": False,
        },
        "nextWeekKey": "2026-09-07",
        "nextMondayAfterRecord": True,
    }


def test_e2e_navigation_retries_only_a_document_commit_timeout() -> None:
    class FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self.goto_calls: list[tuple[str, str]] = []
            self.selector_calls: list[tuple[str, str]] = []

        def goto(self, url: str, *, wait_until: str):
            self.goto_calls.append((url, wait_until))
            if len(self.goto_calls) == 1:
                raise TimeoutError("fixture commit timeout")
            self.url = url
            return {"status": 200}

        def wait_for_selector(self, selector: str, *, state: str):
            self.selector_calls.append((selector, state))

    page = FakePage()
    response = _navigate_page(
        page,
        "https://fixture.test/dashboard?view=home",
        ready_selector="body[data-view='home']",
    )

    assert response == {"status": 200}
    assert page.goto_calls == [
        ("https://fixture.test/dashboard?view=home", "commit"),
        ("https://fixture.test/dashboard?view=home", "commit"),
    ]
    assert page.selector_calls == [("body[data-view='home']", "attached")]
    assert page._qa_navigation_retry_evidence == [
        {
            "action": "goto",
            "attempt": 1,
            "wait_until": "commit",
            "reason": "navigation_timeout",
        }
    ]


def test_e2e_navigation_does_not_replay_a_committed_page_on_app_timeout() -> None:
    class FakePage:
        url = "about:blank"

        def __init__(self) -> None:
            self.goto_calls = 0

        def goto(self, url: str, *, wait_until: str):
            self.goto_calls += 1
            self.url = url
            return {"status": 200, "wait_until": wait_until}

        def wait_for_selector(self, _selector: str, *, state: str):
            assert state == "attached"
            raise TimeoutError("fixture app readiness timeout")

    page = FakePage()
    with pytest.raises(QaFailure, match="앱 준비 상태") as exc_info:
        _navigate_page(
            page,
            "https://fixture.test/dashboard?view=search",
            ready_selector="body[data-view='search']",
        )

    assert page.goto_calls == 1
    assert exc_info.value.evidence["ready_selector"] == "body[data-view='search']"


def test_e2e_navigation_keeps_retry_evidence_on_terminal_timeout() -> None:
    class FakePage:
        url = "about:blank"

        def goto(self, _url: str, *, wait_until: str):
            assert wait_until == "commit"
            raise TimeoutError("fixture commit timeout")

    with pytest.raises(QaFailure, match="반복 초과") as exc_info:
        _navigate_page(FakePage(), "https://fixture.test/dashboard")

    evidence = exc_info.value.evidence
    assert evidence["attempts"] == 2
    assert [item["attempt"] for item in evidence["navigation_retries"]] == [1, 2]


def test_signal_list_p0_timeout_records_readiness_inputs() -> None:
    expected = {
        "url": "/dashboard",
        "marketStatus": "refreshing",
        "revision": 6,
        "itemCount": 14,
        "currentCount": 14,
        "stageCounts": [{"stage": "all", "count": 14}],
        "loading": False,
    }

    class FakePage:
        def wait_for_function(self, expression: str, *, timeout: int) -> None:
            assert "state.aiSignalMarketStatus === 'ready'" in expression
            assert timeout == 20_000
            raise TimeoutError("fixture readiness timeout")

        def evaluate(self, expression: str) -> dict:
            assert "stageCounts" in expression
            return expected

    with pytest.raises(QaFailure, match="AI 시그널 목록 준비 조건") as exc_info:
        _wait_for_ai_signal_list_ready(FakePage(), timeout_ms=20_000)

    assert exc_info.value.evidence == {"ui_snapshot": expected}


def test_signal_list_p0_wait_keeps_success_contract() -> None:
    class FakePage:
        def wait_for_function(self, expression: str, *, timeout: int) -> None:
            assert "tabs.length === 5" in expression
            assert timeout == 1_000

        def evaluate(self, _expression: str) -> None:
            raise AssertionError("successful readiness must not collect failure evidence")

    _wait_for_ai_signal_list_ready(FakePage(), timeout_ms=1_000)


def test_e2e_reload_retries_commit_without_replaying_app_readiness() -> None:
    class FakePage:
        url = "https://fixture.test/dashboard?view=home"

        def __init__(self) -> None:
            self.reload_calls = 0
            self.selector_calls = 0

        def reload(self, *, wait_until: str):
            assert wait_until == "commit"
            self.reload_calls += 1
            if self.reload_calls == 1:
                raise TimeoutError("fixture reload commit timeout")
            return {"status": 200}

        def wait_for_selector(self, selector: str, *, state: str):
            assert selector == "body[data-view='home']"
            assert state == "attached"
            self.selector_calls += 1

    page = FakePage()
    assert _navigate_page(
        page,
        ready_selector="body[data-view='home']",
    ) == {"status": 200}
    assert page.reload_calls == 2
    assert page.selector_calls == 1


def test_e2e_navigation_propagates_non_timeout_errors_and_rejects_load_waits() -> None:
    class BrokenPage:
        url = "about:blank"

        def goto(self, url: str, *, wait_until: str):
            self.url = url
            assert wait_until == "commit"
            return {"status": 200}

        def wait_for_selector(self, _selector: str, *, state: str):
            assert state == "attached"
            raise RuntimeError("fixture page crashed")

    page = BrokenPage()
    with pytest.raises(RuntimeError, match="page crashed"):
        _navigate_page(
            page,
            "https://fixture.test/dashboard",
            ready_selector="body[data-view='home']",
        )

    with pytest.raises(ValueError, match="only valid before document commit"):
        _navigate_page(
            page,
            "https://fixture.test/dashboard",
            wait_until="domcontentloaded",
        )


def test_portfolio_production_screens_are_registered_for_e2e() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")

    assert "SIG-UI-016" in E2E_CASE_IDS
    assert "SIG-UI-017" in E2E_CASE_IDS
    assert "SIG-UI-018" in E2E_CASE_IDS
    assert "SIG-UI-019" in E2E_CASE_IDS
    assert "SIG-UI-020" in E2E_CASE_IDS
    assert "SIG-UI-021" in E2E_CASE_IDS
    assert "SIG-PERF-001" in E2E_CASE_IDS
    assert "SIG-UI-023" not in E2E_CASE_IDS
    assert "SIG-UI-024" not in E2E_CASE_IDS
    assert "SIG-UI-025" not in E2E_CASE_IDS
    assert "SIG-UI-028" not in E2E_CASE_IDS
    assert "SIG-UI-030" in E2E_CASE_IDS
    assert "SIG-UI-035" in E2E_CASE_IDS
    from app.qa.e2e import US_E2E_CASE_IDS
    assert "REC-US-INDEPENDENT-001" in US_E2E_CASE_IDS
    assert "SIG-UI-032" in US_E2E_CASE_IDS
    assert "SIG-PERF-US-001" in US_E2E_CASE_IDS
    assert "DATA-US-NEWS-001" in US_E2E_CASE_IDS
    assert "def _run_us_standalone_e2e_checks" in source
    assert '"#recommend-list .recommend-card",\n                    state="visible"' in source
    assert "from urllib.parse import parse_qs, unquote, urlencode, urlsplit" in source
    assert 'moving_end.get("originalCount") != 2' in source
    assert 'refreshed.get("originalCount") != 2' in source
    assert "def portfolio_production_screens_case" in source
    assert "def signal_performance_overview_case" in source
    assert 'case_id="SIG-PERF-001"' in source
    assert "feature-ai-signals-production.jpg" in source
    assert "매수 확정 종목의 전략 기준가와 수익률" in source
    assert 'page.wait_for_load_state("domcontentloaded")' in source
    assert "def stock_title_logo_case" in source
    assert '("278470", "official")' in source
    assert '("014950", "fallback")' in source
    assert '"title_logo": title_logo' in source
    assert "title_alignment" in source
    assert 'signal_label_result["case_id"] = "SIG-UI-021"' in source
    assert "부분 매도 대기(2차)" in source
    assert "부분 수익 확정(2차)" in source
    assert "def hot_community_market_toggle_case" in source
    assert 'case_id="SIG-UI-023"' in source
    assert "커뮤니티 시장 토글이 미국 국기·태극기" in source
    assert "def watchlist_groups_case" in source
    assert 'case_id="SIG-UI-024"' in source
    assert "state.quoteStreamScopes.clear();" in source
    assert "syncQuoteStreamSubscriptions = () => {};" in source
    assert "await loadWatchlist({force: true, ttlMs: 0});" in source
    assert '[data-code="035720"][data-market-scope="kr"]' in source
    assert '"code": "035420"' in source
    assert '"qa delayed quote fixture"' in source
    assert '"delayed_quote_fallback": delayed_row' in source
    assert "qa_us_watchlist_items" not in source
    assert 'rf".*/watchlists/(?:us\\.)?{re.escape(share_id)}/groups' in source
    assert 'rf".*/watchlists/(?:us\\.)?{re.escape(share_id)}/recommendation-tracks' in source
    assert "quantSignalCurrentState(state.stockQuantSignals).headline" in source
    assert "interaction_hold_visual_delta_px" in source
    assert "핀종목의 로고·스파크라인·현재가·오늘 등락률" in source
    assert "def watch_market_map_case" in source
    assert 'case_id="SIG-UI-025"' in source
    assert "def domestic_product_boundary_case" in source
    assert 'case_id="SIG-UI-030"' in source
    assert "미국 관심종목 버블의 홈 배치·전용 시장 범위" in source
    assert "미국 전용 홈의 관심종목 범위가 미국으로 고정" in source
    assert "미국 관심종목이 시가총액 순으로 표시" in source
    assert "미국 당일 장외 전용 분봉이 직전 정규장 폴백" in source
    assert "qa-ai-semiconductor" not in source
    assert 'rf"^https?://[^/]+/(?:us-gateway/)?us/watchlists/' in source
    assert 'or placement["selectedScope"] != "us"' not in source
    assert 'or not -2 <= placement["top50VisualGap"] <= 48' in source
    assert "!home?.contains(marketMap) || !home.contains(top50)" in source
    assert "document.querySelector('#home-surge-us')" in source
    assert "장전·장중·시간외·장 마감 상태 계약" in source
    assert "직전 정규장 마감 기준" in source
    assert "timeline.hasHistory && timeline.latestMinutes > timeline.openMinutes" in source
    assert '"Input.dispatchTouchEvent"' in source
    assert "window.__qaTimelinePointerTypes?.includes('touch')" in source
    assert "dataset.lastInteraction === 'drag'" in source
    assert "zone?.dataset.lastInteraction === 'tap'" in source
    assert 'timeline["session"] != "미국 정규장 · 뉴욕시간"' in source
    assert 'timeline["openLabel"] != "09:30"' in source
    assert 'timeline["closeLabel"] != "16:00"' in source
    assert "오늘 등락 방향·강도별 버블 색상 단계" in source
    assert "오늘 타임라인 계약" in source
    assert "시간 스크러빙에 따른 버블 수익률·크기·색·접근성 전환" in source
    assert "#watch-market-map-timeline-track" in source
    assert "단일 클러스터 중력·충돌 진입 모션" in source


def test_us_standalone_e2e_checks_archived_actions_and_visible_live_news() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")

    assert 'or "관심 추가하기" not in observed["text"]' in source
    assert 'or "AI 설명 받기" not in observed["text"]' in source
    assert 'or "추천" not in observed["text"]' not in source
    assert '#trend-live-panel:not([hidden]) #trend-thread a[href^="http"]' in source
    assert 'page.wait_for_selector("#stock-mini-chart", state="attached")' in source
    assert 'page.wait_for_selector("#stock-mini-chart")' not in source


def test_domestic_e2e_accepts_only_explicit_verified_replay_pending_for_representative_stocks(
    monkeypatch,
) -> None:
    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url):
            if url.endswith("/quant-signals"):
                return httpx.Response(
                    503,
                    json={
                        "detail": "이전 장중 매매 기록을 재검증 중입니다."
                    },
                )
            if url.endswith("/quote"):
                return httpx.Response(
                    200,
                    json={"quote": {"price": 100, "change_rate": 0.1}},
                )
            return httpx.Response(
                200,
                json={"code": "069500", "name": "KODEX 200", "market": "KOSPI"},
            )

    monkeypatch.setattr("app.qa.e2e.httpx.Client", lambda **_kwargs: FakeClient())

    with pytest.raises(QaFailure):
        _stock_contract("https://staging.test", 5, "069500")

    payload = _stock_contract(
        "https://staging.test",
        5,
        "069500",
        allow_verified_replay_pending=True,
    )
    assert payload["signal_http"] == 503
    assert payload["signal_replay_pending"] is True
    assert "재검증 중" in payload["signal_failure_detail"]
    assert payload["signal_action"] is None

    source = (Path(__file__).parents[1] / "app" / "qa" / "e2e.py").read_text()
    readiness_source = source[
        source.index("contract_started = monotonic()") : source.index(
            "market_signals = _market_signal_contract",
            source.index("contract_started = monotonic()"),
        )
    ]
    assert readiness_source.count("allow_verified_replay_pending=True") == 2
    replay_pending_source = source[
        source.index("if stock.get(\"signal_replay_pending\"):") : source.index(
            "elif (",
            source.index("if stock.get(\"signal_replay_pending\"):"),
        )
    ]
    assert "status.textContent.includes('재검증 중')" in replay_pending_source
    assert "status.textContent.includes('확정 신호를 표시하지 않습니다')" in replay_pending_source


def test_domestic_e2e_tracks_verified_prices_without_claiming_a_signal(monkeypatch) -> None:
    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url):
            if url.endswith("/quant-signals"):
                return httpx.Response(
                    200,
                    json={
                        "data_state": "incomplete",
                        "excluded_session_date": "2026-11-06",
                        "verified_sessions": [
                            {"trade_date": "2026-11-10", "close": 198900, "volume": 100}
                        ],
                        "current": None,
                    },
                )
            if url.endswith("/quote"):
                return httpx.Response(200, json={"quote": {"price": 198900}})
            return httpx.Response(
                200,
                json={"code": "005930", "name": "삼성전자", "market": "KOSPI"},
            )

    monkeypatch.setattr("app.qa.e2e.httpx.Client", lambda **_kwargs: FakeClient())
    payload = _stock_contract("https://staging.test", 5, "005930")
    assert payload["signal_data_state"] == "incomplete"
    assert payload["excluded_session_date"] == "2026-11-06"
    assert payload["verified_sessions"][0]["trade_date"] == "2026-11-10"
    assert payload["signal_action"] is None


def test_domestic_e2e_suppresses_only_the_verified_replay_pending_http_error() -> None:
    allowed = {(503, "/stocks/069500/quant-signals")}

    assert (
        _http_response_error(
            503,
            "https://staging.test/stocks/069500/quant-signals?_=123",
            allowed,
        )
        is None
    )
    assert _http_response_error(
        503,
        "https://staging.test/stocks/005930/quant-signals",
        allowed,
    )
    assert _http_response_error(
        500,
        "https://staging.test/stocks/069500/quant-signals",
        allowed,
    )
    assert _http_response_error(
        503,
        "https://staging.test/stocks/069500/quant-signals",
    )


def test_domestic_e2e_keeps_the_independent_us_product_out_of_boundary_check() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    domestic_case = source.split("def domestic_product_boundary_case", 1)[1].split(
        'case_id="SIG-UI-030"', 1
    )[0]

    assert '_page_url(base_url, "/us", view="home", market_scope="us")' not in domestic_case
    assert "레거시 /us 진입이 국내 홈으로 수렴하지 않았습니다." not in domestic_case
    assert 'path.startswith("/us/") and request["resource_type"] != "document"' in domestic_case
    assert "packed-bubble 중력 재배치 모션" in source
    assert "버블 드래그와 충돌 후 원위치 정착" in source
    assert "reduced-motion에서 실행" in source
    assert "state.watchMarketMapPhysics" in source
    assert "metadata_leaks" in source
    assert "metadataLeaks" in source
    assert "focus_returned_after_live_render" in source
    assert "empty_state_cta" in source
    assert "contrastRatio" in source
    assert "keyboard_activated_search" in source


def test_gpt_briefing_copy_contract_is_registered_for_e2e() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")

    assert "SIG-UI-018" in E2E_CASE_IDS
    assert "def staging_gpt_briefing_copy_case" in source
    assert 'request.get("page_type") != "briefing_edition"' in source
    assert 'request.get("facts", {}).get("edition")' in source
    assert 'visibleModelWords: /GPT|문구 정리|데이터 요약/.test' in source


def test_gpt_recommendation_detail_isolated_from_live_quote_updates() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def staging_gpt_detail_copy_case", 1)[1].split(
        "def staging_gpt_briefing_copy_case", 1
    )[0]

    assert 'page.route_web_socket(' in case_source
    assert '"**/stocks/quotes*"' in case_source
    assert '"**/stocks/105560/quote*"' in case_source
    assert "content?.dataset.summaryDisplay === 'ready'" in case_source


def test_ai_signal_live_return_contract_is_registered_for_e2e() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")

    assert "SIG-CONTRACT-003" in E2E_CASE_IDS
    assert "live_return_contract = page.evaluate(" in source
    assert "quote('005930', 10, 105000" in source
    assert "quote('005930', 11, 106000" in source
    assert "quote('005930', 9, 109000" in source
    assert "status: 'fallback'" in source
    assert "status: 'recovered'" in source
    assert 'ariaLive' in source and 'ariaAtomic' in source


def test_stock_detail_e2e_waits_for_async_market_session_metadata() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def search_stock_case", 1)[1].split(
        "def signal_filter_case", 1
    )[0]

    assert "state.currentDashboard?.quote" in case_source
    assert "#stock-market-status-label" in case_source
    assert "market_snapshot_handle = page.wait_for_function(" in case_source
    assert "displayedPrice === price" in case_source
    assert "displayedSession.includes(sessionLabel)" in case_source
    assert "observed_quote = market_snapshot_handle.json_value()" in case_source
    assert "displayed_session: displayedSession" in case_source
    assert '_assert_stock_quote_text(detail_text, {"name": samsung["name"]})' in case_source
    assert "_assert_stock_quote_text(detail_text, samsung)" not in case_source
    assert '"observed_quote": observed_quote' in case_source
    assert 'arg=samsung["price"]' not in case_source


def test_ai_signal_e2e_compares_one_live_revision_instead_of_stale_counts() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def signal_filter_case", 1)[1].split(
        "def stock_case", 1
    )[0]

    assert "ui_signal_snapshot = page.evaluate(" in case_source
    assert "normalizedAiSignalItems(state.aiSignalItems).filter(" in case_source
    assert "itemMatchesMarketScope(item, state.marketScope)" in case_source
    assert "domModeCounts" in case_source
    assert "stageCounts" in case_source
    assert "expectedStageCounts" in case_source
    assert "expectedStageCounts['recent-sell'] = aiSignalCompletedTradeItems()" in case_source
    assert 'stage_counts != ui_signal_snapshot["expectedStageCounts"]' in case_source
    assert "Number.isSafeInteger(state.aiSignalRevision)" in case_source
    assert '"ui_snapshot": ui_signal_snapshot' in case_source
    assert 'arg=market_signals["current_count"]' not in case_source
    assert 'ui_signal_snapshot["revision"],' not in case_source
    assert "candidate_scan_contract = page.evaluate(" in case_source
    assert '"label": "시총 상위 150개 탐색 완료"' in case_source
    assert '"detail": "매수 후보 0개 · 매도 대기 0개 · 10개 종목 재검증 중"' in case_source


def test_ai_signal_performance_e2e_treats_zero_trades_as_an_empty_sample() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def signal_performance_overview_case", 1)[1].split(
        "def stock_case", 1
    )[0]

    assert 'missing_state.get("status") != "표본 없음"' in case_source
    assert 'missing_state.get("value") != "-"' in case_source
    assert "성과 표본이 없을 때 빈 표본 상태" in case_source
    assert "성과 표본이 없을 때 집계 중 상태" not in case_source
    assert 'page.locator(\'[data-ai-signal-stage="recent-sell"]\').click()' in case_source
    assert 'summary.completed_trade_items' in case_source
    assert 'completed_list.get("ledgerCount")' in case_source
    assert 'completed_list.get("summaryCount")' in case_source
    assert '"청산일 최신순"' in case_source
    assert '"매도" not in label' in case_source
    assert '"completed_trade_list": completed_list' in case_source


def test_sticky_signal_controls_wait_for_page_load_not_a_stale_snapshot_count() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def stacked_signal_controls_case", 1)[1].split(
        "def home_market_carousel_motion_case", 1
    )[0]

    assert "불러오는 중입니다." in case_source
    assert 'arg=market_signals["current_count"]' not in case_source
    assert 'data-ai-signal-stage="recent-sell"' in case_source
    assert "주의: AI의 매도 타이밍을 무조건 따라가지마세요!" in case_source
    assert "strategy_price_anchor" in case_source
    assert "strategy_price_vertical_order" in case_source
    assert 'price_alignment.get("priceTop")' in case_source
    assert 'price_alignment.get("metaBottom")' in case_source
    assert 'wait_for(state="hidden")' in case_source


def test_home_ai_response_e2e_unhides_the_fixture_parent_section() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def home_watchlist_response_detail_case", 1)[1].split(
        "def home_notification_entry_case", 1
    )[0]

    assert "const personal = document.querySelector(" in case_source
    assert "if (!list || !personal)" in case_source
    assert "state.homeAiSignalsRequestId += 1;" in case_source
    assert "state.aiSignalLoadSequence += 1;" in case_source
    assert "window.clearTimeout(state.homeAiSignalsRetryTimer);" in case_source
    assert "window.clearTimeout(state.aiSignalRevisionTimer);" in case_source
    assert "window.clearTimeout(state.aiSignalReconcileTimer);" in case_source
    assert "state.quoteStreamSignalControlActive = false;" in case_source
    assert "pauseQuoteStreamConnection('checking');" in case_source
    assert "loadHomeAiSignals = async () => false;" in case_source
    assert "renderHomeAiResponse = () => {};" in case_source
    assert "주가에 영향을 줄 핵심 이벤트" not in case_source
    assert "summary_request_count_before_return" in case_source
    assert "requests.length === expectedCount" in case_source
    assert '"change_rate": 1.25' in case_source
    assert '"현재가"' in case_source
    assert '"오늘"' in case_source
    assert '"판단 근거"' in case_source
    assert '"가격 지도"' in case_source
    assert '"상승 흐름 확인선"' in case_source
    assert '"매수가 아님"' in case_source
    assert '!= [["pullback", "breakout", "wait"]]' in case_source
    assert "personal.hidden = false;" in case_source
    assert "window.__qaStockSummaryReleaseQueue = [];" in case_source
    assert "window.__qaReleaseStockSummary = async () =>" in case_source
    assert "window.__qaStockSummaryReleaseQueue.shift()" in case_source
    assert "performance.now() + 5000" in case_source
    assert "window.setTimeout(resolve, 10)" in case_source
    assert case_source.count("window.__qaReleaseStockSummary();") == 3
    assert case_source.index("personal.hidden = false;") < case_source.index(
        'personal.wait_for(state="visible")'
    )
    assert "document.activeElement?.id === expected" in case_source
    assert 'arg="qa-ai-stock-response-row"' in case_source
    assert "timeout=min(int(timeout * 1000), 3_000)" in case_source


def test_us_e2e_removes_home_interest_response_without_stopping_signals() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    case_source = source.split("def us_product_boundary_case", 1)[1].split(
        "return [", 1
    )[0]

    assert "hasHomeAiResponse: Boolean(document.querySelector('#home-ai-response'))" in case_source
    assert "hasHomeAiResponseCopy: document.body.innerText.includes('미국 관심종목 대응')" in case_source
    assert "hasHomeAiResponseTimer: Boolean(state.homeAiResponseRefreshTimer)" in case_source
    assert 'shell["hasHomeAiResponse"]' in case_source
    assert '"/us/market/quant-signals" not in observed_paths' in case_source


def test_stock_detail_e2e_waits_for_visible_news_controls_and_settled_logo() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    stock_case_source = source.split("def stock_case", 1)[1].split(
        "def stock_title_logo_case", 1
    )[0]
    logo_case_source = source.split("def stock_title_logo_case", 1)[1].split(
        "def interest_loading_case", 1
    )[0]

    assert "section?.querySelectorAll('[role=\"tablist\"]')" in stock_case_source
    assert "!node.hidden" in stock_case_source
    assert "style.display !== 'none'" in stock_case_source
    assert "logo?.dataset.stockCode !== fixture.code" in logo_case_source
    assert "image?.complete" in logo_case_source
    assert "image.naturalWidth > 0" in logo_case_source
    assert 'stage=f"{code} 종목명·로고 준비"' in logo_case_source
    assert "quantSignalCurrentState(payload).headline === actual" in stock_case_source
    assert 'document.querySelector("#quant-current-label")' in stock_case_source.replace("'", '"')


def test_layout_and_copy_e2e_cases_isolate_unrelated_market_data_failures() -> None:
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    compact_case_source = source.split("def compact_content_flow_case", 1)[1].split(
        "def community_mobile_shortcut_case", 1
    )[0]
    copy_case_source = source.split("def staging_gpt_detail_copy_case", 1)[1].split(
        "def staging_gpt_briefing_copy_case", 1
    )[0]

    assert '"**/stocks/005930/intraday*"' in compact_case_source
    assert '"source": "qa_fixture"' in compact_case_source
    assert '"**/stock-logos/*.png*"' in copy_case_source
    assert 'Path("app/static/stock-logos/AAPL.png").resolve()' in copy_case_source


@pytest.mark.qa_gate
def test_report_redaction_removes_nested_credentials() -> None:
    payload = redact(
        {
            "authorization": "Bearer do-not-log",
            "nested": {
                "app_secret": "very-secret",
                "message": "GET https://example.test/?token_key=abc123 failed",
                "cookie": "session-cookie-secret",
                "error": "Timeout\n - cookie: sn_invite_access=invite-cookie-secret; extra=private-cookie\nNext line",
                "inline_note": "request sn_write_session=write-cookie-secret failed",
            },
        }
    )
    encoded = json.dumps(payload)

    assert "do-not-log" not in encoded
    assert "very-secret" not in encoded
    assert "abc123" not in encoded
    for secret in ("session-cookie-secret", "invite-cookie-secret", "private-cookie", "write-cookie-secret"):
        assert secret not in encoded
    from app.qa.e2e import _result
    result = _result({}, "TEST", "fail", "cookie: sn_invite_access=invite-cookie-secret", 0)
    assert "invite-cookie-secret" not in result["message"]
    assert encoded.count("[REDACTED]") >= 3


@pytest.mark.qa_gate
def test_gate_report_exercises_current_strategy_invariants(tmp_path: Path) -> None:
    junit = tmp_path / "pytest.xml"
    _write_pytest_junit(junit, _all_mapped_pytest_testcases())
    report = run_data_signal_qa(
        mode="gate",
        base_url="http://testserver",
        pytest_junit=junit,
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert report["schema_version"] == "1.0"
    assert report["strategy_version"] == "position-lifecycle-v8.1"
    assert report["us_strategy_version"] == "position-lifecycle-us-v3-hybrid1"
    assert report["catalog_case_count"] == 185
    assert len(by_id) == len(report["checks"])
    assert by_id["SIG-ENTRY-001"]["status"] == "pass"
    assert by_id["SIG-ENTRY-002"]["status"] == "pass"
    assert by_id["SIG-EXECUTION-002"]["status"] == "pass"
    assert by_id["SIG-EXIT-001"]["status"] == "pass"
    assert by_id["SIG-CONTRACT-001"]["status"] == "pass"
    assert all(by_id[case_id]["status"] == "pass" for case_id in PYTEST_QA_CASE_TESTS)
    assert report["deployment_blocked"] is False


@pytest.mark.qa_gate
def test_mapped_gate_cases_require_their_named_junit_testcases(tmp_path: Path) -> None:
    expected_case_ids = {
        "SIG-PUSH-CONSENT-001",
        "DATA-COM-003",
        "DATA-KR-QUOTE-SESSION-001",
        "DATA-ETF-001",
        "DATA-KR-REGULAR-001",
        "DATA-GLOBAL-002",
        "DATA-COM-008",
        "DATA-COM-005",
        "DATA-COM-006",
        "DATA-COM-007",
        "DATA-DART-001",
        "DATA-KIS-002",
        "DATA-KIS-003",
        "DATA-KIS-008",
        "DATA-KIS-009",
        "DATA-CALENDAR-CONTENT-007",
        "DATA-FUND-RESEARCH-002",
        "DATA-FUND-RESEARCH-003",
        "DATA-US-NEWS-001",
        "DATA-US-NEWS-TABS-001",
        "REC-US-INDEPENDENT-001",
        "DATA-US-UNIVERSE-001",
        "DATA-US-SIGNAL-INPUT-001",
        "DATA-US-EVIDENCE-001",
        "SIG-US-VERSION-001",
        "SIG-US-LIFECYCLE-001",
        "SIG-US-CHASE-001",
        "SIG-US-REENTRY-001",
        "SIG-US-HYBRID-001",
        "SIG-US-SHADOW-001",
        "SIG-US-CONTRACT-001",
        "SIG-US-MCP-001",
        "SIG-US-MIGRATION-001",
        "SIG-CONTRACT-002",
        "SIG-CONTRACT-007",
            "SIG-PUSH-VAPID-001",
        "SIG-PUSH-INTRADAY-001",
        "SIG-PUSH-COMMUNITY-001",
        "SIG-PUSH-COMMUNITY-002",
        "SIG-PUSH-NEWS-001",
        "SIG-KR-SNAPSHOT-CACHE-001",
        "SIG-KR-INTRADAY-ORDER-001",
        "SIG-KR-NO-TRADE-MINUTE-001",
        "SIG-KR-FLAT-REPLAY-001",
        "SIG-KR-FLAT-REPLAY-002",
        "DATA-KR-REGULAR-GAP-001",
        "DATA-KR-REGULAR-PRIORITY-001",
            "DATA-KR-REGULAR-TOSS-001",
            "DATA-KR-REGULAR-AUCTION-001",
            "DATA-KR-REGULAR-KIS-REVISION-001",
            "DATA-KR-REGULAR-DELAYED-AUCTION-001",
        "SIG-KR-REGULAR-VALIDATION-CACHE-001",
            "SIG-EVIDENCE-003",
        "SIG-KR-INTRADAY-PANIC-STRENGTH-001",
        "SIG-KR-INTRADAY-REPLAY-001",
        "SIG-KR-INTRADAY-SEAL-001",
        "SIG-KR-INTRADAY-CORROBORATION-001",
        "SIG-KR-FORWARD-001",
        "SIG-KR-SCOPE-001",
        "SIG-KR-CANDIDATE-RELIABILITY-001",
        "SIG-LIFECYCLE-003",
        "SIG-EXIT-005",
        "SIG-UI-022",
        "SIG-UI-025",
        "SIG-UI-030",
        "SIG-UI-031",
        "SIG-UI-032",
        "SIG-UI-033",
        "SIG-UI-035",
        "SIG-UI-036",
        "SIG-UI-037",
        "SIG-PERF-001",
        "SIG-PERF-US-001",
        "SIG-ENTRY-008",
        "SIG-ENTRY-009",
        "SIG-ENTRY-010",
        "EXEC-TOSS-LIVE-001",
        "EXEC-TOSS-POSITION-GUARD-001",
    }
    expected_case_ids.update({
        "DATA-KR-CURSOR-MINUTE-001",
        "DATA-KRX-NAVER-002",
        "DATA-KRX-NAVER-005",
        "DATA-US-ADR-HALF-CENT-001",
        "DATA-US-ADR-NULL-CLOSE-001",
        "OPS-COST-001",
        "SIG-KR-OBSERVED-ENTRY-001",
        "SIG-KR-NEXT-OPEN-001",
        "SIG-KR-CONFIRMED-PLACEHOLDER-001",
        "SIG-KR-LEGACY-WARMUP-001",
        "SIG-KR-LIVE-ORDER-GUARD-001",
        "SIG-US-EXIT-BOUNDARY-001",
        "SIG-FORWARD-BENCHMARK-001",
    })
    assert set(PYTEST_QA_CASE_TESTS) == expected_case_ids
    assert all(PYTEST_QA_CASE_TESTS.values())
    assert all(
        testcase_id.startswith("tests.") and ".test_" in testcase_id
        for testcase_ids in PYTEST_QA_CASE_TESTS.values()
        for testcase_id in testcase_ids
    )

    junit = tmp_path / "one-test.xml"
    _write_pytest_junit(
        junit,
        ["tests.test_data_signal_qa.test_report_redaction_removes_nested_credentials"],
    )
    report = run_data_signal_qa(
        mode="gate",
        base_url="http://testserver",
        pytest_junit=junit,
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert all(by_id[case_id]["status"] == "fail" for case_id in expected_case_ids)
    assert report["deployment_blocked"] is True


@pytest.mark.qa_gate
def test_mapped_junit_failure_cannot_clear_its_qa_case(tmp_path: Path) -> None:
    failing_testcase = PYTEST_QA_CASE_TESTS["SIG-US-CHASE-001"][0]
    junit = tmp_path / "failed-mapped-test.xml"
    _write_pytest_junit(
        junit,
        _all_mapped_pytest_testcases(),
        statuses={failing_testcase: "failure"},
    )

    report = run_data_signal_qa(
        mode="gate",
        base_url="http://testserver",
        pytest_junit=junit,
    )
    by_id = {item["id"]: item for item in report["checks"]}
    chase = by_id["SIG-US-CHASE-001"]

    assert chase["status"] == "fail"
    assert chase["evidence"]["not_passed_testcases"] == {
        failing_testcase: "failure"
    }
    assert report["deployment_blocked"] is True


@pytest.mark.qa_gate
def test_p0_failure_blocks_deployment() -> None:
    collector = ResultCollector(load_qa_catalog())
    collector.add("DATA-KRX-NAVER-002", "fail", "stale")
    collector.add("DATA-GLOBAL-002", "warn", "source outage")
    results = collector.results
    p0_failures = [
        item.id for item in results if item.priority == "P0" and item.status == "fail"
    ]

    assert p0_failures == ["DATA-KRX-NAVER-002"]


@pytest.mark.qa_gate
def test_gate_without_pytest_evidence_is_blocked() -> None:
    report = run_data_signal_qa(mode="gate", base_url="http://testserver")

    assert report["deployment_blocked"] is True
    assert report["summary"]["p0_missing"]


class FakeReadOnlyApi:
    quality_price_state = "ready"
    market_signal_items = [
        {
            "code": "005930",
            "signal_date": "2026-08-28",
            "execution_date": "2026-08-28",
            "action": "hold",
            "is_current_holding": True,
            "display_return_kind": "open_position",
            "display_return_rate": "5.0",
            "current": {
                "action": "holding",
                "position_open": True,
                "price": 105000,
                "unrealized_return": 5.0,
                "as_of": "2026-08-29T10:00:00+09:00",
            },
            "holding_context": {
                "return_basis": {
                    "price": "105000",
                    "return_rate": "5.0",
                    "return_rate_per_price": "0.0001",
                }
            },
        }
    ]

    def __init__(self, base_url: str, timeout: float):
        self.base_url = base_url
        self.timeout = timeout

    def close(self) -> None:
        return None

    @staticmethod
    def probe_mobile_external_url(url: object) -> dict[str, object]:
        return {
            "url": str(url),
            "final_url": str(url),
            "http_status": 200,
            "latency_ms": 1,
            "content_type": "text/html",
        }

    @staticmethod
    def _meta(path: str) -> dict[str, object]:
        return {
            "path": path,
            "http_status": 200,
            "latency_ms": 1,
            "content_type": "application/json",
            "cache_control": "no-store",
            "data_state": "ready",
            "data_as_of": "2026-10-03T09:00:00+09:00",
        }

    @staticmethod
    def _us_universe_as_of() -> str:
        from app.services.us_market_calendar import (
            latest_completed_us_market_session,
        )

        return latest_completed_us_market_session().session_date.isoformat()

    def get(self, path: str, **params: object):
        if path == "/push/config":
            return {
                "enabled": True,
                "public_key": "fixture-public-vapid-key",
                "market_scope": "kr",
                "condition_options": [
                    {
                        "id": "market_ai_signal",
                        "description": (
                            "국내장 전일 종가로 확인한 다음 거래일 매수 후보와 "
                            "검증된 매도·수익확정 신호를 알려드립니다."
                        ),
                    },
                ],
            }, self._meta(path)
        if path == "/health":
            return {
                "status": "ok",
                "strategy_version": "position-lifecycle-v8.1",
                "us_strategy_version": "position-lifecycle-us-v3-hybrid1",
                "us_dashboard_version": "20261204us175",
                "us_market_enabled": True,
            }, self._meta(path)
        if path == "/readyz":
            return {
                "status": "ok",
                "database_ok": True,
                "us_strategy_version": "position-lifecycle-us-v3-hybrid1",
                "us_dashboard_version": "20261204us175",
                "us_market_enabled": True,
            }, self._meta(path)
        if path == "/meta/integrations":
            return [{"name": "kis_market_data", "configured": True}], self._meta(path)
        if path == "/meta/signal-data-quality":
            ready = {
                "source": "fixture",
                "state": "ready",
                "coverage_rate": 1.0,
                "latest_date": "2026-08-28",
            }
            return {
                "status": "degraded",
                "strategy_version": "position-lifecycle-v8.1",
                "as_of": "2026-10-08T18:00:00+09:00",
                "intraday_path_seal": {
                    "trade_date": "2026-10-07", "finalized": 1,
                    "pending": 0, "version_mismatch": 0,
                },
                "datasets": {
                    "price": {**ready, "state": self.quality_price_state},
                    "investor_flow": ready,
                    "market_index": ready,
                    "fundamentals": {
                        **ready,
                        "state": "caution",
                        "coverage_rate": 0.84,
                    },
                    "research": {
                        **ready,
                        "api": {"last_success_at": "2026-08-29T09:55:00"},
                    },
                    "disclosure": {
                        **ready,
                        "api": {"last_success_at": "2026-08-29T09:55:00"},
                    },
                    "news": ready,
                    "stock_news": ready,
                    "entry_evidence_snapshot": ready,
                },
                "coherence": {
                    "state": "ready",
                    "signal_window_orphan_stock_codes": {"price": 0, "flow": 0},
                    "future_dated_rows": {
                        "price": 0,
                        "flow": 0,
                        "research": 0,
                        "disclosure": 0,
                    },
                    "malformed_fundamental_snapshots": 0,
                    "flow_normalization": "합계 우선",
                },
                "api_probe": {
                    "items": [
                        {"key": "price", "state": "ready"},
                        {
                            "key": "kis_historical_intraday", "state": "ready",
                            "source": "KIS dated KRX minute chart",
                            "trade_date": "2026-08-29", "points": 382,
                            "first_time": "090000", "last_time": "153000",
                        },
                        {
                            "key": "kis_current_day_intraday", "state": "ready",
                            "source": "KIS current-day KRX minute chart",
                            "trade_date": "2026-10-07", "points": 381,
                            "first_time": "090000", "last_time": "153000",
                            "ohlc": {
                                "open": 100000, "high": 105000,
                                "low": 99000, "close": 103000,
                            },
                        },
                        {"key": "disclosure", "state": "unavailable"},
                        {"key": "news", "state": "ready"},
                    ]
                },
            }, self._meta(path)
        if path == "/stocks/005930/prices":
            return [{
                "trade_date": "2026-10-07", "open": 100000,
                "high": 105000, "low": 99000, "close": 103000,
            }], self._meta(path)
        if path == "/market/quant-signals":
            snapshot_generated_at = datetime.now().astimezone().isoformat()
            filter_versions = (
                "buy-filter-v7.4-baseline",
                "buy-filter-h1",
                "buy-filter-h2",
                "buy-filter-h3",
            )
            return {
                "status": "ready",
                "strategy_version": "position-lifecycle-v8.1",
                "execution_model": "close-confirmed-intraday-trigger-v1",
                "as_of": "2026-08-29T10:00:00+09:00",
                # Live QA has a market-hours freshness gate. Keep the baseline
                # fixture fresh regardless of when this test suite is run;
                # stale/future fixtures override this field explicitly.
                "snapshot_generated_at": datetime.now(KST).isoformat(),
                "signal_revision": 7,
                "signal_revision_as_of": "2026-08-29T10:00:00+09:00",
                "signal_revision_scope": "canonical_market_feed",
                "recent_days": 30,
                "items": self.market_signal_items,
                "performance_summary": {
                    "version": "market-signal-realized-performance-v1",
                    "as_of": "2026-08-29T10:00:00+09:00",
                    "return_basis": "completed_trade_net_of_costs",
                    "one_share_display_version": "kr-one-share-display-v1",
                    "display_aggregation_basis": "one_share_gross_cash_return",
                    "display_cost_basis": "gross_before_costs_tax",
                    "benchmark_basis": "same_market_same_holding_period",
                    "completed_trade_window_days": 30,
                    "completed_trade_items": [
                        {
                            "code": "005930" if index < 2 else f"{index:06d}",
                            "name": "삼성전자" if index < 2 else f"종목 {index}",
                            "market": "KOSPI",
                            "market_scope": "kr",
                            "currency": "KRW",
                            "side": "sell",
                            "event_side": "sell",
                            "signal_date": (
                                date(2026, 8, 28) - timedelta(days=index)
                            ).isoformat(),
                            "entry_date": (
                                date(2026, 8, 20) - timedelta(days=index)
                            ).isoformat(),
                            "execution_date": (
                                date(2026, 8, 29) - timedelta(days=index)
                            ).isoformat(),
                            "price": 100_000 + index,
                            "return_rate": 2.0 if index < 12 else -1.0,
                            "display_return_rate": 2.0 if index < 12 else -1.0,
                            "display_return_kind": "closed_trade",
                            "state_after": "exited",
                            "status": "confirmed",
                        }
                        for index in range(20)
                    ],
                    "windows": {
                        "7d": {
                            "window_days": 7,
                            "completed_trades": 4,
                            "wins": 2,
                            "losses": 2,
                            "breakeven": 0,
                            "win_rate": 50.0,
                            "average_return": -0.25,
                            "one_share_return": -0.10,
                            "one_share_basis_count": 4,
                            "median_return": -0.1,
                            "matched_benchmark_trades": 4,
                            "average_benchmark_return": 0.1,
                            "average_excess_return": -0.35,
                            "sample_state": "limited",
                            "minimum_required_trades": 20,
                        },
                        "15d": {
                            "window_days": 15,
                            "completed_trades": 10,
                            "wins": 6,
                            "losses": 4,
                            "breakeven": 0,
                            "win_rate": 60.0,
                            "average_return": 0.6,
                            "one_share_return": 0.75,
                            "one_share_basis_count": 10,
                            "median_return": 0.4,
                            "matched_benchmark_trades": 10,
                            "average_benchmark_return": 0.2,
                            "average_excess_return": 0.4,
                            "sample_state": "limited",
                            "minimum_required_trades": 20,
                        },
                        "30d": {
                            "window_days": 30,
                            "completed_trades": 20,
                            "wins": 12,
                            "losses": 8,
                            "breakeven": 0,
                            "win_rate": 60.0,
                            "average_return": 1.25,
                            "one_share_return": 1.40,
                            "one_share_basis_count": 20,
                            "median_return": 0.8,
                            "matched_benchmark_trades": 20,
                            "average_benchmark_return": 0.4,
                            "average_excess_return": 0.85,
                            "sample_state": "sufficient",
                            "minimum_required_trades": 20,
                        },
                    },
                },
                "entry_safety_guard": {
                    "version": "market-signal-entry-safety-v1",
                    "active": False,
                    "state": "inactive",
                    "effective_on": None,
                    "window_days": 30,
                    "minimum_required_trades": 20,
                    "completed_trades": 20,
                    "average_return": 1.25,
                    "decisions": [],
                },
                "filter_forward_comparison": {
                    "version": "entry-filter-fixed-cohort-forward-v1",
                    "cohort_market_cap_date": "2026-09-02",
                    "period_start": "2026-09-04",
                    "period_end": "2026-09-28",
                    "execution_model": "close-confirmed-intraday-trigger-v1",
                    "filters": {
                        version: {
                            "symbols": 100,
                            "completed_trades": 12,
                            "win_rate": 58.33,
                            "average_trade_return": 0.5,
                            "average_max_drawdown": -0.2,
                        }
                        for version in filter_versions
                    },
                    "rolling_last_trades": {
                        version: {
                            "requested_trades": 20,
                            "completed_trades": 12,
                            "win_rate": 58.33,
                            "average_trade_return": 0.5,
                        }
                        for version in filter_versions
                    },
                    "promotion_assessment": {
                        "candidate": "buy-filter-h3",
                        "current_active": "buy-filter-h1",
                        "status": "shadow_collecting",
                        "eligible_for_operator_review": False,
                        "automatic_promotion": False,
                        "operator_approval_required": True,
                        "minimum_forward_trades": 40,
                        "minimum_recent_trades": 20,
                        "checks": {
                            "minimum_forward_trades": False,
                            "minimum_recent_trades": False,
                            "positive_recent_expectancy": True,
                            "recent_expectancy_not_below_h1": True,
                            "forward_expectancy_not_below_h1": True,
                            "drawdown_not_worse_than_h1": True,
                        },
                    },
                },
            }, self._meta(path)
        if path == "/market/recommendations":
            return {
                "as_of": "2026-08-29T10:00:00+09:00",
                "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
                "signal_unavailable_count": 0,
                "signal_state": "ready",
                "signal_message": "",
                "candidate_count": 0,
                "qualified_count": 0,
                "pending_count": 0,
                "entered_today_count": 0,
                "items": [],
            }, self._meta(path)
        if path == "/us/market/quant-signals":
            universe_as_of = self._us_universe_as_of()
            return {
                "status": "ready",
                "data_state": "ready",
                "strategy_version": "position-lifecycle-us-v3-hybrid1",
                "baseline_strategy_version": "us-momentum-watch-v1",
                "rollout_mode": "hybrid_forward",
                "hybrid_ledger_ready": True,
                "daily_setup_ready": True,
                "collector_fresh": True,
                "signal_execution_enabled": True,
                "execution_model": "same-session-observed-entry-us-v1",
                "execution_enabled": False,
                "stateful_lifecycle_replay_enabled": True,
                "reentry_runtime_enabled": True,
                "lifecycle_replay_version": "same-session-observed-entry-us-v1",
                "stateful_lifecycle_replay_complete": True,
                "stateful_lifecycle_replay_eligible_count": 98,
                "stateful_lifecycle_replay_completed_count": 98,
                "sector_classification_version": "us-sector-etf-cik-v7",
                "sector_classification_error_count": 0,
                "confirmed_count": 0,
                "preliminary_count": 0,
                "entry_pending_count": 0,
                "new_entries_allowed": True,
                "snapshot_id": (
                    f"position-lifecycle-us-v3-hybrid1:{universe_as_of}:fixture"
                ),
                "snapshot_checksum": "canonical-fixture-checksum",
                "universe_data_state": "ready",
                "universe_count": 100,
                "evaluated_count": 100,
                "data_coverage_count": 100,
                "signal_eligible_count": 98,
                "insufficient_history_count": 2,
                "universe_as_of": universe_as_of,
                "universe_checksum": "fixture-checksum",
                "coverage": {
                    "universe_count": 100,
                    "evaluated_count": 100,
                    "data_coverage_count": 100,
                    "signal_eligible_count": 98,
                    "insufficient_history_count": 2,
                    "history_error_count": 0,
                    "sector_classification_error_count": 0,
                    "coverage_percent": 100.0,
                    "complete": True,
                },
                "methodology": [
                    "분할·배당 수정 OHLC를 사용합니다.",
                    "SPY·QQQ 시장 국면을 확인합니다.",
                    "USD 거래대금 참여도를 확인합니다.",
                ],
                "items": [],
            }, self._meta(path)
        if path == "/us/market/recommendations":
            universe_as_of = self._us_universe_as_of()
            return {
                "status": "ready",
                "data_state": "ready",
                "strategy_version": "position-lifecycle-us-v3-hybrid1",
                "baseline_strategy_version": "us-momentum-watch-v1",
                "sector_classification_version": "us-sector-etf-cik-v7",
                "rollout_mode": "hybrid_forward",
                "hybrid_ledger_ready": True,
                "daily_setup_ready": True,
                "collector_fresh": True,
                "signal_execution_enabled": True,
                "execution_model": "same-session-observed-entry-us-v1",
                "execution_enabled": False,
                "stateful_lifecycle_replay_enabled": True,
                "reentry_runtime_enabled": True,
                "lifecycle_replay_version": "same-session-observed-entry-us-v1",
                "new_entries_allowed": True,
                "recommendation_model_version": (
                    "us-independent-recommendation-v1"
                ),
                "recommendation_selection_rule": (
                    "recommendation_score_ranked_with_terminal_exit_exclusion"
                ),
                "snapshot_id": (
                    f"position-lifecycle-us-v3-hybrid1:{universe_as_of}:fixture"
                ),
                "snapshot_checksum": "canonical-fixture-checksum",
                "universe_count": 100,
                "evaluated_count": 100,
                "data_coverage_count": 100,
                "signal_eligible_count": 98,
                "insufficient_history_count": 2,
                "universe_as_of": universe_as_of,
                "coverage": {
                    "universe_count": 100,
                    "evaluated_count": 100,
                    "data_coverage_count": 100,
                    "signal_eligible_count": 98,
                    "insufficient_history_count": 2,
                    "history_error_count": 0,
                    "sector_classification_error_count": 0,
                    "coverage_percent": 100.0,
                    "complete": True,
                },
                "candidate_count": 1,
                "items": [
                    {
                        "code": "AAPL",
                        "currency": "USD",
                        "action": "추천 후보",
                        "recommendation_score": 92.4,
                        "recommendation_model_version": (
                            "us-independent-recommendation-v1"
                        ),
                        "ai_trade_signal": {
                            "code": "AAPL",
                            "currency": "USD",
                            "current": {
                                "action": "no_signal",
                                "position_open": False,
                                "model_exposure_percent": 0,
                            },
                        },
                    }
                ],
            }, self._meta(path)
        if path == "/us/stocks/NVDA/ai-analysis":
            universe_as_of = self._us_universe_as_of()
            return {
                "code": "NVDA",
                "status": "ready",
                "data_state": "ready",
                "snapshot_id": (
                    f"position-lifecycle-us-v3-hybrid1:{universe_as_of}:fixture"
                ),
                "snapshot_checksum": "canonical-fixture-checksum",
                "new_entries_allowed": True,
                "is_current_universe_member": True,
                "public_evidence_status": "ready",
                "evidence_session_date": universe_as_of,
                "stance": "관망 우선",
                "data_covered": 3,
                "data_total": 3,
                "as_of": f"{universe_as_of}T20:00:00+00:00",
                "current": {"action": "no_signal", "label": "관망"},
                "public_reasons": [
                    {
                        "key": "trend_20d",
                        "label": "20일 가격",
                        "state": "positive",
                        "available": True,
                    },
                    {
                        "key": "trend_60d",
                        "label": "60일 가격",
                        "state": "neutral",
                        "available": True,
                    },
                    {
                        "key": "flow",
                        "label": "거래대금 참여도",
                        "state": "negative",
                        "available": True,
                    },
                ],
            }, self._meta(path)
        if path == "/stocks/005930":
            return {
                "code": "005930",
                "name": "삼성전자",
                "market": "KOSPI",
            }, self._meta(path)
        if path == "/stocks/005930/dashboard":
            return {
                "code": "005930",
                "stock": {"code": "005930"},
                "quote": {"market_cap": 1_578_000_000_000_000},
            }, self._meta(path)
        if path == "/stocks/005930/quote":
            observed = datetime.now(KST)
            regular = is_korea_regular_market_session(observed)
            return {
                "code": "005930",
                "price": 100,
                "as_of": observed.isoformat() if regular else "2026-08-29T10:00:00+09:00",
                "market_state": "regular" if regular else "closed",
                "quote": {
                    "price": 100,
                    "market_session": "integrated_regular" if regular else "closed",
                },
            }, self._meta(path)
        if path == "/stocks/005930/intraday":
            observed = datetime.now(KST)
            regular = is_korea_regular_market_session(observed)
            minute = observed - timedelta(minutes=1)
            return {
                "source": "fixture",
                "market_state": "regular" if regular else "closed",
                "trade_date": observed.date().isoformat() if regular else "2026-08-29",
                "points": [
                    {
                        "trade_date": minute.strftime("%Y%m%d") if regular else "20260829",
                        "trade_time": minute.strftime("%H%M%S") if regular else "100000",
                        "price": 100,
                    },
                ],
            }, self._meta(path)
        if path == "/stocks/247540/intraday":
            return {
                "source": "unavailable",
                "as_of": "2026-10-08T08:30:00+09:00",
                "market_state": "closed",
                "trade_date": None,
                "points": [],
            }, self._meta(path)
        if path == "/stocks/005930/community-feed":
            return {
                "code": "005930",
                "name": "삼성전자",
                "mode": str(params.get("mode") or "latest"),
                "providers": [
                    {
                        "key": "naver_board",
                        "source": "naver_finance_board",
                        "configured": True,
                        "message": "최근 글 1건",
                        "items": [
                            {
                                "post_id": "429247260",
                                "title": "삼성전자 최신 의견",
                                "author_name": "개미투자자",
                                "like_count": 12,
                                "view_count": 345,
                                "reply_count": 7,
                                "url": "https://m.stock.naver.com/domestic/stock/005930/discussion/429247260",
                            }
                        ],
                    }
                ],
            }, self._meta(path)
        if path == "/us/stocks/WMB/dashboard":
            return {
                "symbol": "WMB",
                "name": "Williams Companies Inc. (The)",
                "sentiment": {
                    "domestic_items": [],
                    "overseas_items": [{
                        "title": "Williams Companies (WMB) Debt Deal Puts Its Valuation Story Back In Focus",
                        "source": "Yahoo Finance",
                        "press_name": "Simply Wall St.",
                        "url": "https://finance.yahoo.com/news/williams-companies-wmb-debt-deal",
                        "detail_url": "https://finance.yahoo.com/news/williams-companies-wmb-debt-deal",
                        "published_at": datetime.now(UTC).isoformat(),
                    }],
                },
            }, self._meta(path)
        if path == "/us/stocks/WMB/community-feed":
            return {
                "code": "WMB",
                "name": "Williams Companies Inc. (The)",
                "mode": "latest",
                "providers": [
                    {
                        "key": "naver_board",
                        "source": "naver_world_stock_board",
                        "configured": True,
                        "message": "최근 글 1건",
                        "items": [
                            {
                                "post_id": "429388394",
                                "title": "윌리엄스 컴퍼니즈 실적 요약",
                                "author_name": "미국주식러",
                                "url": "https://m.stock.naver.com/worldstock/stock/WMB/discussion/429388394",
                            }
                        ],
                    }
                ],
            }, self._meta(path)
        if path == "/stocks/005930/quant-signals":
            return {
                "strategy_version": "position-lifecycle-v8.1",
                "data_state": "ready",
                "current": {"action": "hold"},
                "as_of": "2026-08-29T10:00:00+09:00",
            }, self._meta(path)
        if path == "/realtime/status":
            return {
                "public_quote_channels": {
                    "max_codes_per_client": 64,
                    "unique_codes": 0,
                    "kis_realtime_codes": 0,
                    "fallback_codes": 0,
                    "kis_session_codes": 0,
                    "idle_grace_active": False,
                    "idle_grace_seconds": 60,
                    "contention_backoff_seconds": 30,
                    "min_broadcast_interval_ms": 1000,
                },
                "connections": {"total": 0},
            }, self._meta(path)
        if path == "/market/indices":
            return {
                "items": [
                    {"code": "KOSPI", "current": 2700},
                    {"code": "KOSDAQ", "current": 860},
                ],
                "status": "ready",
            }, self._meta(path)
        if path == "/research-reports":
            return [
                {
                    "source": "stockhub",
                    "external_id": "stockhub-16331",
                    "stock_code": "000660",
                    "detail_url": "https://www.stockhub.kr/stock/000660",
                    "pdf_url": None,
                },
                {
                    "source": "naver_finance",
                    "external_id": "96025",
                    "stock_code": "000660",
                    "detail_url": "https://m.stock.naver.com/domestic/stock/000660/research/96025",
                    "pdf_url": None,
                },
            ], self._meta(path)
        if path == "/disclosures":
            return [
                {
                    "source": "dart_api",
                    "external_id": "20260923900787",
                    "stock_code": "473050",
                    "detail_url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260923900787",
                }
            ], self._meta(path)
        if path == "/market/global-assets":
            return {
                "items": [
                    {"code": "SP500"},
                    {"code": "NASDAQ"},
                    {"code": "SOX"},
                    {"code": "DOW"},
                ],
                "status": "ready",
            }, self._meta(path)
        if path in {"/news-items", "/stocks/005930/news-items"}:
            meta = {
                **self._meta(path),
                "cache_control": "no-store, no-cache, must-revalidate",
            }
            if path.endswith("/news-items") and path.startswith("/stocks/"):
                meta["data_state"] = "ready"
                meta["data_as_of"] = datetime.now(UTC).isoformat()
            return [
                {
                    "source": "naver_finance",
                    "external_id": "015:fixture",
                    "title": "최신 반도체 뉴스",
                    "published_at": datetime.now(UTC).isoformat(),
                }
            ], meta
        if path == "/us.webmanifest":
            return {
                "name": "비밀노트 미국증시",
                "scope": "/us",
                "start_url": "/us?view=home",
            }, self._meta(path)
        if path == "/us-version":
            return {"version": "20261204us175"}, self._meta(path)
        if path == "/us/stocks/search":
            return [{"code": "AAPL", "name": "Apple"}], self._meta(path)
        if path == "/us/market/trends":
            return {
                "status": "ready",
                "data_state": "live",
                "as_of": datetime.now(UTC).isoformat(),
                "events": [],
                "past_events": [],
                "timeline": [{
                    "id": "us-news-fixture",
                    "title": "뉴욕증시, 반도체 랠리에 강세",
                    "source": "Reuters",
                    "url": "https://news.example/us-market",
                    "published_at": datetime.now(UTC).isoformat(),
                    "impact": "호재",
                    "category": "반도체",
                }],
            }, self._meta(path)
        if path == "/us/stocks/AAPL/dashboard":
            return {"symbol": "AAPL", "as_of": "2026-08-28"}, self._meta(path)
        if path == "/us/stocks/NVDA/dashboard":
            return {
                "symbol": "NVDA",
                "name": "NVIDIA",
                "quote": {"market_cap": 5_491_269_270_000},
            }, self._meta(path)
        if path == "/us/stocks/NVDA/intraday":
            return {
                "source": "fixture",
                "trade_date": "2026-08-28",
                "reference_price": 170.25,
                "points": [
                    {"trade_date": "2026-08-28", "trade_time": "100000", "price": 172.0},
                ],
            }, self._meta(path)
        if path == "/us/fx/usdkrw":
            return {"rate": 1341.36, "source": "fixture"}, self._meta(path)
        return {"items": [], "status": "ready"}, self._meta(path)

    def get_text(self, path: str, **params: object):
        if path == "/us":
            return (
                '<html lang="ko" data-market-universe="us"><head>'
                '<meta name="secret-note-market-universe" content="us" />'
                '<title>비밀노트 | 미국증시</title>'
                '<link href="/assets/dashboard/styles.css?v=20261204us175" />'
                '</head><body><section id="home-view"></section>'
                '<section id="home-ai-response"></section>'
                '<nav id="bottom-nav"></nav>'
                '<script src="/dashboard-app-v170.js?v=20261204us175"></script>'
                '</body></html>',
                self._meta(path),
            )
        if path == "/dashboard-app-v170.js":
            return (
                'const IS_US_ONLY_PRODUCT = PRODUCT_MARKET_UNIVERSE === "us";\n'
                'const US_MARKET_ENABLED = PRODUCT_MARKET_UNIVERSE !== "kr";\n'
                'const requestedMarketScopeValue = IS_US_ONLY_PRODUCT\n  ? "us"\n'
                '  : PRODUCT_MARKET_UNIVERSE === "kr"\n    ? "kr"\n'
                'if (!US_MARKET_ENABLED) return null;\n'
                'const PRODUCT_VERSION_ENDPOINT = IS_US_ONLY_PRODUCT ? "/us-version" : "/dashboard-version";\n'
                'liveUrl("/market/global-assets?limit=30");\n'
                'document.getElementById("home-ai-response")?.remove();\n'
                'if (IS_US_ONLY_PRODUCT || state.view !== "home") return;\n'
                'stockNewsTabTouched: false;\n'
                'collections.domestic.length === 0;\n'
                'collections.overseas.length > 0;\n'
                'state.stockNewsTabTouched = true;\n'
                'timeZone: "Asia/Seoul"; 한국시간;',
                self._meta(path),
            )
        if path == "/assets/staging/toss-ia.js":
            return (
                'feedModes.dataset.feedColumns = stagingUsMarketContext ? "2" : "3";',
                self._meta(path),
            )
        if path == "/assets/staging/toss-fidelity.css":
            return (
                'body[data-staging-ia="tds-video"] '
                '.staging-feed-modes[data-feed-columns="2"] {'
                'grid-template-columns: repeat(2, minmax(0, 1fr)) !important}'
                '.staging-feed-panels { min-height: 0 !important; }',
                self._meta(path),
            )
        assert path == "/dashboard"
        return (
            '<html lang="ko" data-market-universe="kr"><head>'
            '<meta name="secret-note-market-universe" content="kr" />'
            '<title>비밀노트 | 국내증시</title>'
            '<link href="/assets/dashboard/styles.css?v=20261204v605" />'
            '</head><body><section id="home-view"></section>'
            '<section id="home-ai-response"></section>'
            '<nav id="bottom-nav"></nav>'
            '<script src="/dashboard-app-v170.js?v=20261204v605"></script>'
            '</body></html>',
            self._meta(path),
        )

    def post_json(self, path: str, payload: dict[str, object]):
        assert path == "/ai/page-summary"
        fallback = dict(payload["fallback"])
        return 200, {
            **fallback,
            "generation_mode": "rules",
            "model_name": None,
            "generation_note": "fixture fallback",
            "prompt_version": "staging-page-summary-v12",
            "cache_hit": False,
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "estimated_cost_usd": None,
        }, self._meta(path)


@pytest.mark.qa_live
def test_live_link_audit_rejects_mobile_blocked_stockhub_board(monkeypatch) -> None:
    from app.qa import runner

    class BrokenResearchLinkApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/research-reports":
                return [
                    {
                        "source": "stockhub",
                        "external_id": "stockhub-16331",
                        "stock_code": "000660",
                        "detail_url": "https://www.db-fi.com/bbs/board.php?bo_table=research",
                        "pdf_url": None,
                    }
                ], self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", BrokenResearchLinkApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(
        mode="live",
        surface="dashboard",
        base_url="https://fixture-staging.test",
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["DATA-FUND-RESEARCH-003"]["status"] == "fail"
    assert by_id["DATA-FUND-RESEARCH-003"]["evidence"]["external_id"] == (
        "stockhub-16331"
    )
    assert by_id["DATA-DART-001"]["status"] == "pass"


@pytest.mark.qa_live
def test_live_us_surface_runs_full_data_contract_and_product_boundary(
    monkeypatch,
) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(
        mode="live",
        surface="us",
        base_url="https://fixture-staging.test",
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert report["surface"] == "us"
    assert by_id["SIG-UI-031"]["status"] == "pass"
    assert by_id["DATA-US-NEWS-001"]["status"] == "pass"
    assert by_id["DATA-US-NEWS-TABS-001"]["status"] == "pass"
    assert by_id["SIG-US-CONTRACT-001"]["status"] == "pass"
    assert by_id["DATA-US-UNIVERSE-001"]["status"] == "pass"
    assert report["deployment_blocked"] is False


def test_us_ui_e2e_version_check_honors_only_the_expected_gateway_prefix():
    from app.qa.e2e import _us_current_shell_assets

    for gateway in (False, True):
        prefix = "/us-gateway" if gateway else ""
        shell = {
            "commonCss": f"{prefix}/assets/dashboard/styles.css?v=current&build=current",
            "commonScript": f"{prefix}/dashboard-app-v170.js?v=current",
        }
        assert _us_current_shell_assets(shell, "current", gateway_expected=gateway)
        assert not _us_current_shell_assets(shell, "current", gateway_expected=not gateway)
        assert not _us_current_shell_assets(shell, "next", gateway_expected=gateway)
        for key in shell:
            for invalid in (None, shell[key].replace("v=current", "v=current-old"), shell[key] + "&v=stale"):
                assert not _us_current_shell_assets({**shell, key: invalid}, "current", gateway_expected=gateway)


def test_us_ui_asset_version_requires_exact_unambiguous_value():
    from app.qa.runner import current_asset_version, shell_asset_version

    for value, expected in [
        (None, False),
        ("", False),
        ("/dashboard-app-v170.js?v=current", True),
        ("/dashboard-app-v170.js?build=current&v=current", True),
        ("/dashboard-app-v170.js?v=current-old", False),
        ("/dashboard-app-v170.js?v=current&v=stale", False),
        ("/dashboard-app-v170.js?v=stale", False),
        ("/assets/nasdaq/app.js?v=current", False),
        ("https://other.test/dashboard-app-v170.js?v=current", False),
    ]:
        assert current_asset_version(value, "/dashboard-app-v170.js", "current") is expected
        if value is not None:
            shell = f'<script src="{value}"></script>'
            assert shell_asset_version(shell, "src", "/dashboard-app-v170.js", "current") is expected
            assert shell_asset_version(shell * 2, "src", "/dashboard-app-v170.js", "current") is False


@pytest.mark.qa_live
def test_live_us_surface_rejects_a_stale_uiux_build_even_when_its_endpoints_agree(
    monkeypatch,
) -> None:
    from app.qa import runner
    from app.main import US_DASHBOARD_CLIENT_VERSION

    stale_version = "20261014us148"

    class StaleUsUiApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path in {"/health", "/readyz"}:
                return {**payload, "us_dashboard_version": stale_version}, meta
            if path == "/us-version":
                return {"version": stale_version}, meta
            return payload, meta

        def get_text(self, path: str, **params: object):
            payload, meta = super().get_text(path, **params)
            if path == "/us":
                return payload.replace(US_DASHBOARD_CLIENT_VERSION, stale_version), meta
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", StaleUsUiApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(
        mode="live",
        surface="us",
        base_url="https://fixture-staging.test",
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["DATA-COM-002"]["status"] == "pass"
    assert by_id["SIG-UI-031"]["status"] == "fail"
    assert "UIUX 번들 버전" in by_id["SIG-UI-031"]["message"]
    assert by_id["SIG-UI-031"]["evidence"]["expected_client_version"] == US_DASHBOARD_CLIENT_VERSION
    assert by_id["SIG-UI-031"]["evidence"]["endpoint_client_version"] == stale_version
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_us_gateway_live_requires_dedicated_shell_assets_and_api(monkeypatch) -> None:
    from app.qa import runner

    class GatewayApi(FakeReadOnlyApi):
        route_enabled = True

        def _gateway_meta(self, path: str) -> dict[str, object]:
            return {
                **self._meta(path),
                "us_market_route": "dedicated-service" if self.route_enabled else None,
            }

        def get(self, path: str, **params: object):
            if path == "/us-version":
                return {"version": "us-test"}, self._gateway_meta(path)
            if path == "/us/market/quant-signals":
                return {"items": []}, self._gateway_meta(path)
            return super().get(path, **params)

        def get_text(self, path: str, **params: object):
            if path == "/us":
                return (
                    '<meta name="secret-note-market-universe" content="us" />'
                    '<link href="/us-gateway/assets/dashboard/styles.css?v=us-test" />'
                    '<script src="/us-gateway/dashboard-app-v170.js?v=us-test"></script>',
                    self._gateway_meta(path),
                )
            if path == "/us-gateway/assets/us-public-bridge.js":
                return 'window.__US_PUBLIC_GATEWAY__ = prefix;', self._gateway_meta(path)
            return super().get_text(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", GatewayApi)
    report = run_data_signal_qa(
        mode="live", surface="us-gateway", base_url="https://fixture-staging.test"
    )
    assert report["summary"]["p0_failures"] == []
    assert report["checks"][0]["id"] == "DATA-COM-006"
    assert report["checks"][0]["status"] == "pass"

    GatewayApi.route_enabled = False
    blocked = run_data_signal_qa(
        mode="live", surface="us-gateway", base_url="https://fixture-staging.test"
    )
    assert blocked["summary"]["p0_failures"] == ["DATA-COM-006"]


@pytest.mark.qa_gate
def test_us_gateway_e2e_normalizes_news_api_path_without_hiding_bypass() -> None:
    gateway_url = "https://fixture-staging.test/us-gateway/us/market/trends?limit=10"
    bypass_url = "https://fixture-staging.test/us/market/trends?limit=10"
    assert _us_observed_path(gateway_url, gateway_expected=True) == "/us/market/trends"
    assert _us_observed_path(bypass_url, gateway_expected=True) == "/us/market/trends"
    assert _us_observed_path(gateway_url, gateway_expected=False) == (
        "/us-gateway/us/market/trends"
    )


@pytest.mark.qa_live
def test_us_live_accepts_confirmed_model_holdings_and_exits(monkeypatch) -> None:
    from app.qa import runner

    class ModelLifecycleApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/us/market/quant-signals":
                holding = {
                    "code": "MSFT", "currency": "USD", "market_cap_rank": 4,
                    "status": "confirmed", "is_preliminary": False,
                    "current": {"action": "holding", "position_open": True,
                                "model_exposure_percent": "100.00"},
                    "public_reasons": [
                        {"key": key, "available": True}
                        for key in ("trend_20d", "trend_60d", "flow")
                    ],
                }
                exited = {
                    **holding, "code": "NVDA", "market_cap_rank": 1,
                    "current": {"action": "exited", "position_open": False,
                                "model_exposure_percent": "0.00"},
                }
                payload = {**payload, "items": [holding, exited], "confirmed_count": 1}
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", ModelLifecycleApi)
    report = run_data_signal_qa(
        mode="live", surface="us", base_url="https://fixture-staging.test"
    )
    by_id = {item["id"]: item for item in report["checks"]}
    assert by_id["SIG-US-CONTRACT-001"]["status"] == "pass", by_id["SIG-US-CONTRACT-001"]


@pytest.mark.qa_live
def test_us_live_rejects_inconsistent_model_exposure(monkeypatch) -> None:
    from app.qa import runner

    class BrokenExposureApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/us/market/quant-signals":
                payload = {
                    **payload,
                    "items": [{
                        "code": "MSFT", "currency": "USD", "market_cap_rank": 4,
                        "status": "confirmed", "is_preliminary": False,
                        "current": {"action": "holding", "position_open": True,
                                    "model_exposure_percent": "0.00"},
                        "public_reasons": [
                            {"key": key, "available": True}
                            for key in ("trend_20d", "trend_60d", "flow")
                        ],
                    }],
                    "confirmed_count": 1,
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", BrokenExposureApi)
    report = run_data_signal_qa(
        mode="live", surface="us", base_url="https://fixture-staging.test"
    )
    by_id = {item["id"]: item for item in report["checks"]}
    assert by_id["SIG-US-CONTRACT-001"]["status"] == "fail"
    assert "MSFT" in by_id["SIG-US-VERSION-001"]["evidence"]["invalid_items"]


@pytest.mark.qa_live
def test_domestic_live_skips_us_snapshot_when_collector_disabled(monkeypatch) -> None:
    from app.qa import runner

    class DomesticOnlyApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/us/market/quant-signals":
                raise AssertionError("domestic live must not request the US snapshot")
            payload, meta = super().get(path, **params)
            if path in {"/health", "/readyz"}:
                payload = {**payload, "us_market_enabled": False}
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", DomesticOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(
        mode="live", surface="dashboard", base_url="https://fixture-staging.test"
    )
    by_id = {item["id"]: item for item in report["checks"]}
    for case_id in (
        "SIG-US-VERSION-001", "DATA-US-UNIVERSE-001",
        "DATA-US-SIGNAL-INPUT-001", "DATA-US-EVIDENCE-001",
        "SIG-US-CONTRACT-001", "REC-US-INDEPENDENT-001", "SIG-UI-022",
    ):
        assert by_id[case_id]["status"] == "skip"
        assert by_id[case_id]["evidence"]["us_market_enabled"] is False


def test_domestic_live_continues_all_domestic_checks_when_us_service_is_off(monkeypatch) -> None:
    from app.qa import runner

    us_requests = []

    class DomesticOnlyApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path.startswith("/us") or (path == "/push/config" and params.get("market_scope") == "us"):
                us_requests.append(path)
            return super().get(path, **params)

        def get_text(self, path: str, **params: object):
            if path.startswith("/us"):
                us_requests.append(path)
            return super().get_text(path, **params)

    monkeypatch.setenv("QA_US_SERVICE_ENABLED", "false")
    monkeypatch.setattr(runner, "ReadOnlyApi", DomesticOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", surface="dashboard", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert us_requests == []
    for case_id in ("DATA-COM-006", "DATA-GLOBAL-002", "SIG-US-VERSION-001"):
        assert by_id[case_id]["status"] == "skip"
    for case_id in ("SIG-UI-025", "SIG-UI-026", "SIG-PUSH-COMMUNITY-002"):
        assert by_id[case_id]["status"] == "pass"


@pytest.mark.qa_live
def test_live_us_contract_accepts_confirmed_model_lifecycle_items(monkeypatch) -> None:
    """Live QA must distinguish model holds/exits from preliminary entries."""

    from app.qa import runner

    reasons = [
        {"key": "trend_20d", "available": True},
        {"key": "trend_60d", "available": True},
        {"key": "flow", "available": True},
    ]

    class ModelLifecycleUsApi(FakeReadOnlyApi):
        confirmed_count = 3

        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path != "/us/market/quant-signals":
                return payload, meta
            return {
                **payload,
                "confirmed_count": self.confirmed_count,
                "preliminary_count": 1,
                "entry_pending_count": 0,
                "items": [
                    {
                        "code": "AAPL",
                        "currency": "USD",
                        "status": "confirmed",
                        "is_preliminary": False,
                        "market_cap_rank": 1,
                        "public_reasons": reasons,
                        "current": {
                            "action": "holding",
                            "position_open": True,
                            "model_exposure_percent": "100.00",
                        },
                    },
                    {
                        "code": "MSFT",
                        "currency": "USD",
                        "status": "preliminary",
                        "is_preliminary": True,
                        "market_cap_rank": 2,
                        "public_reasons": reasons,
                        "current": {
                            "action": "full_exit_pending",
                            "position_open": True,
                            "model_exposure_percent": "100.00",
                        },
                    },
                    {
                        "code": "NVDA",
                        "currency": "USD",
                        "status": "confirmed",
                        "is_preliminary": False,
                        "market_cap_rank": 3,
                        "public_reasons": reasons,
                        "current": {
                            "action": "exited",
                            "position_open": False,
                            "model_exposure_percent": "0.00",
                        },
                    },
                    {
                        "code": "BUD", "currency": "USD", "status": "confirmed",
                        "is_preliminary": False, "market_cap_rank": 4,
                        "public_reasons": reasons,
                        "current": {"action": "partially_exited", "position_open": True,
                                    "model_exposure_percent": "50.00"},
                    },
                ],
            }, meta

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", ModelLifecycleUsApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(
        mode="live",
        surface="us",
        base_url="https://fixture-staging.test",
    )
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-US-VERSION-001"]["status"] == "pass"
    assert by_id["SIG-US-CONTRACT-001"]["status"] == "pass"
    evidence = by_id["SIG-US-CONTRACT-001"]["evidence"]
    assert evidence["preliminary_count"] == 1
    assert evidence["confirmed_count"] == 3
    assert evidence["visible_item_count"] == 4
    assert report["deployment_blocked"] is False

    ModelLifecycleUsApi.confirmed_count = 2
    blocked = run_data_signal_qa(mode="live", surface="us", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in blocked["checks"]}
    assert by_id["SIG-US-VERSION-001"]["status"] == "fail"
    assert by_id["SIG-US-VERSION-001"]["evidence"]["confirmed_position_count"] == 3
    assert blocked["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_intraday_push_contract_rejects_outdated_notification_copy(
    monkeypatch,
) -> None:
    from app.qa import runner

    class OutdatedPushCopyApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/push/config":
                payload = {
                    **payload,
                    "condition_options": [
                        {
                            "id": "market_ai_signal",
                            "description": "국내장 장중 예비·장 마감 확정 신호를 알려드립니다.",
                        }
                    ],
                }
            return payload, meta

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", OutdatedPushCopyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-PUSH-INTRADAY-001"]["status"] == "fail"
    assert report["deployment_blocked"] is True


def test_next_open_live_qa_keeps_only_verified_previous_close_buy_candidate() -> None:
    from app.qa.runner import KST, _expired_preliminary_market_signal_codes

    opening = datetime(2026, 11, 13, 9, 4, tzinfo=KST)
    candidate = {
        "code": "005930",
        "side": "buy",
        "signal_date": "2026-11-12",
        "status": "preliminary",
        "entry_execution_policy_version": "kr-close-next-open-entry-v1",
        "alert_eligible": True,
        "next_open_candidate_verified": True,
    }
    check = _expired_preliminary_market_signal_codes
    assert check([candidate], "2026-11-12", opening) == []
    assert check([candidate], "2026-11-12", opening.replace(hour=9, minute=0)) == []
    assert check([candidate], "2026-11-12", opening.replace(hour=9, minute=10)) == ["005930"]
    assert check([candidate], "2026-11-12", opening.replace(hour=8, minute=59)) == []
    friday_candidate = {**candidate, "signal_date": "2026-11-13"}
    assert check([friday_candidate], "2026-11-13", opening.replace(day=15)) == []
    assert check([friday_candidate], "2026-11-13", opening.replace(day=17)) == ["005930"]
    assert check([candidate], "2026-11-11", opening) == ["005930"]
    for changes in (
        {"signal_date": "2026-11-11"},
        {"side": "sell"},
        {"entry_execution_policy_version": None},
        {"alert_eligible": False},
        {"execution_replay_state": "unverified"},
        {"next_open_candidate_verified": False},
    ):
        assert check([{**candidate, **changes}], "2026-11-12", opening) == ["005930"]
    assert check([{**candidate, "signal_date": "2026-11-13"}], "2026-11-13", opening) == []


@pytest.mark.qa_live
@pytest.mark.parametrize("disabled_field", ["enabled", "public_key"])
def test_live_intraday_push_contract_blocks_unconfigured_staging(
    monkeypatch, disabled_field: str
) -> None:
    from app.qa import runner

    class UnconfiguredPushApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/push/config":
                payload = {**payload, disabled_field: False if disabled_field == "enabled" else None}
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", UnconfiguredPushApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-PUSH-INTRADAY-001")
    assert check["status"] == "fail"
    assert check["evidence"]["public_key_present"] is (disabled_field != "public_key")
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_report_distinguishes_allowed_caution_and_source_probe_warning(
    monkeypatch,
) -> None:
    from app.qa import runner

    class ClosedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 8, 8, 30, tzinfo=tz)

    monkeypatch.setattr(sys.modules[__name__], "datetime", ClosedDatetime)
    monkeypatch.setattr(runner, "datetime", ClosedDatetime)
    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(
        runner,
        "_public_websocket_check",
        lambda collector, base_url, timeout, **kwargs: collector.add(
            "DATA-KIS-005", "pass", "fixture websocket"
        ),
    )
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["DATA-FUND-RESEARCH-001"]["status"] == "warn"
    assert by_id["DATA-GLOBAL-003"]["status"] == "warn"
    assert by_id["DATA-KRX-NAVER-002"]["status"] == "pass"
    assert by_id["SIG-UI-025"]["status"] == "pass"
    assert by_id["SIG-PUSH-COMMUNITY-002"]["status"] == "pass"
    assert by_id["SIG-PUSH-COMMUNITY-002"]["evidence"]["condition_disabled"] is True
    watch_map_evidence = by_id["SIG-UI-025"]["evidence"]
    assert watch_map_evidence["domestic"]["market_scope"] == "kr"
    assert watch_map_evidence["domestic"]["market_cap_krw"] == pytest.approx(
        1_578_000_000_000_000
    )
    assert watch_map_evidence["overseas"]["market_scope"] == "us"
    assert watch_map_evidence["overseas"]["market_cap_usd"] == pytest.approx(
        5_491_269_270_000
    )
    assert "fx" not in watch_map_evidence
    assert watch_map_evidence["intraday"]["domestic"]["points"] == 1
    assert watch_map_evidence["intraday"]["overseas"]["reference_price"] == pytest.approx(170.25)
    assert by_id["SIG-UI-026"]["status"] == "pass"
    assert by_id["SIG-UI-026"]["evidence"]["item_count"] == 1
    assert by_id["SIG-PERF-001"]["status"] == "pass"
    assert by_id["SIG-PERF-001"]["evidence"]["windows"]["7d"] == {
        "completed_trades": 4,
        "win_rate": 50.0,
        "average_return": -0.25,
        "one_share_return": -0.10,
        "one_share_basis_count": 4,
        "median_return": -0.1,
        "matched_benchmark_trades": 4,
        "average_excess_return": -0.35,
        "sample_state": "limited",
    }
    assert by_id["SIG-PERF-001"]["evidence"]["windows"]["15d"] == {
        "completed_trades": 10,
        "win_rate": 60.0,
        "average_return": 0.6,
        "one_share_return": 0.75,
        "one_share_basis_count": 10,
        "median_return": 0.4,
        "matched_benchmark_trades": 10,
        "average_excess_return": 0.4,
        "sample_state": "limited",
    }
    assert by_id["SIG-PERF-001"]["evidence"]["windows"]["30d"] == {
        "completed_trades": 20,
        "win_rate": 60.0,
        "average_return": 1.25,
        "one_share_return": 1.40,
        "one_share_basis_count": 20,
        "median_return": 0.8,
        "matched_benchmark_trades": 20,
        "average_excess_return": 0.85,
        "sample_state": "sufficient",
    }
    assert by_id["SIG-PERF-001"]["evidence"]["completed_trade_ledger"] == {
        "window_days": 30,
        "count": 20,
        "latest_execution_date": "2026-08-29",
        "oldest_execution_date": "2026-08-10",
    }
    assert by_id["SIG-ENTRY-008"]["status"] == "pass"
    assert by_id["SIG-ENTRY-008"]["evidence"]["active"] is False
    assert by_id["SIG-ENTRY-009"]["status"] == "pass"
    assert by_id["SIG-ENTRY-009"]["evidence"]["promotion_assessment"][
        "automatic_promotion"
    ] is False
    assert report["market_state"] == "closed"
    assert report["deployment_blocked"] is False


@pytest.mark.qa_live
@pytest.mark.parametrize(
    "failure", ["no_chart", "pending_path", "version_mismatch", "ohlc_mismatch"]
)
def test_live_current_day_minute_seal_blocks_unverified_promotion(
    monkeypatch, failure: str
) -> None:
    from app.qa import runner

    class UnverifiedSealApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                if failure == "no_chart":
                    payload["api_probe"]["items"] = [
                        row for row in payload["api_probe"]["items"]
                        if row["key"] != "kis_current_day_intraday"
                    ]
                elif failure == "pending_path":
                    payload["intraday_path_seal"]["pending"] = 1
                elif failure == "version_mismatch":
                    payload["intraday_path_seal"]["version_mismatch"] = 1
                else:
                    item = next(
                        row for row in payload["api_probe"]["items"]
                        if row["key"] == "kis_current_day_intraday"
                    )
                    item["ohlc"]["close"] += 1000
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", UnverifiedSealApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(
        item for item in report["checks"]
        if item["id"] == "SIG-KR-INTRADAY-SEAL-001"
    )
    assert check["status"] == "fail"
    assert report["deployment_blocked"] is True


@pytest.mark.parametrize("as_of,expected", [
    ("2026-10-13T08:00:00+09:00", "skip"),
    ("2026-10-13T15:39:59+09:00", "skip"),
    ("2026-10-13T15:40:00+09:00", "fail"),
    ("invalid", "fail"),
])
def test_live_preclose_does_not_require_future_close_but_invalid_time_fails(monkeypatch, as_of, expected):
    from app.qa import runner
    class BeforeCloseApi(FakeReadOnlyApi):
        def get(self, path, **params):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                payload["as_of"] = as_of
                payload["api_probe"]["items"] = [row for row in payload["api_probe"]["items"] if row["key"] != "kis_current_day_intraday"]
            return payload, meta
    monkeypatch.setattr(runner, "ReadOnlyApi", BeforeCloseApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    checks = {item["id"]:item for item in report["checks"]}
    assert checks["SIG-KR-INTRADAY-SEAL-001"]["status"] == expected
    assert checks["DATA-KIS-008"]["status"] == "pass"
    if expected == "skip":
        assert checks["SIG-KR-INTRADAY-SEAL-001"]["evidence"]["seal_requirement"] == "pending_today_close_not_verified"


@pytest.mark.qa_live
def test_live_krx_holiday_skips_only_session_dependent_close_evidence(
    monkeypatch,
) -> None:
    from app.qa import runner

    class HolidayApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                payload["as_of"] = "2026-10-09T18:00:00+09:00"
                historical = next(
                    row for row in payload["api_probe"]["items"]
                    if row["key"] == "kis_historical_intraday"
                )
                historical.update(
                    state="invalid", trade_date="2026-10-08",
                    points=380, last_time="151900",
                )
                payload["api_probe"]["items"] = [
                    row for row in payload["api_probe"]["items"]
                    if row["key"] != "kis_current_day_intraday"
                ]
                payload["intraday_path_seal"] = {
                    "trade_date": "2026-10-09",
                    "finalized": 0,
                    "pending": 0,
                    "version_mismatch": 0,
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", HolidayApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    checks = {item["id"]: item for item in report["checks"]}

    for case_id in ("DATA-KIS-008", "SIG-KR-INTRADAY-SEAL-001"):
        assert checks[case_id]["status"] == "skip"
        assert checks[case_id]["evidence"]["market_date"] == "2026-10-09"
        assert checks[case_id]["evidence"]["is_krx_session"] is False
        assert checks[case_id]["evidence"]["calendar_reason"] == "krx_holiday_or_weekend"
    assert report["deployment_blocked"] is False


@pytest.mark.qa_live
def test_live_krx_holiday_still_passes_valid_dated_replay(monkeypatch) -> None:
    from app.qa import runner

    class HolidayWithDatedReplayApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                payload["as_of"] = "2026-10-09T18:00:00+09:00"
                payload["api_probe"]["items"] = [
                    row for row in payload["api_probe"]["items"]
                    if row["key"] != "kis_current_day_intraday"
                ]
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", HolidayWithDatedReplayApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    checks = {item["id"]: item for item in report["checks"]}

    assert checks["DATA-KIS-008"]["status"] == "pass"
    assert checks["DATA-KIS-008"]["evidence"]["replay_source"] == "dated_kis"
    assert checks["SIG-KR-INTRADAY-SEAL-001"]["status"] == "skip"
    assert report["deployment_blocked"] is False


@pytest.mark.qa_live
@pytest.mark.parametrize("closing_volume,expected", [(500, "pass"), (0, "fail")])
def test_live_krx_recent_print_can_complete_zero_volume_chart_seal(
    monkeypatch, closing_volume: int, expected: str
) -> None:
    from app.qa import runner

    class AuctionPrintApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                historical = next(row for row in payload["api_probe"]["items"]
                                  if row["key"] == "kis_historical_intraday")
                historical.update({"state": "invalid", "points": 380,
                                   "last_time": "151900"})
                current = next(row for row in payload["api_probe"]["items"]
                               if row["key"] == "kis_current_day_intraday")
                current.update({"state": "invalid", "points": 391,
                                "non_trade_auction_points": 10, "ohlc": None})
                payload["intraday_path_seal"]["sample"] = {
                    "state": "ready", "source": "kis_rest+ccnl_auction",
                    "points": 381, "first_time": "090000", "last_time": "153000",
                    "closing_trade_volume": closing_volume,
                    "ohlc": {"open": 100000, "high": 105000,
                             "low": 99000, "close": 103000},
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", AuctionPrintApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    checks = {item["id"]: item for item in report["checks"]}
    assert checks["DATA-KIS-008"]["status"] == expected
    assert checks["SIG-KR-INTRADAY-SEAL-001"]["status"] == expected


@pytest.mark.qa_live
def test_live_kis_intraday_chart_rejects_future_market_minutes(monkeypatch) -> None:
    from app.qa import runner

    class FutureMinuteApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/stocks/247540/intraday":
                return {
                    "source": "kis_rest",
                    "as_of": "2026-10-08T08:30:00+09:00",
                    "trade_date": "2026-10-08",
                    "points": [{
                        "trade_date": "20261008", "trade_time": "153000",
                        "price": 100000,
                    }],
                }, self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", FutureMinuteApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-003")
    assert check["status"] == "fail"
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_intraday_push_qa_uses_actual_dispatch_snapshot_scope(monkeypatch) -> None:
    from app.qa import runner
    from app.services.quant_signals import MARKET_SIGNAL_UNIVERSE_LIMIT

    dispatch_requests: list[dict[str, object]] = []

    class RecordingApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/market/quant-signals" and params.get("limit") == 0:
                dispatch_requests.append(params)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", RecordingApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    case = next(
        item for item in load_qa_catalog()["cases"]
        if item["id"] == "SIG-PUSH-INTRADAY-001"
    )
    assert case["inputs"]["dispatch_snapshot_universe_limit"] == MARKET_SIGNAL_UNIVERSE_LIMIT
    assert case["inputs"]["dispatch_snapshot_limit"] == 0
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-PUSH-INTRADAY-001")
    assert check["status"] == "pass"
    assert check["evidence"]["dispatch_universe_limit"] == MARKET_SIGNAL_UNIVERSE_LIMIT
    assert any(
        request.get("universe_limit") == MARKET_SIGNAL_UNIVERSE_LIMIT
        and request.get("recent_days") == 30
        for request in dispatch_requests
    )


@pytest.mark.qa_live
def test_live_intraday_push_qa_rejects_prior_session_preliminary(monkeypatch) -> None:
    from app.qa import runner

    class ExpiredPreliminaryApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/market/quant-signals" and params.get("limit") == 0:
                payload = {
                    **payload,
                    "items": [
                        *payload["items"],
                        {
                            "code": "035720",
                            "signal_date": (
                                datetime.now(KST).date() - timedelta(days=1)
                            ).isoformat(),
                            "status": "preliminary",
                            "is_preliminary": True,
                        },
                    ],
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", ExpiredPreliminaryApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-PUSH-INTRADAY-001")
    assert check["status"] == "fail"
    assert check["evidence"]["expired_preliminary_codes"] == ["035720"]


@pytest.mark.qa_live
def test_live_representative_signal_keeps_p0_open_for_verified_price_only(monkeypatch) -> None:
    from app.qa import runner

    class VerifiedPriceOnlyApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/stocks/005930/quant-signals":
                payload = {
                    **payload,
                    "data_state": "incomplete",
                    "excluded_session_date": "2026-11-06",
                    "current": None,
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", VerifiedPriceOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-002")
    assert check["status"] == "fail"
    assert "검증 대기" in check["message"]
    assert check["evidence"]["excluded_session_date"] == "2026-11-06"


@pytest.mark.qa_live
def test_live_korea_market_session_rejects_previous_close_at_open(monkeypatch) -> None:
    from app.qa import runner

    observed = datetime(2026, 10, 8, 9, 5, tzinfo=runner.KST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed if tz is None else observed.astimezone(tz)

    class PreviousCloseApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/stocks/005930/intraday":
                payload = {**payload, "market_state": "closed"}
            if path == "/stocks/005930/quote":
                payload = {
                    **payload,
                    "quote": {**payload.get("quote", {}), "market_session": "closed"},
                }
            return payload, meta

    monkeypatch.setattr(runner, "datetime", FixedDatetime)
    monkeypatch.setattr(runner, "ReadOnlyApi", PreviousCloseApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-002")
    assert check["status"] == "fail"
    assert "장마감 상태" in check["message"]
    assert report["deployment_blocked"] is True


def _check_live_korea_market_session_minutes_and_quote(
    monkeypatch, stale: bool
) -> None:
    from app.qa import runner

    observed = datetime(2026, 10, 8, 9, 5, tzinfo=runner.KST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed if tz is None else observed.astimezone(tz)

    class FreshSessionApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/stocks/005930/intraday":
                payload = {
                    **payload,
                    "market_state": "regular",
                    "trade_date": "2026-10-08",
                    "points": [
                        {
                            "trade_date": "20261008",
                            "trade_time": "090000" if stale else "090400",
                            "price": 100,
                        }
                    ],
                }
            if path == "/stocks/005930/quote":
                payload = {
                    **payload,
                    "as_of": (
                        "2026-10-08T08:59:00+09:00"
                        if stale else "2026-10-08T09:04:30+09:00"
                    ),
                    "quote": {**payload.get("quote", {}), "market_session": "krx_regular"},
                }
            return payload, meta

    monkeypatch.setattr(runner, "datetime", FixedDatetime)
    monkeypatch.setattr(runner, "ReadOnlyApi", FreshSessionApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-002")
    assert check["status"] == ("fail" if stale else "pass")
    if stale:
        assert "5분 이상" in check["message"]


@pytest.mark.qa_live
def test_live_korea_market_session_accepts_fresh_minutes_and_quote(monkeypatch) -> None:
    _check_live_korea_market_session_minutes_and_quote(monkeypatch, stale=False)


@pytest.mark.qa_live
def test_live_korea_market_session_rejects_stale_minutes_and_quote(monkeypatch) -> None:
    _check_live_korea_market_session_minutes_and_quote(monkeypatch, stale=True)


@pytest.mark.qa_live
def test_live_dated_kis_403_requires_verified_current_day_replay_source(
    monkeypatch,
) -> None:
    from app.qa import runner

    class ForbiddenHistoricalApi(FakeReadOnlyApi):
        current_day_ready = True

        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                for item in payload["api_probe"]["items"]:
                    if item["key"] == "kis_historical_intraday":
                        item.update(
                            state="unavailable", http_status=403,
                            failure_endpoint="oauth_token",
                        )
                if not self.current_day_ready:
                    payload["api_probe"]["items"] = [
                        item for item in payload["api_probe"]["items"]
                        if item["key"] != "kis_current_day_intraday"
                    ]
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", ForbiddenHistoricalApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-008")
    assert check["status"] == "pass"
    assert check["evidence"]["replay_source"] == "sealed_current_day"
    assert check["evidence"]["historical_kis_http_status"] == 403
    assert check["evidence"]["historical_kis_failure_endpoint"] == "oauth_token"
    assert report["deployment_blocked"] is False

    ForbiddenHistoricalApi.current_day_ready = False
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-008")
    assert check["status"] == "fail"
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_dated_kis_accepts_only_verified_latest_completed_session(monkeypatch):
    from app.qa import runner

    class StoredReplayApi(FakeReadOnlyApi):
        stored_day = "2026-11-30"

        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/meta/signal-data-quality":
                payload = json.loads(json.dumps(payload))
                payload["as_of"] = "2026-12-01T06:30:00+09:00"
                payload["api_probe"]["items"] = [
                    {"key": "kis_historical_intraday", "state": "invalid"},
                ]
                payload["completed_regular_session"] = {
                    "code": "005930",
                    "trade_date": self.stored_day,
                    "state": "ready",
                    "source": "kis+naver_krx_closing_auction",
                    "first_time": "090000",
                    "last_time": "153000",
                    "points": 381,
                    "closing_trade_volume": 20,
                }
            return payload, meta

    monkeypatch.setattr(runner, "ReadOnlyApi", StoredReplayApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-008")
    assert check["status"] == "pass"
    assert check["evidence"]["replay_source"] == "verified_stored_completed_session"
    assert check["evidence"]["historical_kis_state"] == "invalid"

    StoredReplayApi.stored_day = "2026-11-27"
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "DATA-KIS-008")
    assert check["status"] == "fail"


@pytest.mark.qa_live
def test_live_intraday_transient_unavailable_recovers_with_bounded_retry(
    monkeypatch,
) -> None:
    from app.qa import runner

    class TransientIntradayApi(FakeReadOnlyApi):
        intraday_calls = 0

        def get(self, path: str, **params: object):
            if path == "/stocks/005930/intraday" and params.get("limit") == "390":
                self.intraday_calls += 1
                if self.intraday_calls < 3:
                    return {"source": "unavailable", "points": []}, self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", TransientIntradayApi)
    monkeypatch.setattr(runner, "sleep", lambda _seconds: None)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-UI-025")

    assert check["status"] == "pass"
    assert check["evidence"]["intraday"]["domestic"]["attempts"] == 3
    assert check["evidence"]["intraday"]["domestic"]["initial_source"] == "unavailable"


@pytest.mark.qa_live
def test_live_intraday_persistent_unavailable_remains_p0(monkeypatch) -> None:
    from app.qa import runner

    class UnavailableIntradayApi(FakeReadOnlyApi):
        intraday_calls = 0

        def get(self, path: str, **params: object):
            if path == "/stocks/005930/intraday" and params.get("limit") == "390":
                self.intraday_calls += 1
                return {"source": "unavailable", "points": []}, self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", UnavailableIntradayApi)
    monkeypatch.setattr(runner, "sleep", lambda _seconds: None)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-UI-025")

    assert check["status"] == "fail"
    assert check["evidence"]["attempts"] == 31
    assert "SIG-UI-025" in report["summary"]["p0_failures"]


@pytest.mark.qa_live
def test_live_intraday_malformed_empty_response_is_not_retried(monkeypatch) -> None:
    from app.qa import runner

    class MalformedIntradayApi(FakeReadOnlyApi):
        intraday_calls = 0

        def get(self, path: str, **params: object):
            if path == "/stocks/005930/intraday" and params.get("limit") == "390":
                self.intraday_calls += 1
                return {"source": "kis_rest", "points": []}, self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", MalformedIntradayApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-UI-025")

    assert check["status"] == "fail"
    assert check["evidence"]["attempts"] == 1
    assert "SIG-UI-025" in report["summary"]["p0_failures"]


@pytest.mark.qa_live
def test_live_report_fails_empty_domestic_community(monkeypatch) -> None:
    from app.qa import runner

    class EmptyCommunityApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/stocks/005930/community-feed":
                return {
                    "code": "005930",
                    "name": "삼성전자",
                    "mode": "latest",
                    "providers": [
                        {
                            "key": "naver_board",
                            "source": "naver_finance_board",
                            "configured": True,
                            "message": "최근 글을 찾지 못했습니다.",
                            "items": [],
                        }
                    ],
                }, self._meta(path)
            return super().get(path, **params)

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", EmptyCommunityApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-UI-026"]["status"] == "fail"
    assert "비어" in by_id["SIG-UI-026"]["message"]


@pytest.mark.qa_live
def test_live_recommendation_contract_accepts_redacted_entered_today_evidence(
    monkeypatch,
) -> None:
    from app.qa import runner

    class PublicEnteredTodayApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/market/recommendations":
                return {
                    "as_of": "2026-08-29T10:00:00+09:00",
                    "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
                    "candidate_count": 1,
                    "qualified_count": 1,
                    "signal_unavailable_count": 0,
                    "signal_state": "ready",
                    "pending_count": 0,
                    "entered_today_count": 1,
                    "items": [
                        {
                            "code": "003550",
                            "action": "관찰",
                            "score_action": "관찰",
                            "recommendation_state": "entered_today",
                            "recommendation_label": "추천 후보",
                            "buy_condition_met": True,
                            "rank": 1,
                            "strategy_entry_price": 118_500,
                            "ai_trade_signal": {
                                "data_state": "ready",
                                "current": {
                                    "action": "entered",
                                    "position_open": True,
                                    "live_observation": False,
                                    "entry_date": "2026-08-29",
                                    "entry_price": 118_500,
                                    "entry_confirmation": None,
                                    "lifecycle": {
                                        "latest_transition": {
                                            "side": "buy",
                                            "transition_date": "2026-08-29",
                                        }
                                    },
                                }
                            },
                        }
                    ],
                }, self._meta(path)
            return super().get(path, **params)

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", PublicEnteredTodayApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-002"]["status"] == "pass", json.dumps(
        by_id["SIG-CONTRACT-002"], ensure_ascii=False
    )
    assert by_id["SIG-CONTRACT-002"]["evidence"]["entered_today_count"] == 1
    assert report["deployment_blocked"] is False


@pytest.mark.qa_live
def test_live_recommendation_contract_accepts_redacted_current_holding(
    monkeypatch,
) -> None:
    from app.qa import runner

    class PublicHoldingApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/market/recommendations":
                return {
                    "as_of": "2026-09-21T16:00:00+09:00",
                    "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
                    "candidate_count": 1,
                    "qualified_count": 1,
                    "signal_unavailable_count": 0,
                    "signal_state": "ready",
                    "pending_count": 0,
                    "entered_today_count": 0,
                    "holding_count": 1,
                    "items": [
                        {
                            "code": "090430",
                            "action": "관찰",
                            "score_action": "관찰",
                            "recommendation_state": "holding",
                            "recommendation_label": "추천 후보",
                            "buy_condition_met": True,
                            "rank": 1,
                            "strategy_entry_price": 129_200,
                            "ai_trade_signal": {
                                "data_state": "ready",
                                "current": {
                                    "action": "holding",
                                    "position_open": True,
                                    "live_observation": False,
                                    "entry_date": "2026-09-15",
                                    "entry_price": 129_200,
                                    "entry_confirmation": None,
                                    "lifecycle": {
                                        "latest_transition": {
                                            "side": "buy",
                                            "transition_date": "2026-09-15",
                                        }
                                    },
                                }
                            },
                        }
                    ],
                }, self._meta(path)
            return super().get(path, **params)

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", PublicHoldingApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-002"]["status"] == "pass", json.dumps(
        by_id["SIG-CONTRACT-002"], ensure_ascii=False
    )
    assert by_id["SIG-CONTRACT-002"]["evidence"]["holding_count"] == 1
    assert report["deployment_blocked"] is False


@pytest.mark.qa_live
@pytest.mark.parametrize("missing_signal", [False, True], ids=["explicit-unavailable", "silent-null"])
def test_live_recommendation_contract_requires_explicit_signal_failure(monkeypatch, missing_signal):
    from app.qa import runner

    class PartialSignalApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/market/recommendations":
                return {
                    "as_of": "2026-11-09T16:00:00+09:00",
                    "selection_rule": "recommendation_score_ranked_with_terminal_exit_exclusion",
                    "candidate_count": 1,
                    "qualified_count": 1,
                    "pending_count": 0,
                    "entered_today_count": 0,
                    "holding_count": 0,
                    "signal_unavailable_count": 0 if missing_signal else 1,
                    "signal_state": "ready" if missing_signal else "partial",
                    "signal_message": "" if missing_signal else "추천 후보 1개의 AI 매매 시그널 근거를 확인하지 못했습니다.",
                    "items": [{
                        "code": "005930", "rank": 1, "action": "관찰",
                        "score_action": "관찰", "recommendation_state": "score_selected",
                        "recommendation_label": "추천 후보", "buy_condition_met": True,
                        "ai_trade_signal": None if missing_signal else {
                            "data_state": "unavailable",
                            "data_message": "이전 장중 매매 기록을 재검증 중입니다.",
                            "as_of": "2026-11-09T16:00:00+09:00",
                            "strategy_version": "position-lifecycle-v8.1",
                            "current": None,
                        },
                    }],
                }, self._meta(path)
            return super().get(path, **params)

    monkeypatch.setattr(runner, "ReadOnlyApi", PartialSignalApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    check = next(item for item in report["checks"] if item["id"] == "SIG-CONTRACT-002")
    assert check["status"] == ("fail" if missing_signal else "pass")
    if not missing_signal:
        assert check["evidence"]["signal_unavailable_count"] == 1


@pytest.mark.qa_live
def test_live_us_contract_blocks_mismatched_canonical_snapshot_identity(
    monkeypatch,
) -> None:
    from app.qa import runner

    class MismatchedUsSnapshotApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path == "/us/market/recommendations":
                payload = {**payload, "snapshot_checksum": "different-checksum"}
            return payload, meta

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", MismatchedUsSnapshotApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-US-CONTRACT-001"]["status"] == "fail"
    assert "different-checksum" in json.dumps(
        by_id["SIG-US-CONTRACT-001"]["evidence"]
    )
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
@pytest.mark.parametrize("with_pending", [False, True])
def test_live_us_contract_fails_closed_for_incomplete_coverage(
    monkeypatch,
    with_pending: bool,
) -> None:
    from app.qa import runner

    class IncompleteUsCoverageApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path not in {
                "/us/market/quant-signals",
                "/us/market/recommendations",
            }:
                return payload, meta
            payload = {
                **payload,
                "status": "degraded",
                "data_state": "degraded",
                "new_entries_allowed": False,
                "data_coverage_count": 99,
                "coverage": {
                    **dict(payload.get("coverage") or {}),
                    "data_coverage_count": 99,
                    "coverage_percent": 99.0,
                    "complete": False,
                },
            }
            if path == "/us/market/quant-signals":
                payload["entry_pending_count"] = 1 if with_pending else 0
                payload["items"] = (
                    [
                        {
                            "code": "AAPL",
                            "currency": "USD",
                            "status": "preliminary",
                            "is_preliminary": True,
                            "market_cap_rank": 1,
                            "current": {
                                "action": "entry_pending",
                                "position_open": False,
                                "model_exposure_percent": 0,
                            },
                        }
                    ]
                    if with_pending
                    else []
                )
            elif with_pending:
                payload["items"] = [
                    {
                        "code": "AAPL",
                        "action": "관심 매수후보",
                        "ai_trade_signal": {
                            "current": {"action": "entry_pending"}
                        },
                    }
                ]
            return payload, meta

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", IncompleteUsCoverageApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    if with_pending:
        assert by_id["SIG-US-CONTRACT-001"]["status"] == "fail"
        assert report["deployment_blocked"] is True
    else:
        assert by_id["SIG-US-CONTRACT-001"]["status"] == "pass"
        assert by_id["DATA-US-EVIDENCE-001"]["status"] == "warn"
        assert "SIG-US-CONTRACT-001" not in report["summary"]["p0_failures"]


@pytest.mark.qa_live
def test_live_us_contract_accepts_fail_closed_stale_public_items(monkeypatch) -> None:
    from app.qa import runner

    unavailable_reasons = [
        {
            "key": key,
            "label": label,
            "state": "unavailable",
            "summary": f"{label} 자료를 확인하고 있습니다.",
            "available": False,
        }
        for key, label in (
            ("trend_20d", "20일"),
            ("trend_60d", "60일"),
            ("flow", "거래대금 참여도"),
        )
    ]
    signal = {
        "code": "IBM",
        "currency": "USD",
        "status": "preliminary",
        "is_preliminary": False,
        "market_cap_rank": 64,
        "public_reasons": unavailable_reasons,
        "current": {
            "action": "no_signal",
            "label": "관망",
            "position_open": False,
            "model_exposure_percent": 0,
        },
    }

    class StaleUsSnapshotApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            payload, meta = super().get(path, **params)
            if path not in {
                "/us/market/quant-signals",
                "/us/market/recommendations",
            }:
                return payload, meta
            payload = {
                **payload,
                "status": "degraded",
                "data_state": "stale",
                "new_entries_allowed": False,
            }
            if path == "/us/market/quant-signals":
                payload["items"] = [signal]
                payload["preliminary_count"] = 1
                payload["entry_pending_count"] = 0
            else:
                payload["items"] = [
                    {
                        "code": "IBM",
                        "currency": "USD",
                        "action": "관망",
                        "ai_trade_signal": signal,
                    }
                ]
                payload["candidate_count"] = 1
            return payload, meta

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", StaleUsSnapshotApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-US-VERSION-001"]["status"] == "pass"
    assert by_id["SIG-US-CONTRACT-001"]["status"] == "pass"
    assert by_id["SIG-UI-022"]["status"] == "pass"
    assert by_id["DATA-US-EVIDENCE-001"]["status"] == "warn"
    assert report["deployment_blocked"] is False

@pytest.mark.qa_live
def test_live_report_blocks_stale_core_price(monkeypatch) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "stale"
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)
    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")

    assert report["deployment_blocked"] is True
    assert "DATA-KRX-NAVER-002" in report["summary"]["p0_failures"]


@pytest.mark.qa_live
def test_live_report_blocks_weekend_refresh_time_promoted_to_signal_time(monkeypatch) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(
        FakeReadOnlyApi,
        "market_signal_items",
        [
            {
                "code": "373220",
                "signal_date": "2026-08-28",
                "signal_at": "2026-08-30T12:38:41+09:00",
                "action": "entry_watch",
                "status": "preliminary",
                "is_preliminary": True,
                "current": {
                    "action": "entry_watch",
                    "as_of": "2026-08-30T12:38:41+09:00",
                    "live_observation": False,
                    "position_open": False,
                },
            }
        ],
    )
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-003"]["status"] == "fail"
    assert "373220" in json.dumps(by_id["SIG-CONTRACT-003"]["evidence"])
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_report_blocks_open_position_without_live_return_basis(monkeypatch) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(
        FakeReadOnlyApi,
        "market_signal_items",
        [
            {
                "code": "005930",
                "signal_date": "2026-08-28",
                "execution_date": "2026-08-28",
                "action": "holding",
                "is_current_holding": True,
                "display_return_kind": "open_position",
                "display_return_rate": 5.0,
                "current": {"action": "holding", "position_open": True},
            }
        ],
    )
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-003"]["status"] == "fail"
    assert "open_position" in json.dumps(by_id["SIG-CONTRACT-003"]["evidence"])
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_report_blocks_closed_trade_return_that_is_not_frozen(monkeypatch) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(
        FakeReadOnlyApi,
        "market_signal_items",
        [
            {
                "code": "005930",
                "signal_date": "2026-08-28",
                "execution_date": "2026-08-28",
                "action": "exited",
                "is_current_holding": False,
                "display_return_kind": "closed_trade",
                "display_return_rate": 7.0,
                "return_rate": 5.0,
                "live_return_rate": 7.0,
                "current": {"action": "exited", "position_open": False},
            }
        ],
    )
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-003"]["status"] == "fail"
    assert "closed_trade" in json.dumps(by_id["SIG-CONTRACT-003"]["evidence"])
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_report_blocks_inconsistent_realtime_fallback_counts(monkeypatch) -> None:
    from app.qa import runner

    class BrokenRealtimeStatusApi(FakeReadOnlyApi):
        def get(self, path: str, **params: object):
            if path == "/realtime/status":
                return {
                    "public_quote_channels": {
                        "max_codes_per_client": 64,
                        "unique_codes": 2,
                        "kis_realtime_codes": 1,
                        "fallback_codes": 0,
                        "min_broadcast_interval_ms": 1000,
                    },
                    "connections": {"total": 1},
                }, self._meta(path)
            return super().get(path, **params)

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(runner, "ReadOnlyApi", BrokenRealtimeStatusApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["DATA-KIS-006"]["status"] == "fail"
    assert by_id["DATA-KIS-006"]["evidence"] == {
        "unique_codes": 2,
        "kis_realtime_codes": 1,
        "fallback_codes": 0,
    }
    assert report["deployment_blocked"] is True


@pytest.mark.qa_live
def test_live_report_blocks_nonholding_signal_outside_recent_window(monkeypatch) -> None:
    from app.qa import runner

    FakeReadOnlyApi.quality_price_state = "ready"
    monkeypatch.setattr(
        FakeReadOnlyApi,
        "market_signal_items",
        [
            {
                "code": "000660",
                "signal_date": "2026-07-01",
                "execution_date": "2026-07-01",
                "action": "exited",
                "is_current_holding": False,
            },
            {
                "code": "005930",
                "signal_date": "2026-07-01",
                "execution_date": "2026-07-01",
                "action": "hold",
                "is_current_holding": True,
            },
        ],
    )
    monkeypatch.setattr(runner, "ReadOnlyApi", FakeReadOnlyApi)
    monkeypatch.setattr(runner, "_public_websocket_check", lambda *args, **kwargs: None)

    report = run_data_signal_qa(mode="live", base_url="https://fixture-staging.test")
    by_id = {item["id"]: item for item in report["checks"]}

    assert by_id["SIG-CONTRACT-004"]["status"] == "fail"
    assert "000660" in json.dumps(by_id["SIG-CONTRACT-004"]["evidence"])
    assert "005930" not in json.dumps(by_id["SIG-CONTRACT-004"]["evidence"])
    assert report["deployment_blocked"] is True


@pytest.mark.qa_gate
def test_cli_writes_gate_json_report(tmp_path: Path) -> None:
    output = tmp_path / "gate.json"
    junit = tmp_path / "pytest.xml"
    _write_pytest_junit(junit, _all_mapped_pytest_testcases())
    result = CliRunner().invoke(
        app,
        [
            "qa",
            "data-signal",
            "--mode",
            "gate",
            "--base-url",
            "http://testserver",
            "--pytest-junit",
            str(junit),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["mode"] == "gate"
    assert payload["deployment_blocked"] is False


@pytest.mark.qa_e2e
def test_e2e_url_builder_keeps_theme_and_view() -> None:
    url = _page_url("https://example.test/", "/dashboard", view="home", theme="dark")
    assert url == "https://example.test/dashboard?view=home&theme=dark"


@pytest.mark.parametrize("surface,gateway", [("us", False), ("us-gateway", True)])
def test_us_e2e_uses_current_shared_product_contract(monkeypatch, surface, gateway):
    from app.qa import e2e
    from app.main import US_DASHBOARD_CLIENT_VERSION

    observed = {}
    def current_product(**kwargs):
        observed.update(kwargs)
        return [{"case_id": "SIG-UI-031", "status": "pass"}]

    monkeypatch.setattr(e2e, "_run_us_e2e_checks", current_product)
    result = e2e.run_e2e_checks(
        catalog=load_qa_catalog(), base_url="https://fixture.test", timeout=20,
        surface=surface,
    )
    assert observed["gateway_expected"] is gateway
    assert result == [{"case_id": "SIG-UI-031", "status": "pass"}]
    cases = {case["id"]: case for case in observed["catalog"]["cases"]}
    for case_id in e2e.US_E2E_CASE_IDS:
        assert "e2e" in cases[case_id]["modes"]
    assert cases["SIG-UI-031"]["inputs"]["route"] == "/us?view=home"
    assert cases["SIG-UI-031"]["inputs"]["client_version"] == US_DASHBOARD_CLIENT_VERSION
    source = Path("app/qa/e2e.py").read_text(encoding="utf-8")
    assert "expected_us_client_version" in source
    assert '_us_current_shell_assets(shell, expected_us_client_version, gateway_expected=gateway_expected)' in source


def test_us_hybrid_signal_quote_checks_observed_minute_and_pending_display():
    row = {"rolloutMode": "hybrid_forward", "quoteState": "fresh",
           "snapshotLiveObservation": True, "snapshotAgeMs": 60_000,
           "snapshotPrice": 105, "snapshotReturn": 1.234,
           "freshness": "recent", "value": "+1.23%"}
    def ready(item, summary="최근 시세 1"):
        return _us_signal_quote_state_ready({"holdingCount": 1, "summary": summary, "rows": [item]})
    assert ready(row)
    for change in ({"snapshotAgeMs": 150001}, {"snapshotAgeMs": -1},
                   {"snapshotLiveObservation": False}, {"snapshotPrice": None},
                   {"snapshotReturn": float("nan")}, {"value": "+9.99%"},
                   {"freshness": "closed"}):
        assert not ready({**row, **change})
    stale = {**row, "snapshotAgeMs": 150001, "freshness": "checking", "value": "현재가 확인 중"}
    assert ready(stale, "확인 중 1")
    assert not ready({**stale, "value": "+1.23%"}, "확인 중 1")
    assert not ready(stale, "최근 시세 1")
    closed = {**row, "snapshotAgeMs": 3600000, "quoteState": "reference", "freshness": "closed"}
    assert ready(closed, "장 마감 1")
    assert not ready(closed, "최근 시세 1")
