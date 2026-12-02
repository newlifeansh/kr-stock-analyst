from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from statistics import mean
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from app.config import get_settings
from app.services.public_signal import build_public_signal_reasons
from app.services.stock_dashboard import _chart_analysis, _rate, _round_decimal
from app.services.ttl_cache import TTLCache
from app.services.us_market_calendar import (
    US_SIGNAL_PUBLICATION_GRACE,
    USMarketCalendarUnavailable,
    recent_us_market_session_dates,
    us_market_session as official_us_market_session,
)

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_CHART_FALLBACK_URL = "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_SEARCH_URL = "https://query2.finance.yahoo.com/v1/finance/search"
GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
YAHOO_COOKIE_URL = "https://fc.yahoo.com"
YAHOO_CRUMB_URL = "https://query1.finance.yahoo.com/v1/test/getcrumb"
YAHOO_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
YAHOO_QUOTE_SUMMARY_URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
NASDAQ_QUOTE_DETAIL_URL = "https://api.nasdaq.com/api/quote/{symbol}/{section}"
YAHOO_TIMESERIES_URLS = (
    "https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}",
    "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}",
)
NAVER_NEWS_SEARCH_URL = "https://search.naver.com/search.naver"
NAVER_WORLD_LOCAL_NEWS_URL = "https://m.stock.naver.com/front-api/news/worldStock/local/list"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
US_CACHE = TTLCache(maxsize=2048)
US_TTL_SECONDS = 180
US_QUOTE_OPEN_TTL_SECONDS = 15
US_QUOTE_CLOSED_TTL_SECONDS = 300
US_STOCK_NEWS_MAX_AGE_DAYS = 120
US_STOCK_NEWS_FUTURE_TOLERANCE = timedelta(minutes=15)
US_FX_TTL_SECONDS = 300
US_SECTOR_OPEN_TTL_SECONDS = 30
US_SECTOR_CLOSED_TTL_SECONDS = 300
US_HEADERS = {"User-Agent": "Mozilla/5.0"}
US_RECOMMENDATION_MODEL_VERSION = "us-independent-recommendation-v1"
US_RECOMMENDATION_SELECTION_RULE = (
    "recommendation_score_ranked_with_terminal_exit_exclusion"
)
US_RECOMMENDATION_COMPONENT_WEIGHTS: dict[str, Decimal] = {
    "price_momentum": Decimal("45"),
    "liquidity": Decimal("25"),
    "valuation": Decimal("20"),
    "size_stability": Decimal("10"),
}
US_RECOMMENDATION_MAX_PER_SECTOR_FIRST_PASS = 2
YAHOO_OHLC_BOUND_TOLERANCE = Decimal("0.0025")
NEW_YORK_TZ = ZoneInfo("America/New_York")
KOREA_TZ = ZoneInfo("Asia/Seoul")


def _sec_request_headers() -> dict[str, str]:
    user_agent = str(get_settings().sec_user_agent or "").strip()
    if not re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", user_agent):
        raise ValueError("SEC_USER_AGENT must include a contact email address")
    return {
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
    }

US_FUNDAMENTAL_TYPES: tuple[str, ...] = (
    "trailingPeRatio",
    "quarterlyDilutedEPS",
    "quarterlyTotalRevenue",
    "quarterlyOperatingIncome",
    "quarterlyNetIncome",
    "annualDilutedEPS",
    "annualTotalRevenue",
    "annualOperatingIncome",
    "annualNetIncome",
    "quarterlyStockholdersEquity",
    "annualStockholdersEquity",
    "quarterlyCommonStockEquity",
    "annualCommonStockEquity",
    "quarterlyTangibleBookValue",
    "annualTangibleBookValue",
    "quarterlyOrdinarySharesNumber",
    "annualOrdinarySharesNumber",
    "quarterlyShareIssued",
    "annualShareIssued",
    "quarterlyTotalDebt",
    "annualTotalDebt",
    "quarterlyCashAndCashEquivalents",
    "annualCashAndCashEquivalents",
    "quarterlyTotalAssets",
    "annualTotalAssets",
    "trailingAnnualDividendYield",
    "trailingAnnualDividendRate",
)

US_QUOTE_SUMMARY_MODULES: tuple[str, ...] = (
    "financialData",
    "recommendationTrend",
    "upgradeDowngradeHistory",
)

US_NEWS_POSITIVE_SIGNALS: tuple[tuple[str, int, str], ...] = (
    ("all-time high", 4, "사상 최고가 기대"),
    ("record high", 4, "신고가 기대"),
    ("buy zone", 3, "매수 구간 진입"),
    ("bullish", 3, "강세 의견"),
    ("outperform", 3, "시장 대비 우위"),
    ("upgrade", 3, "투자의견 상향"),
    ("raises price target", 3, "목표가 상향"),
    ("raised price target", 3, "목표가 상향"),
    ("price target raised", 3, "목표가 상향"),
    ("beat estimates", 3, "실적 예상 상회"),
    ("beats estimates", 3, "실적 예상 상회"),
    ("beats expectations", 3, "기대치 상회"),
    ("strong earnings", 3, "실적 호조"),
    ("strong demand", 3, "수요 호조"),
    ("ai demand", 2, "AI 수요"),
    ("growth", 2, "성장 기대"),
    ("surge", 2, "강한 상승"),
    ("jumps", 2, "주가 급등"),
    ("rallies", 2, "상승 랠리"),
    ("gains", 2, "상승"),
    ("wins", 2, "수주/성과"),
    ("joins dow", 2, "지수 편입"),
    ("seat at the dow", 2, "지수 편입"),
    ("dominance", 2, "경쟁력 우위"),
    ("shareholders", 1, "주주가치"),
    ("strategic sense", 1, "전략적 타당성"),
    ("offset higher", 1, "비용 상쇄 가능"),
    ("사상 최고", 4, "사상 최고 기대"),
    ("신고가", 4, "신고가 기대"),
    ("폭등", 3, "강한 상승"),
    ("급등", 3, "강한 상승"),
    ("랠리", 2, "상승 랠리"),
    ("강세", 2, "강세"),
    ("상승", 2, "상승"),
    ("반등", 2, "반등"),
    ("상향", 3, "전망 상향"),
    ("예상 상회", 3, "실적 예상 상회"),
    ("실적 호조", 3, "실적 호조"),
    ("수요 호조", 3, "수요 호조"),
    ("회복", 2, "회복 기대"),
)

US_NEWS_NEGATIVE_SIGNALS: tuple[tuple[str, int, str], ...] = (
    ("downgrade", 3, "투자의견 하향"),
    ("cuts price target", 3, "목표가 하향"),
    ("price target cut", 3, "목표가 하향"),
    ("misses estimates", 3, "실적 예상 하회"),
    ("misses expectations", 3, "기대치 하회"),
    ("weak earnings", 3, "실적 부진"),
    ("profit warning", 4, "실적 경고"),
    ("lawsuit", 3, "소송 리스크"),
    ("probe", 3, "조사 리스크"),
    ("investigation", 3, "조사 리스크"),
    ("antitrust", 3, "반독점 리스크"),
    ("recall", 3, "리콜 리스크"),
    ("tariff", 2, "관세 부담"),
    ("cost pressure", 2, "비용 압박"),
    ("higher costs", 2, "비용 상승"),
    ("falls", 2, "주가 하락"),
    ("falling", 2, "주가 하락"),
    ("drops", 2, "주가 하락"),
    ("trades down", 2, "주가 하락"),
    ("plunges", 3, "급락"),
    ("slumps", 3, "급락"),
    ("overvalued", 3, "고평가 부담"),
    ("bearish", 3, "약세 의견"),
    ("concerns", 2, "우려"),
    ("risk", 1, "리스크"),
    ("delay", 2, "지연"),
    ("years away", 2, "성과 지연"),
    ("without collecting personal data", 1, "개인정보 규제 이슈"),
    ("폭락", 3, "급락"),
    ("급락", 3, "급락"),
    ("하락", 2, "하락"),
    ("약세", 2, "약세"),
    ("하향", 3, "전망 하향"),
    ("예상 하회", 3, "실적 예상 하회"),
    ("실적 부진", 3, "실적 부진"),
    ("둔화", 2, "둔화 우려"),
    ("소송", 3, "소송 리스크"),
    ("조사", 2, "조사 리스크"),
    ("규제", 2, "규제 리스크"),
    ("우려", 2, "우려"),
    ("부담", 1, "부담"),
)
US_COMPANY_SUFFIXES = (
    "incorporated",
    "corporation",
    "company",
    "companies",
    "holdings",
    "holding",
    "limited",
    "class",
    "inc",
    "corp",
    "co",
    "ltd",
    "plc",
    "sa",
)


_FALLBACK_NASDAQ_UNIVERSE: list[dict[str, str]] = [
    {"code": "NVDA", "name": "NVIDIA", "sector": "AI 반도체"},
    {"code": "MSFT", "name": "Microsoft", "sector": "클라우드/AI"},
    {"code": "AAPL", "name": "Apple", "sector": "소비자기기"},
    {"code": "AMZN", "name": "Amazon", "sector": "클라우드/커머스"},
    {"code": "GOOGL", "name": "Alphabet Class A", "sector": "광고/AI"},
    {"code": "GOOG", "name": "Alphabet Class C", "sector": "광고/AI"},
    {"code": "META", "name": "Meta Platforms", "sector": "소셜/AI"},
    {"code": "AVGO", "name": "Broadcom", "sector": "AI 반도체"},
    {"code": "TSLA", "name": "Tesla", "sector": "전기차/AI"},
    {"code": "COST", "name": "Costco", "sector": "유통"},
    {"code": "NFLX", "name": "Netflix", "sector": "콘텐츠"},
    {"code": "AMD", "name": "Advanced Micro Devices", "sector": "반도체"},
    {"code": "PEP", "name": "PepsiCo", "sector": "필수소비재"},
    {"code": "ADBE", "name": "Adobe", "sector": "소프트웨어"},
    {"code": "CSCO", "name": "Cisco", "sector": "네트워크"},
    {"code": "TMUS", "name": "T-Mobile US", "sector": "통신"},
    {"code": "INTU", "name": "Intuit", "sector": "소프트웨어"},
    {"code": "QCOM", "name": "Qualcomm", "sector": "반도체"},
    {"code": "TXN", "name": "Texas Instruments", "sector": "반도체"},
    {"code": "AMAT", "name": "Applied Materials", "sector": "반도체 장비"},
    {"code": "ISRG", "name": "Intuitive Surgical", "sector": "의료기기"},
    {"code": "AMGN", "name": "Amgen", "sector": "바이오"},
    {"code": "BKNG", "name": "Booking Holdings", "sector": "여행"},
    {"code": "HON", "name": "Honeywell", "sector": "산업재"},
    {"code": "VRTX", "name": "Vertex Pharmaceuticals", "sector": "바이오"},
    {"code": "SBUX", "name": "Starbucks", "sector": "소비재"},
    {"code": "PANW", "name": "Palo Alto Networks", "sector": "보안"},
    {"code": "ADP", "name": "Automatic Data Processing", "sector": "서비스"},
    {"code": "MU", "name": "Micron Technology", "sector": "메모리"},
    {"code": "LRCX", "name": "Lam Research", "sector": "반도체 장비"},
    {"code": "ADI", "name": "Analog Devices", "sector": "반도체"},
    {"code": "KLAC", "name": "KLA", "sector": "반도체 장비"},
    {"code": "MELI", "name": "MercadoLibre", "sector": "이커머스"},
    {"code": "GILD", "name": "Gilead Sciences", "sector": "바이오"},
    {"code": "REGN", "name": "Regeneron", "sector": "바이오"},
    {"code": "MDLZ", "name": "Mondelez", "sector": "필수소비재"},
    {"code": "SNPS", "name": "Synopsys", "sector": "EDA"},
    {"code": "CDNS", "name": "Cadence Design", "sector": "EDA"},
    {"code": "CRWD", "name": "CrowdStrike", "sector": "보안"},
    {"code": "PYPL", "name": "PayPal", "sector": "핀테크"},
    {"code": "MAR", "name": "Marriott", "sector": "여행"},
    {"code": "ABNB", "name": "Airbnb", "sector": "여행"},
    {"code": "MRVL", "name": "Marvell Technology", "sector": "AI 반도체"},
    {"code": "ASML", "name": "ASML Holding", "sector": "반도체 장비"},
    {"code": "ARM", "name": "Arm Holdings", "sector": "반도체 IP"},
    {"code": "INTC", "name": "Intel", "sector": "반도체"},
    {"code": "SHOP", "name": "Shopify", "sector": "이커머스"},
    {"code": "CEG", "name": "Constellation Energy", "sector": "전력/원전"},
    {"code": "PLTR", "name": "Palantir", "sector": "AI 소프트웨어"},
    {"code": "APP", "name": "AppLovin", "sector": "광고테크"},
]

_FALLBACK_SP500_UNIVERSE: list[dict[str, str]] = [
    {"code": "LLY", "name": "Eli Lilly", "sector": "헬스케어", "market": "SP500"},
    {"code": "BRK.B", "name": "Berkshire Hathaway", "sector": "금융", "market": "SP500"},
    {"code": "JPM", "name": "JPMorgan Chase", "sector": "금융", "market": "SP500"},
    {"code": "V", "name": "Visa", "sector": "결제", "market": "SP500"},
    {"code": "MA", "name": "Mastercard", "sector": "결제", "market": "SP500"},
    {"code": "UNH", "name": "UnitedHealth Group", "sector": "헬스케어", "market": "SP500"},
    {"code": "WMT", "name": "Walmart", "sector": "필수소비재", "market": "SP500"},
    {"code": "XOM", "name": "Exxon Mobil", "sector": "에너지", "market": "SP500"},
    {"code": "JNJ", "name": "Johnson & Johnson", "sector": "헬스케어", "market": "SP500"},
    {"code": "PG", "name": "Procter & Gamble", "sector": "필수소비재", "market": "SP500"},
    {"code": "HD", "name": "Home Depot", "sector": "소비재", "market": "SP500"},
    {"code": "ORCL", "name": "Oracle", "sector": "소프트웨어", "market": "SP500"},
    {"code": "BAC", "name": "Bank of America", "sector": "금융", "market": "SP500"},
    {"code": "KO", "name": "Coca-Cola", "sector": "필수소비재", "market": "SP500"},
    {"code": "CVX", "name": "Chevron", "sector": "에너지", "market": "SP500"},
    {"code": "MRK", "name": "Merck", "sector": "헬스케어", "market": "SP500"},
    {"code": "ABBV", "name": "AbbVie", "sector": "바이오", "market": "SP500"},
    {"code": "CRM", "name": "Salesforce", "sector": "소프트웨어", "market": "SP500"},
    {"code": "MCD", "name": "McDonald's", "sector": "소비재", "market": "SP500"},
    {"code": "TMO", "name": "Thermo Fisher Scientific", "sector": "헬스케어", "market": "SP500"},
    {"code": "ACN", "name": "Accenture", "sector": "IT 서비스", "market": "SP500"},
    {"code": "LIN", "name": "Linde", "sector": "소재", "market": "SP500"},
    {"code": "GE", "name": "GE Aerospace", "sector": "산업재", "market": "SP500"},
    {"code": "IBM", "name": "IBM", "sector": "IT 서비스", "market": "SP500"},
    {"code": "DIS", "name": "Walt Disney", "sector": "콘텐츠", "market": "SP500"},
    {"code": "CAT", "name": "Caterpillar", "sector": "산업재", "market": "SP500"},
]

US_KOREAN_ALIASES: dict[str, tuple[str, ...]] = {
    "NVDA": ("엔비디아", "엔비디아주식", "젠슨황"),
    "MSFT": ("마이크로소프트", "마소", "MS", "오픈AI관련주"),
    "AAPL": ("애플", "아이폰", "맥북", "팀쿡"),
    "AMZN": ("아마존", "아마존닷컴", "AWS"),
    "GOOGL": ("구글", "알파벳", "알파벳A"),
    "GOOG": ("구글", "알파벳", "알파벳C"),
    "META": ("메타", "페이스북", "인스타그램"),
    "AVGO": ("브로드컴",),
    "TSLA": ("테슬라", "일론머스크", "전기차"),
    "COST": ("코스트코",),
    "NFLX": ("넷플릭스",),
    "AMD": ("AMD", "에이엠디", "어드밴스드마이크로디바이시스"),
    "PEP": ("펩시", "펩시코"),
    "ADBE": ("어도비",),
    "CSCO": ("시스코",),
    "TMUS": ("티모바일", "T모바일"),
    "INTU": ("인튜이트",),
    "QCOM": ("퀄컴",),
    "TXN": ("텍사스인스트루먼트",),
    "AMAT": ("어플라이드머티리얼즈", "어플라이드머티어리얼즈"),
    "ISRG": ("인튜이티브서지컬",),
    "AMGN": ("암젠",),
    "BKNG": ("부킹홀딩스", "부킹닷컴"),
    "HON": ("허니웰",),
    "VRTX": ("버텍스",),
    "SBUX": ("스타벅스",),
    "PANW": ("팔로알토", "팔로알토네트웍스"),
    "ADP": ("ADP", "오토매틱데이터프로세싱"),
    "MU": ("마이크론", "마이크론테크놀로지"),
    "LRCX": ("램리서치",),
    "ADI": ("아날로그디바이시스",),
    "KLAC": ("KLA", "케이엘에이"),
    "MELI": ("메르카도리브레",),
    "GILD": ("길리어드",),
    "REGN": ("리제네론",),
    "MDLZ": ("몬델리즈",),
    "SNPS": ("시놉시스",),
    "CDNS": ("케이던스",),
    "CRWD": ("크라우드스트라이크",),
    "PYPL": ("페이팔",),
    "MAR": ("메리어트",),
    "ABNB": ("에어비앤비",),
    "MRVL": ("마벨", "마벨테크놀로지"),
    "ASML": ("ASML", "에이에스엠엘"),
    "ARM": ("ARM", "암홀딩스"),
    "INTC": ("인텔",),
    "SHOP": ("쇼피파이",),
    "CEG": ("컨스텔레이션에너지",),
    "PLTR": ("팔란티어",),
    "APP": ("앱러빈", "앱러브인"),
    "LLY": ("일라이릴리", "릴리"),
    "BRK.B": ("버크셔", "버크셔해서웨이", "워런버핏"),
    "JPM": ("JP모건", "제이피모건", "제이피모건체이스"),
    "V": ("비자", "VISA"),
    "MA": ("마스터카드",),
    "UNH": ("유나이티드헬스", "유나이티드헬스그룹"),
    "WMT": ("월마트",),
    "XOM": ("엑슨모빌",),
    "JNJ": ("존슨앤드존슨", "존슨앤존슨"),
    "PG": ("프록터앤갬블", "P&G"),
    "HD": ("홈디포",),
    "ORCL": ("오라클",),
    "BAC": ("뱅크오브아메리카", "BoA"),
    "KO": ("코카콜라",),
    "CVX": ("쉐브론", "셰브론"),
    "MRK": ("머크",),
    "ABBV": ("애브비", "앱비"),
    "CRM": ("세일즈포스",),
    "MCD": ("맥도날드",),
    "TMO": ("써모피셔", "써모피셔사이언티픽"),
    "ACN": ("액센츄어", "액센추어"),
    "LIN": ("린데",),
    "GE": ("GE", "지이에어로스페이스"),
    "IBM": ("IBM", "아이비엠"),
    "DIS": ("디즈니", "월트디즈니"),
    "CAT": ("캐터필러", "캐터필라"),
    "WMB": (
        "Williams Companies",
        "Williams Cos",
        "윌리엄스컴퍼니즈",
        "윌리엄스 컴퍼니즈",
    ),
}

US_NEWS_AMBIGUOUS_IDENTITY_TERMS: dict[str, set[str]] = {
    "WMB": {"williams", "윌리엄스"},
}

US_UNIVERSE_DATA_PATH = Path(__file__).with_name("us_equity_universe.json")


def _load_us_equity_universe() -> tuple[list[dict[str, object]], dict[str, object]]:
    try:
        payload = json.loads(US_UNIVERSE_DATA_PATH.read_text(encoding="utf-8"))
        items = payload.get("items") or []
        if not isinstance(items, list) or not items:
            raise ValueError("US equity universe is empty")
        codes = [str(item.get("code") or "") for item in items]
        if len(codes) != len(set(codes)):
            raise ValueError("US equity universe contains duplicate tickers")
        popular = {
            item["code"]: item
            for item in [*_FALLBACK_NASDAQ_UNIVERSE, *_FALLBACK_SP500_UNIVERSE]
        }
        items = [
            {
                **item,
                **(
                    {
                        "name": popular[str(item["code"])]["name"],
                        "sector": popular[str(item["code"])]["sector"],
                    }
                    if str(item.get("code")) in popular
                    else {}
                ),
            }
            for item in items
        ]
        return items, payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        nasdaq = [
            {**item, "market": "NASDAQ", "markets": ["NASDAQ"]}
            for item in _FALLBACK_NASDAQ_UNIVERSE
        ]
        sp500 = [
            {**item, "market": "SP500", "markets": ["SP500"]}
            for item in _FALLBACK_SP500_UNIVERSE
        ]
        items = [*nasdaq, *sp500]
        return items, {
            "schema_version": 0,
            "counts": {
                "nasdaq_100": len(nasdaq),
                "sp500": len(sp500),
                "overlap": 0,
                "union": len(items),
            },
            "sources": {},
        }


US_EQUITY_UNIVERSE, US_EQUITY_UNIVERSE_METADATA = _load_us_equity_universe()
NASDAQ_UNIVERSE = [
    item for item in US_EQUITY_UNIVERSE if "NASDAQ" in (item.get("markets") or [])
]
SP500_UNIVERSE = [
    item for item in US_EQUITY_UNIVERSE if "SP500" in (item.get("markets") or [])
]
US_UNIVERSE_COUNTS = dict(US_EQUITY_UNIVERSE_METADATA.get("counts") or {})
US_UNIVERSE_BY_CODE = {item["code"]: item for item in US_EQUITY_UNIVERSE}

US_SECTOR_ETFS: list[dict[str, str]] = [
    {"symbol": "QQQ", "label": "NASDAQ 100", "sector": "성장주"},
    {"symbol": "SOXX", "label": "미국 반도체", "sector": "반도체"},
    {"symbol": "XLK", "label": "미국 기술주", "sector": "기술주"},
    {"symbol": "LIT", "label": "글로벌 2차전지", "sector": "2차전지"},
    {"symbol": "XLY", "label": "미국 소비재", "sector": "자동차/소비"},
    {"symbol": "XLF", "label": "미국 금융", "sector": "금융"},
    {"symbol": "XLE", "label": "미국 에너지", "sector": "에너지"},
    {"symbol": "XLB", "label": "미국 소재", "sector": "소재/화학"},
    {"symbol": "XLI", "label": "미국 산업재", "sector": "산업재"},
    {"symbol": "XLV", "label": "미국 헬스케어", "sector": "헬스케어"},
    {"symbol": "XLP", "label": "미국 필수소비재", "sector": "필수소비재"},
    {"symbol": "XLU", "label": "미국 유틸리티", "sector": "유틸리티"},
    {"symbol": "JETS", "label": "미국 항공", "sector": "항공"},
    {"symbol": "IYT", "label": "미국 운송", "sector": "운송/해운"},
    {"symbol": "SPY", "label": "S&P 500", "sector": "대형주"},
    {"symbol": "IWM", "label": "Russell 2000", "sector": "중소형주"},
]


@dataclass
class USPrice:
    code: str
    trade_date: date
    open: Optional[Decimal]
    high: Optional[Decimal]
    low: Optional[Decimal]
    close: Optional[Decimal]
    volume: Optional[int]
    trading_value: Optional[Decimal]
    market_cap: Optional[int] = None
    listed_shares: Optional[int] = None
    adjusted_ohlc_complete: Optional[bool] = None


def _symbol(value: str) -> str:
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
    return "".join(ch for ch in value.strip().upper() if ch in allowed)[:12]


def _chart_symbol_candidates(symbol: str) -> list[str]:
    base = _symbol(symbol)
    candidates = [base]
    if "." in base:
        candidates.append(base.replace(".", "-"))
    if "-" in base:
        candidates.append(base.replace("-", "."))
    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def _company_key(value: str) -> str:
    tokens: list[str] = []
    current = []
    for char in value.lower():
        if char.isalnum():
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    filtered = [token for token in tokens if token not in US_COMPANY_SUFFIXES]
    compact = "".join(filtered or tokens)
    changed = True
    while changed:
        changed = False
        for suffix in US_COMPANY_SUFFIXES:
            if len(compact) > len(suffix) + 2 and compact.endswith(suffix):
                compact = compact[: -len(suffix)]
                changed = True
                break
    return compact


def _korean_alias_match(query_key: str, code: str) -> bool:
    if len(query_key) < 2:
        return False
    for alias in US_KOREAN_ALIASES.get(code, ()):
        alias_key = _company_key(alias)
        if alias_key and (query_key in alias_key or alias_key in query_key):
            return True
    return False


def _to_decimal(value: object) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _list_get(items: list[object], index: int) -> Optional[object]:
    return items[index] if index < len(items) else None


def _fmt_market(exchange: Optional[str]) -> str:
    if exchange in {"NMS", "NGM", "NCM", "NASDAQ"}:
        return "NASDAQ"
    if exchange in {"NYQ", "NYSE"}:
        return "NYSE"
    return exchange or "US"


def _parse_date(value: object) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except Exception:
        return None


def _parse_epoch_datetime(value: object) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc)
    except Exception:
        return None


def _raw_metric_value(item: object) -> Optional[Decimal]:
    if not isinstance(item, dict):
        return None
    reported = item.get("reportedValue") or {}
    if isinstance(reported, dict):
        return _to_decimal(reported.get("raw"))
    return None


def _yahoo_raw_value(item: object, key: str) -> Optional[Decimal]:
    if not isinstance(item, dict):
        return None
    value = item.get(key)
    if isinstance(value, dict):
        return _to_decimal(value.get("raw"))
    return _to_decimal(value)


def _yahoo_text_value(item: object, key: str) -> Optional[str]:
    if not isinstance(item, dict):
        return None
    value = item.get(key)
    if isinstance(value, dict):
        raw = value.get("raw") or value.get("fmt") or value.get("longFmt")
        return str(raw) if raw not in (None, "") else None
    return str(value) if value not in (None, "") else None


def _metric_series(fundamentals: dict[str, list[dict[str, object]]], name: str) -> list[dict[str, object]]:
    rows = [item for item in fundamentals.get(name, []) if _raw_metric_value(item) is not None]
    return sorted(rows, key=lambda item: str(item.get("asOfDate") or ""))


def _latest_metric(
    fundamentals: dict[str, list[dict[str, object]]],
    *names: str,
) -> tuple[Optional[Decimal], Optional[date]]:
    for name in names:
        series = _metric_series(fundamentals, name)
        if series:
            latest = series[-1]
            return _raw_metric_value(latest), _parse_date(latest.get("asOfDate"))
    return None, None


def _sum_latest_quarters(fundamentals: dict[str, list[dict[str, object]]], name: str, count: int = 4) -> Optional[Decimal]:
    series = _metric_series(fundamentals, name)
    values = [_raw_metric_value(item) for item in series[-count:]]
    usable = [value for value in values if value is not None]
    if len(usable) < count:
        return None
    return sum(usable)


def _metric_growth(
    fundamentals: dict[str, list[dict[str, object]]],
    name: str,
    compare_year_ago: bool = True,
) -> Optional[Decimal]:
    series = _metric_series(fundamentals, name)
    if len(series) < 2:
        return None
    latest = _raw_metric_value(series[-1])
    base_index = -5 if compare_year_ago and len(series) >= 5 else -2
    base = _raw_metric_value(series[base_index])
    return _rate(latest, base)


def _safe_ratio(numerator: Optional[Decimal], denominator: Optional[Decimal]) -> Optional[Decimal]:
    if numerator is None or denominator in (None, Decimal("0")):
        return None
    return _round_decimal(numerator / denominator)


def _median_decimal(values: list[Decimal]) -> Optional[Decimal]:
    usable = sorted(value for value in values if value is not None)
    if not usable:
        return None
    middle = len(usable) // 2
    if len(usable) % 2:
        return _round_decimal(usable[middle])
    return _round_decimal((usable[middle - 1] + usable[middle]) / Decimal("2"))


def _zscore(current: Optional[Decimal], series: list[Decimal]) -> Optional[Decimal]:
    values = [Decimal(str(value)) for value in series if value is not None and Decimal(str(value)) > 0]
    if current is None or current <= 0 or len(values) < 3:
        return None
    average = sum(values) / Decimal(len(values))
    variance = sum((value - average) ** 2 for value in values) / Decimal(len(values))
    if variance <= 0:
        return None
    return _round_decimal((Decimal(str(current)) - average) / variance.sqrt())


def _peer_group_key(stock: dict[str, object]) -> str:
    sector = str(stock.get("sector") or "")
    market = str(stock.get("market") or "")
    if any(keyword in sector for keyword in ("반도체", "메모리")):
        return "semiconductors"
    if any(keyword in sector for keyword in ("기술", "클라우드", "소프트웨어", "AI", "광고", "소셜", "보안", "EDA", "네트워크", "IT 서비스", "핀테크")):
        return "technology"
    if any(keyword in sector for keyword in ("금융", "결제")):
        return "financials"
    if any(keyword in sector for keyword in ("헬스케어", "바이오", "의료")):
        return "healthcare"
    if "에너지" in sector:
        return "energy"
    if "소재" in sector:
        return "materials"
    if "부동산" in sector:
        return "real_estate"
    if "통신" in sector:
        return "communications"
    if any(keyword in sector for keyword in ("산업재", "운송", "항공")):
        return "industrials"
    if "필수소비재" in sector:
        return "staples"
    if any(keyword in sector for keyword in ("전력", "원전", "유틸리티")):
        return "utilities"
    if any(keyword in sector for keyword in ("소비", "전기차", "유통", "여행", "이커머스", "콘텐츠", "자동차")):
        return "consumer"
    return "sp500" if market == "SP500" else "nasdaq"


def _industry_valuation_stats(peer_key: str) -> dict[str, object]:
    key = ("us_industry_valuation_stats", peer_key)

    def build() -> dict[str, object]:
        peers = US_EQUITY_UNIVERSE if peer_key == "all" else [item for item in US_EQUITY_UNIVERSE if _peer_group_key(item) == peer_key]
        per_values: list[Decimal] = []
        pbr_values: list[Decimal] = []
        try:
            quotes = fetch_us_quote_batch([str(item["code"]) for item in peers])
        except Exception:
            quotes = {}
        for quote in quotes.values():
            per = _to_decimal(quote.get("trailingPE"))
            pbr = _to_decimal(quote.get("priceToBook"))
            if per is not None and Decimal("0") < per < Decimal("500"):
                per_values.append(per)
            if pbr is not None and Decimal("0") < pbr < Decimal("200"):
                pbr_values.append(pbr)
        return {
            "peer_group": peer_key,
            "industry_per": _median_decimal(per_values),
            "industry_pbr": _median_decimal(pbr_values),
            "per_values": per_values,
            "pbr_values": pbr_values,
        }

    return US_CACHE.get_or_set(key, US_TTL_SECONDS * 4, build)


def _valuation_score(valuation: dict[str, object]) -> Decimal:
    z_values = [
        Decimal(str(value))
        for value in (valuation.get("per_zscore"), valuation.get("pbr_zscore"))
        if value is not None
    ]
    if z_values:
        average_z = sum(z_values) / Decimal(len(z_values))
        return max(Decimal("0"), min(Decimal("100"), Decimal("50") - average_z * Decimal("14")))
    per = _to_decimal(valuation.get("per"))
    pbr = _to_decimal(valuation.get("pbr"))
    industry_per = _to_decimal(valuation.get("industry_per"))
    if per is not None and industry_per not in (None, Decimal("0")):
        relative = per / industry_per
        score = Decimal("50") + (Decimal("1") - relative) * Decimal("35")
        if pbr is not None:
            score -= min(Decimal("25"), pbr * Decimal("1.5"))
        return max(Decimal("0"), min(Decimal("100"), score))
    if per is not None and pbr is not None:
        return max(Decimal("0"), Decimal("100") - min(Decimal("80"), per + pbr * Decimal("4")))
    return Decimal("45")


def _metric_event(
    title: str,
    published_at: Optional[date],
    score: Optional[Decimal] = None,
    source: str = "Yahoo Fundamentals",
) -> dict[str, object]:
    sentiment = "neutral"
    sentiment_label = "중립"
    if score is not None and score > 0:
        sentiment = "positive"
        sentiment_label = "긍정"
    elif score is not None and score < 0:
        sentiment = "negative"
        sentiment_label = "부정"
    return {
        "title": title,
        "source": source,
        "url": None,
        "published_at": datetime.combine(published_at, time(0), tzinfo=timezone.utc) if published_at else None,
        "sentiment": sentiment,
        "sentiment_label": sentiment_label,
        "sentiment_score": score or Decimal("0"),
        "sentiment_confidence": "보통" if score is not None else "낮음",
        "sentiment_reason": "전년/직전 대비 개선" if score and score > 0 else "전년/직전 대비 둔화" if score and score < 0 else "방향성 확인 필요",
    }


def _fetch_yahoo_timeseries_once(symbol: str, url_template: str) -> dict[str, list[dict[str, object]]]:
    now = datetime.now(timezone.utc)
    response = requests.get(
        url_template.format(symbol=symbol),
        params={
            "type": ",".join(US_FUNDAMENTAL_TYPES),
            "period1": int((now - timedelta(days=365 * 6)).timestamp()),
            "period2": int((now + timedelta(days=30)).timestamp()),
        },
        headers=US_HEADERS,
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    rows = (payload.get("timeseries") or {}).get("result") or []
    if not rows:
        raise ValueError("Yahoo fundamentals not found")
    result: dict[str, list[dict[str, object]]] = {}
    for block in rows:
        for key, value in block.items():
            if key in {"meta", "timestamp"}:
                continue
            if isinstance(value, list):
                result[key] = value
    if not result:
        raise ValueError("Yahoo fundamentals not found")
    return result


def fetch_us_fundamentals(symbol: str, refresh: bool = False) -> dict[str, list[dict[str, object]]]:
    code = resolve_us_stock(symbol)["code"]
    key = ("us_fundamentals", code)
    if not refresh:
        return US_CACHE.get_or_set(key, US_TTL_SECONDS * 4, lambda: fetch_us_fundamentals(code, refresh=True))
    last_error: Optional[Exception] = None
    for candidate in _chart_symbol_candidates(code):
        for url_template in YAHOO_TIMESERIES_URLS:
            try:
                payload = _fetch_yahoo_timeseries_once(candidate, url_template)
                US_CACHE.set(key, payload, US_TTL_SECONDS * 4)
                return payload
            except Exception as exc:
                last_error = exc
                continue
    raise ValueError(f"US fundamentals not found for {symbol}") from last_error


def _yahoo_auth(refresh: bool = False) -> dict[str, object]:
    key = ("yahoo_auth", "crumb")
    if not refresh:
        return US_CACHE.get_or_set(key, 60 * 60 * 6, lambda: _yahoo_auth(refresh=True))
    session = requests.Session()
    session.headers.update(US_HEADERS)
    try:
        session.get(YAHOO_COOKIE_URL, timeout=10)
    except Exception:
        pass
    response = session.get(YAHOO_CRUMB_URL, timeout=10)
    response.raise_for_status()
    crumb = response.text.strip()
    if not crumb or " " in crumb or "<" in crumb:
        raise ValueError("Yahoo crumb not available")
    payload = {"crumb": crumb, "cookies": session.cookies.get_dict()}
    US_CACHE.set(key, payload, 60 * 60 * 6)
    return payload


def _fetch_yahoo_quote_summary_once(symbol: str, refresh_auth: bool = False) -> dict[str, object]:
    auth = _yahoo_auth(refresh=refresh_auth)
    response = requests.get(
        YAHOO_QUOTE_SUMMARY_URL.format(symbol=symbol),
        params={"modules": ",".join(US_QUOTE_SUMMARY_MODULES), "crumb": auth.get("crumb")},
        headers=US_HEADERS,
        cookies=auth.get("cookies") if isinstance(auth.get("cookies"), dict) else None,
        timeout=15,
    )
    if response.status_code == 401 and not refresh_auth:
        return _fetch_yahoo_quote_summary_once(symbol, refresh_auth=True)
    response.raise_for_status()
    payload = response.json()
    quote_summary = payload.get("quoteSummary") or {}
    if quote_summary.get("error"):
        raise ValueError(str(quote_summary.get("error")))
    result = quote_summary.get("result") or []
    if not result:
        raise ValueError("Yahoo quote summary not found")
    return result[0]


def _fetch_yahoo_quote_batch_once(
    symbols: list[str],
    refresh_auth: bool = False,
) -> list[dict[str, object]]:
    auth = _yahoo_auth(refresh=refresh_auth)
    response = requests.get(
        YAHOO_QUOTE_URL,
        params={"symbols": ",".join(symbols), "crumb": auth.get("crumb")},
        headers=US_HEADERS,
        cookies=auth.get("cookies") if isinstance(auth.get("cookies"), dict) else None,
        timeout=20,
    )
    if response.status_code == 401 and not refresh_auth:
        return _fetch_yahoo_quote_batch_once(symbols, refresh_auth=True)
    response.raise_for_status()
    return ((response.json().get("quoteResponse") or {}).get("result") or [])


def _fetch_yahoo_quote_price_once(
    symbol: str,
    refresh_auth: bool = False,
) -> dict[str, object]:
    """Fetch one quote through Yahoo's independent quote-summary price module."""

    auth = _yahoo_auth(refresh=refresh_auth)
    response = requests.get(
        YAHOO_QUOTE_SUMMARY_URL.format(symbol=symbol),
        params={
            "modules": "price,defaultKeyStatistics",
            "crumb": auth.get("crumb"),
        },
        headers=US_HEADERS,
        cookies=auth.get("cookies") if isinstance(auth.get("cookies"), dict) else None,
        timeout=15,
    )
    if response.status_code == 401 and not refresh_auth:
        return _fetch_yahoo_quote_price_once(symbol, refresh_auth=True)
    response.raise_for_status()
    payload = response.json()
    quote_summary = payload.get("quoteSummary") or {}
    if quote_summary.get("error"):
        raise ValueError(str(quote_summary.get("error")))
    result = quote_summary.get("result") or []
    if not result or not isinstance(result[0].get("price"), dict):
        raise ValueError("Yahoo quote-summary price not found")
    normalized = {
        key: value.get("raw")
        if isinstance(value, dict) and "raw" in value
        else value
        for key, value in result[0]["price"].items()
    }
    statistics = result[0].get("defaultKeyStatistics") or {}
    if isinstance(statistics, dict):
        for key in ("sharesOutstanding", "impliedSharesOutstanding"):
            value = statistics.get(key)
            if isinstance(value, dict) and "raw" in value:
                normalized[key] = value.get("raw")
            elif value not in (None, ""):
                normalized[key] = value
    return normalized


def _quote_price_payload_is_usable(quote: dict[str, object]) -> bool:
    required = (
        "symbol",
        "quoteType",
        "exchange",
        "currency",
        "regularMarketTime",
        "regularMarketPrice",
        "marketCap",
    )
    return all(quote.get(key) not in (None, "", {}) for key in required)


def _yahoo_us_equity_quote_date(code: str, quote: dict[str, object]) -> Optional[date]:
    if (
        _symbol(str(quote.get("symbol") or "")).replace("-", ".") != code.replace("-", ".")
        or _fmt_market(str(quote.get("exchange") or "").upper()) not in {"NYSE", "NASDAQ"}
        or str(quote.get("currency") or "").upper() != "USD"
        or str(quote.get("quoteType") or "").upper() != "EQUITY"
    ):
        return None
    try:
        return datetime.fromtimestamp(
            int(quote.get("regularMarketTime") or 0), timezone.utc,
        ).astimezone(NEW_YORK_TZ).date()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _yahoo_final_regular_minute_close(
    code: str, completed_date: date, exchange: str,
) -> Optional[Decimal]:
    session = official_us_market_session(completed_date)
    if session is None:
        return None
    chart = fetch_chart_range(code, range_="5d", interval="1m", refresh=True)
    meta = chart.get("meta") or {}
    if (
        _symbol(str(meta.get("symbol") or "")).replace("-", ".") != code.replace("-", ".")
        or _fmt_market(str(meta.get("exchangeName") or "").upper()) != exchange
        or str(meta.get("currency") or "").upper() != "USD"
        or str(meta.get("instrumentType") or "").upper() != "EQUITY"
    ):
        return None
    final_minute = int((session.close_at - timedelta(minutes=1)).timestamp())
    timestamps = chart.get("timestamp") or []
    if timestamps.count(final_minute) != 1:
        return None
    index = timestamps.index(final_minute)
    bars = (chart.get("indicators", {}).get("quote") or [{}])[0]
    close = _to_decimal(_list_get(bars.get("close") or [], index))
    volume = _to_decimal(_list_get(bars.get("volume") or [], index))
    if close is None or not close.is_finite() or close <= 0:
        return None
    if volume is None or not volume.is_finite() or volume <= 0:
        return None
    return close


def _nasdaq_completed_market_cap_from_detail(
    code: str,
    completed_date: date,
    completed_close: Decimal,
    prior_close: Decimal,
    prior_screen: dict[str, object],
) -> int:
    """Cross-check a current Nasdaq detail cap against the prior screen shares.

    Its current cap must agree with the prior screen's share count, and its
    prices must be corroborated by Yahoo's dated regular-session observations.
    """
    if str(prior_screen.get("screen_exchange") or "").upper() not in {"NYSE", "NASDAQ"}:
        raise ValueError("Prior Nasdaq screen exchange is missing")
    rows: dict[str, dict[str, object]] = {}
    for section in ("info", "summary"):
        response = requests.get(
            NASDAQ_QUOTE_DETAIL_URL.format(symbol=code, section=section),
            params={"assetclass": "stocks"},
            headers={**US_HEADERS, "Accept": "application/json,text/plain,*/*"},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ValueError("Nasdaq completed-session detail is missing")
        rows[section] = data
    info = rows["info"]
    summary = rows["summary"]
    if (
        _symbol(str(info.get("symbol") or "")) != code
        or _symbol(str(summary.get("symbol") or "")) != code
        or str(info.get("assetClass") or "").upper() != "STOCKS"
        or str(info.get("exchange") or "").upper()
        != str(prior_screen["screen_exchange"]).upper()
    ):
        raise ValueError("Nasdaq completed-session detail identity conflicts")
    info_close = info.get("secondaryData") or {}
    summary_values = summary.get("summaryData") or {}
    if not isinstance(info_close, dict) or not isinstance(summary_values, dict):
        raise ValueError("Nasdaq completed-session detail is incomplete")
    stamp = str(info_close.get("lastTradeTimestamp") or "")
    session = official_us_market_session(completed_date)
    match = re.fullmatch(r"Closed at (.+) ET", stamp)
    if (
        session is None or match is None
        or datetime.strptime(match.group(1), "%b %d, %Y %I:%M %p").replace(tzinfo=NEW_YORK_TZ)
        != session.close_at
    ):
        raise ValueError("Nasdaq detail is not the completed regular session")

    def number(value: object) -> Optional[Decimal]:
        if not isinstance(value, str):
            return None
        return _to_decimal(value.replace("$", "").replace(",", ""))

    previous_row = summary_values.get("PreviousClose")
    cap_row = summary_values.get("MarketCap")
    exchange_row = summary_values.get("Exchange")
    if any(not isinstance(row, dict) for row in (previous_row, cap_row, exchange_row)):
        raise ValueError("Nasdaq completed-session detail fields are incomplete")
    current_price = number(info_close.get("lastSalePrice"))
    previous_price = number(previous_row.get("value"))
    current_cap = number(cap_row.get("value"))
    screen_price = _to_decimal(prior_screen.get("screen_last_price"))
    screen_cap = _to_decimal(prior_screen.get("screen_market_cap"))
    if (
        str(exchange_row.get("value") or "").upper()
        != str(prior_screen["screen_exchange"]).upper()
        or current_price is None or current_price <= 0
        or previous_price is None or previous_price <= 0
        or abs(previous_price - prior_close).quantize(Decimal("0.00001")) > Decimal("0.005")
        or current_cap is None or current_cap <= 0
        or current_cap != current_cap.to_integral_value()
        or screen_price is None or screen_price <= 0
        or screen_cap is None or screen_cap <= 0
    ):
        raise ValueError("Nasdaq completed-session price or cap conflicts")
    derived_cap = (screen_cap / screen_price * current_price).to_integral_value(
        rounding=ROUND_HALF_UP
    )
    if abs(current_cap - derived_cap) > 1:
        raise ValueError("Nasdaq completed-session share count conflicts")
    # The official Nasdaq price can match Yahoo's final traded minute even
    # when the Yahoo daily bar uses a different closing print.
    half_cent = Decimal("0.005")
    if abs(current_price - completed_close).quantize(Decimal("0.00001")) > half_cent:
        minute_close = _yahoo_final_regular_minute_close(
            code, completed_date, str(prior_screen["screen_exchange"]).upper(),
        )
        if (
            minute_close is None
            or abs(current_price - minute_close).quantize(Decimal("0.00001")) > half_cent
        ):
            raise ValueError("Nasdaq completed-session close is not corroborated")
    return int(current_cap)


def fetch_us_quote_price(
    symbol: str,
    refresh: bool = False,
) -> dict[str, object]:
    """Fetch one normalized quote independently from the large batch endpoint."""

    code = _symbol(symbol)
    if not code:
        raise ValueError("US quote symbol is empty")
    key = ("us_quote_price", code)
    if not refresh:
        return US_CACHE.get_or_set(
            key,
            US_TTL_SECONDS,
            lambda: fetch_us_quote_price(code, refresh=True),
        )
    last_error: Optional[Exception] = None
    for candidate in _chart_symbol_candidates(code):
        try:
            quote = _fetch_yahoo_quote_price_once(candidate)
            if not _quote_price_payload_is_usable(quote):
                raise ValueError("Yahoo quote-summary price is incomplete")
            US_CACHE.set(key, quote, US_TTL_SECONDS)
            return quote
        except Exception as exc:
            last_error = exc
    raise ValueError(f"US quote price not found for {symbol}") from last_error


def fetch_us_completed_session_quote(
    symbol: str,
    completed_date: date,
    *,
    refresh: bool = False,
    fallback_quote: Optional[dict[str, object]] = None,
    prior_screen: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    """Return a quote proven against one completed US session.

    Yahoo can leave an ADR's quote endpoint on the prior session while the
    chart is current. Reconstruct missing cap data using dated chart, share
    count and exchange evidence.
    """

    code = _symbol(symbol)
    try:
        summary = fetch_us_quote_price(code, refresh=refresh)
    except ValueError:
        summary = {}
    observed_date = _yahoo_us_equity_quote_date(code, summary)
    fallback_date = _yahoo_us_equity_quote_date(code, fallback_quote or {})
    if not summary or (observed_date != completed_date and fallback_date == completed_date):
        summary = fallback_quote or {}
        observed_date = fallback_date
    if (
        _quote_price_payload_is_usable(summary)
        and observed_date == completed_date
    ):
        return summary

    chart = fetch_chart_range(
        code,
        range_="5d",
        interval="1d",
        refresh=True,
    )
    meta = chart.get("meta") or {}
    timestamps = list(chart.get("timestamp") or [])
    chart_quote = (chart.get("indicators", {}).get("quote") or [{}])[0]
    closes = list(chart_quote.get("close") or [])
    completed_timestamp: Optional[int] = None
    completed_close: Optional[Decimal] = None
    completed_bar_index: Optional[int] = None
    price_derivation: Optional[str] = None
    prior_close: Optional[Decimal] = None
    prior_date: Optional[date] = None
    if prior_screen is not None:
        recent_sessions = recent_us_market_session_dates(completed_date, 2)
        if len(recent_sessions) != 2:
            raise ValueError("Prior Nasdaq screen session cannot be verified")
        prior_date = recent_sessions[0]
    for index, timestamp in enumerate(timestamps):
        try:
            trade_date = datetime.fromtimestamp(
                int(timestamp),
                timezone.utc,
            ).astimezone(NEW_YORK_TZ).date()
        except (TypeError, ValueError, OSError):
            continue
        close = _to_decimal(_list_get(closes, index))
        if trade_date == completed_date:
            completed_timestamp = int(timestamp)
            completed_bar_index = index
            if close is not None and close > 0:
                completed_close = close
        elif trade_date == prior_date and close is not None and close > 0:
            prior_close = close
    if completed_timestamp is not None and completed_close is None:
        # Yahoo sometimes publishes the completed ADR bar with its close null
        # while both the chart metadata and separate quote give the same
        # regular-market price. Keep this confined to market-cap reconstruction.
        trading_period = meta.get("currentTradingPeriod") or {}
        regular_period = trading_period.get("regular") or {}
        try:
            meta_time = int(meta.get("regularMarketTime") or 0)
            quote_time = int(summary.get("regularMarketTime") or 0)
            regular_end = int(regular_period.get("end") or 0)
            meta_date = datetime.fromtimestamp(
                meta_time, timezone.utc,
            ).astimezone(NEW_YORK_TZ).date()
            regular_end_date = datetime.fromtimestamp(
                regular_end, timezone.utc,
            ).astimezone(NEW_YORK_TZ).date()
        except (TypeError, ValueError, OSError):
            meta_time = quote_time = regular_end = 0
            meta_date = regular_end_date = None
        meta_price = _to_decimal(meta.get("regularMarketPrice"))
        quote_price = _to_decimal(summary.get("regularMarketPrice"))
        bar_open = _to_decimal(_list_get(chart_quote.get("open") or [], completed_bar_index))
        bar_high = _to_decimal(_list_get(chart_quote.get("high") or [], completed_bar_index))
        bar_low = _to_decimal(_list_get(chart_quote.get("low") or [], completed_bar_index))
        bar_volume = _to_decimal(_list_get(chart_quote.get("volume") or [], completed_bar_index))
        chart_symbol = _symbol(str(meta.get("symbol") or ""))
        if (
            _list_get(closes, completed_bar_index) is None
            and meta_time == quote_time
            and meta_time >= regular_end > 0
            and meta_date == regular_end_date == observed_date == completed_date
            and meta_price is not None and meta_price > 0
            and quote_price is not None and abs(meta_price - quote_price) <= Decimal("0.005")
            and bar_open is not None and bar_open > 0
            and bar_high is not None and bar_high > 0
            and bar_low is not None and bar_low > 0
            and bar_volume is not None and bar_volume > 0
            and bar_low - Decimal("0.005") <= meta_price <= bar_high + Decimal("0.005")
            and chart_symbol.replace("-", ".") == code.replace("-", ".")
            and str(meta.get("exchangeName") or "").upper()
            in {"NMS", "NGM", "NCM", "NYQ", "NASDAQ", "NYSE"}
            and str(meta.get("currency") or "").upper() == "USD"
            and str(meta.get("instrumentType") or "").upper() == "EQUITY"
        ):
            completed_close = meta_price
            price_derivation = "verified_chart_meta_regular_price_for_null_close"
    if completed_timestamp is None or completed_close is None:
        raise ValueError("Yahoo chart does not contain the completed-session close")

    shares = None
    if observed_date is not None:
        shares = (
            _to_decimal(summary.get("sharesOutstanding"))
            or _to_decimal(summary.get("impliedSharesOutstanding"))
        )
    if observed_date is not None and (shares is None or shares <= 0):
        summary_market_cap = _to_decimal(summary.get("marketCap"))
        summary_price = _to_decimal(summary.get("regularMarketPrice"))
        if (
            summary_market_cap is not None
            and summary_market_cap > 0
            and summary_price is not None
            and summary_price > 0
        ):
            shares = summary_market_cap / summary_price
    market_cap_derivation: Optional[str] = None
    nasdaq_market_cap: Optional[int] = None
    if (shares is None or shares <= 0) and prior_screen is not None:
        screen_date = prior_screen.get("screen_as_of")
        if isinstance(screen_date, str):
            try:
                screen_date = date.fromisoformat(screen_date)
            except ValueError:
                screen_date = None
        screen_cap = _to_decimal(prior_screen.get("screen_market_cap"))
        screen_price = _to_decimal(prior_screen.get("screen_last_price"))
        current_price = _to_decimal(summary.get("regularMarketPrice"))
        chart_symbol = _symbol(str(meta.get("symbol") or ""))
        if not (
            screen_date == prior_date
            and screen_cap is not None and screen_cap > 0
            and screen_price is not None and screen_price > 0
            and prior_close is not None
            and chart_symbol.replace("-", ".") == code.replace("-", ".")
            and str(meta.get("exchangeName") or "").upper()
            in {"NMS", "NGM", "NCM", "NYQ", "NASDAQ", "NYSE"}
            and str(meta.get("currency") or "").upper() == "USD"
            and str(meta.get("instrumentType") or "").upper() == "EQUITY"
        ):
            raise ValueError("Prior Nasdaq share-count bridge evidence is incomplete")
        current_quote_matches = bool(
            current_price is not None and current_price > 0
            and current_price.quantize(Decimal("0.01"))
            == completed_close.quantize(Decimal("0.01"))
            and observed_date == completed_date
        )
        if current_quote_matches and abs(prior_close - screen_price) <= Decimal("0.005"):
            shares = screen_cap / screen_price
            market_cap_derivation = "prior_nasdaq_shares_x_yahoo_completed_close"
        else:
            try:
                if _fmt_market(str(meta.get("exchangeName") or "").upper()) != str(
                    prior_screen.get("screen_exchange") or ""
                ).upper():
                    raise ValueError("Nasdaq detail and chart exchanges differ")
                nasdaq_market_cap = _nasdaq_completed_market_cap_from_detail(
                    code, completed_date, completed_close, prior_close,
                    prior_screen,
                )
            except (ValueError, requests.RequestException) as exc:
                raise ValueError("Prior Nasdaq share-count bridge evidence is incomplete") from exc
            market_cap_derivation = "nasdaq_completed_detail_crosschecked_prior_screen_shares"
    if (shares is None or shares <= 0) and nasdaq_market_cap is None:
        raise ValueError("Yahoo quote summary does not contain a positive share count")

    market_cap = (
        nasdaq_market_cap if nasdaq_market_cap is not None else int(
            (shares * completed_close).to_integral_value(rounding=ROUND_HALF_UP)
        )
    )
    repaired = {
        **summary,
        "symbol": str(meta.get("symbol") or code),
        "quoteType": str(meta.get("instrumentType") or ""),
        "exchange": str(meta.get("exchangeName") or ""),
        "currency": str(meta.get("currency") or ""),
        "regularMarketTime": completed_timestamp,
        "regularMarketPrice": completed_close,
        "marketCap": market_cap,
    }
    if market_cap_derivation is not None:
        repaired["marketCapDerivation"] = market_cap_derivation
    if price_derivation is not None:
        repaired["regularMarketPriceDerivation"] = price_derivation
    return repaired


def fetch_us_quote_batch(
    symbols: list[str],
    refresh: bool = False,
) -> dict[str, dict[str, object]]:
    canonical = list(dict.fromkeys(_symbol(symbol) for symbol in symbols if _symbol(symbol)))
    key = ("us_quote_batch", tuple(sorted(canonical)))
    if not refresh:
        return US_CACHE.get_or_set(
            key,
            US_TTL_SECONDS,
            lambda: fetch_us_quote_batch(canonical, refresh=True),
        )
    yahoo_to_code = {
        (_chart_symbol_candidates(symbol)[-1] if "." in symbol else symbol): symbol
        for symbol in canonical
    }
    rows: dict[str, dict[str, object]] = {}
    requested = list(yahoo_to_code)
    for offset in range(0, len(requested), 100):
        for quote in _fetch_yahoo_quote_batch_once(requested[offset : offset + 100]):
            yahoo_symbol = _symbol(str(quote.get("symbol") or ""))
            code = yahoo_to_code.get(yahoo_symbol) or yahoo_to_code.get(yahoo_symbol.replace("-", "."))
            if code:
                rows[code] = quote
    US_CACHE.set(key, rows, US_TTL_SECONDS)
    return rows


def _us_quote_observation(
    raw: dict[str, object],
    session: dict[str, object],
) -> tuple[Optional[Decimal], Optional[datetime], bool]:
    """Return the best public quote without presenting a stale venue as live."""

    session_name = str(session.get("session") or "closed")
    candidates: list[tuple[str, str, str]] = []
    if session_name == "premarket":
        candidates.append(("preMarketPrice", "preMarketTime", "premarket"))
    elif session_name == "afterhours":
        candidates.append(("postMarketPrice", "postMarketTime", "afterhours"))
    candidates.append(("regularMarketPrice", "regularMarketTime", "regular"))

    for price_key, time_key, venue in candidates:
        price = _to_decimal(raw.get(price_key))
        if price is None or price <= 0:
            continue
        observed_at: Optional[datetime] = None
        timestamp = _to_decimal(raw.get(time_key))
        if timestamp is not None and timestamp > 0:
            try:
                observed_at = datetime.fromtimestamp(float(timestamp), timezone.utc)
            except (OverflowError, OSError, ValueError):
                observed_at = None
        venue_is_live = bool(session.get("is_live")) and venue == session_name
        return price, observed_at, venue_is_live
    return None, None, False


def us_quote_snapshots(
    symbols: list[str],
    *,
    refresh: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, object]:
    """Build one bounded quote response for signal-list return calculations."""

    canonical = list(dict.fromkeys(_symbol(symbol) for symbol in symbols if _symbol(symbol)))
    canonical = canonical[:20]
    session = _us_market_session(now)
    ttl = US_QUOTE_OPEN_TTL_SECONDS if session["is_live"] else US_QUOTE_CLOSED_TTL_SECONDS
    key = ("us_quote_snapshots", tuple(sorted(canonical)), str(session["session"]))
    if not refresh:
        return US_CACHE.get_or_set(
            key,
            ttl,
            lambda: us_quote_snapshots(canonical, refresh=True, now=now),
        )

    requested_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    raw_quotes = fetch_us_quote_batch(canonical, refresh=True)
    items: list[dict[str, object]] = []
    for code in canonical:
        raw = raw_quotes.get(code) or {}
        price, observed_at, venue_is_live = _us_quote_observation(raw, session)
        if price is None:
            continue
        previous_close = (
            _to_decimal(raw.get("regularMarketPreviousClose"))
            or _to_decimal(raw.get("previousClose"))
        )
        effective_observed_at = observed_at or requested_at
        items.append(
            {
                "type": "quote",
                "code": code,
                "as_of": effective_observed_at,
                "observed_at": effective_observed_at,
                "source": "yahoo_quote_batch",
                "interval_seconds": ttl,
                "quote": {
                    "trade_date": effective_observed_at.astimezone(NEW_YORK_TZ).date(),
                    "price": price,
                    "previous_close": previous_close,
                    "change_value": (
                        price - previous_close
                        if previous_close is not None
                        else None
                    ),
                    "change_rate": _rate(price, previous_close),
                    "market_session": session["session"] if venue_is_live else "closed",
                    "market_session_label": (
                        session["label"] if venue_is_live else "최근 미국 정규장 시세"
                    ),
                    "market_local_time": session["local_time"],
                    "is_live": venue_is_live,
                },
            }
        )
    payload = {
        "type": "quotes",
        "market_scope": "us",
        "as_of": requested_at,
        "market_session": session["session"],
        "market_session_label": session["label"],
        "interval_seconds": ttl,
        "requested_codes": canonical,
        "items": items,
    }
    US_CACHE.set(key, payload, ttl)
    return payload


def fetch_us_research_summary(symbol: str, refresh: bool = False) -> dict[str, object]:
    code = resolve_us_stock(symbol)["code"]
    key = ("us_research_summary", code)
    if not refresh:
        return US_CACHE.get_or_set(key, US_TTL_SECONDS * 4, lambda: fetch_us_research_summary(code, refresh=True))
    last_error: Optional[Exception] = None
    for candidate in _chart_symbol_candidates(code):
        try:
            payload = _fetch_yahoo_quote_summary_once(candidate)
            US_CACHE.set(key, payload, US_TTL_SECONDS * 4)
            return payload
        except Exception as exc:
            last_error = exc
            continue
    raise ValueError(f"US research summary not found for {symbol}") from last_error


def _sec_ticker_map(refresh: bool = False) -> dict[str, str]:
    key = ("sec_ticker_map", "all")
    if not refresh:
        return US_CACHE.get_or_set(key, 60 * 60 * 24, lambda: _sec_ticker_map(refresh=True))
    response = requests.get(
        SEC_TICKERS_URL,
        headers=_sec_request_headers(),
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    mapping = {
        str(item.get("ticker") or "").upper(): str(item.get("cik_str") or "").zfill(10)
        for item in payload.values()
        if item.get("ticker") and item.get("cik_str")
    }
    US_CACHE.set(key, mapping, 60 * 60 * 24)
    return mapping


def _sec_cik_for_symbol(symbol: str) -> Optional[str]:
    mapping = _sec_ticker_map()
    for candidate in _chart_symbol_candidates(symbol):
        cik = mapping.get(candidate) or mapping.get(candidate.replace(".", "-")) or mapping.get(candidate.replace("-", "."))
        if cik:
            return cik
    return None


def sec_filings(symbol: str, limit: int = 8, refresh: bool = False) -> list[dict[str, object]]:
    stock = resolve_us_stock(symbol)
    code = stock["code"]
    key = ("sec_filings", code)
    if not refresh:
        return US_CACHE.get_or_set(key, US_TTL_SECONDS * 4, lambda: sec_filings(code, limit=limit, refresh=True))
    cik = _sec_cik_for_symbol(code)
    if not cik:
        return []
    response = requests.get(
        SEC_SUBMISSIONS_URL.format(cik=cik),
        headers=_sec_request_headers(),
        timeout=20,
    )
    response.raise_for_status()
    recent = ((response.json() or {}).get("filings") or {}).get("recent") or {}
    filings: list[dict[str, object]] = []
    for index, form in enumerate(recent.get("form") or []):
        if len(filings) >= limit:
            break
        filing_date = _parse_date(_list_get(recent.get("filingDate") or [], index))
        accession = str(_list_get(recent.get("accessionNumber") or [], index) or "")
        document = str(_list_get(recent.get("primaryDocument") or [], index) or "")
        description = str(_list_get(recent.get("primaryDocDescription") or [], index) or form or "SEC filing")
        cik_path = str(int(cik))
        accession_path = accession.replace("-", "")
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_path}/{accession_path}/{document}"
            if accession and document
            else None
        )
        form_label = {
            "10-K": "연간 사업보고서",
            "10-Q": "분기보고서",
            "8-K": "주요 경영사항 보고",
            "4": "임원·주요주주 거래",
            "DEF 14A": "정기 주주총회 위임장",
            "S-8": "임직원 주식보상 등록",
        }.get(str(form), "SEC 제출 서류")
        filings.append(
            {
                "title": f"{form} · {form_label}",
                "original_title": description,
                "source": "SEC EDGAR",
                "url": url,
                "published_at": datetime.combine(filing_date, time(0), tzinfo=timezone.utc) if filing_date else None,
                "sentiment": "neutral",
                "sentiment_label": "중립",
                "sentiment_score": Decimal("0"),
                "sentiment_confidence": "낮음",
                "sentiment_reason": "SEC 제출 서류",
                "form": form,
                "accession_number": accession,
            }
        )
    US_CACHE.set(key, filings, US_TTL_SECONDS * 4)
    return filings


def _google_news_items(
    query: str,
    limit: int = 10,
    *,
    language: str = "ko",
) -> list[dict[str, object]]:
    korean = language.lower().startswith("ko")
    response = requests.get(
        GOOGLE_NEWS_RSS_URL,
        params=(
            {"q": query, "hl": "ko", "gl": "KR", "ceid": "KR:ko"}
            if korean
            else {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}
        ),
        headers=US_HEADERS,
        timeout=12,
    )
    response.raise_for_status()
    root = ET.fromstring(response.content)
    rows: list[dict[str, object]] = []
    for item in root.findall("./channel/item")[:limit]:
        published_at = None
        pub_date = item.findtext("pubDate")
        if pub_date:
            try:
                published_at = parsedate_to_datetime(pub_date).astimezone(timezone.utc)
            except Exception:
                published_at = None
        source_node = item.find("source")
        rows.append(
            {
                "title": item.findtext("title") or "",
                "source": source_node.text if source_node is not None and source_node.text else "Google News",
                "url": item.findtext("link"),
                "published_at": published_at,
            }
        )
    return rows


def _parse_naver_search_datetime(
    value: object,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    text = " ".join(str(value or "").split()).replace("새 창 열림", "").strip()
    if not text:
        return None
    current = now or datetime.now(KOREA_TZ)
    relative = re.fullmatch(r"(\d+)\s*(분|시간|일)\s*전", text)
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        delta = (
            timedelta(minutes=amount)
            if unit == "분"
            else timedelta(hours=amount)
            if unit == "시간"
            else timedelta(days=amount)
        )
        return (current - delta).replace(tzinfo=None)
    if text == "어제":
        return (current - timedelta(days=1)).replace(tzinfo=None)
    for fmt in ("%Y.%m.%d. %H:%M", "%Y.%m.%d %H:%M", "%Y.%m.%d.", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _naver_news_query_candidates(stock: dict[str, object]) -> list[str]:
    code = str(stock.get("code") or "").strip().upper()
    aliases = list(US_KOREAN_ALIASES.get(code, ()))
    name = str(stock.get("name") or "").strip()
    candidates: list[str] = []
    if name:
        candidates.append(name)
    candidates.extend(
        str(alias).strip()
        for alias in aliases
        if str(alias).strip().casefold() != code.casefold()
    )
    candidates.append(code)
    unique: list[str] = []
    seen: set[str] = set()
    for query in candidates:
        cleaned = " ".join(query.split()).strip()
        key = cleaned.casefold()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    return unique


def _us_news_identity_terms(stock: dict[str, object]) -> set[str]:
    """Return company-name terms that identify a stock without ticker ambiguity."""
    code = str(stock.get("code") or "").strip().upper()
    name = str(stock.get("name") or "").strip()
    ticker_forms = {
        code.casefold(),
        code.replace(".", "-").casefold(),
        code.replace("-", ".").casefold(),
    }
    terms = {
        str(alias).strip().casefold()
        for alias in US_KOREAN_ALIASES.get(code, ())
        if str(alias).strip().casefold() not in ticker_forms
    }
    # Keep meaningful words from the original company name. Registry/share
    # boilerplate is not an identity signal and creates false positives.
    ignored = {"new", "york", "registry", "shares", "class", "the", *US_COMPANY_SUFFIXES}
    terms.update(
        token.lower()
        for token in re.findall(r"[A-Za-z]{3,}|[가-힣]{2,}", name)
        if token.lower() not in ignored
    )
    ambiguous = US_NEWS_AMBIGUOUS_IDENTITY_TERMS.get(code, set())
    return {term for term in terms if term and term not in ambiguous}


def _us_news_term_matches(text: str, term: str) -> bool:
    """Match Latin identities on token boundaries and Korean names as phrases."""
    normalized = " ".join(str(term or "").split()).casefold()
    if not normalized:
        return False
    if re.search(r"[가-힣]", normalized):
        return normalized in text
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(normalized)}(?![A-Za-z0-9])",
            text,
            flags=re.IGNORECASE,
        )
    )


def _us_news_title_matches_stock(
    title: object,
    stock: dict[str, object],
    *,
    allow_ticker_only: bool = False,
) -> bool:
    text = " ".join(str(title or "").split()).casefold()
    if not text:
        return False
    if any(_us_news_term_matches(text, term) for term in _us_news_identity_terms(stock)):
        return True
    code = str(stock.get("code") or "").strip().upper()
    ticker_forms = {
        value.casefold()
        for value in (code, code.replace(".", "-"), code.replace("-", "."))
        if value
    }
    ticker_matches = any(_us_news_term_matches(text, ticker) for ticker in ticker_forms)
    # Short tickers are common words and acronyms (MA, V, WMB, GE). Naver
    # search has no trusted ticker association, so a bare short ticker must
    # never identify a company. Yahoo relatedTickers may opt in explicitly.
    return ticker_matches and (len(re.sub(r"\W", "", code)) >= 4 or allow_ticker_only)


def _us_news_published_at_utc(value: object) -> Optional[datetime]:
    parsed: Optional[datetime]
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KOREA_TZ)
    return parsed.astimezone(timezone.utc)


def _us_news_title_fingerprint(title: object) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "", str(title or "").casefold())


def _filter_us_news_for_stock(
    rows: list[dict[str, object]],
    stock: dict[str, object],
    *,
    limit: int = 10,
    now: Optional[datetime] = None,
    allow_ticker_only: bool = False,
) -> list[dict[str, object]]:
    """Keep current, uniquely identified articles tied to one selected stock."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)
    cutoff = current - timedelta(days=US_STOCK_NEWS_MAX_AGE_DAYS)
    candidates: list[tuple[datetime, dict[str, object]]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split()).strip()
        url = str(item.get("url") or item.get("link") or "").strip()
        published_at = _us_news_published_at_utc(item.get("published_at"))
        if (
            not title
            or not url
            or published_at is None
            or published_at < cutoff
            or published_at > current + US_STOCK_NEWS_FUTURE_TOLERANCE
            or not _us_news_title_matches_stock(
                title,
                stock,
                allow_ticker_only=allow_ticker_only,
            )
        ):
            continue
        candidates.append((published_at, {**item, "title": title, "url": url}))
    candidates.sort(key=lambda row: row[0], reverse=True)
    filtered: list[dict[str, object]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for _, item in candidates:
        url = str(item["url"])
        title_key = _us_news_title_fingerprint(item["title"])
        if url in seen_urls or not title_key or title_key in seen_titles:
            continue
        seen_urls.add(url)
        seen_titles.add(title_key)
        filtered.append(item)
        if len(filtered) >= limit:
            break
    return filtered


def _naver_world_news_code_candidates(stock: dict[str, object]) -> list[str]:
    """Return the Reuters-style code used by Naver's US stock news API."""
    base = str(stock.get("code") or "").strip().upper().replace(".", "-")
    if not base:
        return []
    exchange_name = str(
        stock.get("exchange_name")
        or stock.get("exchangeName")
        or stock.get("full_exchange_name")
        or stock.get("fullExchangeName")
        or ""
    ).strip().upper()
    if exchange_name in {"NMS", "NGM", "NCM", "NAS", "NASDAQ"} or "NASDAQ" in exchange_name:
        return [f"{base}.O"]
    if exchange_name in {"NYQ", "NYS", "NYSE"} or (
        "NEW YORK STOCK EXCHANGE" in exchange_name
        or ("NYSE" in exchange_name and "AMERICAN" not in exchange_name)
    ):
        return [f"{base}.N"]
    if exchange_name in {"ASE", "AMEX"} or "NYSE AMERICAN" in exchange_name:
        return [f"{base}.A"]
    markets = {str(value).upper() for value in (stock.get("markets") or [])}
    market = str(stock.get("market") or "").upper()
    if market:
        markets.add(market)
    if "NASDAQ" in markets:
        return [f"{base}.O"]
    if "NYSE" in markets:
        return [f"{base}.N"]
    if "AMEX" in markets:
        return [f"{base}.A"]
    return [f"{base}.O", f"{base}.N", f"{base}.A"]


def _parse_naver_world_local_news_payload(
    payload: object,
    limit: int = 10,
) -> list[dict[str, object]]:
    if not isinstance(payload, dict):
        return []
    rows: list[dict[str, object]] = []
    for item in (payload.get("result") or [])[:limit]:
        if not isinstance(item, dict):
            continue
        title = unescape(" ".join(str(item.get("title") or "").split())).strip()
        office_id = str(item.get("officeId") or "").strip()
        article_id = str(item.get("articleId") or "").strip()
        if not title or not re.search(r"[가-힣]", title) or not office_id or not article_id:
            continue
        published_at = None
        raw_datetime = str(item.get("datetime") or "").strip()
        if raw_datetime:
            try:
                published_at = datetime.strptime(raw_datetime, "%Y%m%d%H%M")
            except ValueError:
                published_at = None
        rows.append(
            {
                "title": title,
                "source": str(item.get("officeName") or "네이버 뉴스").strip() or "네이버 뉴스",
                "url": f"https://n.news.naver.com/mnews/article/{office_id}/{article_id}",
                "published_at": published_at,
            }
        )
    return rows


def _naver_world_local_news_items(
    symbol: str,
    limit: int = 10,
    *,
    stock: Optional[dict[str, object]] = None,
    now: Optional[datetime] = None,
) -> list[dict[str, object]]:
    del now  # Filtering is centralized after all Naver candidates are collected.
    if stock is None:
        try:
            stock = resolve_us_stock(symbol)
        except Exception:
            stock = {"code": _symbol(symbol), "name": ""}
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    last_error: Exception | None = None
    for reuters_code in _naver_world_news_code_candidates(stock):
        try:
            response = requests.get(
                NAVER_WORLD_LOCAL_NEWS_URL,
                params={"reutersCode": reuters_code, "page": 1, "pageSize": limit},
                headers={**US_HEADERS, "Referer": "https://m.stock.naver.com/worldstock/"},
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            last_error = exc
            continue
        for item in _parse_naver_world_local_news_payload(payload, limit=limit):
            url = str(item.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            rows.append(item)
            if len(rows) >= limit:
                return rows
        if rows:
            return rows[:limit]
    if not rows and last_error is not None:
        raise last_error
    return rows


def _parse_naver_news_search_html(html: str, limit: int = 10) -> list[dict[str, object]]:
    soup = BeautifulSoup(html, "html.parser")
    rows: list[dict[str, object]] = []
    for title_link in soup.select('a[data-heatmap-target=".tit"]')[:limit]:
        title_node = title_link.select_one(".sds-comps-text-type-headline1")
        title = " ".join((title_node or title_link).get_text(" ", strip=True).split())
        title = title.replace("새 창 열림", "").strip()
        url = str(title_link.get("href") or "").strip()
        if not title or not url or not re.search(r"[가-힣]", title):
            continue
        card = title_link
        for _ in range(6):
            card = card.parent
            if card is None:
                break
            if (
                card.select_one(".sds-comps-profile-info-title-text")
                and card.select_one(".sds-comps-profile-info-subtext")
            ):
                break
        if card is None:
            continue
        source_node = card.select_one(".sds-comps-profile-info-title-text")
        source = (
            " ".join(source_node.get_text(" ", strip=True).split())
            if source_node
            else ""
        )
        source = source.replace("새 창 열림", "").strip() or "네이버 뉴스"
        date_node = card.select_one(".sds-comps-profile-info-subtext")
        rows.append(
            {
                "title": title,
                "source": source,
                "url": url,
                "published_at": _parse_naver_search_datetime(date_node.get_text(" ", strip=True) if date_node else None),
            }
        )
    return rows


def _naver_news_items(
    symbol: str,
    limit: int = 10,
    *,
    stock: Optional[dict[str, object]] = None,
    now: Optional[datetime] = None,
) -> list[dict[str, object]]:
    if stock is None:
        try:
            stock = resolve_us_stock(symbol)
        except Exception:
            stock = {"code": _symbol(symbol), "name": ""}
    rows: list[dict[str, object]] = []
    last_error: Exception | None = None
    successful_request = False
    for query in _naver_news_query_candidates(stock):
        try:
            response = requests.get(
                NAVER_NEWS_SEARCH_URL,
                # Naver's relevance ordering is required here. Its latest-first
                # mode can turn an exact company query into a broad market feed.
                params={"where": "news", "query": query, "sort": "0"},
                headers=US_HEADERS,
                timeout=12,
            )
            response.raise_for_status()
        except Exception as exc:
            last_error = exc
            continue
        successful_request = True
        rows.extend(
            _parse_naver_news_search_html(response.text, limit=max(limit * 3, 30))
        )
    if not successful_request and last_error is not None:
        raise last_error
    return _filter_us_news_for_stock(rows, stock, limit=limit, now=now)


def _yahoo_news_thumbnail(item: dict[str, object]) -> Optional[str]:
    thumbnail = item.get("thumbnail")
    resolutions = thumbnail.get("resolutions") if isinstance(thumbnail, dict) else None
    if not isinstance(resolutions, list):
        return None
    preferred = next(
        (
            resolution.get("url")
            for resolution in resolutions
            if isinstance(resolution, dict)
            and resolution.get("url")
            and resolution.get("tag") == "140x140"
        ),
        None,
    )
    if preferred:
        return str(preferred)
    first = next(
        (
            resolution.get("url")
            for resolution in resolutions
            if isinstance(resolution, dict) and resolution.get("url")
        ),
        None,
    )
    return str(first) if first else None


def _parse_yahoo_news_payload(
    payload: object,
    symbol: str,
    *,
    stock: Optional[dict[str, object]] = None,
    limit: int = 10,
    now: Optional[datetime] = None,
) -> list[dict[str, object]]:
    """Normalize Yahoo Finance search news into the dashboard article model."""
    if not isinstance(payload, dict):
        return []
    resolved_stock = stock or {"code": _symbol(symbol), "name": ""}
    normalized_symbol = _symbol(symbol).replace("-", ".").upper()
    rows: list[dict[str, object]] = []
    for item in payload.get("news") or []:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split()).strip()
        url = str(item.get("link") or item.get("url") or "").strip()
        if not title or not url:
            continue
        related = {
            _symbol(str(value)).replace("-", ".").upper()
            for value in (item.get("relatedTickers") or [])
            if str(value).strip()
        }
        # Yahoo's result list can contain related market stories. Require the
        # title to mention the requested company so broad Europe/semiconductor
        # stories do not leak into a per-stock news tab.
        if related and normalized_symbol not in related:
            continue
        if not _us_news_title_matches_stock(
            title,
            resolved_stock,
            allow_ticker_only=normalized_symbol in related,
        ):
            continue
        key = str(item.get("uuid") or url)
        rows.append(
            {
                "title": title,
                "source": "Yahoo Finance",
                "source_category": "overseas",
                "press_name": str(item.get("publisher") or "Yahoo Finance").strip() or "Yahoo Finance",
                "url": url,
                "detail_url": url,
                "external_id": str(item.get("uuid") or key),
                "published_at": _parse_epoch_datetime(item.get("providerPublishTime")),
                "image_url": _yahoo_news_thumbnail(item),
            }
        )
    return _filter_us_news_for_stock(
        rows,
        resolved_stock,
        limit=limit,
        now=now,
        allow_ticker_only=True,
    )


def _yahoo_news_items(
    symbol: str,
    limit: int = 10,
    *,
    stock: Optional[dict[str, object]] = None,
) -> list[dict[str, object]]:
    code = _symbol(symbol)
    if not code:
        return []
    cache_key = ("yahoo_news", code, limit)

    def load() -> list[dict[str, object]]:
        try:
            resolved_stock = stock or resolve_us_stock(code)
            payload = _search_yahoo(code, limit=1, news_count=max(limit, 10))
            return _parse_yahoo_news_payload(payload, code, stock=resolved_stock, limit=limit)
        except Exception:
            # News availability must not make the quote/dashboard unavailable.
            return []

    return US_CACHE.get_or_set(cache_key, US_TTL_SECONDS, load)


def _chart_has_prices(result: dict[str, object]) -> bool:
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    return any(value is not None for value in closes)


def _fetch_yahoo_chart_once(
    symbol: str,
    url_template: str,
    range_: str,
    interval: str,
    include_prepost: bool,
) -> dict[str, object]:
    response = requests.get(
        url_template.format(symbol=symbol),
        params={"range": range_, "interval": interval, "includePrePost": "true" if include_prepost else "false",
                **({"events": "splits"} if interval == "1m" else {})},
        headers=US_HEADERS,
        timeout=12,
    )
    response.raise_for_status()
    payload = response.json()
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not result or not _chart_has_prices(result):
        raise ValueError("Yahoo chart data not found")
    return result


def _fetch_chart(symbol: str, range_: str = "1y", interval: str = "1d", include_prepost: bool = False) -> dict[str, object]:
    if "=" in symbol:
        candidates = [_symbol(symbol) if not symbol.endswith("=X") else symbol.upper()]
    else:
        candidates = _chart_symbol_candidates(symbol)
    ranges = [(range_, interval)]
    if range_ == "1y" and interval == "1d":
        ranges.extend([("2y", "1d"), ("6mo", "1d"), ("5y", "1wk")])
    last_error: Optional[Exception] = None
    for yahoo_symbol in candidates:
        for candidate_range, candidate_interval in ranges:
            for url_template in (YAHOO_CHART_URL, YAHOO_CHART_FALLBACK_URL):
                try:
                    return _fetch_yahoo_chart_once(
                        yahoo_symbol,
                        url_template,
                        candidate_range,
                        candidate_interval,
                        include_prepost,
                    )
                except Exception as exc:
                    last_error = exc
                    continue
    raise ValueError(f"Yahoo chart data not found for {symbol}") from last_error


def _us_market_session(now: Optional[datetime] = None) -> dict[str, object]:
    current_value = now or datetime.now(timezone.utc)
    if current_value.tzinfo is None or current_value.utcoffset() is None:
        current_value = current_value.replace(tzinfo=timezone.utc)
    current_utc = current_value.astimezone(timezone.utc)
    current = current_utc.astimezone(NEW_YORK_TZ)
    premarket_start = current.replace(hour=4, minute=0, second=0, microsecond=0)
    afterhours_end = current.replace(hour=20, minute=0, second=0, microsecond=0)
    try:
        exchange_session = official_us_market_session(current.date())
    except USMarketCalendarUnavailable:
        exchange_session = None

    if (
        exchange_session is not None
        and premarket_start <= current < exchange_session.open_at.astimezone(NEW_YORK_TZ)
    ):
        session = "premarket"
        label = "미국 프리장 진행 중"
        is_live = True
    elif (
        exchange_session is not None
        and exchange_session.open_at <= current_utc < exchange_session.close_at
    ):
        session = "regular"
        label = "미국 정규장 진행 중"
        is_live = True
    elif (
        exchange_session is not None
        and exchange_session.close_at <= current_utc
        and current < afterhours_end
    ):
        session = "afterhours"
        label = "미국 애프터장 진행 중"
        is_live = True
    else:
        session = "closed"
        label = "미국 정규장 마감/대기"
        is_live = False
    return {
        "session": session,
        "label": label,
        "is_regular": session == "regular",
        "is_live": is_live,
        "local_time": current,
        "refresh_interval_seconds": 60 if is_live else 300,
    }


def _sector_etf_snapshot(item: dict[str, str], live: bool = False) -> dict[str, object]:
    fallback = False
    try:
        result = _fetch_chart(
            item["symbol"],
            range_="1d" if live else "5d",
            interval="1m" if live else "1d",
            include_prepost=live,
        )
    except ValueError:
        if not live:
            raise
        # Some ETFs have no prints yet in today's premarket (empty 1d chart).
        # Keep the dated last actual print, never invent a current-session price.
        result = _fetch_chart(item["symbol"], range_="5d", interval="1m", include_prepost=True)
        fallback = True
    meta = result.get("meta") or {}
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    close_points = [
        (index, parsed)
        for index, value in enumerate(quote.get("close") or [])
        if (parsed := _to_decimal(value)) is not None
    ]
    timestamps = result.get("timestamp") or []
    price = close_points[-1][1] if live and close_points else _to_decimal(meta.get("regularMarketPrice"))
    previous = _to_decimal(meta.get("chartPreviousClose")) or _to_decimal(meta.get("previousClose"))
    if price is None and close_points:
        price = close_points[-1][1]
    if previous is None and len(close_points) >= 2:
        previous = close_points[-2][1]
    trade_date = None
    observed_at = None
    if close_points:
        timestamp_index = close_points[-1][0]
        timestamp = _list_get(timestamps, timestamp_index)
        if timestamp is not None:
            observed_at = datetime.fromtimestamp(timestamp, timezone.utc)
            trade_date = observed_at.astimezone(NEW_YORK_TZ).date()
    return {
        "symbol": item["symbol"],
        "label": item["label"],
        "sector": item["sector"],
        "trade_date": trade_date,
        "price": price,
        "previous_close": previous,
        "change_rate": _rate(price, previous),
        "source": "Yahoo Finance",
        "observed_at": observed_at,
        "data_mode": "latest_available_reference" if fallback else ("recent_quote" if live else "latest_regular_close"),
    }


def us_sector_moves(refresh: bool = False) -> dict[str, object]:
    session = _us_market_session()
    ttl = US_SECTOR_OPEN_TTL_SECONDS if session["is_live"] else US_SECTOR_CLOSED_TTL_SECONDS
    key = ("us_sector_moves", session["session"])
    if not refresh:
        return US_CACHE.get_or_set(key, ttl, lambda: us_sector_moves(refresh=True))

    rows: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(_sector_etf_snapshot, item, bool(session["is_live"])) for item in US_SECTOR_ETFS]
        for future in as_completed(futures):
            try:
                rows.append(future.result())
            except Exception:
                continue
    order = {item["symbol"]: index for index, item in enumerate(US_SECTOR_ETFS)}
    payload = {
        "as_of": datetime.now(timezone.utc),
        "market_session": session["session"],
        "market_session_label": session["label"],
        "market_local_time": session["local_time"],
        "refresh_interval_seconds": session["refresh_interval_seconds"],
        "data_mode": (
            "mixed_recent_and_reference"
            if any(row.get("data_mode") == "latest_available_reference" for row in rows)
            else f"current_{session['session']}" if session["is_live"] else "latest_regular_close"
        ),
        "items": sorted(rows, key=lambda row: order.get(str(row.get("symbol")), 999)),
    }
    US_CACHE.set(key, payload, ttl)
    return payload


def fetch_chart_range(
    symbol: str,
    range_: str = "1y",
    interval: str = "1d",
    include_prepost: bool = False,
    refresh: bool = False,
) -> dict[str, object]:
    code = _symbol(symbol)
    key = ("us_chart", code, range_, interval, bool(include_prepost))

    def build() -> dict[str, object]:
        return _fetch_chart(
            code,
            range_=range_,
            interval=interval,
            include_prepost=include_prepost,
        )

    if refresh:
        payload = build()
        US_CACHE.set(key, payload, US_TTL_SECONDS)
        return payload
    return US_CACHE.get_or_set(key, US_TTL_SECONDS, build)


def fetch_chart(symbol: str, refresh: bool = False) -> dict[str, object]:
    return fetch_chart_range(symbol, refresh=refresh)


def usdkrw_rate(refresh: bool = False) -> dict[str, object]:
    key = ("us_fx", "USDKRW")
    if refresh:
        US_CACHE.set(key, _usdkrw_rate_payload(), US_FX_TTL_SECONDS)
    return US_CACHE.get_or_set(key, US_FX_TTL_SECONDS, _usdkrw_rate_payload)


def _usdkrw_rate_payload() -> dict[str, object]:
    result = _fetch_chart("USDKRW=X", range_="1d", interval="1m")
    meta = result.get("meta") or {}
    price = _to_decimal(meta.get("regularMarketPrice")) or _to_decimal(meta.get("previousClose"))
    return {
        "base": "USD",
        "quote": "KRW",
        "rate": price,
        "as_of": datetime.now(timezone.utc),
        "source": "Yahoo Finance",
    }


def _chart_price_rows(
    symbol: str,
    result: dict[str, object],
    limit: int,
    *,
    require_adjusted_ohlc: bool = False,
) -> tuple[dict[str, object], list[USPrice]]:
    meta = result.get("meta") or {}
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    adjusted = (result.get("indicators", {}).get("adjclose") or [{}])[0]
    adjusted_closes = adjusted.get("adjclose") or []
    timestamps = result.get("timestamp") or []
    rows: list[USPrice] = []
    for index, ts in enumerate(timestamps):
        raw_close = _to_decimal(_list_get(quote.get("close") or [], index))
        adjusted_close = _to_decimal(_list_get(adjusted_closes, index))
        raw_open = _to_decimal(_list_get(quote.get("open") or [], index))
        raw_high = _to_decimal(_list_get(quote.get("high") or [], index))
        raw_low = _to_decimal(_list_get(quote.get("low") or [], index))
        volume = _list_get(quote.get("volume") or [], index)
        bound_tolerance = (
            max(raw_open, raw_close) * YAHOO_OHLC_BOUND_TOLERANCE
            if raw_open is not None
            and raw_open > 0
            and raw_close is not None
            and raw_close > 0
            else Decimal("0")
        )
        adjusted_ohlc_complete = bool(
            adjusted_close is not None
            and adjusted_close > 0
            and raw_close is not None
            and raw_close > 0
            and raw_open is not None
            and raw_open > 0
            and raw_high is not None
            and raw_high > 0
            and raw_low is not None
            and raw_low > 0
            and raw_high >= raw_low
            # Yahoo occasionally publishes an official open a few basis points
            # outside the reported high/low. Keep rejecting material geometry
            # errors while accepting that bounded provider rounding drift; the
            # normalized row below clamps the final high/low around OHLC.
            and raw_high + bound_tolerance >= max(raw_open, raw_close)
            and raw_low - bound_tolerance <= min(raw_open, raw_close)
            and volume is not None
            and int(volume) > 0
        )
        if require_adjusted_ohlc and not adjusted_ohlc_complete:
            continue
        close = adjusted_close or raw_close
        if close is None or raw_close in (None, Decimal("0")):
            continue
        adjustment_factor = close / raw_close if raw_close is not None else Decimal("1")
        open_price = (raw_open or raw_close) * adjustment_factor
        high = (raw_high or raw_close) * adjustment_factor
        low = (raw_low or raw_close) * adjustment_factor
        # Dollar-volume participation reflects traded notional on that date,
        # so it uses the raw close even though signals use adjusted OHLC.
        trading_value = raw_close * Decimal(str(volume)) if volume is not None else None
        rows.append(
            USPrice(
                code=_symbol(symbol),
                trade_date=datetime.fromtimestamp(ts, timezone.utc).astimezone(NEW_YORK_TZ).date(),
                open=open_price,
                high=max(high, open_price, close),
                low=min(low, open_price, close),
                close=close,
                volume=int(volume) if volume is not None else None,
                trading_value=trading_value,
                adjusted_ohlc_complete=adjusted_ohlc_complete,
            )
        )
    return meta, rows[-limit:]


def chart_prices(symbol: str, refresh: bool = False, limit: int = 250) -> tuple[dict[str, object], list[USPrice]]:
    result = fetch_chart(symbol, refresh=refresh)
    return _chart_price_rows(symbol, result, limit)


def _us_quote_price_and_trade_date(
    meta: dict[str, object],
    latest: Optional[USPrice],
    market_session: str,
) -> tuple[Optional[Decimal], Optional[date]]:
    """Select a Yahoo quote and the date carried by that same observation.

    Yahoo can publish ``regularMarketPrice`` and its timestamp before the daily
    chart appends the completed bar. Pairing that current price with the last
    chart row's date makes the stock dashboard appear one session stale even
    though the displayed price is current.
    """

    candidates: list[tuple[str, str]] = []
    if market_session == "premarket":
        candidates.append(("preMarketPrice", "preMarketTime"))
    elif market_session == "afterhours":
        candidates.append(("postMarketPrice", "postMarketTime"))
    candidates.append(("regularMarketPrice", "regularMarketTime"))

    for price_key, time_key in candidates:
        price = _to_decimal(meta.get(price_key))
        if price is None or price <= 0:
            continue
        timestamp = _to_decimal(meta.get(time_key))
        if timestamp is not None and timestamp > 0:
            try:
                observed_at = datetime.fromtimestamp(
                    float(timestamp),
                    timezone.utc,
                ).astimezone(NEW_YORK_TZ)
                return price, observed_at.date()
            except (OverflowError, OSError, ValueError):
                pass
        return price, latest.trade_date if latest else None

    if latest is None:
        return None, None
    return latest.close, latest.trade_date


def _signal_chart_metadata_matches(
    symbol: str,
    result: dict[str, object],
) -> bool:
    meta = result.get("meta") or {}
    expected_symbol = _symbol(symbol).replace("-", ".")
    observed_symbol = _symbol(str(meta.get("symbol") or "")).replace("-", ".")
    currency = str(meta.get("currency") or "").upper()
    instrument_type = str(meta.get("instrumentType") or "").upper()
    return bool(
        observed_symbol == expected_symbol
        and currency == "USD"
        and instrument_type in {"EQUITY", "ETF"}
    )


def _repair_completed_daily_close_from_intraday(
    symbol: str,
    result: dict[str, object],
    *,
    now: Optional[datetime] = None,
) -> dict[str, object]:
    """Repair provider-lagged recent completed-session rows from Yahoo 5m bars.

    Some Yahoo edges publish the latest daily timestamp, official open/high/low
    and volume before close/adjclose. During the next regular session, the same
    edge can retain a fully-null row for an earlier completed day even after a
    newer daily row is complete. The signal must remain fail-closed, so only
    official XNYS sessions past the 15-minute publication grace are considered.
    A fully-null OHLCV row is rebuilt only from an exact, gap-free vector of
    same-symbol regular-session five-minute bars still present in Yahoo's 5d
    intraday window.
    """

    if not _signal_chart_metadata_matches(symbol, result):
        return result
    timestamps = list(result.get("timestamp") or [])
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    adjusted = (result.get("indicators", {}).get("adjclose") or [{}])[0]
    closes = list(quote.get("close") or [])
    adjusted_closes = list(adjusted.get("adjclose") or [])
    if not timestamps or len(closes) < len(timestamps):
        return result
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)

    repair_candidates: dict[date, dict[str, object]] = {}
    for completed_index, timestamp in enumerate(timestamps):
        provider_close = _to_decimal(_list_get(closes, completed_index))
        provider_adjusted_close = _to_decimal(
            _list_get(adjusted_closes, completed_index)
        )
        # A partially populated or invalid close pair is a different provider
        # contract and must remain fail-closed.
        if provider_close is not None or provider_adjusted_close is not None:
            continue
        session_date = (
            datetime.fromtimestamp(timestamp, timezone.utc)
            .astimezone(NEW_YORK_TZ)
            .date()
        )
        try:
            completed = official_us_market_session(session_date)
        except USMarketCalendarUnavailable:
            continue
        if (
            completed is None
            or current < completed.close_at + US_SIGNAL_PUBLICATION_GRACE
        ):
            continue

        raw_open = _to_decimal(
            _list_get(quote.get("open") or [], completed_index)
        )
        raw_high = _to_decimal(
            _list_get(quote.get("high") or [], completed_index)
        )
        raw_low = _to_decimal(
            _list_get(quote.get("low") or [], completed_index)
        )
        raw_volume = _to_decimal(
            _list_get(quote.get("volume") or [], completed_index)
        )
        provider_ohlv_complete = bool(
            raw_open is not None
            and raw_open > 0
            and raw_high is not None
            and raw_high > 0
            and raw_low is not None
            and raw_low > 0
            and raw_high >= raw_low
            and raw_volume is not None
            and raw_volume > 0
        )
        provider_ohlv_empty = all(
            value is None
            for value in (raw_open, raw_high, raw_low, raw_volume)
        )
        if not provider_ohlv_complete and not provider_ohlv_empty:
            continue
        repair_candidates[session_date] = {
            "index": completed_index,
            "session": completed,
            "raw_open": raw_open,
            "raw_high": raw_high,
            "raw_low": raw_low,
            "raw_volume": raw_volume,
            "provider_ohlv_complete": provider_ohlv_complete,
            "provider_ohlv_empty": provider_ohlv_empty,
            "provider_bounds_invalid": bool(provider_ohlv_complete and not raw_low <= raw_open <= raw_high),
        }
    if not repair_candidates:
        return result

    try:
        intraday = _fetch_chart(
            symbol,
            range_="5d",
            interval="5m",
            include_prepost=False,
        )
    except Exception:
        return result
    if not _signal_chart_metadata_matches(symbol, intraday):
        return result
    intraday_quote = (intraday.get("indicators", {}).get("quote") or [{}])[0]
    intraday_points_by_date: dict[
        date,
        list[
            tuple[
                datetime,
                Optional[Decimal],
                Optional[Decimal],
                Optional[Decimal],
                Optional[Decimal],
                Optional[Decimal],
            ]
        ],
    ] = {session_date: [] for session_date in repair_candidates}
    for index, timestamp in enumerate(intraday.get("timestamp") or []):
        observed_at = datetime.fromtimestamp(timestamp, timezone.utc)
        observed_date = observed_at.astimezone(NEW_YORK_TZ).date()
        candidate = repair_candidates.get(observed_date)
        if candidate is None:
            continue
        completed = candidate["session"]
        open_price = _to_decimal(
            _list_get(intraday_quote.get("open") or [], index)
        )
        high = _to_decimal(_list_get(intraday_quote.get("high") or [], index))
        low = _to_decimal(_list_get(intraday_quote.get("low") or [], index))
        close = _to_decimal(
            _list_get(intraday_quote.get("close") or [], index)
        )
        volume = _to_decimal(
            _list_get(intraday_quote.get("volume") or [], index)
        )
        if completed.open_at <= observed_at <= completed.close_at:
            intraday_points_by_date[observed_date].append(
                (observed_at, open_price, high, low, close, volume)
            )

    repairs: list[dict[str, object]] = []
    for session_date, candidate in repair_candidates.items():
        completed = candidate["session"]
        regular_rows: list[
            tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]
        ] = []
        previous_close: Optional[Decimal] = None
        for point in sorted(intraday_points_by_date[session_date]):
            observed_at, open_price, high, low, close, volume = point
            if all(
                value is None
                for value in (open_price, high, low, close, volume)
            ):
                # Yahoo represents a no-trade five-minute interval as a real
                # timestamp with every quote field null. It is not a missing
                # interval: carry the last traded price with zero volume. A
                # null opening interval has no trustworthy prior price and is
                # therefore still rejected by the exact-vector check below.
                if previous_close is None:
                    continue
                open_price = high = low = close = previous_close
                volume = Decimal("0")
            if (
                open_price is None
                or open_price <= 0
                or high is None
                or high <= 0
                or low is None
                or low <= 0
                or close is None
                or close <= 0
                or volume is None
                or volume < 0
                or high < max(open_price, close)
                or low > min(open_price, close)
            ):
                continue
            regular_rows.append(
                (observed_at, open_price, high, low, close, volume)
            )
            previous_close = close
        if not regular_rows:
            continue
        final_at, _, _, _, intraday_close, _ = regular_rows[-1]
        if final_at < completed.close_at - timedelta(minutes=5):
            continue

        raw_open = candidate["raw_open"]
        raw_high = candidate["raw_high"]
        raw_low = candidate["raw_low"]
        raw_volume = candidate["raw_volume"]
        bounds_rebuilt = False
        if candidate["provider_bounds_invalid"]:
            # A missing close with the open outside H/L is not a valid daily
            # candle. Require every regular five-minute interval, an exact
            # opening anchor, and a compatible consolidated daily volume.
            # Never merely clamp the daily bounds around a guessed close.
            regular_only = [row for row in regular_rows if row[0] < completed.close_at]
            expected = tuple(completed.open_at + timedelta(minutes=5 * index)
                             for index in range(int((completed.close_at - completed.open_at).total_seconds() // 300)))
            if (tuple(row[0] for row in regular_only) != expected
                    or regular_only[0][1] != raw_open
                    or sum((row[5] for row in regular_only), Decimal("0")) > raw_volume):
                continue
            # The optional close-time quote must be an instantaneous flat
            # zero-volume marker, not an additional five-minute interval.
            closing = [row for row in regular_rows if row[0] == completed.close_at]
            if len(closing) > 1 or any(row[5] != 0 or len(set(row[1:5])) != 1 for row in closing):
                continue
            raw_high = max(row[2] for row in regular_rows)
            raw_low = min(row[3] for row in regular_rows)
            bounds_rebuilt = True
        elif candidate["provider_ohlv_complete"]:
            bound_tolerance = (
                max(raw_open, intraday_close) * YAHOO_OHLC_BOUND_TOLERANCE
            )
            if (
                raw_high + bound_tolerance < max(raw_open, intraday_close)
                or raw_low - bound_tolerance > min(raw_open, intraday_close)
            ):
                continue
        else:
            expected_timestamps = tuple(
                completed.open_at + timedelta(minutes=5 * interval_index)
                for interval_index in range(
                    int(
                        (completed.close_at - completed.open_at).total_seconds()
                        // 300
                    )
                )
            )
            observed_timestamps = tuple(row[0] for row in regular_rows)
            if observed_timestamps != expected_timestamps:
                continue
            raw_open = regular_rows[0][1]
            raw_high = max(row[2] for row in regular_rows)
            raw_low = min(row[3] for row in regular_rows)
            raw_volume = sum((row[5] for row in regular_rows), Decimal("0"))
            if raw_volume <= 0:
                continue
        repairs.append(
            {
                "index": candidate["index"],
                "close": intraday_close,
                "raw_open": raw_open,
                "raw_high": raw_high,
                "raw_low": raw_low,
                "raw_volume": raw_volume,
                "provider_ohlv_empty": candidate["provider_ohlv_empty"],
                "bounds_rebuilt": bounds_rebuilt,
            }
        )
    if not repairs:
        return result

    repaired = deepcopy(result)
    repaired_indicators = repaired.setdefault("indicators", {})
    repaired_quotes = repaired_indicators.setdefault("quote", [{}])
    if not repaired_quotes:
        repaired_quotes.append({})
    repaired_adjusted = repaired_indicators.setdefault(
        "adjclose", [{"adjclose": [None] * len(timestamps)}]
    )
    if not repaired_adjusted:
        repaired_adjusted.append({"adjclose": [None] * len(timestamps)})
    repaired_close_values = repaired_quotes[0].setdefault(
        "close", [None] * len(timestamps)
    )
    repaired_adjusted_values = repaired_adjusted[0].setdefault(
        "adjclose", [None] * len(timestamps)
    )
    for values in (repaired_close_values, repaired_adjusted_values):
        while len(values) < len(timestamps):
            values.append(None)
    for repair in repairs:
        completed_index = int(repair["index"])
        repaired_close = repair["close"]
        repaired_close_values[completed_index] = float(repaired_close)
        repaired_adjusted_values[completed_index] = float(repaired_close)
        if repair["bounds_rebuilt"]:
            repaired_quotes[0]["high"][completed_index] = float(repair["raw_high"])
            repaired_quotes[0]["low"][completed_index] = float(repair["raw_low"])
            repaired.setdefault("meta", {}).setdefault("signal_daily_repairs", []).append({
                "timestamp": timestamps[completed_index],
                "basis": "complete_regular_5m_open_anchor_and_daily_volume",
                "fields": ["high", "low", "close", "adjclose"],
            })
        if repair["provider_ohlv_empty"]:
            for key, value in (
                ("open", repair["raw_open"]),
                ("high", repair["raw_high"]),
                ("low", repair["raw_low"]),
                ("volume", repair["raw_volume"]),
            ):
                values = repaired_quotes[0].setdefault(
                    key, [None] * len(timestamps)
                )
                while len(values) < len(timestamps):
                    values.append(None)
                values[completed_index] = float(value)
    return repaired


def chart_prices_range(
    symbol: str,
    range_: str,
    interval: str = "1d",
    refresh: bool = False,
    limit: int = 2000,
    require_adjusted_ohlc: bool = False,
) -> tuple[dict[str, object], list[USPrice]]:
    result = fetch_chart_range(symbol, range_=range_, interval=interval, refresh=refresh)
    if require_adjusted_ohlc:
        if not _signal_chart_metadata_matches(symbol, result):
            raise ValueError("Yahoo signal chart metadata is not a matching USD equity")
        if interval == "1d":
            result = _repair_completed_daily_close_from_intraday(symbol, result)
    return _chart_price_rows(
        symbol,
        result,
        limit,
        require_adjusted_ohlc=require_adjusted_ohlc,
    )


def _price_dict(row: USPrice) -> dict[str, object]:
    return {
        "code": row.code,
        "trade_date": row.trade_date,
        "open": row.open,
        "high": row.high,
        "low": row.low,
        "close": row.close,
        "volume": row.volume,
        "trading_value": row.trading_value,
        "market_cap": row.market_cap,
        "listed_shares": row.listed_shares,
    }


def us_prices(
    symbol: str,
    limit: int = 250,
    refresh: bool = False,
    range_: str = "10y",
) -> list[dict[str, object]]:
    stock = resolve_us_stock(symbol)
    _, rows = chart_prices_range(
        stock["code"],
        range_=range_,
        interval="1d",
        refresh=refresh,
        limit=limit,
    )
    return [_price_dict(row) for row in rows]


def us_intraday_prices(
    symbol: str,
    range_: str = "1d",
    interval: str = "1m",
    refresh: bool = False,
) -> dict[str, object]:
    stock = resolve_us_stock(symbol)
    session = _us_market_session()
    result = fetch_chart_range(
        stock["code"],
        range_=range_,
        interval=interval,
        include_prepost=session["session"] in {"premarket", "afterhours"},
        refresh=refresh,
    )
    meta = result.get("meta") or {}
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    timestamps = result.get("timestamp") or []
    points: list[dict[str, object]] = []
    for index, timestamp in enumerate(timestamps):
        close = _to_decimal(_list_get(quote.get("close") or [], index))
        if close is None:
            continue
        local = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(NEW_YORK_TZ)
        open_price = _to_decimal(_list_get(quote.get("open") or [], index)) or close
        high = _to_decimal(_list_get(quote.get("high") or [], index)) or close
        low = _to_decimal(_list_get(quote.get("low") or [], index)) or close
        volume = _list_get(quote.get("volume") or [], index)
        points.append({
            "trade_date": local.date(),
            "trade_time": local.strftime("%H%M%S"),
            "open": open_price,
            "high": max(high, open_price, close),
            "low": min(low, open_price, close),
            "close": close,
            "price": close,
            "volume": int(volume) if volume is not None else None,
        })
    regular_points_by_date: dict[date, list[dict[str, object]]] = {}
    for point in points:
        trade_time = str(point["trade_time"])
        if "093000" <= trade_time <= "160000":
            regular_points_by_date.setdefault(point["trade_date"], []).append(point)
    regular_trade_dates = sorted(regular_points_by_date)
    regular_trade_date = regular_trade_dates[-1] if regular_trade_dates else None
    regular_reference_price = _us_intraday_reference_price(meta)
    if len(regular_trade_dates) >= 2:
        previous_session_points = regular_points_by_date[regular_trade_dates[-2]]
        if previous_session_points:
            regular_reference_price = _to_decimal(previous_session_points[-1].get("close")) or regular_reference_price
    return {
        "code": stock["code"],
        "source": "Yahoo Finance",
        "as_of": session["local_time"],
        "market_state": "open" if session["is_live"] else "closed",
        "market_session": session["session"],
        "market_session_label": session["label"],
        "market_timezone": "America/New_York",
        "range": range_,
        "interval": interval,
        "trade_date": points[-1]["trade_date"] if points else None,
        "regular_trade_date": regular_trade_date,
        "reference_price": _us_intraday_reference_price(meta),
        "regular_reference_price": regular_reference_price,
        "points": points,
    }


def _nth_from_end(items: list[USPrice], offset: int) -> Optional[USPrice]:
    return items[-1 - offset] if len(items) > offset else None


def _us_previous_close(
    meta: dict[str, object],
    fallback: Optional[Decimal] = None,
) -> Optional[Decimal]:
    return (
        _to_decimal(meta.get("regularMarketPreviousClose"))
        or fallback
        or _to_decimal(meta.get("previousClose"))
        or _to_decimal(meta.get("chartPreviousClose"))
    )


def _us_intraday_reference_price(meta: dict[str, object]) -> Optional[Decimal]:
    reference = (
        _to_decimal(meta.get("regularMarketPreviousClose"))
        or _to_decimal(meta.get("previousClose"))
    )
    if reference is not None:
        return reference
    price = _to_decimal(meta.get("regularMarketPrice"))
    change_rate = _to_decimal(meta.get("regularMarketChangePercent"))
    if price is not None and change_rate is not None and change_rate != Decimal("-100"):
        return price / (Decimal("1") + change_rate / Decimal("100"))
    return _to_decimal(meta.get("chartPreviousClose"))


def _momentum(prices: list[USPrice]) -> dict[str, object]:
    latest = prices[-1] if prices else None
    one_week = _nth_from_end(prices, 5)
    one_month = _nth_from_end(prices, 21)
    three_month = _nth_from_end(prices, 63)
    recent_values = [row.trading_value for row in prices[-5:] if row.trading_value is not None]
    baseline_values = [row.trading_value for row in prices[-25:-5] if row.trading_value is not None]
    recent_average = Decimal(str(mean(recent_values))) if recent_values else None
    baseline_average = Decimal(str(mean(baseline_values))) if baseline_values else None
    return {
        "one_week_return": _rate(latest.close if latest else None, one_week.close if one_week else None),
        "one_month_return": _rate(latest.close if latest else None, one_month.close if one_month else None),
        "three_month_return": _rate(latest.close if latest else None, three_month.close if three_month else None),
        "trading_value_change": _rate(recent_average, baseline_average),
        "latest_trading_value": latest.trading_value if latest else None,
        "baseline_trading_value": _round_decimal(baseline_average, "1") if baseline_average is not None else None,
    }


def _preferred_liquidity_etf(stock: dict[str, object]) -> str:
    sector = str(stock.get("sector") or "")
    market = str(stock.get("market") or "")
    if any(keyword in sector for keyword in ("반도체", "메모리")):
        return "SOXX"
    if any(keyword in sector for keyword in ("클라우드", "소프트웨어", "AI", "광고", "소셜", "보안", "EDA", "네트워크", "IT 서비스", "핀테크")):
        return "XLK"
    if any(keyword in sector for keyword in ("금융", "결제")):
        return "XLF"
    if "에너지" in sector:
        return "XLE"
    if "소재" in sector:
        return "XLB"
    if any(keyword in sector for keyword in ("산업재", "운송", "항공")):
        return "XLI"
    if any(keyword in sector for keyword in ("헬스케어", "바이오", "의료")):
        return "XLV"
    if "필수소비재" in sector:
        return "XLP"
    if any(keyword in sector for keyword in ("전력", "원전", "유틸리티")):
        return "XLU"
    if any(keyword in sector for keyword in ("소비", "전기차", "유통", "여행", "이커머스", "콘텐츠", "자동차")):
        return "XLY"
    if market == "SP500":
        return "SPY"
    return "QQQ"


def _trading_value_flow(momentum: dict[str, object]) -> Optional[Decimal]:
    latest = _to_decimal(momentum.get("latest_trading_value"))
    baseline = _to_decimal(momentum.get("baseline_trading_value"))
    if latest is None or baseline is None:
        return None
    return _round_decimal(latest - baseline, "1")


def _us_liquidity_proxy(
    stock: dict[str, object],
    stock_momentum: dict[str, object],
) -> dict[str, object]:
    etf_symbol = _preferred_liquidity_etf(stock)
    etf_momentum: dict[str, object] = {}
    try:
        _, etf_prices = chart_prices(etf_symbol, limit=60)
        etf_momentum = _momentum(etf_prices)
    except Exception:
        etf_momentum = {}
    stock_flow = _trading_value_flow(stock_momentum)
    etf_flow = _trading_value_flow(etf_momentum)
    return {
        "flow_semantics": "dollar_volume_participation_proxy",
        "stock_dollar_volume_delta": stock_flow,
        "sector_etf_dollar_volume_delta": etf_flow,
        "stock_dollar_volume_change": stock_momentum.get("trading_value_change"),
        "sector_etf_dollar_volume_change": etf_momentum.get("trading_value_change"),
        "source": "Yahoo Finance volume proxy",
        "flow_type": "price_volume_participation_proxy",
        "proxy_notice": "투자자 순매수나 ETF 순유입이 아닌 가격·거래량 기반 거래대금 변화입니다.",
        "stock_liquidity_label": "개별 종목 거래대금 변화",
        "etf_symbol": etf_symbol,
        "etf_liquidity_label": f"{etf_symbol} 거래대금 변화",
    }


def _search_yahoo(query: str, limit: int = 20, news_count: int = 0) -> dict[str, object]:
    response = requests.get(
        YAHOO_SEARCH_URL,
        params={"q": query, "quotesCount": limit, "newsCount": news_count},
        headers=US_HEADERS,
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


def search_us_stocks(query: str, limit: int = 20) -> list[dict[str, object]]:
    cleaned = query.strip()
    normalized = cleaned.upper()
    query_key = _company_key(cleaned)
    items: dict[str, dict[str, object]] = {}
    for item in US_EQUITY_UNIVERSE:
        item_key = _company_key(item["name"])
        if (
            normalized in item["code"]
            or cleaned.lower() in item["name"].lower()
            or (
                len(query_key) >= 4
                and (
                    query_key in item_key
                    or (len(item_key) >= 4 and item_key in query_key)
                )
            )
            or _korean_alias_match(query_key, item["code"])
        ):
            items[item["code"]] = {
                "code": item["code"],
                "name": item["name"],
                "market": item.get("market", "NASDAQ"),
                "markets": item.get("markets") or [item.get("market", "NASDAQ")],
                "sector": item["sector"],
            }
    try:
        search_query = cleaned
        if len(query_key) >= 4 and query_key != _company_key(cleaned.replace(".", " ")):
            search_query = query_key
        payload = _search_yahoo(search_query, limit=limit)
        for quote in payload.get("quotes") or []:
            symbol = _symbol(quote.get("symbol") or "")
            if not symbol or quote.get("quoteType") not in {None, "EQUITY"}:
                continue
            market = _fmt_market(quote.get("exchange"))
            if market not in {"NASDAQ", "NYSE", "US"}:
                continue
            items[symbol] = {
                "code": symbol,
                "name": quote.get("longname") or quote.get("shortname") or symbol,
                "market": market,
                "markets": (US_UNIVERSE_BY_CODE.get(symbol) or {}).get("markets") or [market],
                "sector": (US_UNIVERSE_BY_CODE.get(symbol) or {}).get("sector"),
            }
    except Exception:
        pass
    return list(items.values())[:limit]


def resolve_us_stock(query: str) -> dict[str, object]:
    code = _symbol(query)
    if code in US_UNIVERSE_BY_CODE:
        item = US_UNIVERSE_BY_CODE[code]
        return {
            "code": code,
            "name": item["name"],
            "market": item.get("market", "NASDAQ"),
            "markets": item.get("markets") or [item.get("market", "NASDAQ")],
            "sector": item["sector"],
        }
    matches = search_us_stocks(query, limit=1)
    if matches:
        return matches[0]
    if not code:
        raise ValueError(f"US stock not found for {query}")
    meta, _ = chart_prices(code, limit=1)
    return {
        "code": code,
        "name": meta.get("longName") or meta.get("shortName") or code,
        "market": _fmt_market(meta.get("exchangeName")),
        "markets": (US_UNIVERSE_BY_CODE.get(code) or {}).get("markets") or [],
        "sector": (US_UNIVERSE_BY_CODE.get(code) or {}).get("sector"),
    }


def _news(
    symbol: str,
    *,
    stock: Optional[dict[str, object]] = None,
    now: Optional[datetime] = None,
) -> list[dict[str, object]]:
    if stock is None:
        try:
            stock = resolve_us_stock(symbol)
        except Exception:
            stock = {"code": _symbol(symbol), "name": ""}
    for loader in (_naver_world_local_news_items, _naver_news_items):
        try:
            rows = []
            for item in loader(symbol, limit=30, stock=stock, now=now):
                title = str(item.get("title") or "").strip()
                if not title or not re.search(r"[가-힣]", title):
                    continue
                rows.append(item)
            filtered = _filter_us_news_for_stock(rows, stock, limit=10, now=now)
            if filtered:
                return filtered
        except Exception:
            continue
    return []


def _financial_series_rows(
    fundamentals: dict[str, list[dict[str, object]]],
    scope: str,
) -> list[dict[str, object]]:
    prefix = "quarterly" if scope == "quarterly" else "annual"
    metric_names = {
        "revenue": f"{prefix}TotalRevenue",
        "operating_profit": f"{prefix}OperatingIncome",
        "net_income": f"{prefix}NetIncome",
        "eps": f"{prefix}DilutedEPS",
    }
    rows_by_date: dict[str, dict[str, object]] = {}
    for key, metric_name in metric_names.items():
        for item in _metric_series(fundamentals, metric_name):
            as_of = str(item.get("asOfDate") or "")[:10]
            value = _raw_metric_value(item)
            if not as_of or value is None:
                continue
            rows_by_date.setdefault(as_of, {})[key] = value
    rows: list[dict[str, object]] = []
    for as_of, values in sorted(rows_by_date.items()):
        revenue = _to_decimal(values.get("revenue"))
        operating_profit = _to_decimal(values.get("operating_profit"))
        net_income = _to_decimal(values.get("net_income"))
        rows.append(
            {
                "period": as_of[:4] if scope == "annual" else as_of[:7].replace("-", "."),
                "reported_at": as_of,
                "estimated": False,
                **values,
                "operating_margin": _round_decimal(operating_profit / revenue * Decimal("100")) if revenue and operating_profit is not None else None,
                "net_margin": _round_decimal(net_income / revenue * Decimal("100")) if revenue and net_income is not None else None,
            }
        )
    return rows[-6:] if scope == "annual" else rows[-8:]


def _classify_us_news_item(item: dict[str, object]) -> dict[str, object]:
    title = str(item.get("title") or "")
    lowered = title.lower()
    raw_score = 0
    reasons: list[str] = []
    for phrase, weight, reason in US_NEWS_POSITIVE_SIGNALS:
        if phrase in lowered:
            raw_score += weight
            reasons.append(reason)
    for phrase, weight, reason in US_NEWS_NEGATIVE_SIGNALS:
        if phrase in lowered:
            raw_score -= weight
            reasons.append(reason)
    normalized_score = max(-100, min(100, raw_score * 20))
    if normalized_score > 0:
        sentiment = "positive"
        sentiment_label = "긍정"
    elif normalized_score < 0:
        sentiment = "negative"
        sentiment_label = "부정"
    else:
        sentiment = "neutral"
        sentiment_label = "중립"
    confidence = "높음" if abs(raw_score) >= 4 else "보통" if abs(raw_score) >= 2 else "낮음"
    return {
        **item,
        "sentiment": sentiment,
        "sentiment_label": sentiment_label,
        "sentiment_score": Decimal(str(normalized_score)),
        "sentiment_confidence": confidence,
        "sentiment_reason": ", ".join(dict.fromkeys(reasons)) if reasons else "명확한 방향성 단어 없음",
    }


def _classify_us_news(items: list[dict[str, object]]) -> list[dict[str, object]]:
    return [_classify_us_news_item(item) for item in items]


def _extract_target_price(title: str) -> Optional[Decimal]:
    patterns = [
        r"price target (?:to|at|of) \$?([0-9]+(?:\.[0-9]+)?)",
        r"(?:raises|raised|cuts|cut|lowers|lowered).{0,40}target.{0,20}\$?([0-9]+(?:\.[0-9]+)?)",
        r"\$([0-9]+(?:\.[0-9]+)?) price target",
    ]
    for pattern in patterns:
        match = re.search(pattern, title, flags=re.IGNORECASE)
        if match:
            return _to_decimal(match.group(1))
    return None


def _research_proxy(news_items: list[dict[str, object]]) -> dict[str, object]:
    signal_items = []
    up_count = 0
    down_count = 0
    latest_target_price = None
    latest_opinion = None
    latest_report_at = None
    for item in news_items:
        title = str(item.get("title") or "")
        lowered = title.lower()
        is_up = any(
            phrase in lowered
            for phrase in (
                "upgrade",
                "raises price target",
                "raised price target",
                "price target raised",
                "bullish",
                "outperform",
                "buy rating",
                "stays bullish",
            )
        )
        is_down = any(
            phrase in lowered
            for phrase in (
                "downgrade",
                "cuts price target",
                "cut price target",
                "price target cut",
                "lowers price target",
                "bearish",
                "underperform",
                "sell rating",
            )
        )
        if not is_up and not is_down:
            continue
        signal_items.append(item)
        if is_up:
            up_count += 1
        if is_down:
            down_count += 1
        if latest_target_price is None:
            latest_target_price = _extract_target_price(title)
        if latest_opinion is None:
            latest_opinion = "상향/긍정" if is_up and not is_down else "하향/부정" if is_down and not is_up else "혼재"
        if latest_report_at is None:
            latest_report_at = item.get("published_at")
    total = len(signal_items)
    return {
        "report_count_90d": total,
        "target_up_count": up_count,
        "target_down_count": down_count,
        "target_up_ratio": _round_decimal(Decimal(up_count) / Decimal(total) * Decimal("100")) if total else None,
        "latest_target_price": latest_target_price,
        "latest_opinion": latest_opinion,
        "latest_report_at": latest_report_at,
    }


def _grade_tone(grade: object) -> int:
    normalized = str(grade or "").lower()
    if any(word in normalized for word in ("strong buy", "buy", "outperform", "overweight", "positive")):
        return 1
    if any(word in normalized for word in ("sell", "underperform", "underweight", "negative")):
        return -1
    return 0


def _grade_label(grade: object) -> Optional[str]:
    normalized = str(grade or "").strip().lower()
    if not normalized:
        return None
    if "strong buy" in normalized:
        return "강력매수"
    if "buy" in normalized:
        return "매수"
    if any(word in normalized for word in ("outperform", "overweight")):
        return "시장상회"
    if any(word in normalized for word in ("hold", "neutral", "equal weight", "market perform")):
        return "중립"
    if any(word in normalized for word in ("underperform", "underweight")):
        return "시장하회"
    if "sell" in normalized:
        return "매도"
    return str(grade)


def _recommendation_key_label(key: object, mean: Optional[Decimal] = None) -> Optional[str]:
    normalized = str(key or "").replace("_", " ").strip().lower()
    labels = {
        "strong buy": "강력매수",
        "buy": "매수",
        "hold": "중립",
        "underperform": "시장하회",
        "sell": "매도",
    }
    if normalized in labels:
        return labels[normalized]
    if mean is not None:
        if mean <= Decimal("1.8"):
            return "강력매수"
        if mean <= Decimal("2.5"):
            return "매수"
        if mean <= Decimal("3.5"):
            return "중립"
        if mean <= Decimal("4.2"):
            return "시장하회"
        return "매도"
    return None


def _research_from_quote_summary(
    summary: dict[str, object],
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    financial = summary.get("financialData") if isinstance(summary.get("financialData"), dict) else {}
    trend = summary.get("recommendationTrend") if isinstance(summary.get("recommendationTrend"), dict) else {}
    history = summary.get("upgradeDowngradeHistory") if isinstance(summary.get("upgradeDowngradeHistory"), dict) else {}
    trend_rows = trend.get("trend") if isinstance(trend, dict) else []
    current_trend = next((row for row in trend_rows if isinstance(row, dict) and row.get("period") == "0m"), None)
    if current_trend is None and isinstance(trend_rows, list) and trend_rows:
        current_trend = trend_rows[0] if isinstance(trend_rows[0], dict) else None

    trend_counts = {
        key: int(current_trend.get(key) or 0) if isinstance(current_trend, dict) else 0
        for key in ("strongBuy", "buy", "hold", "sell", "strongSell")
    }
    trend_total = sum(trend_counts.values())
    positive_trend = trend_counts["strongBuy"] + trend_counts["buy"]
    negative_trend = trend_counts["sell"] + trend_counts["strongSell"]

    current_time = now or datetime.now(timezone.utc)
    history_rows = []
    if isinstance(history, dict):
        for row in history.get("history") or []:
            if not isinstance(row, dict):
                continue
            report_at = _parse_epoch_datetime(row.get("epochGradeDate"))
            if report_at and report_at < current_time - timedelta(days=90):
                continue
            history_rows.append({**row, "report_at": report_at})

    up_count = 0
    down_count = 0
    latest_target_price = _yahoo_raw_value(financial, "targetMeanPrice")
    latest_opinion = _recommendation_key_label(
        _yahoo_text_value(financial, "recommendationKey"),
        _yahoo_raw_value(financial, "recommendationMean"),
    )
    latest_report_at = None
    for row in history_rows:
        action = str(row.get("action") or "").lower()
        price_action = str(row.get("priceTargetAction") or "").lower()
        to_tone = _grade_tone(row.get("toGrade"))
        from_tone = _grade_tone(row.get("fromGrade"))
        if action == "up" or "raise" in price_action or to_tone > from_tone:
            up_count += 1
        elif action == "down" or any(word in price_action for word in ("lower", "cut", "reduce")) or to_tone < from_tone:
            down_count += 1
        if latest_report_at is None and row.get("report_at"):
            latest_report_at = row.get("report_at")
        if latest_target_price is None:
            latest_target_price = _to_decimal(row.get("currentPriceTarget"))
        if latest_opinion is None and row.get("toGrade"):
            latest_opinion = _grade_label(row.get("toGrade"))

    if up_count == 0 and down_count == 0 and trend_total:
        up_count = positive_trend
        down_count = negative_trend

    analyst_count = int(_yahoo_raw_value(financial, "numberOfAnalystOpinions") or 0)
    report_count = len(history_rows) or analyst_count or trend_total
    ratio_denominator = trend_total or (up_count + down_count)
    target_up_ratio = (
        _round_decimal(Decimal(positive_trend or up_count) / Decimal(ratio_denominator) * Decimal("100"))
        if ratio_denominator
        else None
    )
    return {
        "report_count_90d": report_count,
        "target_up_count": up_count,
        "target_down_count": down_count,
        "target_up_ratio": target_up_ratio,
        "latest_target_price": latest_target_price,
        "latest_opinion": latest_opinion,
        "latest_report_at": latest_report_at,
        "analyst_opinion_count": analyst_count or trend_total,
        "recommendation_mean": _yahoo_raw_value(financial, "recommendationMean"),
        "target_high_price": _yahoo_raw_value(financial, "targetHighPrice"),
        "target_low_price": _yahoo_raw_value(financial, "targetLowPrice"),
        "source": "Yahoo Finance quoteSummary",
    }


def _merge_research_signals(news_research: dict[str, object], analyst_research: dict[str, object]) -> dict[str, object]:
    if not analyst_research.get("report_count_90d"):
        return news_research
    merged = {**news_research}
    analyst_count = int(analyst_research.get("report_count_90d") or 0)
    news_count = int(merged.get("report_count_90d") or 0)
    if analyst_count >= news_count:
        for key in (
            "report_count_90d",
            "target_up_count",
            "target_down_count",
            "target_up_ratio",
            "latest_opinion",
            "latest_report_at",
        ):
            if analyst_research.get(key) is not None:
                merged[key] = analyst_research[key]
    for key in (
        "latest_target_price",
        "analyst_opinion_count",
        "recommendation_mean",
        "target_high_price",
        "target_low_price",
        "source",
    ):
        if analyst_research.get(key) is not None:
            merged[key] = analyst_research[key]
    return merged


def _financial_snapshot(
    fundamentals: dict[str, list[dict[str, object]]],
    price: Optional[Decimal],
) -> dict[str, object]:
    quarterly_revenue, revenue_date = _latest_metric(fundamentals, "quarterlyTotalRevenue")
    quarterly_operating_income, profit_date = _latest_metric(fundamentals, "quarterlyOperatingIncome")
    quarterly_eps, eps_date = _latest_metric(fundamentals, "quarterlyDilutedEPS")
    ttm_revenue = _sum_latest_quarters(fundamentals, "quarterlyTotalRevenue") or _latest_metric(fundamentals, "annualTotalRevenue")[0]
    ttm_operating_income = _sum_latest_quarters(fundamentals, "quarterlyOperatingIncome") or _latest_metric(fundamentals, "annualOperatingIncome")[0]
    ttm_eps = _sum_latest_quarters(fundamentals, "quarterlyDilutedEPS") or _latest_metric(fundamentals, "annualDilutedEPS")[0]
    shares, _ = _latest_metric(
        fundamentals,
        "quarterlyOrdinarySharesNumber",
        "quarterlyShareIssued",
        "annualOrdinarySharesNumber",
        "annualShareIssued",
    )
    equity, _ = _latest_metric(
        fundamentals,
        "quarterlyStockholdersEquity",
        "quarterlyCommonStockEquity",
        "quarterlyTangibleBookValue",
        "annualStockholdersEquity",
        "annualCommonStockEquity",
        "annualTangibleBookValue",
    )
    trailing_pe, _ = _latest_metric(fundamentals, "trailingPeRatio")
    per_series = [
        value
        for value in (_raw_metric_value(item) for item in _metric_series(fundamentals, "trailingPeRatio"))
        if value is not None and value > 0
    ]
    dividend_yield, _ = _latest_metric(fundamentals, "trailingAnnualDividendYield")
    if dividend_yield is not None and dividend_yield < Decimal("1"):
        dividend_yield = dividend_yield * Decimal("100")
    market_cap = price * shares if price is not None and shares is not None else None
    bps = _safe_ratio(equity, shares)
    per = trailing_pe or _safe_ratio(price, ttm_eps)
    pbr = _safe_ratio(price, bps) or _safe_ratio(market_cap, equity)
    if pbr is not None and pbr < Decimal("0.05"):
        pbr = None
        market_cap = None
    revenue_growth = _metric_growth(fundamentals, "quarterlyTotalRevenue")
    operating_profit_growth = _metric_growth(fundamentals, "quarterlyOperatingIncome")
    latest_date = revenue_date or profit_date or eps_date
    event_title = []
    if quarterly_revenue is not None:
        event_title.append(f"매출 ${_round_decimal(quarterly_revenue / Decimal('1000000000'), '0.1')}B")
    if quarterly_operating_income is not None:
        event_title.append(f"영업이익 ${_round_decimal(quarterly_operating_income / Decimal('1000000000'), '0.1')}B")
    if quarterly_eps is not None:
        event_title.append(f"EPS ${_round_decimal(quarterly_eps, '0.01')}")
    latest_events = []
    if event_title:
        latest_events.append(
            _metric_event(
                "최근 분기 " + " · ".join(event_title),
                latest_date,
                operating_profit_growth if operating_profit_growth is not None else revenue_growth,
            )
        )
    return {
        "ttm_revenue": ttm_revenue,
        "ttm_operating_income": ttm_operating_income,
        "ttm_eps": ttm_eps,
        "quarterly_revenue": quarterly_revenue,
        "quarterly_operating_income": quarterly_operating_income,
        "quarterly_eps": quarterly_eps,
        "revenue_growth": revenue_growth,
        "operating_profit_growth": operating_profit_growth,
        "shares": shares,
        "market_cap": market_cap,
        "equity": equity,
        "bps": bps,
        "per": _round_decimal(per) if per is not None else None,
        "pbr": _round_decimal(pbr) if pbr is not None else None,
        "per_series": per_series,
        "dividend_yield": _round_decimal(dividend_yield) if dividend_yield is not None else None,
        "latest_events": latest_events,
    }


def _market_cap_with_quote_fallback(
    symbol: str,
    financials: dict[str, object],
    refresh: bool = False,
) -> Optional[Decimal]:
    financial_market_cap = _to_decimal(financials.get("market_cap"))
    if financial_market_cap is not None and financial_market_cap > 0:
        return financial_market_cap
    try:
        quote = fetch_us_quote_batch([symbol], refresh=refresh).get(_symbol(symbol), {})
    except Exception:
        return None
    quote_market_cap = _to_decimal(quote.get("marketCap"))
    return quote_market_cap if quote_market_cap is not None and quote_market_cap > 0 else None


def build_us_dashboard(symbol: str, refresh: bool = False) -> dict[str, object]:
    stock = resolve_us_stock(symbol)
    meta, prices = chart_prices(stock["code"], refresh=refresh, limit=250)
    latest = prices[-1] if prices else None
    previous = _nth_from_end(prices, 1)
    market_session = _us_market_session()
    price, quote_trade_date = _us_quote_price_and_trade_date(
        meta,
        latest,
        str(market_session["session"]),
    )
    previous_close = _us_previous_close(meta, previous.close if previous else None)
    day_high = _to_decimal(meta.get("regularMarketDayHigh"))
    day_low = _to_decimal(meta.get("regularMarketDayLow"))
    volume = meta.get("regularMarketVolume") or (latest.volume if latest else None)
    trading_value = price * Decimal(str(volume)) if price is not None and volume is not None else None
    news_stock = {
        **stock,
        "exchange_name": meta.get("exchangeName"),
        "full_exchange_name": meta.get("fullExchangeName"),
    }
    domestic_news_items = _classify_us_news(_news(stock["code"], stock=news_stock))
    overseas_news_items = _classify_us_news(
        _yahoo_news_items(stock["code"], limit=10, stock=news_stock)
    )
    news_items = [*domestic_news_items, *overseas_news_items]
    sentiment_points = [Decimal(str(item.get("sentiment_score") or 0)) for item in news_items]
    positive = sum(1 for item in news_items if item.get("sentiment") == "positive")
    negative = sum(1 for item in news_items if item.get("sentiment") == "negative")
    neutral = max(0, len(news_items) - positive - negative)
    sentiment_score = _round_decimal(sum(sentiment_points) / Decimal(len(sentiment_points))) if sentiment_points else None
    chart = _chart_analysis(prices)
    momentum = _momentum(prices)
    flows = _us_liquidity_proxy(stock, momentum)
    try:
        fundamentals = fetch_us_fundamentals(stock["code"], refresh=refresh)
    except Exception:
        fundamentals = {}
    financials = _financial_snapshot(fundamentals, price) if fundamentals else {}
    financials["market_cap"] = _market_cap_with_quote_fallback(
        stock["code"],
        financials,
        refresh=refresh,
    )
    peer_stats = _industry_valuation_stats(_peer_group_key(stock)) if financials else {}
    per_zscore = _zscore(financials.get("per"), financials.get("per_series") or []) or _zscore(
        financials.get("per"), peer_stats.get("per_values") or []
    )
    pbr_zscore = _zscore(financials.get("pbr"), peer_stats.get("pbr_values") or [])
    if financials and (per_zscore is None or (pbr_zscore is None and financials.get("pbr") is not None)):
        market_stats = _industry_valuation_stats("all")
        per_zscore = per_zscore or _zscore(financials.get("per"), market_stats.get("per_values") or [])
        pbr_zscore = pbr_zscore or _zscore(financials.get("pbr"), market_stats.get("pbr_values") or [])
    research = _research_proxy(news_items)
    try:
        analyst_research = _research_from_quote_summary(fetch_us_research_summary(stock["code"], refresh=refresh))
        research = _merge_research_signals(research, analyst_research)
    except Exception:
        pass
    try:
        filings = sec_filings(stock["code"], limit=8, refresh=refresh)
    except Exception:
        filings = []

    return {
        "code": stock["code"],
        "name": stock["name"],
        "market": stock["market"],
        "currency": "USD",
        "flow_semantics": "dollar_volume_participation_proxy",
        "as_of": datetime.now(timezone.utc),
        "company_profile": {
            "short_summary": (
                f"{stock['name']} 종목은 미국 {stock['market']}에 상장된 "
                f"{stock.get('sector') or '기업'} 종목입니다. 실적, 밸류에이션, 뉴스와 SEC 공시를 함께 확인하세요."
            ),
            "industry": stock.get("sector"),
            "sector": stock.get("sector"),
            "source_label": "SEC EDGAR · Yahoo Finance",
            "source_url": f"https://www.sec.gov/edgar/search/#/q={stock['code']}",
        },
        "financial_series": {
            "annual": _financial_series_rows(fundamentals, "annual") if fundamentals else [],
            "quarterly": _financial_series_rows(fundamentals, "quarterly") if fundamentals else [],
            "currency": "USD",
            "unit": "USD",
            "source": "Yahoo Finance 재무 데이터",
        },
        "quote": {
            "trade_date": quote_trade_date,
            "price": price,
            "previous_close": previous_close,
            "change_value": price - previous_close if price is not None and previous_close is not None else None,
            "change_rate": _rate(price, previous_close),
            "day_high": day_high,
            "day_low": day_low,
            "volume": int(volume) if volume is not None else None,
            "trading_value": trading_value,
            "market_cap": financials.get("market_cap"),
            "market_session": market_session["session"],
            "market_session_label": market_session["label"],
            "market_local_time": market_session["local_time"],
            "is_live": market_session["is_live"],
        },
        "revisions": {
            **research,
            "estimated_revenue": financials.get("ttm_revenue"),
            "estimated_operating_profit": financials.get("ttm_operating_income"),
            "estimated_eps": financials.get("ttm_eps"),
            "estimated_per": financials.get("per"),
        },
        "surprise": {
            "recent_count": len(financials.get("latest_events") or []),
            "positive_count": sum(1 for item in financials.get("latest_events") or [] if item.get("sentiment") == "positive"),
            "negative_count": sum(1 for item in financials.get("latest_events") or [] if item.get("sentiment") == "negative"),
            "latest_events": financials.get("latest_events") or [],
            "latest_revenue": financials.get("quarterly_revenue"),
            "latest_operating_profit": financials.get("quarterly_operating_income"),
            "latest_eps": financials.get("quarterly_eps"),
            "revenue_growth": financials.get("revenue_growth"),
            "operating_profit_growth": financials.get("operating_profit_growth"),
        },
        "guidance": {
            "recent_count": len(filings),
            "positive_count": 0,
            "negative_count": 0,
            "latest_events": filings,
        },
        "momentum": momentum,
        "chart_analysis": chart,
        "flows": flows,
        "valuation": {
            "per": financials.get("per"),
            "pbr": financials.get("pbr"),
            "eps": financials.get("ttm_eps"),
            "bps": financials.get("bps"),
            "estimated_per": financials.get("per"),
            "estimated_eps": financials.get("ttm_eps"),
            "industry_per": peer_stats.get("industry_per"),
            "dividend_yield": financials.get("dividend_yield"),
            "per_zscore": per_zscore,
            "pbr_zscore": pbr_zscore,
            "ev_ebitda_zscore": None,
        },
        "macro_sensitivity": {
            "interest_rate": Decimal("-0.20") if stock.get("sector") in {"클라우드/AI", "소프트웨어", "AI 소프트웨어"} else Decimal("-0.10"),
            "fx": Decimal("0.20"),
            "fx_usdkrw": Decimal("0.20"),
            "commodity": Decimal("-0.10"),
            "export": Decimal("0.30"),
            "exports": Decimal("0.30"),
        },
        "sentiment": {
            "score": sentiment_score,
            "positive_count": positive,
            "negative_count": negative,
            "neutral_count": neutral,
            # Keep latest_items as the Korean domestic feed for compatibility;
            # the explicit collections power the domestic/overseas tabs.
            "latest_items": domestic_news_items,
            "domestic_items": domestic_news_items,
            "overseas_items": overseas_news_items,
            "domestic_source": "Naver News",
            "overseas_source": "Yahoo Finance",
        },
        "coverage": {
            "price": bool(prices),
            "investor_flow": bool(
                flows.get("stock_dollar_volume_delta") is not None
                or flows.get("sector_etf_dollar_volume_delta") is not None
                or flows.get("stock_dollar_volume_change") is not None
                or flows.get("sector_etf_dollar_volume_change") is not None
            ),
            "research_proxy": bool(research.get("report_count_90d")),
            "disclosure": bool(filings),
            "news": bool(domestic_news_items or overseas_news_items),
            "valuation": bool(financials.get("per") or financials.get("pbr") or financials.get("ttm_eps")),
            "macro_sensitivity": True,
        },
    }


def _dashboard_cached(symbol: str) -> Optional[dict[str, object]]:
    try:
        return US_CACHE.get_or_set(("us_dashboard", _symbol(symbol)), US_TTL_SECONDS, lambda: build_us_dashboard(symbol))
    except Exception:
        return None


def _us_universe_for_market(market: str = "ALL") -> list[dict[str, object]]:
    normalized = (market or "ALL").upper()
    if normalized == "NASDAQ":
        return NASDAQ_UNIVERSE
    if normalized in {"SP500", "S&P500", "S&P_500"}:
        return SP500_UNIVERSE
    return US_EQUITY_UNIVERSE


def _us_market_label(market: str = "ALL") -> str:
    normalized = (market or "ALL").upper()
    if normalized == "NASDAQ":
        return "NASDAQ"
    if normalized in {"SP500", "S&P500", "S&P_500"}:
        return "S&P 500"
    return "전체 미장"


def _us_recommendation_universe() -> list[dict[str, object]]:
    """Return the completed-session top-100 signal universe, or no fallback."""

    from app.services.us_signal_universe import build_us_signal_universe

    payload = build_us_signal_universe()
    return list(payload.get("items") or [])


def _quote_batch_dashboards(universe: list[dict[str, object]]) -> list[dict[str, object]]:
    quotes = fetch_us_quote_batch([str(item["code"]) for item in universe])
    dashboards: list[dict[str, object]] = []
    for item in universe:
        code = str(item["code"])
        quote = quotes.get(code)
        if not quote:
            continue
        price = _to_decimal(quote.get("regularMarketPrice"))
        volume = int(quote.get("regularMarketVolume") or 0) or None
        average_volume = _to_decimal(quote.get("averageDailyVolume3Month"))
        volume_change = (
            _round_decimal((Decimal(volume) / average_volume - Decimal("1")) * Decimal("100"))
            if volume is not None and average_volume not in (None, Decimal("0"))
            else None
        )
        market_time = quote.get("regularMarketTime")
        trade_date = None
        if market_time:
            try:
                trade_date = datetime.fromtimestamp(int(market_time), tz=timezone.utc).date()
            except (TypeError, ValueError, OSError):
                pass
        dividend_yield = _to_decimal(quote.get("dividendYield"))
        if dividend_yield is None:
            dividend_yield = _to_decimal(quote.get("trailingAnnualDividendYield"))
            if dividend_yield is not None and dividend_yield < Decimal("1"):
                dividend_yield *= Decimal("100")
        one_month_return = _to_decimal(quote.get("fiftyDayAverageChangePercent"))
        three_month_return = _to_decimal(quote.get("twoHundredDayAverageChangePercent"))
        if one_month_return is not None:
            one_month_return *= Decimal("100")
        if three_month_return is not None:
            three_month_return *= Decimal("100")
        dashboards.append(
            {
                "code": code,
                "name": item["name"],
                "market": item.get("market", "NASDAQ"),
                "quote": {
                    "trade_date": trade_date,
                    "price": price,
                    "change_rate": _to_decimal(quote.get("regularMarketChangePercent")),
                    "volume": volume,
                    "trading_value": price * Decimal(volume) if price is not None and volume else None,
                    "market_cap": _to_decimal(quote.get("marketCap")),
                },
                "momentum": {
                    "one_week_return": None,
                    "one_month_return": _round_decimal(one_month_return),
                    "three_month_return": _round_decimal(three_month_return),
                    "trading_value_change": volume_change,
                },
                "sentiment": {
                    "score": Decimal("0"),
                    "positive_count": 0,
                    "negative_count": 0,
                    "neutral_count": 0,
                },
                "valuation": {
                    "per": _to_decimal(quote.get("trailingPE")),
                    "pbr": _to_decimal(quote.get("priceToBook")),
                    "dividend_yield": _round_decimal(dividend_yield),
                },
            }
        )
    return dashboards


def build_us_rankings(
    category: str = "surge",
    limit: int = 20,
    market: str = "ALL",
    mode: str = "",
    *,
    universe_override: Optional[list[dict[str, object]]] = None,
) -> dict[str, object]:
    category = category if category in {
        "surge",
        "volume",
        "market_cap",
        "dividend",
        "per",
        "trading_value",
        "valuation",
        "momentum",
        "sentiment",
    } else "surge"
    normalized_mode = str(mode or "").strip().lower()
    universe = universe_override if universe_override is not None else _us_universe_for_market(market)
    bulk_supported = category != "sentiment" and not (
        category == "surge" and normalized_mode in {"week", "weekly", "month", "monthly"}
    )
    if bulk_supported:
        try:
            dashboards = _quote_batch_dashboards(universe)
        except Exception:
            dashboards = []
    else:
        dashboards = []
        with ThreadPoolExecutor(max_workers=min(12, max(1, len(universe)))) as executor:
            futures = [executor.submit(_dashboard_cached, str(item["code"])) for item in universe]
            for future in as_completed(futures):
                payload = future.result()
                if payload:
                    dashboards.append(payload)

    def metric(payload: dict[str, object]) -> Decimal:
        quote = payload["quote"]
        momentum = payload["momentum"]
        sentiment = payload["sentiment"]
        valuation = payload.get("valuation") or {}
        if category == "volume":
            return Decimal(str(quote.get("volume") or 0))
        if category == "market_cap":
            return Decimal(str(quote.get("market_cap") or 0))
        if category == "dividend":
            dividend_yield = Decimal(str(valuation.get("dividend_yield") or 0))
            if normalized_mode == "amount":
                return Decimal(str(quote.get("price") or 0)) * dividend_yield / Decimal("100")
            return dividend_yield
        if category == "per":
            return Decimal(str(valuation.get("per") or 0))
        if category == "trading_value":
            return Decimal(str(quote.get("trading_value") or 0))
        if category == "momentum":
            return Decimal(str(momentum.get("three_month_return") or momentum.get("one_month_return") or 0))
        if category == "sentiment":
            return Decimal(str(sentiment.get("score") or 0))
        if category == "valuation":
            return _valuation_score(valuation)
        if category == "surge" and normalized_mode in {"week", "weekly"}:
            return Decimal(str(momentum.get("one_week_return") or 0))
        if category == "surge" and normalized_mode in {"month", "monthly"}:
            return Decimal(str(momentum.get("one_month_return") or 0))
        return Decimal(str(quote.get("change_rate") or 0))

    if category in {"per", "dividend", "market_cap", "volume"}:
        dashboards = [payload for payload in dashboards if metric(payload) > 0]
    reverse = category != "per"
    rows = []
    for rank, payload in enumerate(sorted(dashboards, key=metric, reverse=reverse)[:limit], start=1):
        quote = payload["quote"]
        momentum = payload["momentum"]
        sentiment = payload["sentiment"]
        valuation = payload.get("valuation") or {}
        dividend_yield = valuation.get("dividend_yield")
        dividend_per_share = (
            Decimal(str(quote.get("price"))) * Decimal(str(dividend_yield)) / Decimal("100")
            if quote.get("price") is not None and dividend_yield is not None
            else None
        )
        rows.append(
            {
                "rank": rank,
                "category": category,
                "code": payload["code"],
                "name": payload["name"],
                "market": payload["market"],
                "trade_date": quote.get("trade_date"),
                "currency": "USD",
                "price": quote.get("price"),
                "change_rate": quote.get("change_rate"),
                "volume": quote.get("volume"),
                "market_cap": quote.get("market_cap"),
                "one_week_return": momentum.get("one_week_return"),
                "one_month_return": momentum.get("one_month_return"),
                "three_month_return": momentum.get("three_month_return"),
                "trading_value": quote.get("trading_value"),
                "trading_value_change": momentum.get("trading_value_change"),
                "per": valuation.get("per"),
                "pbr": valuation.get("pbr"),
                "dividend_yield": dividend_yield,
                "dividend_per_share": dividend_per_share,
                "sentiment_score": sentiment.get("score"),
                "news_count": sum(sentiment.get(key, 0) for key in ("positive_count", "negative_count", "neutral_count")),
                "metric_value": metric(payload),
            }
        )
    return {
        "category": category,
        "mode": normalized_mode,
        "market": _us_market_label(market),
        "source": "yahoo_finance",
        "as_of": datetime.now(timezone.utc),
        "items": rows,
    }


def _us_recommendation_decimal(value: object) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    return parsed if parsed.is_finite() else None


def _us_recommendation_percentiles(
    values: dict[str, Decimal],
    *,
    higher_is_better: bool = True,
) -> dict[str, Decimal]:
    """Return deterministic 0-100 cross-sectional ranks with average ties."""

    if not values:
        return {}
    ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
    if len(ordered) == 1:
        return {ordered[0][0]: Decimal("100.00")}
    result: dict[str, Decimal] = {}
    index = 0
    denominator = Decimal(len(ordered) - 1)
    while index < len(ordered):
        end = index
        while end + 1 < len(ordered) and ordered[end + 1][1] == ordered[index][1]:
            end += 1
        average_rank = (Decimal(index) + Decimal(end)) / Decimal("2")
        percentile = average_rank / denominator * Decimal("100")
        if not higher_is_better:
            percentile = Decimal("100") - percentile
        percentile = percentile.quantize(Decimal("0.01"))
        for position in range(index, end + 1):
            result[ordered[position][0]] = percentile
        index = end + 1
    return result


def _us_recommendation_candidates(
    members: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Score Top100 members without reading or reusing their trade-signal action."""

    normalized: list[dict[str, object]] = []
    for raw in members:
        member = dict(raw)
        code = str(member.get("code") or "").strip().upper()
        rank = _us_recommendation_decimal(member.get("market_cap_rank"))
        market_cap = _us_recommendation_decimal(member.get("market_cap"))
        liquidity = _us_recommendation_decimal(
            member.get("average_daily_dollar_volume_3m")
        )
        momentum_50 = _us_recommendation_decimal(
            member.get("legacy_fifty_day_average_change_percent")
        )
        momentum_200 = _us_recommendation_decimal(
            member.get("legacy_two_hundred_day_average_change_percent")
        )
        if (
            not code
            or rank is None
            or rank < 1
            or rank > 100
            or market_cap is None
            or market_cap <= 0
            or liquidity is None
            or liquidity <= 0
            or (momentum_50 is None and momentum_200 is None)
        ):
            continue
        normalized.append(
            {
                **member,
                "code": code,
                "_market_cap": market_cap,
                "_liquidity": liquidity,
                "_momentum_50": momentum_50,
                "_momentum_200": momentum_200,
                "_pe": _us_recommendation_decimal(
                    member.get("legacy_trailing_pe")
                ),
                "_pb": _us_recommendation_decimal(
                    member.get("legacy_price_to_book")
                ),
            }
        )

    value_maps = {
        "momentum_50": {
            item["code"]: item["_momentum_50"]
            for item in normalized
            if item["_momentum_50"] is not None
        },
        "momentum_200": {
            item["code"]: item["_momentum_200"]
            for item in normalized
            if item["_momentum_200"] is not None
        },
        "liquidity": {item["code"]: item["_liquidity"] for item in normalized},
        "market_cap": {item["code"]: item["_market_cap"] for item in normalized},
        "pe": {
            item["code"]: item["_pe"]
            for item in normalized
            if item["_pe"] is not None and item["_pe"] > 0
        },
        "pb": {
            item["code"]: item["_pb"]
            for item in normalized
            if item["_pb"] is not None and item["_pb"] > 0
        },
    }
    ranks = {
        "momentum_50": _us_recommendation_percentiles(value_maps["momentum_50"]),
        "momentum_200": _us_recommendation_percentiles(value_maps["momentum_200"]),
        "liquidity": _us_recommendation_percentiles(value_maps["liquidity"]),
        "market_cap": _us_recommendation_percentiles(value_maps["market_cap"]),
        "pe": _us_recommendation_percentiles(
            value_maps["pe"], higher_is_better=False
        ),
        "pb": _us_recommendation_percentiles(
            value_maps["pb"], higher_is_better=False
        ),
    }

    candidates: list[dict[str, object]] = []
    for item in normalized:
        code = str(item["code"])
        momentum_parts = [
            (ranks["momentum_50"].get(code), Decimal("60")),
            (ranks["momentum_200"].get(code), Decimal("40")),
        ]
        observed_momentum = [part for part in momentum_parts if part[0] is not None]
        momentum_weight = sum((part[1] for part in observed_momentum), Decimal("0"))
        momentum_score = (
            sum((part[0] * part[1] for part in observed_momentum), Decimal("0"))
            / momentum_weight
        ).quantize(Decimal("0.01"))
        valuation_parts = [ranks["pe"].get(code), ranks["pb"].get(code)]
        observed_valuation = [value for value in valuation_parts if value is not None]
        components: dict[str, Decimal] = {
            "price_momentum": momentum_score,
            "liquidity": ranks["liquidity"][code],
            "size_stability": ranks["market_cap"][code],
        }
        if observed_valuation:
            components["valuation"] = (
                sum(observed_valuation, Decimal("0"))
                / Decimal(len(observed_valuation))
            ).quantize(Decimal("0.01"))
        observed_weight = sum(
            (US_RECOMMENDATION_COMPONENT_WEIGHTS[key] for key in components),
            Decimal("0"),
        )
        score = (
            sum(
                (
                    value * US_RECOMMENDATION_COMPONENT_WEIGHTS[key]
                    for key, value in components.items()
                ),
                Decimal("0"),
            )
            / observed_weight
        ).quantize(Decimal("0.01"))
        one_month_return = (
            item["_momentum_50"] * Decimal("100")
            if item["_momentum_50"] is not None
            else None
        )
        three_month_return = (
            item["_momentum_200"] * Decimal("100")
            if item["_momentum_200"] is not None
            else None
        )
        component_labels = {
            "price_momentum": "중기 가격 흐름",
            "liquidity": "거래대금 유동성",
            "valuation": "밸류에이션",
            "size_stability": "시가총액 안정성",
        }
        strongest = sorted(
            components.items(), key=lambda entry: (-entry[1], entry[0])
        )[:2]
        reasons = [
            f"{component_labels[key]}가 Top100 안에서 {value.quantize(Decimal('1'))}점입니다."
            for key, value in strongest
        ]
        candidates.append(
            {
                "code": code,
                "name": item.get("name") or code,
                "market": item.get("market") or "NASDAQ",
                "currency": "USD",
                "sector": item.get("sector"),
                "market_cap_rank": int(item["market_cap_rank"]),
                "price": item.get("price"),
                "change_rate": item.get("legacy_regular_market_change_percent"),
                "one_month_return": one_month_return,
                "three_month_return": three_month_return,
                "trading_value": item.get("average_daily_dollar_volume_3m"),
                "trading_value_change": None,
                "recommendation_score": score,
                "recommendation_components": components,
                "recommendation_reasons": reasons,
                "recommendation_model_version": US_RECOMMENDATION_MODEL_VERSION,
                "recommendation_selection_rule": US_RECOMMENDATION_SELECTION_RULE,
                "recommendation_observed_weight": observed_weight,
            }
        )
    return sorted(
        candidates,
        key=lambda item: (
            -Decimal(str(item["recommendation_score"])),
            int(item["market_cap_rank"]),
            str(item["code"]),
        ),
    )


def _select_diverse_us_recommendations(
    candidates: list[dict[str, object]], limit: int
) -> list[dict[str, object]]:
    selected: list[dict[str, object]] = []
    selected_codes: set[str] = set()
    sector_counts: dict[str, int] = {}
    for candidate in candidates:
        sector = str(candidate.get("sector") or "분류 미확인")
        if sector_counts.get(sector, 0) >= US_RECOMMENDATION_MAX_PER_SECTOR_FIRST_PASS:
            continue
        selected.append(candidate)
        selected_codes.add(str(candidate["code"]))
        sector_counts[sector] = sector_counts.get(sector, 0) + 1
        if len(selected) >= limit:
            return selected
    for candidate in candidates:
        if str(candidate["code"]) in selected_codes:
            continue
        selected.append(candidate)
        if len(selected) >= limit:
            break
    return selected


def _us_recommendation_no_signal(
    candidate: dict[str, object], canonical: dict[str, object]
) -> dict[str, object]:
    as_of = canonical.get("universe_as_of") or canonical.get("as_of")
    return {
        "code": candidate["code"],
        "name": candidate["name"],
        "market": candidate["market"],
        "currency": "USD",
        "status": canonical.get("status"),
        "data_state": canonical.get("data_state"),
        "strategy_version": canonical.get("strategy_version"),
        "snapshot_id": canonical.get("snapshot_id"),
        "snapshot_checksum": canonical.get("snapshot_checksum"),
        "flow_semantics": "dollar_volume_participation_proxy",
        "public_reasons": [
            {"key": key, "state": "unavailable", "available": False, "as_of": as_of}
            for key in ("trend_20d", "trend_60d", "flow")
        ],
        "current": {
            "action": "no_signal",
            "label": "관망",
            "position_open": False,
            "model_exposure_percent": 0,
            "live_observation": False,
            "as_of": as_of,
            "next_confirmation": "추천 순위와 별도로 다음 완료 정규장에서 시그널 조건을 다시 확인합니다.",
        },
    }


def _us_terminal_exit_signal(signal: object) -> bool:
    current = signal.get("current") if isinstance(signal, dict) else None
    return bool(
        isinstance(current, dict)
        and str(current.get("action") or "").strip().lower() == "exited"
        # A fresh quote does not reopen a position closed in the hybrid ledger.
        and current.get("position_open") is not True
    )


def build_us_recommendations(
    limit: int = 8,
    candidate_limit: int = 30,
    *,
    db: Optional[Session] = None,
    feed: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    """Rank US recommendations independently from the canonical trade signal."""

    from copy import deepcopy

    from app.services.us_position_lifecycle import (
        load_us_position_lifecycle_snapshot,
        us_position_lifecycle_preparing_payload,
    )

    canonical = deepcopy(feed) if isinstance(feed, dict) else None
    if canonical is None and db is not None:
        canonical = load_us_position_lifecycle_snapshot(db)
        if canonical is not None:
            from app.services.us_hybrid_signals import project_us_hybrid_feed
            canonical = project_us_hybrid_feed(db, canonical)
    if canonical is None:
        canonical = us_position_lifecycle_preparing_payload()
    normalized_candidate_limit = max(5, min(100, int(candidate_limit)))
    universe_members = list(canonical.get("universe_members") or [])
    snapshot_ready = bool(
        canonical.get("status") == "ready"
        and canonical.get("data_state") == "ready"
        and str(canonical.get("snapshot_id") or "").strip()
        and str(canonical.get("snapshot_checksum") or "").strip()
        and bool(universe_members)
    )
    canonical_items = list(canonical.get("items") or [])
    scored_items = (
        _us_recommendation_candidates(universe_members) if snapshot_ready else []
    )
    candidate_items = scored_items[:normalized_candidate_limit]
    signal_by_code = {
        str(signal.get("code") or "").upper(): signal
        for signal in canonical_items
        if isinstance(signal, dict) and signal.get("code")
    }
    items: list[dict[str, object]] = []
    terminal_exit_excluded_count = 0
    for candidate in candidate_items:
        signal = signal_by_code.get(str(candidate["code"]).upper())
        if _us_terminal_exit_signal(signal):
            terminal_exit_excluded_count += 1
            continue
        recommendation_reasons = list(candidate.get("recommendation_reasons") or [])
        item = {
            **candidate,
            "rank": 0,
            "action": "추천 후보",
            "decision_reason": " · ".join(recommendation_reasons),
            "score_decision_reason": "미국 전용 추천 점수로 선별했으며 매매 시그널과 독립적으로 계산합니다.",
            "reasons": recommendation_reasons,
            "risks": ["추천 순위는 매수 시점이 아니며 현재 시그널 상태를 따로 확인해야 합니다."],
            "chart_analysis": {
                "trend": "추천 상위권",
                "risks": ["시그널 조건은 추천 점수와 별도로 계산합니다."],
            },
        }
        item["ai_trade_signal"] = (
            signal if isinstance(signal, dict) else _us_recommendation_no_signal(item, canonical)
        )
        items.append(item)
    selected = _select_diverse_us_recommendations(
        items, max(1, min(20, int(limit)))
    )
    for index, item in enumerate(selected, start=1):
        item["rank"] = index
    return {
        "status": canonical.get("status"),
        "data_state": canonical.get("data_state"),
        "as_of": canonical.get("as_of"),
        "snapshot_generated_at": canonical.get("snapshot_generated_at"),
        "snapshot_id": canonical.get("snapshot_id"),
        "snapshot_checksum": canonical.get("snapshot_checksum"),
        "strategy_version": canonical.get("strategy_version"),
        "baseline_strategy_version": canonical.get("baseline_strategy_version"),
        "sector_classification_version": canonical.get("sector_classification_version"),
        "rollout_mode": canonical.get("rollout_mode"),
        "hybrid_ledger_ready": canonical.get("hybrid_ledger_ready"),
        "daily_setup_ready": canonical.get("daily_setup_ready"),
        "collector_fresh": canonical.get("collector_fresh"),
        "signal_execution_enabled": canonical.get("signal_execution_enabled"),
        "execution_model": canonical.get("execution_model"),
        "execution_enabled": canonical.get("execution_enabled", False),
        "stateful_lifecycle_replay_enabled": canonical.get(
            "stateful_lifecycle_replay_enabled", False
        ),
        "reentry_runtime_enabled": canonical.get("reentry_runtime_enabled", False),
        "lifecycle_replay_version": canonical.get("lifecycle_replay_version"),
        "universe_as_of": canonical.get("universe_as_of"),
        "ranking_as_of": canonical.get("ranking_as_of"),
        "universe_count": canonical.get("universe_count", 0),
        "evaluated_count": canonical.get("evaluated_count", 0),
        "data_coverage_count": canonical.get("data_coverage_count", 0),
        "signal_eligible_count": canonical.get("signal_eligible_count", 0),
        "insufficient_history_count": canonical.get("insufficient_history_count", 0),
        "sector_classification_error_count": canonical.get(
            "sector_classification_error_count", 0
        ),
        "coverage": deepcopy(canonical.get("coverage") or {}),
        "new_entries_allowed": canonical.get("new_entries_allowed", False),
        "refresh_required": canonical.get("refresh_required", True),
        "state_reason": canonical.get("state_reason"),
        "refresh_requested": canonical.get("refresh_requested", False),
        "refresh_enqueued": canonical.get("refresh_enqueued", False),
        "refresh_mode": canonical.get("refresh_mode", "collector_owned"),
        "candidate_count": len(candidate_items),
        "total_candidate_count": len(scored_items),
        "terminal_exit_excluded_count": terminal_exit_excluded_count,
        "recommendation_model_version": US_RECOMMENDATION_MODEL_VERSION,
        "recommendation_selection_rule": US_RECOMMENDATION_SELECTION_RULE,
        "recommendation_component_weights": dict(US_RECOMMENDATION_COMPONENT_WEIGHTS),
        "selection_state": (
            "stale" if canonical.get("daily_setup_ready") is False and snapshot_ready
            else "ready" if snapshot_ready else "unavailable"
        ),
        "selection_message": (
            f"{str(canonical.get('universe_as_of') or canonical.get('as_of') or '이전 완료장')[:10]} "
            "자료 기준 추천입니다. 최근 미국 완료장 자료 갱신을 기다리는 동안 신규 진입은 보류합니다."
            if snapshot_ready and canonical.get("daily_setup_ready") is False
            else "미국 Top100 추천 점수로 순위를 계산하되, 전량 매도를 "
            "완료한 종목은 새 매수 조건이 확인될 때까지 제외합니다."
            if snapshot_ready
            else "완료된 미국 Top100 스냅샷이 준비되면 추천 점수를 다시 계산합니다."
        ),
        "methodology": list(canonical.get("methodology") or []),
        "recommendation_methodology": [
            "미국 Top100 안에서 50일·200일 가격 흐름, 3개월 평균 거래대금, 밸류에이션, 시가총액 안정성을 교차 비교합니다.",
            "추천 점수와 순위는 매매 시그널 action을 점수 입력으로 사용하지 않지만, 전량 매도 완료 상태는 추천 자격에서 제외합니다.",
            "자료가 없는 밸류에이션 항목은 중립값으로 채우지 않고 관측된 구성요소의 가중치만 다시 합산합니다.",
        ],
        "items": selected,
    }


def build_us_quant_signals(
    limit: int = 20,
    recent_days: int = 30,
    *,
    db: Optional[Session] = None,
    feed: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    from copy import deepcopy

    from app.services.us_position_lifecycle import (
        load_us_position_lifecycle_snapshot,
        us_position_lifecycle_preparing_payload,
    )

    canonical = deepcopy(feed) if isinstance(feed, dict) else None
    if canonical is None and db is not None:
        canonical = load_us_position_lifecycle_snapshot(db)
        if canonical is not None:
            from app.services.us_hybrid_signals import project_us_hybrid_feed
            canonical = project_us_hybrid_feed(db, canonical)
    if canonical is None:
        canonical = us_position_lifecycle_preparing_payload()
    normalized_limit = max(1, min(50, int(limit)))
    normalized_recent_days = max(1, min(90, int(recent_days)))
    full_items = list(canonical.get("items") or [])
    canonical["items"] = full_items[:normalized_limit]
    history = list(canonical.get("preliminary_history") or [])
    through_date = canonical.get("universe_as_of")
    try:
        history_cutoff = date.fromisoformat(str(through_date)[:10]) - timedelta(
            days=normalized_recent_days
        )
        canonical["preliminary_history"] = [
            item
            for item in history
            if not isinstance(item, dict)
            or not item.get("signal_date")
            or date.fromisoformat(str(item["signal_date"])[:10]) >= history_cutoff
        ]
    except ValueError:
        canonical["preliminary_history"] = history
    canonical["recent_days"] = normalized_recent_days
    canonical["total_preliminary_count"] = sum(
        1
        for item in full_items
        if isinstance(item, dict) and item.get("is_preliminary") is True
    )
    canonical["preliminary_count"] = sum(
        1
        for item in canonical["items"]
        if isinstance(item, dict) and item.get("is_preliminary") is True
    )
    canonical["confirmed_count"] = sum(
        1
        for item in canonical["items"]
        if isinstance(item, dict)
        and isinstance(item.get("current"), dict)
        and item["current"].get("position_open") is True
    )
    return canonical


US_MARKET_NEWS_QUERIES: tuple[tuple[str, str], ...] = (
    ("미국 증시 OR 뉴욕증시", "ko"),
    ("나스닥 OR S&P500", "ko"),
    ("Wall Street stock market", "en"),
)
US_MARKET_NEWS_LEADER_CODES: tuple[str, ...] = (
    "NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "GOOG", "TSLA",
    "AVGO", "AMD", "NFLX", "ORCL", "JPM", "WMT", "XOM",
)


def _us_market_news_category(title: str) -> str:
    lowered = title.casefold()
    category_signals = (
        ("금리", ("금리", "연준", "국채", "채권", "fed ", "federal reserve", "yield")),
        ("AI", ("ai ", "ai·", "인공지능", "데이터센터", "data center")),
        ("반도체", ("반도체", "엔비디아", "semiconductor", "nvidia", "chip")),
        ("실적", ("실적", "매출", "영업이익", "earnings", "revenue", "profit")),
        ("정책", ("트럼프", "관세", "규제", "백악관", "tariff", "regulation", "white house")),
        ("원자재", ("유가", "원유", "금값", "brent", "crude oil", "gold")),
    )
    for label, signals in category_signals:
        if any(signal in lowered for signal in signals):
            return label
    return "시장"


def _us_market_news_leaders(title: str) -> list[str]:
    lowered = title.casefold()
    upper_tokens = set(re.findall(r"\b[A-Z][A-Z.]{1,5}\b", title))
    leaders: list[str] = []
    for code in US_MARKET_NEWS_LEADER_CODES:
        stock = US_UNIVERSE_BY_CODE.get(code) or {}
        names = [str(stock.get("name") or "").strip(), *US_KOREAN_ALIASES.get(code, ())]
        name_match = any(
            len(name) >= 3 and name.casefold() in lowered
            for name in names
            if name
        )
        if code in upper_tokens or name_match:
            leaders.append(code)
    return leaders[:4]


def _is_relevant_us_market_news(title: str) -> bool:
    lowered = title.casefold()
    excluded = (
        "상장 이전",
        "상장주식 토큰화",
        "상장 주식 토큰화",
        "최소 주주지분 요건",
        "nasdaq capital market",
        "listing compliance",
    )
    if any(signal in lowered for signal in excluded):
        return False
    market_signals = (
        "뉴욕증시", "미국증시", "미국 증시", "美증시", "나스닥", "다우지수",
        "다우 지수", "s&p500", "s&p 500", "월가", "미국 주식", "서학개미",
        "wall street", "stock market", "u.s. stocks", "us stocks", "nasdaq", "dow jones",
    )
    if any(signal in lowered for signal in market_signals):
        return True
    return bool(_us_market_news_leaders(title))


def _normalize_us_market_news_item(
    item: dict[str, object],
    *,
    now: datetime,
    cutoff: datetime,
) -> Optional[dict[str, object]]:
    title = " ".join(str(item.get("title") or "").split()).strip()
    source = " ".join(str(item.get("source") or "Google News").split()).strip()
    url = str(item.get("url") or "").strip()
    published_at = item.get("published_at")
    if not title or not url or not isinstance(published_at, datetime):
        return None
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    published_at = published_at.astimezone(timezone.utc)
    if published_at < cutoff or published_at > now + timedelta(minutes=10):
        return None
    source_suffix = f" - {source}"
    if source and title.casefold().endswith(source_suffix.casefold()):
        title = title[: -len(source_suffix)].rstrip()
    if not _is_relevant_us_market_news(title):
        return None
    classified = _classify_us_news_item(
        {
            "title": title,
            "source": source,
            "url": url,
            "published_at": published_at,
        }
    )
    sentiment = str(classified.get("sentiment") or "neutral")
    return {
        "id": f"us-news-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}",
        "published_at": published_at,
        "title": title,
        "source": source,
        "url": url,
        "category": _us_market_news_category(title),
        "impact": "호재" if sentiment == "positive" else "악재" if sentiment == "negative" else "중립",
        "leader_stocks": _us_market_news_leaders(title),
        "sentiment": sentiment,
        "sentiment_score": classified.get("sentiment_score"),
        "sentiment_confidence": classified.get("sentiment_confidence"),
        "sentiment_reason": classified.get("sentiment_reason"),
        "source_feed": item.get("source_feed"),
    }


def _naver_us_market_news_items(limit: int = 60) -> list[dict[str, object]]:
    """Independent live feed using the existing numeric press/article parser."""
    from app.collectors.news import NAVER_MOBILE_FRONT_API, _mobile_news_item

    response = requests.get(
        f"{NAVER_MOBILE_FRONT_API}/news/category",
        params={"category":"mainnews", "page":1, "pageSize":60},
        headers={"User-Agent":"Mozilla/5.0", "Referer":"https://m.stock.naver.com/"},
        timeout=6,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True or not isinstance(payload.get("result"), list):
        raise ValueError("Naver market news returned an invalid envelope")
    rows = []
    for raw in payload["result"]:
        if not isinstance(raw, dict):
            continue
        item = _mobile_news_item(raw, "market")
        if item is None or not item.detail_url or not item.published_at or not _is_relevant_us_market_news(item.title):
            continue
        rows.append({"title":item.title, "source":item.press_name or "네이버 금융",
                     "url":item.detail_url, "published_at":item.published_at.replace(tzinfo=KOREA_TZ).astimezone(timezone.utc),
                     "source_feed":"Naver Finance"})
    return rows[:limit]


def _us_market_news_items(
    *,
    days: int,
    now: datetime,
    limit: int = 60,
) -> list[dict[str, object]]:
    cutoff = now - timedelta(days=days)
    raw_items: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=len(US_MARKET_NEWS_QUERIES) + 1) as executor:
        futures = {
            executor.submit(_google_news_items, query, 30, language=language): "Google News RSS"
            for query, language in US_MARKET_NEWS_QUERIES
        }
        # Fetch independent sources concurrently; do not add serial retries to
        # the existing 12-second RSS request budget or manufacture stale news.
        futures[executor.submit(_naver_us_market_news_items, 60)] = "Naver Finance"
        for future in as_completed(futures):
            try:
                raw_items.extend({**item, "source_feed":futures[future]} for item in future.result())
            except Exception:
                continue

    timeline: list[dict[str, object]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for item in raw_items:
        normalized = _normalize_us_market_news_item(item, now=now, cutoff=cutoff)
        if not normalized:
            continue
        url_key = str(normalized["url"]).casefold()
        title_key = re.sub(r"\W+", "", str(normalized["title"]).casefold())
        if url_key in seen_urls or title_key in seen_titles:
            continue
        seen_urls.add(url_key)
        seen_titles.add(title_key)
        timeline.append(normalized)
    timeline.sort(key=lambda item: item["published_at"], reverse=True)
    return timeline[:limit]


def build_us_trends(
    days: int = 7,
    *,
    now: Optional[datetime] = None,
    news_items: Optional[list[dict[str, object]]] = None,
) -> dict[str, object]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    normalized_days = max(1, min(30, int(days)))
    cutoff = current - timedelta(days=normalized_days)
    if news_items is None:
        timeline = _us_market_news_items(days=normalized_days, now=current)
    else:
        timeline = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()
        for item in news_items:
            normalized = _normalize_us_market_news_item(item, now=current, cutoff=cutoff)
            if not normalized:
                continue
            url_key = str(normalized["url"]).casefold()
            title_key = re.sub(r"\W+", "", str(normalized["title"]).casefold())
            if url_key in seen_urls or title_key in seen_titles:
                continue
            seen_urls.add(url_key)
            seen_titles.add(title_key)
            timeline.append(normalized)
        timeline.sort(key=lambda item: item["published_at"], reverse=True)
        timeline = timeline[:60]
    return {
        "status": "ready" if timeline else "unavailable",
        "data_state": "live" if timeline else "unavailable",
        "as_of": current,
        "window_start": cutoff,
        "window_end": current,
        "headline": "실제 보도된 미국 시장 뉴스를 최신순으로 보여드립니다.",
        "source_name": " / ".join(sorted({str(item["source_feed"]) for item in timeline if item.get("source_feed")})) or "기사 원문",
        "events": [],
        "past_events": [],
        "timeline": timeline,
    }


def _us_market_impact_factor_defaults() -> list[dict[str, object]]:
    return [
        {
            "key": "rate",
            "label": "금리",
            "interpretation_good": "금리 부담이 낮아지면 대형 성장주와 장기 스토리 종목의 밸류에이션이 회복되기 쉽습니다.",
            "interpretation_bad": "금리 부담이 커지면 고PER 성장주와 장기 스토리 종목 밸류에이션에 압박이 생깁니다.",
            "affected_sectors": ["대형 성장주", "소프트웨어", "반도체"],
            "leader_stocks": ["MSFT", "AAPL", "AMZN", "META"],
        },
        {
            "key": "dollar",
            "label": "달러",
            "interpretation_good": "달러 부담이 낮아지면 글로벌 유동성과 위험자산 선호 회복에 우호적입니다.",
            "interpretation_bad": "달러가 강하면 글로벌 유동성 부담이 커지고 위험자산 선호가 약해질 수 있습니다.",
            "affected_sectors": ["대형 기술주", "소비재", "클라우드"],
            "leader_stocks": ["AAPL", "NVDA", "TSLA", "AMZN"],
        },
        {
            "key": "bond",
            "label": "채권",
            "interpretation_good": "채권금리 안정은 성장주의 할인율 부담을 덜어주는 신호입니다.",
            "interpretation_bad": "채권수익률 상승은 주식보다 채권 매력을 키워 성장주에 부담을 줍니다.",
            "affected_sectors": ["클라우드", "SaaS", "플랫폼"],
            "leader_stocks": ["MSFT", "GOOGL", "CRM", "NVDA"],
        },
        {
            "key": "commodity",
            "label": "원자재",
            "interpretation_good": "원자재 부담이 낮아지면 소비주와 일부 제조업 마진 기대에 우호적입니다.",
            "interpretation_bad": "원자재 가격 상승은 물류와 제조 원가 부담을 키워 마진 압박으로 이어질 수 있습니다.",
            "affected_sectors": ["소비재", "전기차", "에너지"],
            "leader_stocks": ["TSLA", "AMZN", "CEG", "XOM"],
        },
        {
            "key": "risk",
            "label": "위험자산",
            "interpretation_good": "AI와 위험자산 선호가 강하면 나스닥과 반도체 주도주의 유동성이 강화되기 쉽습니다.",
            "interpretation_bad": "위험자산 선호가 약해지면 고변동 성장주 중심으로 차익실현 압력이 커질 수 있습니다.",
            "affected_sectors": ["AI", "반도체", "고성장 소프트웨어"],
            "leader_stocks": ["NVDA", "AVGO", "AMD", "PLTR"],
        },
    ]


def _us_market_impact_keywords() -> dict[str, tuple[str, ...]]:
    return {
        "rate": ("금리", "fed", "rate", "yield", "10y", "fomc"),
        "dollar": ("달러", "usd", "dollar", "dxy", "환율"),
        "bond": ("채권", "bond", "yield", "10y", "treasury"),
        "commodity": ("원유", "oil", "commodity", "energy", "원자재"),
        "risk": ("ai", "capex", "gpu", "반도체", "위험자산", "growth", "data center"),
    }


def _us_market_impact_direction(text: str, fallback: str = "") -> int:
    normalized = (text or "").lower()
    score = 0
    positive_words = ("우호", "확대", "회복", "완화", "강화", "수요", "호조", "랠리", "improves", "recovery", "supportive")
    negative_words = ("부담", "압박", "둔화", "약화", "위험", "긴축", "악재", "강세", "상승", "risk-off", "pressure")
    for word in positive_words:
        if word in normalized:
            score += 1
    for word in negative_words:
        if word in normalized:
            score -= 1
    if fallback == "호재":
        score += 1
    elif fallback == "악재":
        score -= 1
    return score


def build_us_market_impact() -> dict[str, object]:
    payload = build_us_trends(days=7)
    now = payload.get("as_of") or datetime.now(timezone.utc)
    factors = []
    keyword_map = _us_market_impact_keywords()
    for base in _us_market_impact_factor_defaults():
        factors.append(
            {
                **base,
                "raw": Decimal("4"),
                "direction_score": Decimal("0"),
                "evidence": [],
                "stocks": list(base["leader_stocks"]),
                "sectors": list(base["affected_sectors"]),
            }
        )

    def push_evidence(target: dict[str, object], source: str, metric: str, value_text: str, url: str = "") -> None:
        evidence = target["evidence"]
        if len(evidence) >= 3:
            return
        evidence.append(
            {
                "source": source,
                "metric": metric,
                "value_text": value_text,
                "as_of": now.isoformat(),
                "url": url or "https://finance.yahoo.com/",
            }
        )

    def apply_signal(text: str, fallback: str, source_name: str, title: str, summary: str, url: str, weight: Decimal, stocks: list[str], sectors: list[str]) -> None:
        lower_text = (text or "").lower()
        for factor in factors:
            keys = keyword_map[factor["key"]]
            if not any(keyword in lower_text for keyword in keys):
                continue
            factor["raw"] += weight
            factor["direction_score"] += Decimal(str(_us_market_impact_direction(text, fallback)))
            factor["stocks"].extend(stocks or [])
            factor["sectors"].extend(sectors or [])
            push_evidence(factor, source_name, title, summary, url)

    for event in payload.get("events", []):
        text = " ".join(
            [
                str(event.get("title") or ""),
                str(event.get("category") or ""),
                str(event.get("expected_impact") or ""),
                " ".join(str(value) for value in event.get("affected_variables", [])),
                " ".join(str(value) for value in event.get("affected_sectors", [])),
                " ".join(str(value) for value in event.get("watch_points", [])),
            ]
        )
        apply_signal(
            text,
            "호재" if "우호" in str(event.get("expected_impact") or "") or "확대" in str(event.get("expected_impact") or "") else "악재",
            str(event.get("source_name") or "US Macro"),
            str(event.get("title") or "미국 이벤트"),
            str(event.get("expected_impact") or ""),
            str(event.get("source_url") or "https://finance.yahoo.com/"),
            Decimal("12") if event.get("importance") == "중요" else Decimal("8"),
            list(event.get("leader_stocks") or []),
            list(event.get("affected_sectors") or []),
        )

    for item in payload.get("timeline", []):
        text = " ".join(
            [
                str(item.get("title") or ""),
                str(item.get("category") or ""),
                str(item.get("impact") or ""),
                str(item.get("related_event") or ""),
            ]
        )
        apply_signal(
            text,
            str(item.get("impact") or ""),
            str(item.get("source") or "US Timeline"),
            str(item.get("title") or "미국 타임라인"),
            str(item.get("impact") or ""),
            "https://finance.yahoo.com/",
            Decimal("10"),
            list(item.get("leader_stocks") or []),
            [],
        )

    raw_total = sum(Decimal(str(factor["raw"])) for factor in factors) or Decimal("1")
    result_factors = []
    running_percent = Decimal("0")
    for index, factor in enumerate(factors):
        raw_percent = (Decimal(str(factor["raw"])) / raw_total) * Decimal("100")
        percent = Decimal("100") - running_percent if index == len(factors) - 1 else _round_decimal(raw_percent, "0.1") or Decimal("0")
        running_percent += percent
        direction = "호재" if Decimal(str(factor["direction_score"])) >= 0 else "악재"
        result_factors.append(
            {
                "key": factor["key"],
                "label": factor["label"],
                "percent": max(Decimal("0"), percent),
                "direction": direction,
                "confidence": Decimal("76") if factor["evidence"] else Decimal("62"),
                "interpretation": factor["interpretation_good"] if direction == "호재" else factor["interpretation_bad"],
                "evidence": factor["evidence"],
                "affected_sectors": list(dict.fromkeys(factor["sectors"]))[:4],
                "leader_stocks": list(dict.fromkeys(factor["stocks"]))[:5],
            }
        )

    result_factors.sort(key=lambda item: float(item["percent"]), reverse=True)
    good_weight = sum(float(item["percent"]) for item in result_factors if item["direction"] == "호재")
    bad_weight = sum(float(item["percent"]) for item in result_factors if item["direction"] != "호재")
    market_status = "호재 우위" if good_weight >= bad_weight else "리스크 우위"
    lead = result_factors[0]
    summary = (
        f"{lead['label']} 영향이 가장 크고, 현재는 호재 축이 더 우세합니다."
        if market_status == "호재 우위"
        else f"{lead['label']} 영향이 가장 크고, 현재는 리스크 관리가 더 우선입니다."
    )
    return {
        "as_of": now,
        "market_status": market_status,
        "summary": summary,
        "good_weight": _round_decimal(good_weight, "0.1") or Decimal("0"),
        "bad_weight": _round_decimal(bad_weight, "0.1") or Decimal("0"),
        "factors": result_factors,
    }


def build_us_event_graph(event_id: str) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    if event_id == "ai-capex":
        negative_label = "투자 둔화"
        positive_label = "투자 확대"
        stocks = ["NVDA", "AVGO", "AMD", "MRVL"]
    else:
        negative_label = "금리 상승"
        positive_label = "금리 하락"
        stocks = ["MSFT", "AAPL", "AMZN", "META"]
    impacted = []
    for code in stocks:
        base = US_UNIVERSE_BY_CODE.get(code, {"name": code})
        impacted.append(
            {
                "code": code,
                "name": base["name"],
                "market": "NASDAQ",
                "market_cap": None,
                "impact_score": Decimal("70"),
                "impact_direction": "호재",
                "reasons": [f"{positive_label} 시 수혜 가능", "미국 대형 성장주 영향권"],
            }
        )
    return {
        "event_id": event_id,
        "title": "AI 설비투자" if event_id == "ai-capex" else "미국 금리 방향",
        "as_of": now,
        "summary": f"{positive_label}과 {negative_label}에 따라 미국 성장주와 S&P 500 주도주의 밸류에이션, 수요 기대가 달라집니다.",
        "scenario": "base",
        "negative_label": negative_label,
        "positive_label": positive_label,
        "layers": [
            {"title": "이벤트", "nodes": [{"id": event_id, "label": "미국 핵심 이벤트", "kind": "event", "detail": "중요", "polarity": "neutral"}]},
            {"title": "1차 변수", "nodes": [{"id": "rate", "label": "금리/AI 투자", "kind": "factor", "detail": "1차 변수", "polarity": "neutral"}]},
            {"title": "2차 영향", "nodes": [{"id": "multiple", "label": "성장주 멀티플", "kind": "sector", "detail": "밸류에이션 영향", "polarity": "neutral"}]},
        ],
        "negative_stocks": impacted[:2],
        "positive_stocks": impacted,
    }
