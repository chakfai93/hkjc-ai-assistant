"""Zero-API-key end-to-end mock simulation (v2: 3-stage AH + William Hill + Skipped Brief)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from .config import Settings
from .db import Database
from .models import (
    AIAnalysisResult,
    Bookmaker1X2Quote,
    BookmakerAHQuote,
    BookmakerOUQuote,
    LineupInfo,
    MatchFundamentals,
    OddsSnapshot,
    RecommendationRecord,
    TrackedMatch,
)
from .quant_filter import evaluate_quant_signal
from .settlement import settle_asian_handicap, status_label_zh
from .telegram_bot import format_recommendation_card, format_skipped_brief, format_stats_report


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


def run_mock_demo(settings: Settings) -> None:
    """Run a realistic v2 simulation showcasing Approved Pick Card + Skipped Brief."""
    now = datetime.now(settings.tz)
    db = Database(":memory:", settings.tz)

    scenarios = [
        {
            "label": "情境 1：英超（五大聯賽）— 威廉降勝抬平 + 亞盤三段降水 + 全主力 → 通過推送",
            "match": TrackedMatch(
                fixture_id=900001,
                league_id=39,
                league_name="英超 (Premier League)",
                season=2026,
                home_team="Arsenal",
                away_team="Newcastle",
                home_team_ch="阿仙奴",
                away_team_ch="紐卡素",
                kickoff=now + timedelta(minutes=15),
                is_big5=True,
                hkjc_front_end_id="FB1023",
            ),
            "early": OddsSnapshot(
                900001,
                "EARLY",
                now - timedelta(hours=8),
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.88, 2.02),
                    BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.86, 2.00),
                ],
                euro_quotes=[
                    Bookmaker1X2Quote(7, "William Hill", 1.75, 3.60, 4.60),
                    Bookmaker1X2Quote(4, "Pinnacle", 1.76, 3.70, 4.70),
                ],
                ou_quotes=[BookmakerOUQuote(8, "Bet365", 2.75, 1.90, 1.94)],
            ),
            "t50": OddsSnapshot(
                900001,
                "T50",
                now - timedelta(minutes=35),
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.80, 2.10),
                    BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.79, 2.07),
                    BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.81, 2.05),
                ],
                euro_quotes=[
                    Bookmaker1X2Quote(7, "William Hill", 1.67, 3.75, 5.00),
                    Bookmaker1X2Quote(4, "Pinnacle", 1.69, 3.80, 5.10),
                ],
                ou_quotes=[BookmakerOUQuote(8, "Bet365", 2.75, 1.86, 1.98)],
            ),
            "t15": OddsSnapshot(
                900001,
                "T15",
                now,
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.72, 2.21),
                    BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.73, 2.15),
                    BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.74, 2.14),
                ],
                euro_quotes=[
                    Bookmaker1X2Quote(7, "William Hill", 1.62, 3.85, 5.25),
                    Bookmaker1X2Quote(4, "Pinnacle", 1.64, 3.92, 5.35),
                ],
                ou_quotes=[BookmakerOUQuote(8, "Bet365", 2.75, 1.85, 1.99)],
            ),
            "ai": AIAnalysisResult(
                approved=True,
                confidence_score=89,
                confidence_tier="HIGH",
                recommended_side="HOME",
                recommended_line="-0.75",
                summary="威廉希爾持續降主勝抬平負，亞盤三段降水形成歐亞共振。",
                fundamentals_note="阿仙奴主場 7 戰 6 勝場均入 2.4 球且全主力出擊；紐卡素兩名主力中堅缺陣，近 3 次交鋒全負。",
                odds_intent_note="威廉主勝由 1.75 連降至 1.62 同時抬高和賠至 3.85，排除平局顧慮，屬真實資金看好而非誘盤。",
                key_reasons=[
                    "歐亞共振：威廉降主勝 -0.13 配合亞盤三段急降至 1.73 低水",
                    "主場攻防統治力極強，且正選陣容齊整無輪換",
                    "客隊防線殘缺，歷史交鋒明顯處於下風",
                ],
                risk_warnings=["防範客隊早段反擊偷襲"],
                raw_model="mock-v2",
            ),
            "ft_score": (2, 0),
        },
        {
            "label": "情境 2：西甲（五大聯賽）— 歐賠暗降和局 + 主隊輪換 → 推送「略過場次簡報」",
            "match": TrackedMatch(
                fixture_id=900002,
                league_id=140,
                league_name="西甲 (La Liga)",
                season=2026,
                home_team="Barcelona",
                away_team="Villarreal",
                home_team_ch="巴塞隆拿",
                away_team_ch="維拉利爾",
                kickoff=now + timedelta(minutes=15),
                is_big5=True,
                hkjc_front_end_id="FB1048",
            ),
            "early": OddsSnapshot(
                900002,
                "EARLY",
                now - timedelta(hours=8),
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -1.0, 1.84, 2.05),
                    BookmakerAHQuote(8, "Bet365", 1.3, -1.0, 1.82, 2.04),
                ],
                euro_quotes=[Bookmaker1X2Quote(7, "William Hill", 1.50, 4.33, 5.80)],
            ),
            "t50": OddsSnapshot(
                900002,
                "T50",
                now - timedelta(minutes=35),
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -1.0, 1.88, 2.01),
                    BookmakerAHQuote(8, "Bet365", 1.3, -1.0, 1.87, 1.99),
                ],
                euro_quotes=[Bookmaker1X2Quote(7, "William Hill", 1.57, 4.00, 5.25)],
            ),
            "t15": OddsSnapshot(
                900002,
                "T15",
                now,
                quotes=[
                    BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.78, 2.10),
                    BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.77, 2.08),
                ],
                euro_quotes=[Bookmaker1X2Quote(7, "William Hill", 1.62, 3.80, 4.80)],
            ),
            "ai": AIAnalysisResult(
                approved=False,
                confidence_score=54,
                confidence_tier="REJECT",
                recommended_side="HOME",
                recommended_line="-0.75",
                summary="主隊歐聯前大幅輪換且威廉連升主勝壓低和賠，爆冷風險偏高。",
                fundamentals_note="巴塞輪休三名攻擊核心，維拉利爾近 5 場不敗且客場入球效率極高。",
                odds_intent_note="威廉主勝由 1.50 抬升至 1.62、和賠急壓至 3.80，亞盤由讓一球退至半一，明顯在防平局與主隊失分。",
                key_reasons=[],
                risk_warnings=["主隊輪換攻力大減", "歐亞同步退盤防冷"],
                veto_reason="首發大幅輪換＋威廉抬勝壓平＋亞盤退盤，三項紅旗同時出現，堅決略過。",
                raw_model="mock-v2",
            ),
            "ft_score": (1, 1),
        },
    ]

    print("=" * 68)
    print("🧪 HKJC 亞盤深度解盤 AI 助手 (v2) — 零金鑰全流程模擬測試")
    print("=" * 68)

    for sc in scenarios:
        print(f"\n▶ {sc['label']}")
        quant = evaluate_quant_signal(sc["t15"], sc["t50"], settings, early=sc["early"])
        ai: AIAnalysisResult = sc["ai"]

        if ai.approved:
            card = format_recommendation_card(sc["match"], quant, ai, minutes_to_kickoff=15)
            print("\n--- Telegram 推薦卡片預覽 ---")
            print(_strip_html(card))
            print("----------------------------")

            rec_id = db.save_recommendation(
                RecommendationRecord(
                    id=None,
                    fixture_id=sc["match"].fixture_id,
                    hkjc_front_end_id=sc["match"].hkjc_front_end_id,
                    league_name=sc["match"].league_name,
                    home_team=sc["match"].home_team,
                    away_team=sc["match"].away_team,
                    home_team_ch=sc["match"].home_team_ch,
                    away_team_ch=sc["match"].away_team_ch,
                    kickoff=sc["match"].kickoff,
                    pick_side=ai.recommended_side,
                    pick_team=sc["match"].home_team_ch,
                    pick_line=quant.recommended_line,
                    avg_bookmaker_odds=quant.avg_pick_odds,
                    quant_score=quant.score,
                    ai_confidence=ai.confidence_score,
                    summary=ai.summary,
                    reasons_json=json.dumps(ai.key_reasons, ensure_ascii=False),
                    risks_json=json.dumps(ai.risk_warnings, ensure_ascii=False),
                    created_at=now,
                    user_action="BET",
                )
            )
            hg, ag = sc["ft_score"]
            outcome, profit = settle_asian_handicap(
                ai.recommended_side, quant.recommended_line, quant.avg_pick_odds, hg, ag
            )
            db.settle_recommendation(rec_id, outcome, hg, ag, profit)
            print(f"  [模擬賽果結算] 全場 {hg}-{ag} -> {status_label_zh(outcome)} ({profit:+.2f}u)")
        else:
            brief = format_skipped_brief(sc["match"], quant, ai, minutes_to_kickoff=15)
            print("\n--- Telegram 略過場次簡報預覽 ---")
            print(_strip_html(brief))
            print("--------------------------------")

    print("\n" + "=" * 68)
    print(_strip_html(format_stats_report(db.get_stats(days=7), db.get_stats(days=None), "📊 模擬覆盤統計")))
    print("=" * 68)
