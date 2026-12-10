"""Match HKJC HDC matches to API-Football fixtures and apply schedule eligibility rules."""

from __future__ import annotations

import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

from .config import BIG5_LEAGUE_IDS, BIG5_TOURNAMENT_KEYWORDS, CUP_KEYWORDS, Settings
from .models import HKJCMatch, TrackedMatch


# Common team name aliases between HKJC English names and API-Football names
TEAM_ALIASES: dict[str, str] = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "man city": "manchester city",
    "spurs": "tottenham",
    "tottenham hotspur": "tottenham",
    "wolves": "wolverhampton",
    "wolverhampton wanderers": "wolverhampton",
    "nottingham": "nottingham forest",
    "nottm forest": "nottingham forest",
    "west ham utd": "west ham",
    "west ham united": "west ham",
    "newcastle utd": "newcastle",
    "newcastle united": "newcastle",
    "brighton hove albion": "brighton",
    "brighton and hove albion": "brighton",
    "leicester city": "leicester",
    "ipswich town": "ipswich",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "inter milan": "inter",
    "internazionale": "inter",
    "ac milan": "milan",
    "as roma": "roma",
    "ss lazio": "lazio",
    "hellas verona": "verona",
    "atletico madrid": "atletico madrid",
    "atl madrid": "atletico madrid",
    "athletic bilbao": "athletic club",
    "real betis balompie": "real betis",
    "celta vigo": "celta",
    "rayo vallecano": "rayo vallecano",
    "bayern": "bayern munich",
    "bayern munchen": "bayern munich",
    "fc bayern": "bayern munich",
    "dortmund": "borussia dortmund",
    "bvb": "borussia dortmund",
    "gladbach": "borussia monchengladbach",
    "m gladbach": "borussia monchengladbach",
    "leverkusen": "bayer leverkusen",
    "rb leipzig": "leipzig",
    "frankfurt": "eintracht frankfurt",
    "stuttgart": "vfb stuttgart",
    "marseille": "olympique marseille",
    "lyon": "olympique lyonnais",
    "monaco": "as monaco",
    "lille": "lille osc",
    "central coast": "central coast mariners",
    "western sydney": "western sydney wanderers",
    "melbourne victory": "melbourne victory",
    "melbourne city": "melbourne city",
    "yokohama fm": "yokohama f marinos",
    "yokohama f. marinos": "yokohama f marinos",
    "kawasaki": "kawasaki frontale",
    "urawa": "urawa red diamonds",
    "kashima": "kashima antlers",
    "vissel kobe": "vissel kobe",
    "ulsan hd": "ulsan hyundai",
    "jeonbuk": "jeonbuk motors",
}

NOISE_TOKENS = {
    "fc", "cf", "sc", "ac", "as", "ss", "afc", "cfc", "ufc", "sv", "bv", "vfb",
    "vfl", "tsg", "fsv", "rc", "rcd", "cd", "ud", "sd", "ogc", "osc", "aj", "stade",
    "club", "de", "la", "le", "les", "the", "calcio", "sporting", "united", "utd",
    "city", "town", "rovers", "athletic", "albion", "wanderers", "hotspur",
}


def normalize_team_name(name: str) -> str:
    cleaned = name.lower().strip()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned in TEAM_ALIASES:
        cleaned = TEAM_ALIASES[cleaned]
    return cleaned


def _core_tokens(name: str) -> set[str]:
    norm = normalize_team_name(name)
    tokens = [t for t in norm.split() if t not in NOISE_TOKENS and len(t) > 1]
    return set(tokens) if tokens else set(norm.split())


def team_similarity(name_a: str, name_b: str) -> float:
    norm_a = normalize_team_name(name_a)
    norm_b = normalize_team_name(name_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    if norm_a in norm_b or norm_b in norm_a:
        return 0.92

    seq_score = SequenceMatcher(None, norm_a, norm_b).ratio()
    tok_a = _core_tokens(norm_a)
    tok_b = _core_tokens(norm_b)
    if tok_a and tok_b:
        overlap = len(tok_a & tok_b) / max(len(tok_a), len(tok_b))
    else:
        overlap = 0.0
    return max(seq_score, overlap * 0.95)


def is_big5_match(league_id: Optional[int], league_name: str = "", hkjc_tourn_ch: str = "") -> bool:
    if league_id in BIG5_LEAGUE_IDS:
        return True
    combined = f"{league_name} {hkjc_tourn_ch}".lower()
    return any(kw in combined for kw in BIG5_TOURNAMENT_KEYWORDS)


def is_cup_match(league_name: str, hkjc_tourn_ch: str = "") -> bool:
    combined = f"{league_name} {hkjc_tourn_ch}".lower()
    return any(kw in combined for kw in CUP_KEYWORDS)


def is_eligible_match(
    kickoff: datetime,
    is_big5: bool,
    league_name: str,
    settings: Settings,
    hkjc_tourn_ch: str = "",
) -> bool:
    """Apply user's scope rules:
    1. Big 5 leagues: all hours (no daytime restriction)
    2. Other HKJC HDC matches: HKT 07:00 - 23:59 only
    3. Optionally exclude cup matches for higher hit rate
    """
    if settings.exclude_cups and not is_big5 and is_cup_match(league_name, hkjc_tourn_ch):
        return False

    if is_big5:
        return True

    local_dt = kickoff.astimezone(settings.tz)
    return settings.daytime_start_hour <= local_dt.hour <= settings.daytime_end_hour


def match_hkjc_to_fixtures(
    hkjc_matches: list[HKJCMatch],
    api_fixtures: list[dict],
    settings: Settings,
) -> list[TrackedMatch]:
    """Align HKJC HDC matches with API-Football fixtures and filter by eligibility rules."""
    tracked: list[TrackedMatch] = []
    used_fixture_ids: set[int] = set()

    for hkjc in hkjc_matches:
        best_fixture: Optional[dict] = None
        best_score = 0.0

        for fx in api_fixtures:
            fixture_info = fx.get("fixture") or {}
            fx_id = fixture_info.get("id")
            if not fx_id or fx_id in used_fixture_ids:
                continue

            date_raw = fixture_info.get("date")
            if not date_raw:
                continue
            try:
                fx_kickoff = datetime.fromisoformat(date_raw.replace("Z", "+00:00")).astimezone(
                    settings.tz
                )
            except ValueError:
                continue

            # Kickoff time must be within 35 minutes of each other
            if abs((fx_kickoff - hkjc.kickoff).total_seconds()) > 35 * 60:
                continue

            teams = fx.get("teams") or {}
            home_en = (teams.get("home") or {}).get("name", "")
            away_en = (teams.get("away") or {}).get("name", "")

            home_sim = team_similarity(hkjc.home_en, home_en)
            away_sim = team_similarity(hkjc.away_en, away_en)
            if home_sim < 0.55 or away_sim < 0.55:
                continue

            combined_sim = (home_sim + away_sim) / 2.0
            if combined_sim > best_score:
                best_score = combined_sim
                best_fixture = fx

        if best_fixture is None or best_score < 0.65:
            continue

        fixture_info = best_fixture["fixture"]
        league_info = best_fixture["league"]
        teams_info = best_fixture["teams"]
        fx_id = int(fixture_info["id"])
        league_id = int(league_info["id"])
        league_name = str(league_info.get("name", ""))
        season = int(league_info.get("season", hkjc.kickoff.year))
        fx_kickoff = datetime.fromisoformat(
            fixture_info["date"].replace("Z", "+00:00")
        ).astimezone(settings.tz)

        big5 = is_big5_match(league_id, league_name, hkjc.tournament_ch)
        if not is_eligible_match(fx_kickoff, big5, league_name, settings, hkjc.tournament_ch):
            continue

        used_fixture_ids.add(fx_id)
        tracked.append(
            TrackedMatch(
                fixture_id=fx_id,
                league_id=league_id,
                league_name=BIG5_LEAGUE_IDS.get(league_id, hkjc.tournament_ch or league_name),
                season=season,
                home_team=str((teams_info.get("home") or {}).get("name", hkjc.home_en)),
                away_team=str((teams_info.get("away") or {}).get("name", hkjc.away_en)),
                home_team_ch=hkjc.home_ch or hkjc.home_en,
                away_team_ch=hkjc.away_ch or hkjc.away_en,
                kickoff=fx_kickoff,
                is_big5=big5,
                hkjc_front_end_id=hkjc.front_end_id,
                hkjc_match_id=hkjc.hkjc_id,
                hkjc_hdc_line=hkjc.hkjc_hdc_line or "",
                hkjc_verified=True,
            )
        )

    return tracked
