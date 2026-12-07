"""High-hit-rate quantitative filter based on major bookmaker Asian Handicap consensus."""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from .config import Settings
from .models import BookmakerAHQuote, OddsSnapshot, QuantSignal, Side


def format_line(line: float) -> str:
    if abs(line) < 1e-9:
        return "0"
    sign = "+" if line > 0 else ""
    if float(line).is_integer():
        return f"{sign}{int(line)}"
    return f"{sign}{line:g}"


def _group_by_line(quotes: list[BookmakerAHQuote]) -> dict[float, list[BookmakerAHQuote]]:
    grouped: dict[float, dict[int, BookmakerAHQuote]] = defaultdict(dict)
    for q in quotes:
        # Keep one quote per bookmaker per line
        grouped[q.home_line][q.bookmaker_id] = q
    return {line: list(bk_map.values()) for line, bk_map in grouped.items()}


def _pick_consensus_line(
    grouped: dict[float, list[BookmakerAHQuote]],
    settings: Settings,
) -> tuple[Optional[float], list[BookmakerAHQuote]]:
    candidates: list[tuple[float, list[BookmakerAHQuote], float, float]] = []
    for line, qs in grouped.items():
        if len(qs) < settings.min_bookmakers:
            continue
        if settings.exclude_level_ball and abs(line) < 1e-9:
            continue
        total_weight = sum(q.weight for q in qs)
        avg_home = sum(q.home_odds * q.weight for q in qs) / total_weight
        avg_away = sum(q.away_odds * q.weight for q in qs) / total_weight
        fav_odds = min(avg_home, avg_away)
        # Prefer lines with higher total bookmaker coverage, then lower favoured odds inside target band
        in_band = 1.0 if settings.min_pick_odds <= fav_odds <= settings.max_pick_odds else 0.0
        balance = abs(avg_home - avg_away)
        candidates.append((line, qs, total_weight + in_band * 2.0, balance))

    if not candidates:
        return None, []

    # Sort by weighted bookmaker support desc, then smaller odds imbalance (main market line)
    candidates.sort(key=lambda x: (-x[2], x[3]))
    best_line, best_quotes, _, _ = candidates[0]
    return best_line, best_quotes


def evaluate_quant_signal(
    current: OddsSnapshot,
    earlier: Optional[OddsSnapshot],
    settings: Settings,
) -> QuantSignal:
    """Evaluate major bookmaker Asian Handicap consensus for a high-hit-rate pick."""
    if not current.quotes:
        return QuantSignal(
            passed=False,
            score=0,
            recommended_side=None,
            recommended_line=0.0,
            consensus_home_line=0.0,
            avg_pick_odds=0.0,
            bookmaker_count=0,
            odds_spread=0.0,
            odds_drop=0.0,
            line_upgraded=False,
            reject_reason="外圍大莊暫無有效亞盤賠率數據",
        )

    grouped = _group_by_line(current.quotes)
    consensus_home_line, line_quotes = _pick_consensus_line(grouped, settings)
    if consensus_home_line is None or not line_quotes:
        return QuantSignal(
            passed=False,
            score=0,
            recommended_side=None,
            recommended_line=0.0,
            consensus_home_line=0.0,
            avg_pick_odds=0.0,
            bookmaker_count=len({q.bookmaker_id for q in current.quotes}),
            odds_spread=0.0,
            odds_drop=0.0,
            line_upgraded=False,
            reject_reason=f"有效大莊數不足（需至少 {settings.min_bookmakers} 間）或屬已排除的平手盤",
        )

    total_w = sum(q.weight for q in line_quotes)
    avg_home = sum(q.home_odds * q.weight for q in line_quotes) / total_w
    avg_away = sum(q.away_odds * q.weight for q in line_quotes) / total_w

    side: Side = "HOME" if avg_home <= avg_away else "AWAY"
    pick_line = consensus_home_line if side == "HOME" else round(-consensus_home_line, 2)
    if abs(pick_line) < 1e-9:
        pick_line = 0.0

    side_odds = [q.home_odds if side == "HOME" else q.away_odds for q in line_quotes]
    avg_pick_odds = avg_home if side == "HOME" else avg_away
    odds_spread = round(max(side_odds) - min(side_odds), 3)

    quotes_summary = [
        f"{q.bookmaker_name}: {format_line(pick_line)} @ "
        f"{(q.home_odds if side == 'HOME' else q.away_odds):.2f}"
        for q in sorted(line_quotes, key=lambda x: -x.weight)
    ]

    # Gate 1: Odds range (accept low water for high hit rate, reject high-variance high water)
    if avg_pick_odds > settings.max_pick_odds:
        return QuantSignal(
            passed=False,
            score=35,
            recommended_side=side,
            recommended_line=pick_line,
            consensus_home_line=consensus_home_line,
            avg_pick_odds=round(avg_pick_odds, 3),
            bookmaker_count=len(line_quotes),
            odds_spread=odds_spread,
            odds_drop=0.0,
            line_upgraded=False,
            quotes_summary=quotes_summary,
            reject_reason=f"外圍平均賠率 {avg_pick_odds:.2f} 高於門檻 {settings.max_pick_odds:.2f}，強勢度不足",
        )

    if avg_pick_odds < settings.min_pick_odds:
        return QuantSignal(
            passed=False,
            score=40,
            recommended_side=side,
            recommended_line=pick_line,
            consensus_home_line=consensus_home_line,
            avg_pick_odds=round(avg_pick_odds, 3),
            bookmaker_count=len(line_quotes),
            odds_spread=odds_spread,
            odds_drop=0.0,
            line_upgraded=False,
            quotes_summary=quotes_summary,
            reject_reason=f"外圍平均賠率 {avg_pick_odds:.2f} 低於最低設定 {settings.min_pick_odds:.2f}",
        )

    # Gate 2: Bookmaker consensus agreement
    if odds_spread > 0.18:
        return QuantSignal(
            passed=False,
            score=40,
            recommended_side=side,
            recommended_line=pick_line,
            consensus_home_line=consensus_home_line,
            avg_pick_odds=round(avg_pick_odds, 3),
            bookmaker_count=len(line_quotes),
            odds_spread=odds_spread,
            odds_drop=0.0,
            line_upgraded=False,
            quotes_summary=quotes_summary,
            reject_reason=f"各大莊家賠率分歧過大（價差 {odds_spread:.2f}）",
        )

    # Gate 3: Compare T-50m -> T-15m movement if earlier snapshot exists
    odds_drop = 0.0
    line_upgraded = False
    reasons: list[str] = []

    if earlier and earlier.quotes:
        prev_grouped = _group_by_line(earlier.quotes)
        prev_same_line = prev_grouped.get(consensus_home_line)
        prev_main_line, _ = _pick_consensus_line(prev_grouped, settings)

        if prev_main_line is not None and abs(prev_main_line - consensus_home_line) >= 0.25:
            # Home line becoming more negative favors HOME; becoming more positive favors AWAY
            if side == "HOME" and consensus_home_line < prev_main_line:
                line_upgraded = True
                reasons.append(
                    f"大莊臨場升盤支持主隊（主盤 {format_line(prev_main_line)} → {format_line(consensus_home_line)}）"
                )
            elif side == "AWAY" and consensus_home_line > prev_main_line:
                line_upgraded = True
                reasons.append(
                    f"大莊臨場調整盤口支持客隊（主盤 {format_line(prev_main_line)} → {format_line(consensus_home_line)}）"
                )
            else:
                return QuantSignal(
                    passed=False,
                    score=30,
                    recommended_side=side,
                    recommended_line=pick_line,
                    consensus_home_line=consensus_home_line,
                    avg_pick_odds=round(avg_pick_odds, 3),
                    bookmaker_count=len(line_quotes),
                    odds_spread=odds_spread,
                    odds_drop=0.0,
                    line_upgraded=False,
                    quotes_summary=quotes_summary,
                    reject_reason=(
                        f"臨場盤口逆向退盤（主盤 {format_line(prev_main_line)} → "
                        f"{format_line(consensus_home_line)}），自動排雷"
                    ),
                )

        if prev_same_line:
            prev_w = sum(q.weight for q in prev_same_line)
            prev_pick_odds = (
                sum((q.home_odds if side == "HOME" else q.away_odds) * q.weight for q in prev_same_line)
                / prev_w
            )
            odds_drop = round(prev_pick_odds - avg_pick_odds, 3)

            if odds_drop <= -0.07:
                return QuantSignal(
                    passed=False,
                    score=35,
                    recommended_side=side,
                    recommended_line=pick_line,
                    consensus_home_line=consensus_home_line,
                    avg_pick_odds=round(avg_pick_odds, 3),
                    bookmaker_count=len(line_quotes),
                    odds_spread=odds_spread,
                    odds_drop=odds_drop,
                    line_upgraded=line_upgraded,
                    quotes_summary=quotes_summary,
                    reject_reason=(
                        f"臨場大莊大幅升水（{prev_pick_odds:.2f} → {avg_pick_odds:.2f}），資金流向不利"
                    ),
                )

    # Compute high-hit-rate quant score (0-100)
    score = 52

    # Low-water strength (lower odds = higher market implied win probability)
    if avg_pick_odds <= 1.65:
        score += 22
        reasons.append(f"外圍大莊呈現強低水格局（均賠 {avg_pick_odds:.2f}）")
    elif avg_pick_odds <= 1.75:
        score += 17
        reasons.append(f"外圍大莊低水傾斜明顯（均賠 {avg_pick_odds:.2f}）")
    elif avg_pick_odds <= 1.82:
        score += 12
        reasons.append(f"外圍大莊偏好明確（均賠 {avg_pick_odds:.2f}）")
    else:
        score += 7
        reasons.append(f"外圍大莊溫和看好（均賠 {avg_pick_odds:.2f}）")

    # Bookmaker depth
    if len(line_quotes) >= 4:
        score += 10
        reasons.append(f"{len(line_quotes)} 間主流大莊盤口高度一致")
    elif len(line_quotes) == 3:
        score += 7
        reasons.append("3 間主流大莊達成共識")
    else:
        score += 4

    # Tight odds spread
    if odds_spread <= 0.06:
        score += 5
        reasons.append(f"各大莊價差極窄（±{odds_spread:.2f}），市場意見統一")

    # Late steam movement bonus
    if line_upgraded:
        score += 14
    elif odds_drop >= 0.05:
        score += 12
        reasons.append(f"臨場資金明顯湧入，大莊均賠下降 {odds_drop:.2f}")
    elif odds_drop >= 0.02:
        score += 7
        reasons.append(f"臨場溫和降水 {odds_drop:.2f}，走勢健康")
    elif odds_drop >= -0.01:
        score += 2

    score = max(0, min(100, score))
    passed = score >= settings.min_quant_score

    return QuantSignal(
        passed=passed,
        score=score,
        recommended_side=side,
        recommended_line=pick_line,
        consensus_home_line=consensus_home_line,
        avg_pick_odds=round(avg_pick_odds, 3),
        bookmaker_count=len(line_quotes),
        odds_spread=odds_spread,
        odds_drop=odds_drop,
        line_upgraded=line_upgraded,
        quotes_summary=quotes_summary,
        reasons=reasons,
        reject_reason="" if passed else f"量化綜合評分 {score} 未達門檻 {settings.min_quant_score}",
    )
