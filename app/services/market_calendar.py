from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import re
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from app.services.ttl_cache import TTLCache


KST = ZoneInfo("Asia/Seoul")
NAVER_INDEX_CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
MARKET_SESSION_CACHE = TTLCache(maxsize=2)
MARKET_SESSION_TTL_SECONDS = 60
INVESTOR_FLOW_READY_TIME = time(18, 0)
NAVER_INVESTOR_FLOW_READY_TIME = time(19, 0)


@dataclass(frozen=True)
class KrxSessionHours:
    """Translate a regular market timetable to the session's actual KST clock."""

    delay_hours: int = 0

    @lru_cache(maxsize=160)
    def at(self, hour: int, minute: int = 0) -> time:
        return time(hour + self.delay_hours, minute)

    @lru_cache(maxsize=160)
    def stamp(self, hour: int, minute: int = 0) -> str:
        return self.at(hour, minute).strftime("%H%M%S")


_NORMAL_HOURS = KrxSessionHours()
# KRX's 2026-11-05 CSAT notice shifts both opening and closing by one hour.
_SPECIAL_HOURS = {date(2026, 11, 19): KrxSessionHours(1)}


def krx_session_hours(day: date) -> KrxSessionHours:
    return _SPECIAL_HOURS.get(day, _NORMAL_HOURS)


def _kst_datetime(value: Optional[datetime] = None) -> datetime:
    current = value or datetime.now(KST)
    if current.tzinfo is None:
        return current.replace(tzinfo=KST)
    return current.astimezone(KST)


def _parse_latest_market_session_date(payload: bytes, through: date) -> Optional[date]:
    dates: list[date] = []
    for raw in re.findall(rb'data="(\d{8})\|', payload):
        try:
            parsed = datetime.strptime(raw.decode("ascii"), "%Y%m%d").date()
        except (UnicodeDecodeError, ValueError):
            continue
        if parsed <= through:
            dates.append(parsed)
    return max(dates) if dates else None


def _fetch_latest_market_session_date(through: date) -> Optional[date]:
    response = requests.get(
        NAVER_INDEX_CHART_URL,
        # Collector recovery and deterministic backfills may ask about a
        # completed session several weeks behind today. Ten rows is too short
        # for that lookup and incorrectly turns a valid historical session
        # into ``market_closed``.
        params={"symbol": "KOSPI", "timeframe": "day", "count": "60", "requestType": "0"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=8,
    )
    response.raise_for_status()
    return _parse_latest_market_session_date(response.content, through)


def latest_korea_market_session_date(now: Optional[datetime] = None) -> Optional[date]:
    current = _kst_datetime(now)
    try:
        return MARKET_SESSION_CACHE.get_or_set(
            ("latest_korea_market_session_date", current.date()),
            MARKET_SESSION_TTL_SECONDS,
            lambda: _fetch_latest_market_session_date(current.date()),
        )
    except Exception:
        return None


def latest_completed_korea_market_session_date(now: Optional[datetime] = None) -> Optional[date]:
    """Return the latest session whose end-of-day investor flow should exist.

    Naver's investor table does not expose the current session while trading is
    in progress.  Before its evening publication window, compare flow coverage
    with the latest session through yesterday instead of a potentially stale
    ``daily_price`` table or today's still-forming session.
    """
    current = _kst_datetime(now)
    through = current.date()
    if current.time() < INVESTOR_FLOW_READY_TIME:
        through -= timedelta(days=1)
    lookup_time = datetime.combine(through, time(23, 59, 59), tzinfo=KST)
    return latest_korea_market_session_date(lookup_time)


def latest_published_korea_investor_flow_date(now: Optional[datetime] = None) -> Optional[date]:
    """Return the latest session expected in Naver's investor-flow table.

    Finalized prices become usable before Naver publishes the matching foreign
    and institutional flow table. Keep the flow freshness target on the prior
    session during that publication gap instead of reporting valid stored flow
    data as stale.
    """

    current = _kst_datetime(now)
    through = current.date()
    if current.time() < NAVER_INVESTOR_FLOW_READY_TIME:
        through -= timedelta(days=1)
    lookup_time = datetime.combine(through, time(23, 59, 59), tzinfo=KST)
    return latest_korea_market_session_date(lookup_time)


@lru_cache(maxsize=1)
def _scheduled_krx_calendar():
    import exchange_calendars

    return exchange_calendars.get_calendar("XKRX")


def is_scheduled_korea_market_session_date(target: date) -> bool:
    """Use the exchange schedule before today's closing index bar exists."""

    if target.weekday() >= 5:
        return False
    try:
        return bool(_scheduled_krx_calendar().is_session(target.isoformat()))
    except (TypeError, ValueError):
        return False


def preceding_korea_session(target: date, sessions: int) -> Optional[date]:
    try:
        return _scheduled_krx_calendar().session_offset(target.isoformat(), -sessions).date()
    except (TypeError, ValueError):
        return None


def previous_scheduled_korea_session(target: date) -> Optional[date]:
    """Return the last scheduled session strictly before a calendar date."""
    through = (target - timedelta(days=1)).isoformat()
    try:
        return _scheduled_krx_calendar().date_to_session(through, direction="previous").date()
    except (TypeError, ValueError):
        return None


def is_korea_market_session_date(target: date, now: Optional[datetime] = None) -> bool:
    current = _kst_datetime(now)
    if target.weekday() >= 5 or target > current.date():
        return False
    return is_scheduled_korea_market_session_date(target)


def is_korea_regular_market_session(now: Optional[datetime] = None) -> bool:
    current = _kst_datetime(now)
    return (
        krx_session_hours(current.date()).at(9) <= current.time() <= krx_session_hours(current.date()).at(15, 30)
        and is_korea_market_session_date(current.date(), current)
    )


def is_korea_daily_signal_window(now: Optional[datetime] = None) -> bool:
    current = _kst_datetime(now)
    return (
        krx_session_hours(current.date()).at(15, 40) <= current.time() <= krx_session_hours(current.date()).at(18)
        and is_korea_market_session_date(current.date(), current)
    )
