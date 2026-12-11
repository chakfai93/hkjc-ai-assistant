"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - lightweight fallback before pip install

    def load_dotenv(*_args, **_kwargs) -> bool:
        env_path = Path(".env")
        if not env_path.exists():
            return False
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
        return True

load_dotenv()


# API-Football v3 league IDs for the European Big 5 leagues
BIG5_LEAGUE_IDS: dict[int, str] = {
    39: "英超 (Premier League)",
    140: "西甲 (La Liga)",
    135: "意甲 (Serie A)",
    78: "德甲 (Bundesliga)",
    61: "法甲 (Ligue 1)",
}

# Keywords to recognize Big 5 tournaments directly from HKJC names
BIG5_TOURNAMENT_KEYWORDS: tuple[str, ...] = (
    "英超", "英格蘭超級聯賽", "premier league", "english premier",
    "西甲", "西班牙甲組聯賽", "la liga", "primera division",
    "意甲", "意大利甲組聯賽", "serie a",
    "德甲", "德國甲組聯賽", "bundesliga",
    "法甲", "法國甲組聯賽", "ligue 1",
)

# Preferred major bookmakers in API-Football v3 (ID -> (name, weight))
# Asian Handicap uses broad consensus across major houses; 1X2 highlights William Hill (7)
MAJOR_BOOKMAKERS: dict[int, tuple[str, float]] = {
    4: ("Pinnacle", 1.5),
    8: ("Bet365", 1.3),
    21: ("Sbobet", 1.3),
    32: ("SBO", 1.3),
    7: ("William Hill", 1.2),
    3: ("Betfair", 1.2),
    2: ("Marathonbet", 1.1),
    11: ("1xBet", 1.0),
    16: ("BetVictor", 1.0),
    24: ("Betano", 1.0),
    6: ("Bwin", 0.9),
    1: ("10Bet", 0.9),
}

# Fallback leagues when ALLOW_FALLBACK_WITHOUT_HKJC=true (Big 5 + popular HK daytime leagues)
FALLBACK_DAYTIME_LEAGUE_IDS: set[int] = {
    *BIG5_LEAGUE_IDS.keys(),
    188,  # A-League (澳職)
    98,   # J1 League (日職)
    99,   # J2 League (日乙)
    292,  # K League 1 (韓職)
    293,  # K League 2 (韓乙)
    40,   # Championship (英冠)
    88,   # Eredivisie (荷甲)
    94,   # Primeira Liga (葡超)
    253,  # MLS (美職)
}

CUP_KEYWORDS: tuple[str, ...] = (
    "cup", "copa", "coupe", "pokal", "coppa", "trophy", "shield",
    "盃", "杯", "錦標", "資格賽", "外圍賽", "friendly", "友誼",
)


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return int(raw.strip())


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return float(raw.strip())


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip())
    api_football_key: str = field(default_factory=lambda: os.getenv("API_FOOTBALL_KEY", "").strip())

    # Universal AI settings (supports OpenRouter, DeepSeek, Groq, OpenAI, or Gemini)
    ai_provider: str = field(default_factory=lambda: os.getenv("AI_PROVIDER", "openai_compatible").strip().lower())
    ai_api_key: str = field(
        default_factory=lambda: (os.getenv("AI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
    )
    ai_base_url: str = field(
        default_factory=lambda: os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
    )
    ai_model: str = field(
        default_factory=lambda: (
            os.getenv("AI_MODEL") or os.getenv("GEMINI_MODEL") or "openrouter/free"
        ).strip()
    )
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip())
    ai_enable_web_search: bool = field(default_factory=lambda: _get_bool("AI_ENABLE_WEB_SEARCH", True))
    ai_web_max_results: int = field(default_factory=lambda: _get_int("AI_WEB_MAX_RESULTS", 5))

    timezone_name: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Asia/Hong_Kong").strip())
    notify_before_minutes: int = field(default_factory=lambda: _get_int("NOTIFY_BEFORE_MINUTES", 15))
    snapshot_before_minutes: int = field(default_factory=lambda: _get_int("SNAPSHOT_BEFORE_MINUTES", 50))
    daytime_start_hour: int = field(default_factory=lambda: _get_int("DAYTIME_START_HOUR", 7))
    daytime_end_hour: int = field(default_factory=lambda: _get_int("DAYTIME_END_HOUR", 23))

    # v2 Deep Analysis & Quota Controls
    min_bookmakers: int = field(default_factory=lambda: _get_int("MIN_BOOKMAKERS", 1))
    max_pick_odds: float = field(default_factory=lambda: _get_float("MAX_PICK_ODDS", 2.05))
    min_pick_odds: float = field(default_factory=lambda: _get_float("MIN_PICK_ODDS", 1.40))
    exclude_level_ball: bool = field(default_factory=lambda: _get_bool("EXCLUDE_LEVEL_BALL", False))
    exclude_cups: bool = field(default_factory=lambda: _get_bool("EXCLUDE_CUPS", True))
    min_quant_score: int = field(default_factory=lambda: _get_int("MIN_QUANT_SCORE", 0))
    min_ai_confidence: int = field(default_factory=lambda: _get_int("MIN_AI_CONFIDENCE", 76))
    analyze_every_match: bool = field(default_factory=lambda: _get_bool("ANALYZE_EVERY_MATCH", True))
    send_skipped_brief: bool = field(default_factory=lambda: _get_bool("SEND_SKIPPED_BRIEF", True))
    api_daily_budget: int = field(default_factory=lambda: _get_int("API_DAILY_BUDGET", 92))

    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "data/assistant.db").strip())
    allow_fallback_without_hkjc: bool = field(
        default_factory=lambda: _get_bool("ALLOW_FALLBACK_WITHOUT_HKJC", False)
    )
    enable_telegram_commands: bool = field(
        default_factory=lambda: _get_bool("ENABLE_TELEGRAM_COMMANDS", True)
    )
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").strip().upper())

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)


def load_settings() -> Settings:
    return Settings()
