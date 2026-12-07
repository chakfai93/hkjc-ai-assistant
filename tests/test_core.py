"""Unit tests for core filtering, matching, quant scoring, Asian Handicap settlement, and DB."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from src.ai_analyzer import _extract_json
from src.config import Settings
from src.db import Database
from src.models import BookmakerAHQuote, HKJCMatch, OddsSnapshot, RecommendationRecord
from src.quant_filter import evaluate_quant_signal
from src.settlement import settle_asian_handicap
from src.team_matcher import is_eligible_match, match_hkjc_to_fixtures, team_similarity

HKT = ZoneInfo("Asia/Hong_Kong")


def test_eligibility_rules_big5_vs_daytime() -> None:
    settings = Settings()

    # Big 5 at 03:00 HKT -> eligible (all hours)
    big5_late = datetime(2026, 12, 8, 3, 0, tzinfo=HKT)
    assert is_eligible_match(big5_late, is_big5=True, league_name="Premier League", settings=settings)

    # Non-Big 5 at 03:00 HKT -> excluded (outside 07:00-23:59)
    other_late = datetime(2026, 12, 8, 3, 0, tzinfo=HKT)
    assert not is_eligible_match(other_late, is_big5=False, league_name="Primeira Liga", settings=settings)

    # Non-Big 5 at 16:00 HKT (A-League) -> eligible
    daytime_aleague = datetime(2026, 12, 8, 16, 0, tzinfo=HKT)
    assert is_eligible_match(daytime_aleague, is_big5=False, league_name="A-League", settings=settings)

    # Cup match at 18:00 HKT -> excluded by default
    daytime_cup = datetime(2026, 12, 8, 18, 0, tzinfo=HKT)
    assert not is_eligible_match(daytime_cup, is_big5=False, league_name="Emperor Cup", settings=settings)


def test_team_matching_and_hkjc_alignment() -> None:
    settings = Settings()
    assert team_similarity("Man Utd", "Manchester United") >= 0.9
    assert team_similarity("PSG", "Paris Saint Germain") >= 0.9

    hkjc_matches = [
        HKJCMatch(
            hkjc_id="101",
            front_end_id="FB1001",
            tournament_ch="英超",
            tournament_en="English Premier League",
            home_ch="曼聯",
            home_en="Man Utd",
            away_ch="阿仙奴",
            away_en="Arsenal",
            kickoff=datetime(2026, 12, 8, 3, 30, tzinfo=HKT),
        ),
        HKJCMatch(
            hkjc_id="102",
            front_end_id="FB1002",
            tournament_ch="葡超",
            tournament_en="Primeira Liga",
            home_ch="賓菲加",
            home_en="Benfica",
            away_ch="波圖",
            away_en="Porto",
            kickoff=datetime(2026, 12, 8, 4, 0, tzinfo=HKT),
        ),
    ]

    api_fixtures = [
        {
            "fixture": {"id": 5001, "date": "2026-12-08T03:30:00+08:00"},
            "league": {"id": 39, "name": "Premier League", "season": 2026},
            "teams": {"home": {"name": "Manchester United"}, "away": {"name": "Arsenal"}},
        },
        {
            "fixture": {"id": 5002, "date": "2026-12-08T04:00:00+08:00"},
            "league": {"id": 94, "name": "Primeira Liga", "season": 2026},
            "teams": {"home": {"name": "Benfica"}, "away": {"name": "FC Porto"}},
        },
    ]

    tracked = match_hkjc_to_fixtures(hkjc_matches, api_fixtures, settings)
    # Only Big 5 late match passes; non-Big 5 04:00 match is filtered out
    assert len(tracked) == 1
    assert tracked[0].fixture_id == 5001
    assert tracked[0].is_big5 is True
    assert tracked[0].home_team_ch == "曼聯"


def test_quant_filter_passes_low_water_steam_and_rejects_drift() -> None:
    settings = Settings()
    now = datetime(2026, 12, 8, 19, 45, tzinfo=HKT)

    # Strong low-water home consensus with odds drop -> PASS
    t50 = OddsSnapshot(
        1,
        "T50",
        now,
        [
            BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.82, 2.08),
            BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.80, 2.05),
            BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.81, 2.06),
        ],
    )
    t15 = OddsSnapshot(
        1,
        "T15",
        now,
        [
            BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.72, 2.20),
            BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.73, 2.16),
            BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.74, 2.15),
        ],
    )
    sig = evaluate_quant_signal(t15, t50, settings)
    assert sig.passed is True
    assert sig.recommended_side == "HOME"
    assert sig.recommended_line == -0.75
    assert sig.score >= 80

    # Significant late drift UP (+0.10) -> REJECT
    t15_drift = OddsSnapshot(
        1,
        "T15",
        now,
        [
            BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.92, 1.96),
            BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.91, 1.95),
            BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.93, 1.94),
        ],
    )
    sig_drift = evaluate_quant_signal(t15_drift, t50, settings)
    assert sig_drift.passed is False


def test_asian_handicap_settlement_quarter_lines() -> None:
    # Home -0.75 @ 1.80
    assert settle_asian_handicap("HOME", -0.75, 1.80, 2, 0) == ("WIN", 0.8)
    assert settle_asian_handicap("HOME", -0.75, 1.80, 1, 0) == ("HALF_WIN", 0.4)
    assert settle_asian_handicap("HOME", -0.75, 1.80, 1, 1) == ("LOSS", -1.0)

    # Away +0.25 @ 1.76
    assert settle_asian_handicap("AWAY", 0.25, 1.76, 1, 1) == ("HALF_WIN", 0.38)
    assert settle_asian_handicap("AWAY", 0.25, 1.76, 0, 1) == ("WIN", 0.76)
    assert settle_asian_handicap("AWAY", 0.25, 1.76, 1, 0) == ("LOSS", -1.0)

    # Home -0.25 @ 1.70, draw 0-0 -> HALF_LOSS
    assert settle_asian_handicap("HOME", -0.25, 1.70, 0, 0) == ("HALF_LOSS", -0.5)

    # Home -1.0 @ 1.75, win 1-0 -> PUSH
    assert settle_asian_handicap("HOME", -1.0, 1.75, 1, 0) == ("PUSH", 0.0)


def test_db_recommendation_and_stats(tmp_path) -> None:
    db = Database(str(tmp_path / "test.db"), HKT)
    now = datetime(2026, 12, 7, 18, 0, tzinfo=HKT)
    rec_id = db.save_recommendation(
        RecommendationRecord(
            id=None,
            fixture_id=12345,
            hkjc_front_end_id="FB999",
            league_name="英超",
            home_team="Arsenal",
            away_team="Everton",
            home_team_ch="阿仙奴",
            away_team_ch="愛華頓",
            kickoff=now,
            pick_side="HOME",
            pick_team="阿仙奴",
            pick_line=-0.75,
            avg_bookmaker_odds=1.74,
            quant_score=85,
            ai_confidence=86,
            summary="主隊低水強勢",
            reasons_json="[]",
            risks_json="[]",
            created_at=now,
        )
    )
    db.update_user_action(rec_id, "BET")
    db.settle_recommendation(rec_id, "WIN", 2, 0, 0.74)

    stats = db.get_stats(days=7)
    assert stats["settled"] == 1
    assert stats["hit_rate_pct"] == 100.0
    assert stats["total_profit_units"] == 0.74
    assert stats["user_bet_count"] == 1


def test_ai_json_extraction_handles_fences_and_extra_text() -> None:
    raw = 'Here is the analysis:\n```json\n{"approved": true, "confidence_score": 86}\n```'
    parsed = _extract_json(raw)
    assert parsed["approved"] is True
    assert parsed["confidence_score"] == 86

