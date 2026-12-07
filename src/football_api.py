"""API-Football v3 client with aggressive SQLite caching to stay within free tier limits."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Optional

import httpx

from .config import MAJOR_BOOKMAKERS, Settings
from .db import Database
from .models import BookmakerAHQuote, LineupInfo, MatchFundamentals, OddsSnapshot

logger = logging.getLogger(__name__)

API_FOOTBALL_BASE = "https://v3.football.api-sports.io"
ASIAN_HANDICAP_BET_ID = 4


class APIFootballClient:
    def __init__(self, settings: Settings, db: Database, timeout_seconds: float = 20.0) -> None:
        self.settings = settings
        self.db = db
        self.timeout = timeout_seconds

    def _request(
        self,
        endpoint: str,
        params: dict,
        cache_key: Optional[str] = None,
        ttl_minutes: int = 0,
    ) -> dict:
        if cache_key and ttl_minutes > 0:
            cached = self.db.get_cache(cache_key)
            if cached is not None:
                return cached

        if not self.settings.api_football_key:
            raise RuntimeError("尚未設定 API_FOOTBALL_KEY")

        headers = {"x-apisports-key": self.settings.api_football_key}
        url = f"{API_FOOTBALL_BASE}/{endpoint.lstrip('/')}"
        with httpx.Client(timeout=self.timeout, headers=headers) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        errors = data.get("errors")
        if errors:
            logger.warning("API-Football (%s) 回傳警告/錯誤：%s", endpoint, errors)

        if cache_key and ttl_minutes > 0 and not errors:
            self.db.set_cache(cache_key, data, ttl_minutes=ttl_minutes)
        return data

    def fetch_fixtures_by_date(self, date_str: str) -> list[dict]:
        """Fetch all global fixtures for a date (HKT) using 1 cached call."""
        data = self._request(
            "fixtures",
            params={"date": date_str, "timezone": self.settings.timezone_name},
            cache_key=f"fixtures:{date_str}",
            ttl_minutes=180,
        )
        return data.get("response") or []

    def fetch_fixtures_by_ids(self, fixture_ids: list[int]) -> list[dict]:
        """Batch fetch up to 20 fixtures in 1 single API call for post-match settlement."""
        if not fixture_ids:
            return []
        results: list[dict] = []
        for idx in range(0, len(fixture_ids), 20):
            batch = fixture_ids[idx : idx + 20]
            ids_param = "-".join(str(x) for x in batch)
            data = self._request("fixtures", params={"ids": ids_param})
            results.extend(data.get("response") or [])
        return results

    def fetch_asian_handicap_odds(self, fixture_id: int, stage: str) -> OddsSnapshot:
        """Fetch major bookmaker Asian Handicap odds (bet=4) for a fixture."""
        data = self._request(
            "odds",
            params={"fixture": fixture_id, "bet": ASIAN_HANDICAP_BET_ID},
        )
        quotes = self._parse_ah_quotes(data.get("response") or [])
        return OddsSnapshot(
            fixture_id=fixture_id,
            stage=stage,  # type: ignore[arg-type]
            captured_at=datetime.now(self.settings.tz),
            quotes=quotes,
        )

    def fetch_fundamentals(
        self,
        fixture_id: int,
        league_id: int,
        season: int,
        home_team: str,
        away_team: str,
    ) -> MatchFundamentals:
        """Fetch lineups, injuries, and cached standings only for candidates passing Quant filter."""
        fundamentals = MatchFundamentals(fixture_id=fixture_id)

        # 1. Official pre-match lineups (cached 30m)
        try:
            lineup_data = self._request(
                "fixtures/lineups",
                params={"fixture": fixture_id},
                cache_key=f"lineups:{fixture_id}",
                ttl_minutes=30,
            )
            for entry in lineup_data.get("response") or []:
                team_name = str((entry.get("team") or {}).get("name", ""))
                formation = str(entry.get("formation") or "未知")
                starters = [
                    str((p.get("player") or {}).get("name", ""))
                    for p in (entry.get("startXI") or [])
                    if (p.get("player") or {}).get("name")
                ]
                info = LineupInfo(team_name=team_name, formation=formation, starters=starters)
                if team_name.lower() == home_team.lower():
                    fundamentals.home_lineup = info
                elif team_name.lower() == away_team.lower():
                    fundamentals.away_lineup = info
                elif fundamentals.home_lineup is None:
                    fundamentals.home_lineup = info
                else:
                    fundamentals.away_lineup = info
        except Exception as exc:
            logger.warning("抓取首發陣容失敗 (fixture=%s)：%s", fixture_id, exc)

        # 2. Injuries / suspensions (cached 120m)
        try:
            injury_data = self._request(
                "injuries",
                params={"fixture": fixture_id},
                cache_key=f"injuries:{fixture_id}",
                ttl_minutes=120,
            )
            for entry in injury_data.get("response") or []:
                team_name = str((entry.get("team") or {}).get("name", ""))
                player_name = str((entry.get("player") or {}).get("name", ""))
                reason = str((entry.get("player") or {}).get("reason", "傷停"))
                label = f"{player_name} ({reason})" if player_name else ""
                if not label:
                    continue
                if team_name.lower() == home_team.lower():
                    if label not in fundamentals.home_injuries:
                        fundamentals.home_injuries.append(label)
                elif team_name.lower() == away_team.lower():
                    if label not in fundamentals.away_injuries:
                        fundamentals.away_injuries.append(label)
        except Exception as exc:
            logger.warning("抓取傷停名單失敗 (fixture=%s)：%s", fixture_id, exc)

        # 3. Standings & recent form (cached 12 hours per league+season!)
        try:
            standings_data = self._request(
                "standings",
                params={"league": league_id, "season": season},
                cache_key=f"standings:{league_id}:{season}",
                ttl_minutes=720,
            )
            for resp_item in standings_data.get("response") or []:
                groups = ((resp_item.get("league") or {}).get("standings")) or []
                for table in groups:
                    for row in table:
                        t_name = str((row.get("team") or {}).get("name", ""))
                        if t_name.lower() == home_team.lower():
                            fundamentals.home_rank = row.get("rank")
                            fundamentals.home_points = row.get("points")
                            fundamentals.home_form = str(row.get("form") or "")
                            fundamentals.home_goals_diff = row.get("goalsDiff")
                        elif t_name.lower() == away_team.lower():
                            fundamentals.away_rank = row.get("rank")
                            fundamentals.away_points = row.get("points")
                            fundamentals.away_form = str(row.get("form") or "")
                            fundamentals.away_goals_diff = row.get("goalsDiff")
        except Exception as exc:
            logger.warning("抓取聯賽積分榜失敗 (league=%s)：%s", league_id, exc)

        return fundamentals

    @staticmethod
    def _parse_ah_quotes(response_items: list[dict]) -> list[BookmakerAHQuote]:
        """Parse API-Football Asian Handicap odds into paired (home_line, home_odds, away_odds) quotes."""
        quotes: list[BookmakerAHQuote] = []

        for item in response_items:
            for bk in item.get("bookmakers") or []:
                bk_id = int(bk.get("id", 0))
                if bk_id in MAJOR_BOOKMAKERS:
                    bk_name, weight = MAJOR_BOOKMAKERS[bk_id]
                else:
                    bk_name = str(bk.get("name", f"Bookie-{bk_id}"))
                    weight = 0.7

                for bet in bk.get("bets") or []:
                    if int(bet.get("id", 0)) != ASIAN_HANDICAP_BET_ID and "asian handicap" not in str(
                        bet.get("name", "")
                    ).lower():
                        continue

                    # Pair Home line (-X) with Away line (+X)
                    home_by_line: dict[float, float] = {}
                    away_by_home_line: dict[float, float] = {}

                    for val in bet.get("values") or []:
                        label = str(val.get("value", "")).strip()
                        try:
                            odd_val = float(val.get("odd"))
                        except (TypeError, ValueError):
                            continue

                        m = re.match(r"^(Home|Away)\s+([+-]?\d+(?:\.\d+)?)$", label, re.IGNORECASE)
                        if not m:
                            continue
                        side_word = m.group(1).lower()
                        line_num = float(m.group(2))

                        if side_word == "home":
                            home_by_line[line_num] = odd_val
                        else:
                            # Away +0.75 corresponds to home_line = -0.75
                            home_equiv = round(-line_num, 2)
                            if home_equiv == 0.0:
                                home_equiv = 0.0
                            away_by_home_line[home_equiv] = odd_val

                    # Select the primary (most balanced) Asian Handicap line for this bookmaker
                    paired_lines = sorted(
                        set(home_by_line.keys()) & set(away_by_home_line.keys()),
                        key=lambda ln: abs(home_by_line[ln] - away_by_home_line[ln]),
                    )
                    if not paired_lines:
                        continue

                    # Keep up to the 2 most balanced lines so cross-bookmaker consensus finds exact matches
                    for ln in paired_lines[:2]:
                        quotes.append(
                            BookmakerAHQuote(
                                bookmaker_id=bk_id,
                                bookmaker_name=bk_name,
                                weight=weight,
                                home_line=ln,
                                home_odds=home_by_line[ln],
                                away_odds=away_by_home_line[ln],
                            )
                        )
        return quotes
