"""API-Football v3 client (v2): full-market odds (AH + 1X2/William Hill + O/U), /predictions & quota guard."""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime
from typing import Literal, Optional

import httpx

from .config import MAJOR_BOOKMAKERS, Settings
from .db import Database
from .models import (
    Bookmaker1X2Quote,
    BookmakerAHQuote,
    BookmakerOUQuote,
    LineupInfo,
    MatchFundamentals,
    OddsSnapshot,
)

logger = logging.getLogger(__name__)

API_FOOTBALL_BASE = "https://v3.football.api-sports.io"
MATCH_WINNER_BET_ID = 1
ASIAN_HANDICAP_BET_ID = 4
OVER_UNDER_BET_ID = 5

QuotaPriority = Literal["CRITICAL", "HIGH", "NORMAL"]


class APIQuotaExceeded(RuntimeError):
    """Raised internally when daily API-Football quota budget is reached for a given priority."""


class APIFootballClient:
    # Free tier allows 10 requests/minute -> space uncached calls by >= 6.3s safely across threads
    _rate_lock = threading.Lock()
    _last_request_monotonic: float = 0.0
    MIN_CALL_INTERVAL_SECONDS: float = 6.3

    def __init__(self, settings: Settings, db: Database, timeout_seconds: float = 25.0) -> None:
        self.settings = settings
        self.db = db
        self.timeout = timeout_seconds

    @classmethod
    def _wait_rate_limit_slot(cls) -> None:
        with cls._rate_lock:
            now = time.monotonic()
            elapsed = now - cls._last_request_monotonic
            if elapsed < cls.MIN_CALL_INTERVAL_SECONDS:
                time.sleep(cls.MIN_CALL_INTERVAL_SECONDS - elapsed)
            cls._last_request_monotonic = time.monotonic()

    def _can_spend_quota(self, priority: QuotaPriority) -> bool:
        used = self.db.get_daily_api_calls()
        budget = self.settings.api_daily_budget
        if priority == "CRITICAL":
            return used < min(98, budget + 6)
        if priority == "HIGH":
            return used < budget
        # NORMAL (e.g. non-Big5 early snapshot): reserve headroom for Big 5 & T-15m
        return used < max(40, budget - 16)

    def _request(
        self,
        endpoint: str,
        params: dict,
        cache_key: Optional[str] = None,
        ttl_minutes: int = 0,
        priority: QuotaPriority = "HIGH",
    ) -> dict:
        if cache_key and ttl_minutes > 0:
            cached = self.db.get_cache(cache_key)
            if cached is not None:
                return cached

        if not self.settings.api_football_key:
            raise RuntimeError("尚未設定 API_FOOTBALL_KEY")

        if not self._can_spend_quota(priority):
            used = self.db.get_daily_api_calls()
            raise APIQuotaExceeded(f"今日 API 額度已用 {used} 次，暫緩 {priority} 級請求 ({endpoint})")

        headers = {
            "x-apisports-key": self.settings.api_football_key,
            "Accept": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        url = f"{API_FOOTBALL_BASE}/{endpoint.lstrip('/')}"
        data: dict = {}
        for attempt in range(2):
            self._wait_rate_limit_slot()
            with httpx.Client(timeout=self.timeout, headers=headers) as client:
                resp = client.get(url, params=params)
                if resp.status_code == 429 and attempt == 0:
                    logger.warning("API-Football 觸發每分鐘限流 (429)，等待 15 秒後自動重試...")
                    time.sleep(15)
                    continue
                if resp.status_code >= 400:
                    logger.error("API-Football HTTP %d 回應摘要：%s", resp.status_code, resp.text[:300])
                resp.raise_for_status()
                data = resp.json()
                break

        self.db.increment_daily_api_calls()

        errors = data.get("errors")
        if errors:
            logger.warning("API-Football (%s) 回傳警告/錯誤：%s", endpoint, errors)
            # Cache plan-restricted errors for 12h so we don't keep burning free quota on them
            if cache_key and isinstance(errors, dict) and "plan" in errors:
                self.db.set_cache(cache_key, {"response": [], "errors": errors}, ttl_minutes=720)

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
            priority="CRITICAL",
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
            data = self._request("fixtures", params={"ids": ids_param}, priority="CRITICAL")
            results.extend(data.get("response") or [])
        return results

    def fetch_full_market_odds(
        self,
        fixture_id: int,
        stage: str,
        priority: QuotaPriority = "HIGH",
    ) -> OddsSnapshot:
        """Fetch AH + European 1X2 (including William Hill) + Over/Under in ONE API call."""
        data = self._request(
            "odds",
            params={"fixture": fixture_id},
            priority=priority,
        )
        resp_items = data.get("response") or []
        ah_quotes = self._parse_ah_quotes(resp_items)
        euro_quotes = self._parse_1x2_quotes(resp_items)
        ou_quotes = self._parse_ou_quotes(resp_items)
        return OddsSnapshot(
            fixture_id=fixture_id,
            stage=stage,  # type: ignore[arg-type]
            captured_at=datetime.now(self.settings.tz),
            quotes=ah_quotes,
            euro_quotes=euro_quotes,
            ou_quotes=ou_quotes,
        )

    # Backward-compatible alias
    def fetch_asian_handicap_odds(self, fixture_id: int, stage: str) -> OddsSnapshot:
        return self.fetch_full_market_odds(fixture_id, stage, priority="CRITICAL")

    def fetch_fundamentals(
        self,
        fixture_id: int,
        league_id: int,
        season: int,
        home_team: str,
        away_team: str,
        is_big5: bool = True,
    ) -> MatchFundamentals:
        """Fetch /predictions (home/away split, H2H, form), lineups, injuries, and cached standings."""
        fundamentals = MatchFundamentals(fixture_id=fixture_id)
        prio: QuotaPriority = "HIGH" if is_big5 else "NORMAL"

        # 1. /predictions — richest single-call fundamentals bundle (cached 6 hours)
        try:
            pred_data = self._request(
                "predictions",
                params={"fixture": fixture_id},
                cache_key=f"predictions:{fixture_id}",
                ttl_minutes=360,
                priority="HIGH",
            )
            self._populate_predictions(fundamentals, pred_data.get("response") or [])
        except APIQuotaExceeded as exc:
            logger.info("%s", exc)
        except Exception as exc:
            logger.warning("抓取深度基本面 (/predictions) 失敗 (fixture=%s)：%s", fixture_id, exc)

        # 2. Official pre-match lineups (cached 30m)
        try:
            lineup_data = self._request(
                "fixtures/lineups",
                params={"fixture": fixture_id},
                cache_key=f"lineups:{fixture_id}",
                ttl_minutes=30,
                priority="HIGH",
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
        except APIQuotaExceeded as exc:
            logger.info("%s", exc)
        except Exception as exc:
            logger.warning("抓取首發陣容失敗 (fixture=%s)：%s", fixture_id, exc)

        # 3. Injuries / suspensions (cached 120m)
        try:
            injury_data = self._request(
                "injuries",
                params={"fixture": fixture_id},
                cache_key=f"injuries:{fixture_id}",
                ttl_minutes=120,
                priority=prio,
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
        except APIQuotaExceeded as exc:
            logger.info("%s", exc)
        except Exception as exc:
            logger.warning("抓取傷停名單失敗 (fixture=%s)：%s", fixture_id, exc)

        # 4. Standings & recent form (cached 12 hours per league+season!)
        try:
            standings_data = self._request(
                "standings",
                params={"league": league_id, "season": season},
                cache_key=f"standings:{league_id}:{season}",
                ttl_minutes=720,
                priority=prio,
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
        except APIQuotaExceeded as exc:
            logger.info("%s", exc)
        except Exception as exc:
            logger.warning("抓取聯賽積分榜失敗 (league=%s)：%s", league_id, exc)

        return fundamentals

    @staticmethod
    def _populate_predictions(fundamentals: MatchFundamentals, items: list[dict]) -> None:
        if not items:
            return
        item = items[0]
        preds = item.get("predictions") or {}
        if preds.get("advice"):
            fundamentals.prediction_advice = str(preds["advice"])
        pct = preds.get("percent") or {}
        if pct:
            fundamentals.prediction_percents = (
                f"主勝 {pct.get('home', '?')} / 和 {pct.get('draw', '?')} / 客勝 {pct.get('away', '?')}"
            )

        teams = item.get("teams") or {}
        home_t = teams.get("home") or {}
        away_t = teams.get("away") or {}

        # Home team home-split record & last 5
        h_league = home_t.get("league") or {}
        h_fx = h_league.get("fixtures") or {}
        h_goals = h_league.get("goals") or {}
        h_played = (h_fx.get("played") or {}).get("home")
        if h_played is not None:
            h_wins = (h_fx.get("wins") or {}).get("home", 0)
            h_draws = (h_fx.get("draws") or {}).get("home", 0)
            h_loses = (h_fx.get("loses") or {}).get("home", 0)
            h_gf_avg = ((h_goals.get("for") or {}).get("average") or {}).get("home", "?")
            h_ga_avg = ((h_goals.get("against") or {}).get("average") or {}).get("home", "?")
            fundamentals.home_home_record = (
                f"主場 {h_played} 戰 {h_wins}勝{h_draws}和{h_loses}負（場均入 {h_gf_avg} / 失 {h_ga_avg}）"
            )
        h_last5 = home_t.get("last_5") or {}
        if h_last5:
            h_l5_goals = h_last5.get("goals") or {}
            fundamentals.home_last5_summary = (
                f"近5場狀態 {h_last5.get('form', '?')}｜攻 {h_last5.get('att', '?')} / 守 {h_last5.get('def', '?')}｜"
                f"入 {(h_l5_goals.get('for') or {}).get('total', '?')} 失 {(h_l5_goals.get('against') or {}).get('total', '?')}"
            )
        if not fundamentals.home_form and h_league.get("form"):
            fundamentals.home_form = str(h_league["form"])[-6:]

        # Away team away-split record & last 5
        a_league = away_t.get("league") or {}
        a_fx = a_league.get("fixtures") or {}
        a_goals = a_league.get("goals") or {}
        a_played = (a_fx.get("played") or {}).get("away")
        if a_played is not None:
            a_wins = (a_fx.get("wins") or {}).get("away", 0)
            a_draws = (a_fx.get("draws") or {}).get("away", 0)
            a_loses = (a_fx.get("loses") or {}).get("away", 0)
            a_gf_avg = ((a_goals.get("for") or {}).get("average") or {}).get("away", "?")
            a_ga_avg = ((a_goals.get("against") or {}).get("average") or {}).get("away", "?")
            fundamentals.away_away_record = (
                f"客場 {a_played} 戰 {a_wins}勝{a_draws}和{a_loses}負（場均入 {a_gf_avg} / 失 {a_ga_avg}）"
            )
        a_last5 = away_t.get("last_5") or {}
        if a_last5:
            a_l5_goals = a_last5.get("goals") or {}
            fundamentals.away_last5_summary = (
                f"近5場狀態 {a_last5.get('form', '?')}｜攻 {a_last5.get('att', '?')} / 守 {a_last5.get('def', '?')}｜"
                f"入 {(a_l5_goals.get('for') or {}).get('total', '?')} 失 {(a_l5_goals.get('against') or {}).get('total', '?')}"
            )
        if not fundamentals.away_form and a_league.get("form"):
            fundamentals.away_form = str(a_league["form"])[-6:]

        # Head-to-head comparison metrics
        comp = item.get("comparison") or {}
        if comp:
            parts = []
            for label, key in [
                ("近況", "form"),
                ("進攻", "att"),
                ("防守", "def"),
                ("泊松", "poisson_distribution"),
                ("對賽", "h2h"),
                ("綜合", "total"),
            ]:
                sub = comp.get(key) or {}
                if sub.get("home") and sub.get("away"):
                    parts.append(f"{label} 主{sub['home']}/客{sub['away']}")
            fundamentals.comparison_summary = "｜".join(parts)

        # Last 5 H2H scorelines
        for m in (item.get("h2h") or [])[:5]:
            fx_date = str((m.get("fixture") or {}).get("date", ""))[:10]
            m_teams = m.get("teams") or {}
            m_goals = m.get("goals") or {}
            hn = (m_teams.get("home") or {}).get("name", "")
            an = (m_teams.get("away") or {}).get("name", "")
            hg = m_goals.get("home")
            ag = m_goals.get("away")
            if hn and an and hg is not None and ag is not None:
                fundamentals.h2h_records.append(f"{fx_date} {hn} {hg}-{ag} {an}")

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
                            home_equiv = round(-line_num, 2)
                            if home_equiv == 0.0:
                                home_equiv = 0.0
                            away_by_home_line[home_equiv] = odd_val

                    paired_lines = sorted(
                        set(home_by_line.keys()) & set(away_by_home_line.keys()),
                        key=lambda ln: abs(home_by_line[ln] - away_by_home_line[ln]),
                    )
                    if not paired_lines:
                        continue

                    # Filter strictly to true balanced main Asian Handicap lines (rejects DNB / alternate side-lines like 0 @ 1.43/2.55)
                    balanced_lines = [
                        ln
                        for ln in paired_lines
                        if 1.60 <= home_by_line[ln] <= 2.50
                        and 1.60 <= away_by_home_line[ln] <= 2.50
                        and abs(home_by_line[ln] - away_by_home_line[ln]) <= 0.55
                    ]
                    if balanced_lines:
                        best_bal = abs(home_by_line[balanced_lines[0]] - away_by_home_line[balanced_lines[0]])
                        selected_lines = [
                            ln
                            for ln in balanced_lines[:2]
                            if abs(home_by_line[ln] - away_by_home_line[ln]) <= best_bal + 0.18
                        ]
                    else:
                        # Fallback: only keep the single most balanced line if nothing met strict balance
                        selected_lines = paired_lines[:1]

                    for ln in selected_lines:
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

    @staticmethod
    def _parse_1x2_quotes(response_items: list[dict]) -> list[Bookmaker1X2Quote]:
        """Parse European 1X2 (Match Winner, bet=1) quotes, highlighting William Hill & major houses."""
        quotes: list[Bookmaker1X2Quote] = []
        seen: set[int] = set()

        for item in response_items:
            for bk in item.get("bookmakers") or []:
                bk_id = int(bk.get("id", 0))
                if bk_id in seen:
                    continue
                bk_name = MAJOR_BOOKMAKERS[bk_id][0] if bk_id in MAJOR_BOOKMAKERS else str(bk.get("name", ""))
                # Keep major bookmakers (especially William Hill=7, Pinnacle=4, Bet365=8, Bwin=6, Marathonbet=2)
                if bk_id not in MAJOR_BOOKMAKERS and "william hill" not in bk_name.lower():
                    continue

                for bet in bk.get("bets") or []:
                    if int(bet.get("id", 0)) != MATCH_WINNER_BET_ID and str(bet.get("name", "")).lower() != "match winner":
                        continue
                    vals = {str(v.get("value", "")).strip().lower(): v.get("odd") for v in (bet.get("values") or [])}
                    try:
                        h_odd = float(vals["home"])
                        d_odd = float(vals["draw"])
                        a_odd = float(vals["away"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    seen.add(bk_id)
                    quotes.append(
                        Bookmaker1X2Quote(
                            bookmaker_id=bk_id,
                            bookmaker_name=bk_name,
                            home_odds=h_odd,
                            draw_odds=d_odd,
                            away_odds=a_odd,
                        )
                    )
                    break
        return quotes

    @staticmethod
    def _parse_ou_quotes(response_items: list[dict]) -> list[BookmakerOUQuote]:
        """Parse primary Goals Over/Under (bet=5) line from major bookmakers."""
        quotes: list[BookmakerOUQuote] = []
        seen: set[int] = set()

        for item in response_items:
            for bk in item.get("bookmakers") or []:
                bk_id = int(bk.get("id", 0))
                if bk_id in seen or bk_id not in MAJOR_BOOKMAKERS:
                    continue
                bk_name = MAJOR_BOOKMAKERS[bk_id][0]

                for bet in bk.get("bets") or []:
                    if int(bet.get("id", 0)) != OVER_UNDER_BET_ID and "goals over/under" not in str(
                        bet.get("name", "")
                    ).lower():
                        continue
                    over_map: dict[float, float] = {}
                    under_map: dict[float, float] = {}
                    for v in bet.get("values") or []:
                        label = str(v.get("value", "")).strip()
                        try:
                            odd_val = float(v.get("odd"))
                        except (TypeError, ValueError):
                            continue
                        m = re.match(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", label, re.IGNORECASE)
                        if not m:
                            continue
                        ln = float(m.group(2))
                        if m.group(1).lower() == "over":
                            over_map[ln] = odd_val
                        else:
                            under_map[ln] = odd_val

                    paired = sorted(
                        set(over_map.keys()) & set(under_map.keys()),
                        key=lambda ln: abs(over_map[ln] - under_map[ln]),
                    )
                    if not paired:
                        continue
                    main_ln = paired[0]
                    seen.add(bk_id)
                    quotes.append(
                        BookmakerOUQuote(
                            bookmaker_id=bk_id,
                            bookmaker_name=bk_name,
                            line=main_ln,
                            over_odds=over_map[main_ln],
                            under_odds=under_map[main_ln],
                        )
                    )
                    break
        return quotes
