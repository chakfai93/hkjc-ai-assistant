"""SQLite storage for tracked matches, full-market odds snapshots, recommendations, cache & API quota."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from .models import (
    Bookmaker1X2Quote,
    BookmakerAHQuote,
    BookmakerOUQuote,
    OddsSnapshot,
    RecommendationRecord,
    SettlementStatus,
    TrackedMatch,
)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tracked_matches (
    fixture_id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL,
    league_name TEXT NOT NULL,
    season INTEGER NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_team_ch TEXT NOT NULL,
    away_team_ch TEXT NOT NULL,
    kickoff TEXT NOT NULL,
    is_big5 INTEGER NOT NULL,
    hkjc_front_end_id TEXT NOT NULL DEFAULT '',
    hkjc_match_id TEXT NOT NULL DEFAULT '',
    hkjc_hdc_line TEXT NOT NULL DEFAULT '',
    hkjc_verified INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    quotes_json TEXT NOT NULL,
    UNIQUE(fixture_id, stage)
);

CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id INTEGER NOT NULL UNIQUE,
    hkjc_front_end_id TEXT NOT NULL DEFAULT '',
    league_name TEXT NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_team_ch TEXT NOT NULL,
    away_team_ch TEXT NOT NULL,
    kickoff TEXT NOT NULL,
    pick_side TEXT NOT NULL,
    pick_team TEXT NOT NULL,
    pick_line REAL NOT NULL,
    avg_bookmaker_odds REAL NOT NULL,
    quant_score INTEGER NOT NULL,
    ai_confidence INTEGER NOT NULL,
    summary TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    risks_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    user_action TEXT NOT NULL DEFAULT 'NONE',
    status TEXT NOT NULL DEFAULT 'PENDING',
    home_goals INTEGER,
    away_goals INTEGER,
    profit_units REAL
);

CREATE TABLE IF NOT EXISTS analyzed_matches (
    fixture_id INTEGER PRIMARY KEY,
    decision TEXT NOT NULL,
    confidence INTEGER NOT NULL,
    summary TEXT NOT NULL,
    analyzed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Database:
    def __init__(self, db_path: str, tz: ZoneInfo) -> None:
        self.db_path = db_path
        self.tz = tz
        self._mem_conn: Optional[sqlite3.Connection] = None
        if db_path == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
        else:
            path = Path(db_path)
            if path.parent and str(path.parent) not in {".", ""}:
                path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._mem_conn is not None:
            try:
                yield self._mem_conn
                self._mem_conn.commit()
            except Exception:
                self._mem_conn.rollback()
                raise
            return

        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe migration for existing DBs missing hkjc_hdc_line
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(tracked_matches)").fetchall()}
            if "hkjc_hdc_line" not in cols:
                conn.execute("ALTER TABLE tracked_matches ADD COLUMN hkjc_hdc_line TEXT NOT NULL DEFAULT ''")

    # ---- KV State & Daily API Quota Tracking ----
    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_daily_api_calls(self, now: Optional[datetime] = None) -> int:
        day_key = f"api_calls:{(now or datetime.now(self.tz)).strftime('%Y-%m-%d')}"
        return int(self.get_state(day_key, "0") or "0")

    def increment_daily_api_calls(self, now: Optional[datetime] = None) -> int:
        day_key = f"api_calls:{(now or datetime.now(self.tz)).strftime('%Y-%m-%d')}"
        current = int(self.get_state(day_key, "0") or "0") + 1
        self.set_state(day_key, str(current))
        return current

    # ---- Analyzed Deduplication (Covers both Approved & Skipped briefs) ----
    def has_been_analyzed(self, fixture_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM analyzed_matches WHERE fixture_id = ?", (fixture_id,)
            ).fetchone()
            if row is not None:
                return True
            row2 = conn.execute(
                "SELECT 1 FROM recommendations WHERE fixture_id = ?", (fixture_id,)
            ).fetchone()
            return row2 is not None

    def mark_analyzed(self, fixture_id: int, decision: str, confidence: int, summary: str) -> None:
        now_iso = datetime.now(self.tz).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO analyzed_matches (fixture_id, decision, confidence, summary, analyzed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fixture_id) DO UPDATE SET
                    decision = excluded.decision,
                    confidence = excluded.confidence,
                    summary = excluded.summary,
                    analyzed_at = excluded.analyzed_at
                """,
                (fixture_id, decision, confidence, summary, now_iso),
            )

    # ---- API Cache ----
    def get_cache(self, cache_key: str) -> Optional[dict]:
        now_iso = datetime.now(self.tz).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, expires_at FROM api_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] < now_iso:
                conn.execute("DELETE FROM api_cache WHERE cache_key = ?", (cache_key,))
                return None
            return json.loads(row["payload_json"])

    def set_cache(self, cache_key: str, payload: dict, ttl_minutes: int) -> None:
        expires = (datetime.now(self.tz) + timedelta(minutes=ttl_minutes)).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO api_cache (cache_key, payload_json, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET payload_json = excluded.payload_json, "
                "expires_at = excluded.expires_at",
                (cache_key, json.dumps(payload, ensure_ascii=False), expires),
            )

    # ---- Tracked Matches ----
    def upsert_tracked_match(self, match: TrackedMatch) -> None:
        now_iso = datetime.now(self.tz).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tracked_matches (
                    fixture_id, league_id, league_name, season,
                    home_team, away_team, home_team_ch, away_team_ch,
                    kickoff, is_big5, hkjc_front_end_id, hkjc_match_id,
                    hkjc_hdc_line, hkjc_verified, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fixture_id) DO UPDATE SET
                    league_name = excluded.league_name,
                    home_team_ch = excluded.home_team_ch,
                    away_team_ch = excluded.away_team_ch,
                    kickoff = excluded.kickoff,
                    is_big5 = excluded.is_big5,
                    hkjc_front_end_id = excluded.hkjc_front_end_id,
                    hkjc_match_id = excluded.hkjc_match_id,
                    hkjc_hdc_line = excluded.hkjc_hdc_line,
                    hkjc_verified = excluded.hkjc_verified,
                    updated_at = excluded.updated_at
                """,
                (
                    match.fixture_id,
                    match.league_id,
                    match.league_name,
                    match.season,
                    match.home_team,
                    match.away_team,
                    match.home_team_ch,
                    match.away_team_ch,
                    match.kickoff.isoformat(),
                    1 if match.is_big5 else 0,
                    match.hkjc_front_end_id,
                    match.hkjc_match_id,
                    match.hkjc_hdc_line,
                    1 if match.hkjc_verified else 0,
                    now_iso,
                ),
            )

    def get_upcoming_tracked_matches(self, now: datetime) -> list[TrackedMatch]:
        window_start = (now - timedelta(minutes=5)).isoformat()
        window_end = (now + timedelta(hours=36)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tracked_matches WHERE kickoff >= ? AND kickoff <= ? ORDER BY kickoff ASC",
                (window_start, window_end),
            ).fetchall()
        return [self._row_to_tracked_match(r) for r in rows]

    def get_tracked_match(self, fixture_id: int) -> Optional[TrackedMatch]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_matches WHERE fixture_id = ?", (fixture_id,)
            ).fetchone()
        return self._row_to_tracked_match(row) if row else None

    def _row_to_tracked_match(self, row: sqlite3.Row) -> TrackedMatch:
        return TrackedMatch(
            fixture_id=row["fixture_id"],
            league_id=row["league_id"],
            league_name=row["league_name"],
            season=row["season"],
            home_team=row["home_team"],
            away_team=row["away_team"],
            home_team_ch=row["home_team_ch"],
            away_team_ch=row["away_team_ch"],
            kickoff=datetime.fromisoformat(row["kickoff"]).astimezone(self.tz),
            is_big5=bool(row["is_big5"]),
            hkjc_front_end_id=row["hkjc_front_end_id"],
            hkjc_match_id=row["hkjc_match_id"],
            hkjc_hdc_line=row["hkjc_hdc_line"] if "hkjc_hdc_line" in row.keys() else "",
            hkjc_verified=bool(row["hkjc_verified"]),
        )

    # ---- Full-Market Odds Snapshots (Backward-compatible JSON format) ----
    def save_odds_snapshot(self, snapshot: OddsSnapshot) -> None:
        payload = {
            "ah": [
                {
                    "bookmaker_id": q.bookmaker_id,
                    "bookmaker_name": q.bookmaker_name,
                    "weight": q.weight,
                    "home_line": q.home_line,
                    "home_odds": q.home_odds,
                    "away_odds": q.away_odds,
                }
                for q in snapshot.quotes
            ],
            "euro": [
                {
                    "bookmaker_id": e.bookmaker_id,
                    "bookmaker_name": e.bookmaker_name,
                    "home_odds": e.home_odds,
                    "draw_odds": e.draw_odds,
                    "away_odds": e.away_odds,
                }
                for e in snapshot.euro_quotes
            ],
            "ou": [
                {
                    "bookmaker_id": o.bookmaker_id,
                    "bookmaker_name": o.bookmaker_name,
                    "line": o.line,
                    "over_odds": o.over_odds,
                    "under_odds": o.under_odds,
                }
                for o in snapshot.ou_quotes
            ],
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO odds_snapshots (fixture_id, stage, captured_at, quotes_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fixture_id, stage) DO UPDATE SET
                    captured_at = excluded.captured_at,
                    quotes_json = excluded.quotes_json
                """,
                (
                    snapshot.fixture_id,
                    snapshot.stage,
                    snapshot.captured_at.isoformat(),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )

    def get_odds_snapshot(self, fixture_id: int, stage: str) -> Optional[OddsSnapshot]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM odds_snapshots WHERE fixture_id = ? AND stage = ?",
                (fixture_id, stage),
            ).fetchone()
        if not row:
            return None
        raw = json.loads(row["quotes_json"])
        if isinstance(raw, list):
            # Legacy v1 format
            ah_quotes = [BookmakerAHQuote(**item) for item in raw]
            euro_quotes: list[Bookmaker1X2Quote] = []
            ou_quotes: list[BookmakerOUQuote] = []
        else:
            ah_quotes = [BookmakerAHQuote(**item) for item in raw.get("ah", [])]
            euro_quotes = [Bookmaker1X2Quote(**item) for item in raw.get("euro", [])]
            ou_quotes = [BookmakerOUQuote(**item) for item in raw.get("ou", [])]

        return OddsSnapshot(
            fixture_id=row["fixture_id"],
            stage=row["stage"],
            captured_at=datetime.fromisoformat(row["captured_at"]).astimezone(self.tz),
            quotes=ah_quotes,
            euro_quotes=euro_quotes,
            ou_quotes=ou_quotes,
        )

    # ---- Recommendations & Settlement ----
    def has_recommendation(self, fixture_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM recommendations WHERE fixture_id = ?", (fixture_id,)
            ).fetchone()
            return row is not None

    def save_recommendation(self, rec: RecommendationRecord) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO recommendations (
                    fixture_id, hkjc_front_end_id, league_name,
                    home_team, away_team, home_team_ch, away_team_ch,
                    kickoff, pick_side, pick_team, pick_line,
                    avg_bookmaker_odds, quant_score, ai_confidence,
                    summary, reasons_json, risks_json, created_at,
                    user_action, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.fixture_id,
                    rec.hkjc_front_end_id,
                    rec.league_name,
                    rec.home_team,
                    rec.away_team,
                    rec.home_team_ch,
                    rec.away_team_ch,
                    rec.kickoff.isoformat(),
                    rec.pick_side,
                    rec.pick_team,
                    rec.pick_line,
                    rec.avg_bookmaker_odds,
                    rec.quant_score,
                    rec.ai_confidence,
                    rec.summary,
                    rec.reasons_json,
                    rec.risks_json,
                    rec.created_at.isoformat(),
                    rec.user_action,
                    rec.status,
                ),
            )
            return int(cur.lastrowid)

    def update_user_action(self, rec_id: int, action: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE recommendations SET user_action = ? WHERE id = ?",
                (action, rec_id),
            )

    def get_pending_settlements(self, cutoff_kickoff: datetime) -> list[RecommendationRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM recommendations WHERE status = 'PENDING' AND kickoff <= ? ORDER BY kickoff ASC",
                (cutoff_kickoff.isoformat(),),
            ).fetchall()
        return [self._row_to_rec(r) for r in rows]

    def settle_recommendation(
        self,
        rec_id: int,
        status: SettlementStatus,
        home_goals: Optional[int],
        away_goals: Optional[int],
        profit_units: Optional[float],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE recommendations
                SET status = ?, home_goals = ?, away_goals = ?, profit_units = ?
                WHERE id = ?
                """,
                (status, home_goals, away_goals, profit_units, rec_id),
            )

    def get_stats(self, days: Optional[int] = None) -> dict:
        where_clause = "WHERE status != 'PENDING'"
        params: tuple = ()
        if days is not None:
            since = (datetime.now(self.tz) - timedelta(days=days)).isoformat()
            where_clause += " AND kickoff >= ?"
            params = (since,)

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT status, profit_units, user_action FROM recommendations {where_clause}",
                params,
            ).fetchall()

        counts = {
            "WIN": 0,
            "HALF_WIN": 0,
            "PUSH": 0,
            "HALF_LOSS": 0,
            "LOSS": 0,
            "VOID": 0,
        }
        total_profit = 0.0
        bet_count = 0
        for row in rows:
            st = row["status"]
            if st in counts:
                counts[st] += 1
            if row["profit_units"] is not None:
                total_profit += float(row["profit_units"])
            if row["user_action"] == "BET":
                bet_count += 1

        settled = counts["WIN"] + counts["HALF_WIN"] + counts["PUSH"] + counts["HALF_LOSS"] + counts["LOSS"]
        decided = counts["WIN"] + counts["HALF_WIN"] + counts["HALF_LOSS"] + counts["LOSS"]
        win_like = counts["WIN"] + counts["HALF_WIN"]
        non_loss = counts["WIN"] + counts["HALF_WIN"] + counts["PUSH"]

        return {
            "settled": settled,
            "decided": decided,
            "counts": counts,
            "hit_rate_pct": (win_like / decided * 100.0) if decided > 0 else 0.0,
            "non_loss_rate_pct": (non_loss / settled * 100.0) if settled > 0 else 0.0,
            "total_profit_units": round(total_profit, 2),
            "user_bet_count": bet_count,
        }

    def _row_to_rec(self, row: sqlite3.Row) -> RecommendationRecord:
        return RecommendationRecord(
            id=row["id"],
            fixture_id=row["fixture_id"],
            hkjc_front_end_id=row["hkjc_front_end_id"],
            league_name=row["league_name"],
            home_team=row["home_team"],
            away_team=row["away_team"],
            home_team_ch=row["home_team_ch"],
            away_team_ch=row["away_team_ch"],
            kickoff=datetime.fromisoformat(row["kickoff"]).astimezone(self.tz),
            pick_side=row["pick_side"],
            pick_team=row["pick_team"],
            pick_line=float(row["pick_line"]),
            avg_bookmaker_odds=float(row["avg_bookmaker_odds"]),
            quant_score=int(row["quant_score"]),
            ai_confidence=int(row["ai_confidence"]),
            summary=row["summary"],
            reasons_json=row["reasons_json"],
            risks_json=row["risks_json"],
            created_at=datetime.fromisoformat(row["created_at"]).astimezone(self.tz),
            user_action=row["user_action"],
            status=row["status"],
            home_goals=row["home_goals"],
            away_goals=row["away_goals"],
            profit_units=row["profit_units"],
        )
