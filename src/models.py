"""Core data models for the HKJC Asian Handicap AI Assistant (v2 Deep Analysis)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Optional


Side = Literal["HOME", "AWAY"]
SettlementStatus = Literal["PENDING", "WIN", "HALF_WIN", "PUSH", "HALF_LOSS", "LOSS", "VOID"]
SnapshotStage = Literal["EARLY", "T50", "T15"]


@dataclass
class HKJCMatch:
    hkjc_id: str
    front_end_id: str
    tournament_ch: str
    tournament_en: str
    home_ch: str
    home_en: str
    away_ch: str
    away_en: str
    kickoff: datetime  # timezone-aware (Asia/Hong_Kong)
    has_hdc: bool = True
    hkjc_hdc_line: Optional[str] = None


@dataclass
class TrackedMatch:
    """Unified match record linking HKJC HDC eligibility to API-Football fixture."""

    fixture_id: int
    league_id: int
    league_name: str
    season: int
    home_team: str
    away_team: str
    home_team_ch: str
    away_team_ch: str
    kickoff: datetime  # timezone-aware (Asia/Hong_Kong)
    is_big5: bool
    hkjc_front_end_id: str = ""
    hkjc_match_id: str = ""
    hkjc_hdc_line: str = ""
    hkjc_verified: bool = True


@dataclass
class BookmakerAHQuote:
    bookmaker_id: int
    bookmaker_name: str
    weight: float
    home_line: float  # e.g., -0.75 means home gives 0.75 goals
    home_odds: float
    away_odds: float


@dataclass
class Bookmaker1X2Quote:
    bookmaker_id: int
    bookmaker_name: str
    home_odds: float
    draw_odds: float
    away_odds: float


@dataclass
class BookmakerOUQuote:
    bookmaker_id: int
    bookmaker_name: str
    line: float  # e.g., 2.5 or 2.75
    over_odds: float
    under_odds: float


@dataclass
class OddsSnapshot:
    fixture_id: int
    stage: SnapshotStage
    captured_at: datetime
    quotes: list[BookmakerAHQuote] = field(default_factory=list)
    euro_quotes: list[Bookmaker1X2Quote] = field(default_factory=list)
    ou_quotes: list[BookmakerOUQuote] = field(default_factory=list)


@dataclass
class LineupInfo:
    team_name: str
    formation: str
    starters: list[str] = field(default_factory=list)


@dataclass
class MatchFundamentals:
    fixture_id: int
    home_lineup: Optional[LineupInfo] = None
    away_lineup: Optional[LineupInfo] = None
    home_injuries: list[str] = field(default_factory=list)
    away_injuries: list[str] = field(default_factory=list)
    home_rank: Optional[int] = None
    away_rank: Optional[int] = None
    home_points: Optional[int] = None
    away_points: Optional[int] = None
    home_form: str = ""
    away_form: str = ""
    home_goals_diff: Optional[int] = None
    away_goals_diff: Optional[int] = None
    # v2 deep fundamentals from /predictions
    home_home_record: str = ""
    away_away_record: str = ""
    home_last5_summary: str = ""
    away_last5_summary: str = ""
    comparison_summary: str = ""
    prediction_advice: str = ""
    prediction_percents: str = ""
    h2h_records: list[str] = field(default_factory=list)


@dataclass
class QuantSignal:
    passed: bool
    score: int  # 0-100
    recommended_side: Optional[Side]
    recommended_line: float  # from the picked team's perspective, e.g. -0.75 or +0.25
    consensus_home_line: float
    avg_pick_odds: float
    bookmaker_count: int
    odds_spread: float
    odds_drop: float  # positive means odds shortened (good for our pick)
    line_upgraded: bool
    quotes_summary: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    reject_reason: str = ""
    # v2 rich market trajectory & Euro-Asian comparison fields
    ah_trajectory: str = ""
    william_hill_trajectory: str = ""
    euro_consensus_trajectory: str = ""
    euro_asian_comparison: str = ""
    ou_summary: str = ""
    has_valid_odds: bool = True


@dataclass
class AIAnalysisResult:
    approved: bool
    confidence_score: int  # 0-100
    confidence_tier: Literal["HIGH", "MEDIUM", "REJECT"]
    recommended_side: Side
    recommended_line: str
    summary: str
    fundamentals_note: str = ""
    odds_intent_note: str = ""
    match_script_note: str = ""
    key_reasons: list[str] = field(default_factory=list)
    risk_warnings: list[str] = field(default_factory=list)
    veto_reason: str = ""
    raw_model: str = ""


@dataclass
class RecommendationRecord:
    id: Optional[int]
    fixture_id: int
    hkjc_front_end_id: str
    league_name: str
    home_team: str
    away_team: str
    home_team_ch: str
    away_team_ch: str
    kickoff: datetime
    pick_side: Side
    pick_team: str
    pick_line: float
    avg_bookmaker_odds: float
    quant_score: int
    ai_confidence: int
    summary: str
    reasons_json: str
    risks_json: str
    created_at: datetime
    user_action: str = "NONE"  # NONE / BET / SKIP
    status: SettlementStatus = "PENDING"
    home_goals: Optional[int] = None
    away_goals: Optional[int] = None
    profit_units: Optional[float] = None
