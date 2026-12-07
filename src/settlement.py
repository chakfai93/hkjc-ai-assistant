"""Exact Asian Handicap settlement logic supporting whole, half, and quarter lines."""

from __future__ import annotations

from .models import SettlementStatus, Side


def settle_asian_handicap(
    pick_side: Side,
    pick_line: float,
    odds: float,
    home_goals: int,
    away_goals: int,
) -> tuple[SettlementStatus, float]:
    """Calculate exact Asian Handicap outcome and profit in stake units (1 unit stake).

    Examples (pick_line from the picked team's perspective):
      - Pick HOME -0.75, score 1-0 -> diff = +0.25 -> HALF_WIN, +0.5 * (odds - 1)
      - Pick HOME -0.75, score 2-0 -> diff = +1.25 -> WIN, +1.0 * (odds - 1)
      - Pick AWAY +0.25, score 1-1 -> diff = +0.25 -> HALF_WIN, +0.5 * (odds - 1)
      - Pick HOME -0.25, score 0-0 -> diff = -0.25 -> HALF_LOSS, -0.5
      - Pick HOME -1.0,  score 1-0 -> diff =  0.00 -> PUSH, 0.0
    """
    if pick_side == "HOME":
        goal_diff = home_goals - away_goals
    else:
        goal_diff = away_goals - home_goals

    adjusted = round(goal_diff + pick_line, 4)

    if adjusted > 0.25 + 1e-6:
        return "WIN", round(odds - 1.0, 3)
    if abs(adjusted - 0.25) <= 1e-6:
        return "HALF_WIN", round(0.5 * (odds - 1.0), 3)
    if abs(adjusted) <= 1e-6:
        return "PUSH", 0.0
    if abs(adjusted + 0.25) <= 1e-6:
        return "HALF_LOSS", -0.5
    return "LOSS", -1.0


def status_label_zh(status: SettlementStatus) -> str:
    return {
        "WIN": "✅ 贏全",
        "HALF_WIN": "✅ 贏半",
        "PUSH": "➖ 走盤",
        "HALF_LOSS": "❌ 輸半",
        "LOSS": "❌ 輸全",
        "VOID": "⚪ 取消",
        "PENDING": "⏳ 待結算",
    }.get(status, status)
