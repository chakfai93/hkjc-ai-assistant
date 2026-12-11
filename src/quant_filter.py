"""v2.1 Market Analysis & Quant Engine: balanced main AH line, HKJC anchor, William Hill 1X2 & unambiguous labels."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Optional

from .config import Settings
from .models import Bookmaker1X2Quote, BookmakerAHQuote, OddsSnapshot, QuantSignal, Side

WILLIAM_HILL_ID = 7


def format_line(line: float) -> str:
    if abs(line) < 1e-9:
        return "0"
    sign = "+" if line > 0 else ""
    if float(line).is_integer():
        return f"{sign}{int(line)}"
    return f"{sign}{line:g}"


def format_home_line_zh(home_line: float) -> str:
    """Unambiguous short label for a home-perspective Asian Handicap line."""
    if abs(home_line) < 1e-9:
        return "平手0"
    if home_line < 0:
        return f"主讓{format_line(home_line)}"
    return f"主受讓{format_line(home_line)}(客讓{format_line(-home_line)})"


def describe_handicap_zh(home_ch: str, away_ch: str, home_line: float) -> str:
    """Zero-ambiguity Chinese explanation of favourite (讓球方/上盤) vs underdog (受讓方/下盤)."""
    if abs(home_line) < 1e-9:
        return f"平手盤 0 球（{home_ch} 與 {away_ch} 互不讓球）"
    if home_line < 0:
        return (
            f"主隊 {home_ch} 讓 {format_line(home_line)} 球〔上盤／讓球方〕｜"
            f"客隊 {away_ch} 受讓 {format_line(-home_line)} 球〔下盤／受讓方〕"
        )
    return (
        f"客隊 {away_ch} 讓 {format_line(-home_line)} 球〔上盤／讓球方〕｜"
        f"主隊 {home_ch} 受讓 {format_line(home_line)} 球〔下盤／受讓方〕"
    )


def format_pick_zh(side: Side, team_ch: str, pick_line: float) -> str:
    side_label = "主隊" if side == "HOME" else "客隊"
    if abs(pick_line) < 1e-9:
        return f"{side_label} {team_ch} 平手盤 0 球"
    if pick_line < 0:
        return f"{side_label} {team_ch} 讓 {format_line(pick_line)} 球〔上盤〕"
    return f"{side_label} {team_ch} 受讓 {format_line(pick_line)} 球〔下盤〕"


def parse_hkjc_hdc_condition(condition: str) -> Optional[float]:
    """Parse HKJC HDC home condition string (e.g. '-1/-1.5', '+0.5/+1', '0/-0.5', '-1.5') to float."""
    if not condition:
        return None
    cleaned = condition.strip().replace("[", "").replace("]", "")
    parts = re.findall(r"[+-]?\d+(?:\.\d+)?", cleaned)
    if not parts:
        return None
    try:
        nums = [float(p) for p in parts[:2]]
    except ValueError:
        return None
    if len(nums) == 1:
        val = nums[0]
    else:
        val = (nums[0] + nums[1]) / 2.0
    val = round(val, 2)
    return 0.0 if abs(val) < 1e-9 else val


def _group_by_line(quotes: list[BookmakerAHQuote]) -> dict[float, list[BookmakerAHQuote]]:
    grouped: dict[float, dict[int, BookmakerAHQuote]] = defaultdict(dict)
    for q in quotes:
        # Mathematical sanity filter: reject any corrupted pair whose overround is outside [0.98, 1.16]
        if q.home_odds <= 1.01 or q.away_odds <= 1.01:
            continue
        overround = (1.0 / q.home_odds) + (1.0 / q.away_odds)
        if not (0.98 <= overround <= 1.16):
            continue
        grouped[q.home_line][q.bookmaker_id] = q
    return {line: list(bk_map.values()) for line, bk_map in grouped.items()}


def _euro_fav_to_fair_ah(fav_odds: float) -> float:
    """Convert European 1X2 favourite decimal odds into standard fair Asian Handicap line."""
    if fav_odds <= 1.22:
        return -1.75
    if fav_odds <= 1.32:
        return -1.5
    if fav_odds <= 1.44:
        return -1.25
    if fav_odds <= 1.58:
        return -1.0
    if fav_odds <= 1.76:
        return -0.75
    if fav_odds <= 2.02:
        return -0.5
    if fav_odds <= 2.35:
        return -0.25
    return 0.0


def _avg_1x2(quotes: list[Bookmaker1X2Quote]) -> Optional[tuple[float, float, float]]:
    if not quotes:
        return None
    n = len(quotes)
    return (
        round(sum(q.home_odds for q in quotes) / n, 2),
        round(sum(q.draw_odds for q in quotes) / n, 2),
        round(sum(q.away_odds for q in quotes) / n, 2),
    )


def _find_william_hill(quotes: list[Bookmaker1X2Quote]) -> Optional[Bookmaker1X2Quote]:
    for q in quotes:
        if q.bookmaker_id == WILLIAM_HILL_ID or "william hill" in q.bookmaker_name.lower():
            return q
    return None


def _estimate_fair_home_line(euro_quotes: list[Bookmaker1X2Quote]) -> Optional[float]:
    if not euro_quotes:
        return None
    wh = _find_william_hill(euro_quotes)
    avg = _avg_1x2(euro_quotes)
    ref_h, _ref_d, ref_a = (wh.home_odds, wh.draw_odds, wh.away_odds) if wh else avg  # type: ignore[misc]
    if ref_h <= ref_a:
        return _euro_fav_to_fair_ah(ref_h)
    fair_away = _euro_fav_to_fair_ah(ref_a)
    val = round(-fair_away, 2)
    return 0.0 if abs(val) < 1e-9 else val


def _pick_consensus_line(
    grouped: dict[float, list[BookmakerAHQuote]],
    settings: Settings,
    allow_relaxed: bool = False,
    anchor_home_line: Optional[float] = None,
) -> tuple[Optional[float], list[BookmakerAHQuote]]:
    """Select the TRUE balanced main Asian Handicap line (never DNB / alternate side-lines like 0 @ 1.43/2.55)."""
    min_bk = 1 if allow_relaxed else settings.min_bookmakers
    candidates: list[tuple[float, list[BookmakerAHQuote], float, float]] = []

    for line, qs in grouped.items():
        if len(qs) < min_bk:
            continue
        if not allow_relaxed and settings.exclude_level_ball and abs(line) < 1e-9:
            continue

        total_weight = sum(q.weight for q in qs)
        avg_home = sum(q.home_odds * q.weight for q in qs) / total_weight
        avg_away = sum(q.away_odds * q.weight for q in qs) / total_weight
        balance = abs(avg_home - avg_away)

        # True main Asian Handicap lines are balanced around 1.80-2.10 on BOTH sides.
        # Heavily penalize lopsided side-lines (e.g. 1.43 / 2.55 -> balance = 1.12).
        is_balanced_main = 1.65 <= avg_home <= 2.40 and 1.65 <= avg_away <= 2.40 and balance <= 0.45
        rank_score = (20.0 if is_balanced_main else -25.0) - (balance * 18.0) + min(total_weight, 6.0) * 1.5

        # Anchor bonus if HKJC main HDC line or 1X2 fair line is available
        if anchor_home_line is not None:
            dist = abs(line - anchor_home_line)
            if dist <= 0.25:
                rank_score += 12.0
            elif dist <= 0.50:
                rank_score += 6.0
            elif dist >= 1.0:
                rank_score -= 12.0 * dist

        candidates.append((line, qs, rank_score, balance))

    if not candidates:
        return None, []

    candidates.sort(key=lambda x: (-x[2], x[3]))
    best_line, best_quotes, _, _ = candidates[0]
    return best_line, best_quotes


def _build_1x2_trajectory(
    snapshots: list[tuple[str, OddsSnapshot]],
    william_only: bool,
) -> str:
    points: list[tuple[str, float, float, float]] = []
    for label, snap in snapshots:
        if not snap.euro_quotes:
            continue
        if william_only:
            wh = _find_william_hill(snap.euro_quotes)
            if wh:
                points.append((label, wh.home_odds, wh.draw_odds, wh.away_odds))
        else:
            avg = _avg_1x2(snap.euro_quotes)
            if avg:
                points.append((label, avg[0], avg[1], avg[2]))

    if not points:
        return "暫無威廉希爾歐賠資料" if william_only else "暫無主流歐賠資料"

    prefix = "威廉希爾" if william_only else "主流歐賠均價"
    if len(points) == 1:
        lbl, h, d, a = points[0]
        return f"{prefix}({lbl})：主勝 {h:.2f}｜和 {d:.2f}｜客勝 {a:.2f}"

    first = points[0]
    last = points[-1]
    h_seq = "→".join(f"{p[1]:.2f}" for p in points)
    d_seq = "→".join(f"{p[2]:.2f}" for p in points)
    a_seq = "→".join(f"{p[3]:.2f}" for p in points)
    dh = last[1] - first[1]
    dd = last[2] - first[2]
    da = last[3] - first[3]
    stages = "→".join(p[0] for p in points)
    return (
        f"{prefix}({stages})：主勝 {h_seq} ({dh:+.2f})｜"
        f"和 {d_seq} ({dd:+.2f})｜客勝 {a_seq} ({da:+.2f})"
    )


def _build_ah_trajectory(
    snapshots: list[tuple[str, OddsSnapshot]],
    settings: Settings,
    anchor_home_line: Optional[float],
) -> str:
    parts: list[str] = []
    for label, snap in snapshots:
        if not snap.quotes:
            continue
        grp = _group_by_line(snap.quotes)
        snap_anchor = anchor_home_line if anchor_home_line is not None else _estimate_fair_home_line(snap.euro_quotes)
        ln, qs = _pick_consensus_line(grp, settings, allow_relaxed=True, anchor_home_line=snap_anchor)
        if ln is None or not qs:
            continue
        tw = sum(q.weight for q in qs)
        ah = sum(q.home_odds * q.weight for q in qs) / tw
        aa = sum(q.away_odds * q.weight for q in qs) / tw
        parts.append(f"{label}[{format_home_line_zh(ln)} 主{ah:.2f}/客{aa:.2f}]")
    return " → ".join(parts) if parts else "暫無亞盤軌跡"


def _build_euro_asian_comparison(
    current: OddsSnapshot,
    consensus_home_line: float,
) -> str:
    if not current.euro_quotes:
        return "暫無歐賠對照數據"
    wh = _find_william_hill(current.euro_quotes)
    avg = _avg_1x2(current.euro_quotes)
    ref_h, ref_d, ref_a = (wh.home_odds, wh.draw_odds, wh.away_odds) if wh else avg  # type: ignore[misc]
    ref_name = "威廉希爾" if wh else "歐賠均價"

    if ref_h <= ref_a:
        fair_home_line = _euro_fav_to_fair_ah(ref_h)
        diff = round(consensus_home_line - fair_home_line, 2)
        if diff <= -0.25:
            verdict = f"亞盤較歐賠開深 {abs(diff):g} 球（強勢阻上或造熱，需結合威廉變賠驗證）"
        elif diff >= 0.25:
            verdict = f"亞盤較歐賠開淺 {abs(diff):g} 球（警惕誘上或主隊基本面隱患）"
        else:
            verdict = "歐亞盤口吻合"
    else:
        fair_away_line = _euro_fav_to_fair_ah(ref_a)
        fair_home_line = round(-fair_away_line, 2)
        diff = round(consensus_home_line - fair_home_line, 2)
        if diff >= 0.25:
            verdict = f"客隊亞盤較歐賠開深 {abs(diff):g} 球（強勢支持客隊或造熱客隊）"
        elif diff <= -0.25:
            verdict = f"客隊亞盤較歐賠開淺 {abs(diff):g} 球（警惕誘客或主場抗衡力）"
        else:
            verdict = "歐亞盤口吻合"

    return (
        f"參考 {ref_name}(主{ref_h:.2f}/和{ref_d:.2f}/客{ref_a:.2f}) 折合理論盤口約「{format_home_line_zh(fair_home_line)}」，"
        f"外圍實際主盤「{format_home_line_zh(consensus_home_line)}」 → {verdict}"
    )


def _build_ou_summary(current: OddsSnapshot) -> str:
    if not current.ou_quotes:
        return "暫無大小球數據"
    by_line: dict[float, list] = defaultdict(list)
    for q in current.ou_quotes:
        by_line[q.line].append(q)
    best_ln, qs = sorted(by_line.items(), key=lambda x: -len(x[1]))[0]
    avg_o = sum(q.over_odds for q in qs) / len(qs)
    avg_u = sum(q.under_odds for q in qs) / len(qs)
    return f"大小球 {best_ln:g} 球：大 {avg_o:.2f} / 小 {avg_u:.2f}（{len(qs)} 間大莊）"


def evaluate_quant_signal(
    current: OddsSnapshot,
    earlier: Optional[OddsSnapshot],
    settings: Settings,
    early: Optional[OddsSnapshot] = None,
    hkjc_hdc_line: str = "",
) -> QuantSignal:
    """Evaluate 3-stage balanced Asian Handicap, William Hill 1X2 movement, Euro-Asian alignment & quant score."""
    hkjc_anchor = parse_hkjc_hdc_condition(hkjc_hdc_line)
    euro_anchor = _estimate_fair_home_line(current.euro_quotes)
    anchor_home_line = hkjc_anchor if hkjc_anchor is not None else euro_anchor

    ordered_snaps: list[tuple[str, OddsSnapshot]] = []
    if early is not None:
        ordered_snaps.append(("早盤", early))
    if earlier is not None:
        ordered_snaps.append(("中盤", earlier))
    ordered_snaps.append(("臨場", current))

    wh_traj = _build_1x2_trajectory(ordered_snaps, william_only=True)
    euro_traj = _build_1x2_trajectory(ordered_snaps, william_only=False)
    ah_traj = _build_ah_trajectory(ordered_snaps, settings, anchor_home_line)
    ou_sum = _build_ou_summary(current)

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
            ah_trajectory=ah_traj,
            william_hill_trajectory=wh_traj,
            euro_consensus_trajectory=euro_traj,
            ou_summary=ou_sum,
            has_valid_odds=False,
        )

    grouped = _group_by_line(current.quotes)
    consensus_home_line, line_quotes = _pick_consensus_line(
        grouped, settings, anchor_home_line=anchor_home_line
    )
    strict_blocked_reason = ""
    if consensus_home_line is None or not line_quotes:
        consensus_home_line, line_quotes = _pick_consensus_line(
            grouped, settings, allow_relaxed=True, anchor_home_line=anchor_home_line
        )
        strict_blocked_reason = f"有效大莊數不足（需至少 {settings.min_bookmakers} 間）或屬平手盤"

    if consensus_home_line is None or not line_quotes:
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
            reject_reason="無法解析有效亞盤主盤口",
            ah_trajectory=ah_traj,
            william_hill_trajectory=wh_traj,
            euro_consensus_trajectory=euro_traj,
            ou_summary=ou_sum,
            has_valid_odds=False,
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
        f"{q.bookmaker_name}: {format_home_line_zh(consensus_home_line)} (主{q.home_odds:.2f}/客{q.away_odds:.2f})"
        for q in sorted(line_quotes, key=lambda x: -x.weight)
    ]
    euro_asian = _build_euro_asian_comparison(current, consensus_home_line)

    baseline = earlier if (earlier and earlier.quotes) else (early if (early and early.quotes) else None)
    odds_drop = 0.0
    line_upgraded = False
    line_downgraded = False
    reasons: list[str] = []

    if baseline and baseline.quotes:
        prev_grouped = _group_by_line(baseline.quotes)
        prev_same_line = prev_grouped.get(consensus_home_line)
        prev_main_line, _ = _pick_consensus_line(
            prev_grouped, settings, allow_relaxed=True, anchor_home_line=anchor_home_line
        )

        if prev_main_line is not None and abs(prev_main_line - consensus_home_line) >= 0.25:
            if (side == "HOME" and consensus_home_line < prev_main_line) or (
                side == "AWAY" and consensus_home_line > prev_main_line
            ):
                line_upgraded = True
                reasons.append(
                    f"大莊升盤支持（{format_home_line_zh(prev_main_line)} → {format_home_line_zh(consensus_home_line)}）"
                )
            else:
                line_downgraded = True
                reasons.append(
                    f"⚠️ 盤口逆向退盤（{format_home_line_zh(prev_main_line)} → {format_home_line_zh(consensus_home_line)}）"
                )

        if prev_same_line:
            prev_w = sum(q.weight for q in prev_same_line)
            prev_pick_odds = (
                sum((q.home_odds if side == "HOME" else q.away_odds) * q.weight for q in prev_same_line)
                / prev_w
            )
            odds_drop = round(prev_pick_odds - avg_pick_odds, 3)

    score = 52
    if avg_pick_odds <= 1.65:
        score += 22
        reasons.append(f"外圍大莊呈現強低水格局（均賠 {avg_pick_odds:.2f}）")
    elif avg_pick_odds <= 1.75:
        score += 17
        reasons.append(f"外圍大莊低水傾斜明顯（均賠 {avg_pick_odds:.2f}）")
    elif avg_pick_odds <= 1.85:
        score += 12
        reasons.append(f"外圍大莊溫和看好（均賠 {avg_pick_odds:.2f}）")
    elif avg_pick_odds <= 1.95:
        score += 6
        reasons.append(f"外圍賠率居中（均賠 {avg_pick_odds:.2f}）")
    else:
        score -= 5

    if len(line_quotes) >= 4:
        score += 10
        reasons.append(f"{len(line_quotes)} 間主流大莊盤口一致")
    elif len(line_quotes) == 3:
        score += 7
    elif len(line_quotes) == 2:
        score += 4

    if odds_spread <= 0.06:
        score += 5
    elif odds_spread > 0.18:
        score -= 15
        reasons.append(f"⚠️ 各大莊家價差較大（{odds_spread:.2f}）")

    if line_upgraded:
        score += 14
    elif line_downgraded:
        score -= 22
    elif odds_drop >= 0.05:
        score += 12
        reasons.append(f"臨場資金明顯湧入，大莊均賠下降 {odds_drop:.2f}")
    elif odds_drop >= 0.02:
        score += 7
        reasons.append(f"臨場溫和降水 {odds_drop:.2f}")
    elif odds_drop <= -0.07:
        score -= 20
        reasons.append(f"⚠️ 臨場大莊大幅升水 {abs(odds_drop):.2f}")

    score = max(0, min(100, score))

    reject_reason = strict_blocked_reason
    if not reject_reason:
        if avg_pick_odds > settings.max_pick_odds:
            reject_reason = f"外圍平均賠率 {avg_pick_odds:.2f} 高於門檻 {settings.max_pick_odds:.2f}"
        elif avg_pick_odds < settings.min_pick_odds:
            reject_reason = f"外圍平均賠率 {avg_pick_odds:.2f} 低於最低設定 {settings.min_pick_odds:.2f}"
        elif odds_spread > 0.18:
            reject_reason = f"各大莊家賠率分歧過大（價差 {odds_spread:.2f}）"
        elif line_downgraded:
            reject_reason = "臨場盤口逆向退盤，資金流向不利"
        elif odds_drop <= -0.07:
            reject_reason = f"臨場大莊大幅升水 {abs(odds_drop):.2f}，資金流向不利"
        elif score < settings.min_quant_score:
            reject_reason = f"量化綜合評分 {score} 未達門檻 {settings.min_quant_score}"

    passed = reject_reason == ""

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
        reject_reason=reject_reason,
        ah_trajectory=ah_traj,
        william_hill_trajectory=wh_traj,
        euro_consensus_trajectory=euro_traj,
        euro_asian_comparison=euro_asian,
        ou_summary=ou_sum,
        has_valid_odds=True,
    )
