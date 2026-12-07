"""Zero-API-key end-to-end mock simulation to preview the full workflow and Telegram cards."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from .config import Settings
from .db import Database
from .models import (
    AIAnalysisResult,
    BookmakerAHQuote,
    LineupInfo,
    MatchFundamentals,
    OddsSnapshot,
    TrackedMatch,
)
from .quant_filter import evaluate_quant_signal
from .settlement import settle_asian_handicap, status_label_zh
from .telegram_bot import format_recommendation_card, format_stats_report


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


def run_mock_demo(settings: Settings) -> None:
    """Run a realistic 3-match simulation (Big 5 pass, Big 5 AI veto, Daytime A-League pass)."""
    now = datetime.now(settings.tz)
    db = Database(":memory:", settings.tz)

    scenarios = [
        {
            "label": "情境 1：英超（五大聯賽）— 外圍低水強勢 + 全主力首發 → 預期通過推送",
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
            "t50": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.82, 2.08),
                BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.80, 2.05),
                BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.83, 2.03),
                BookmakerAHQuote(2, "Marathonbet", 1.1, -0.75, 1.81, 2.07),
            ],
            "t15": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, -0.75, 1.72, 2.21),
                BookmakerAHQuote(8, "Bet365", 1.3, -0.75, 1.73, 2.15),
                BookmakerAHQuote(21, "Sbobet", 1.3, -0.75, 1.74, 2.14),
                BookmakerAHQuote(2, "Marathonbet", 1.1, -0.75, 1.75, 2.16),
            ],
            "fundamentals": MatchFundamentals(
                fixture_id=900001,
                home_lineup=LineupInfo("Arsenal", "4-3-3", ["Raya", "Saliba", "Gabriel", "Rice", "Odegaard", "Saka"]),
                away_lineup=LineupInfo("Newcastle", "4-3-3", ["Pope", "Trippier", "Burn", "Guimaraes", "Isak"]),
                home_injuries=[],
                away_injuries=["Botman (Knee)", "Schar (Suspended)"],
                home_rank=1,
                away_rank=8,
                home_points=42,
                away_points=26,
                home_form="WWWWW",
                away_form="WLDDL",
            ),
            "ai": AIAnalysisResult(
                approved=True,
                confidence_score=88,
                confidence_tier="HIGH",
                recommended_side="HOME",
                recommended_line="-0.75",
                summary="外圍大莊一致急跌水至低水，阿仙奴全主力出擊且客隊防線殘缺。",
                key_reasons=[
                    "Pinnacle 與 Bet365 等四間大莊臨場一致降水約 0.08–0.10，資金高度共識",
                    "主隊近 5 場全勝且正選完整，中前場核心悉數首發",
                    "客隊兩名主力中堅缺陣，近 3 場作客防守失球偏多",
                ],
                risk_warnings=["客隊反擊速度仍具威脅，需防範定位球意外失守"],
                raw_model="mock-gemini-2.5-flash",
            ),
            "ft_score": (2, 0),
        },
        {
            "label": "情境 2：西甲（五大聯賽）— 賠率通過初篩，但 AI 發現大幅輪換 → 一票否決排雷",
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
            "t50": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, -1.0, 1.80, 2.09),
                BookmakerAHQuote(8, "Bet365", 1.3, -1.0, 1.78, 2.07),
                BookmakerAHQuote(21, "Sbobet", 1.3, -1.0, 1.81, 2.05),
            ],
            "t15": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, -1.0, 1.77, 2.12),
                BookmakerAHQuote(8, "Bet365", 1.3, -1.0, 1.76, 2.10),
                BookmakerAHQuote(21, "Sbobet", 1.3, -1.0, 1.78, 2.08),
            ],
            "fundamentals": MatchFundamentals(
                fixture_id=900002,
                home_injuries=["Lewandowski (Rested)", "Pedri (Rested)", "Yamal (Bench)"],
                away_injuries=[],
                home_rank=2,
                away_rank=5,
                home_form="WWWDW",
                away_form="WWDWW",
            ),
            "ai": AIAnalysisResult(
                approved=False,
                confidence_score=48,
                confidence_tier="REJECT",
                recommended_side="HOME",
                recommended_line="-1",
                summary="主隊為歐聯大戰大幅輪換前場三叉戟，讓一球風險過高。",
                key_reasons=[],
                risk_warnings=["主隊進攻火力大減", "客隊近 5 場不敗且全主力出擊"],
                veto_reason="首發名單顯示主隊輪休三名進攻核心，且對手近況極佳，違反高命中率排雷原則。",
                raw_model="mock-gemini-2.5-flash",
            ),
            "ft_score": (1, 1),
        },
        {
            "label": "情境 3：澳職（日間賽事 16:00 HKT）— 客隊低水升盤 → 預期通過推送",
            "match": TrackedMatch(
                fixture_id=900003,
                league_id=188,
                league_name="澳職 (A-League)",
                season=2026,
                home_team="Perth Glory",
                away_team="Melbourne Victory",
                home_team_ch="珀斯光輝",
                away_team_ch="墨爾本勝利",
                kickoff=now.replace(hour=16, minute=0, second=0, microsecond=0),
                is_big5=False,
                hkjc_front_end_id="FB0812",
            ),
            "t50": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, 0.5, 2.12, 1.76),
                BookmakerAHQuote(8, "Bet365", 1.3, 0.5, 2.10, 1.75),
                BookmakerAHQuote(21, "Sbobet", 1.3, 0.5, 2.11, 1.77),
            ],
            "t15": [
                BookmakerAHQuote(4, "Pinnacle", 1.5, 0.75, 2.14, 1.74),
                BookmakerAHQuote(8, "Bet365", 1.3, 0.75, 2.12, 1.73),
                BookmakerAHQuote(21, "Sbobet", 1.3, 0.75, 2.13, 1.75),
            ],
            "fundamentals": MatchFundamentals(
                fixture_id=900003,
                home_rank=12,
                away_rank=2,
                home_form="LLLLD",
                away_form="WWWDW",
            ),
            "ai": AIAnalysisResult(
                approved=True,
                confidence_score=84,
                confidence_tier="HIGH",
                recommended_side="AWAY",
                recommended_line="-0.75",
                summary="大莊由客讓半球升至客讓半一仍維持低水，實力差距懸殊。",
                key_reasons=[
                    "三間大莊臨場一致升盤支持客隊，且客隊仍保持 1.74 低水",
                    "主隊聯賽墊底近 5 場僅 1 分，防守場均失球逾 2 球",
                    "客隊爭冠戰意十足且首發陣容齊整",
                ],
                risk_warnings=["作客長途飛行需防範上半場入局較慢"],
                raw_model="mock-gemini-2.5-flash",
            ),
            "ft_score": (0, 1),
        },
    ]

    print("=" * 68)
    print("🧪 HKJC 亞盤高命中 AI 助手 — 零金鑰全流程模擬測試")
    print("=" * 68)

    for sc in scenarios:
        print(f"\n▶ {sc['label']}")
        t50 = OddsSnapshot(sc["match"].fixture_id, "T50", now - timedelta(minutes=35), sc["t50"])
        t15 = OddsSnapshot(sc["match"].fixture_id, "T15", now, sc["t15"])
        quant = evaluate_quant_signal(t15, t50, settings)
        print(f"  [量化層] 通過={quant.passed} | 評分={quant.score}/100 | 均賠={quant.avg_pick_odds:.2f}")

        if not quant.passed:
            print(f"  [淘汰原因] {quant.reject_reason}")
            continue

        ai: AIAnalysisResult = sc["ai"]
        if not ai.approved:
            print(f"  [AI 否決] 信心={ai.confidence_score}/100 | 否決原因：{ai.veto_reason}")
            continue

        card = format_recommendation_card(sc["match"], quant, ai, minutes_to_kickoff=15)
        print("\n--- Telegram 推送卡片預覽 ---")
        print(_strip_html(card))
        print("----------------------------")

        # Simulate post-match settlement
        from .models import RecommendationRecord

        pick_team = sc["match"].home_team_ch if ai.recommended_side == "HOME" else sc["match"].away_team_ch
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
                pick_team=pick_team,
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

    print("\n" + "=" * 68)
    print(_strip_html(format_stats_report(db.get_stats(days=7), db.get_stats(days=None), "📊 模擬覆盤統計")))
    print("=" * 68)
