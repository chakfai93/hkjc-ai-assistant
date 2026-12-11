"""Telegram notification sender (v2: Deep Pick Card + Skipped Match Brief) & interactive command listener."""

from __future__ import annotations

import html
import logging
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from .config import Settings
from .db import Database
from .models import AIAnalysisResult, QuantSignal, RecommendationRecord, TrackedMatch
from .quant_filter import describe_handicap_zh, format_line, format_pick_zh
from .settlement import status_label_zh

logger = logging.getLogger(__name__)


def format_recommendation_card(
    match: TrackedMatch,
    quant: QuantSignal,
    ai: AIAnalysisResult,
    minutes_to_kickoff: int,
    pick_odds_override: Optional[float] = None,
) -> str:
    """Format a v2 deep-analysis HTML recommendation card for Telegram."""
    tier_badge = "🔥 高信心精選" if ai.confidence_tier == "HIGH" else "✅ 穩健精選"
    pick_team_ch = match.home_team_ch if ai.recommended_side == "HOME" else match.away_team_ch
    pick_team_en = match.home_team if ai.recommended_side == "HOME" else match.away_team
    pick_line_val = (
        quant.consensus_home_line if ai.recommended_side == "HOME" else round(-quant.consensus_home_line, 2)
    )
    if abs(pick_line_val) < 1e-9:
        pick_line_val = 0.0
    pick_zh = format_pick_zh(ai.recommended_side, pick_team_ch, pick_line_val)
    hkjc_tag = f" | 馬會編號：{html.escape(match.hkjc_front_end_id)}" if match.hkjc_front_end_id else ""
    hkjc_line_note = f"（馬會主盤：{html.escape(match.hkjc_hdc_line)}）" if match.hkjc_hdc_line else ""
    display_odds = pick_odds_override if pick_odds_override is not None else quant.avg_pick_odds

    reasons_lines = "\n".join(f"• {html.escape(r)}" for r in ai.key_reasons) or "• 基本面與盤口走勢高度一致"
    risks_lines = "\n".join(f"⚠️ {html.escape(r)}" for r in ai.risk_warnings) or "⚠️ 留意臨場突發傷情"
    wh_line = quant.william_hill_trajectory or quant.euro_consensus_trajectory or "暫無歐賠走勢"

    quotes_line = " / ".join(quant.quotes_summary[:4]) if quant.quotes_summary else "暫無多莊明細"
    sections = [
        f"<b>⚽ 亞盤深度建議｜{tier_badge}</b>",
        "━━━━━━━━━━━━━━━",
        f"<b>聯賽：</b>{html.escape(match.league_name)}{hkjc_tag}",
        f"<b>賽事：</b>{html.escape(match.home_team_ch)}（主） vs {html.escape(match.away_team_ch)}（客）",
        f"<b>開賽：</b>{match.kickoff.strftime('%m-%d %H:%M')}（約 {max(1, minutes_to_kickoff)} 分鐘後）",
        "",
        f"🎯 <b>建議方向：{html.escape(pick_zh)} ({html.escape(pick_team_en)})</b>{hkjc_line_note}",
        f"📊 <b>外圍參考均賠：</b>{display_odds:.2f} ｜ <b>AI 信心：</b>{ai.confidence_score}/100",
        f"📉 <b>多莊亞盤軌跡：</b><code>{html.escape(quant.ah_trajectory)}</code>",
        f"🏛️ <b>臨場多莊報價：</b><code>{html.escape(quotes_line)}</code>",
        f"🏦 <b>威廉希爾歐賠：</b><code>{html.escape(wh_line)}</code>",
        "",
        f"💡 <b>核心結論：</b>{html.escape(ai.summary)}",
    ]

    if ai.fundamentals_note:
        sections.append(f"\n📋 <b>【基本面與最新情報】</b>\n{html.escape(ai.fundamentals_note)}")
    if ai.odds_intent_note:
        sections.append(f"\n🔍 <b>【威廉歐賠與多莊亞盤解讀】</b>\n{html.escape(ai.odds_intent_note)}")
    if ai.match_script_note:
        sections.append(f"\n🎬 <b>【劇本與盤口風險推演】</b>\n{html.escape(ai.match_script_note)}")

    sections.extend(
        [
            "",
            f"<b>關鍵理據：</b>\n{reasons_lines}",
            "",
            f"<b>風險提示：</b>\n{risks_lines}",
            "━━━━━━━━━━━━━━━",
            "<i>（請於馬會 App 核對最新讓球盤口後自行決定落注）</i>",
        ]
    )
    return "\n".join(sections)


def format_skipped_brief(
    match: TrackedMatch,
    quant: QuantSignal,
    ai: AIAnalysisResult,
    minutes_to_kickoff: int,
) -> str:
    """Format a concise Telegram brief for matches analyzed and skipped by AI."""
    hkjc_tag = f" | {html.escape(match.hkjc_front_end_id)}" if match.hkjc_front_end_id else ""
    hkjc_line_note = f" ｜ 馬會主盤：{html.escape(match.hkjc_hdc_line)}" if match.hkjc_hdc_line else ""
    handicap_desc = describe_handicap_zh(match.home_team_ch, match.away_team_ch, quant.consensus_home_line)
    wh_line = quant.william_hill_trajectory or quant.euro_consensus_trajectory or "暫無歐賠資料"
    veto_txt = ai.veto_reason or ai.summary or "綜合勝算未達高命中門檻"

    quotes_line = " / ".join(quant.quotes_summary[:4]) if quant.quotes_summary else "暫無多莊明細"
    lines = [
        f"<b>⏭️ 略過場次深度簡報｜信心 {ai.confidence_score}/100（不建議落注）</b>",
        "━━━━━━━━━━━━━━━",
        f"<b>賽事：</b>{html.escape(match.home_team_ch)}（主） vs {html.escape(match.away_team_ch)}（客）（{html.escape(match.league_name)}{hkjc_tag}）",
        f"<b>開賽：</b>{match.kickoff.strftime('%m-%d %H:%M')}（約 {max(1, minutes_to_kickoff)} 分鐘後）{hkjc_line_note}",
        f"⚖️ <b>全場主盤關係：</b>{html.escape(handicap_desc)}",
        f"📉 <b>多莊亞盤軌跡：</b><code>{html.escape(quant.ah_trajectory)}</code>",
        f"🏛️ <b>臨場多莊報價：</b><code>{html.escape(quotes_line)}</code>",
        f"🏦 <b>威廉希爾歐賠：</b><code>{html.escape(wh_line)}</code>",
        f"\n🚫 <b>略過原因：</b>{html.escape(veto_txt)}",
    ]
    if ai.fundamentals_note:
        lines.append(f"\n📋 <b>【基本面與最新情報】</b>\n{html.escape(ai.fundamentals_note)}")
    if ai.odds_intent_note:
        lines.append(f"\n🔍 <b>【威廉歐賠與多莊亞盤解讀】</b>\n{html.escape(ai.odds_intent_note)}")
    if ai.match_script_note:
        lines.append(f"\n🎬 <b>【劇本與盤口風險推演】</b>\n{html.escape(ai.match_script_note)}")
    return "\n".join(lines)[:3950]


def format_stats_report(stats_7d: dict, stats_all: dict, title: str = "📊 命中率統計報告") -> str:
    def _block(label: str, s: dict) -> str:
        c = s["counts"]
        return (
            f"<b>【{label}】</b>\n"
            f"• 已結算場次：{s['settled']} 場（已標記落注：{s['user_bet_count']} 場）\n"
            f"• 戰績：{c['WIN']}贏全 / {c['HALF_WIN']}贏半 / {c['PUSH']}走盤 / "
            f"{c['HALF_LOSS']}輸半 / {c['LOSS']}輸全\n"
            f"• 淨命中率（扣走盤）：<b>{s['hit_rate_pct']:.1f}%</b>\n"
            f"• 不輸盤率（含走盤）：<b>{s['non_loss_rate_pct']:.1f}%</b>\n"
            f"• 參考單位盈虧（按外圍均賠）：<b>{s['total_profit_units']:+.2f}u</b>"
        )

    return f"<b>{html.escape(title)}</b>\n━━━━━━━━━━━━━━━\n{_block('近 7 日', stats_7d)}\n\n{_block('歷史累計', stats_all)}"


class TelegramNotifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._base_url = (
            f"https://api.telegram.org/bot{settings.telegram_bot_token}"
            if settings.telegram_bot_token
            else ""
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def send_message(self, text: str, reply_markup: Optional[dict] = None) -> bool:
        if not self.is_configured:
            logger.warning("Telegram 尚未設定 Token 或 Chat ID，改為於日誌輸出訊息：\n%s", text)
            return False

        payload: dict = {
            "chat_id": self.settings.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup

        import httpx

        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(f"{self._base_url}/sendMessage", json=payload)
                resp.raise_for_status()
            return True
        except Exception as exc:
            logger.error("發送 Telegram 訊息失敗：%s", exc)
            return False

    def send_recommendation(
        self,
        rec_id: int,
        match: TrackedMatch,
        quant: QuantSignal,
        ai: AIAnalysisResult,
        minutes_to_kickoff: int,
        pick_odds_override: Optional[float] = None,
    ) -> bool:
        text = format_recommendation_card(
            match, quant, ai, minutes_to_kickoff, pick_odds_override=pick_odds_override
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ 我已落注", "callback_data": f"act:BET:{rec_id}"},
                    {"text": "⏭️ 略過這場", "callback_data": f"act:SKIP:{rec_id}"},
                ]
            ]
        }
        return self.send_message(text, reply_markup=keyboard)

    def send_skipped_brief(
        self,
        match: TrackedMatch,
        quant: QuantSignal,
        ai: AIAnalysisResult,
        minutes_to_kickoff: int,
    ) -> bool:
        text = format_skipped_brief(match, quant, ai, minutes_to_kickoff)
        return self.send_message(text)

    def send_settlement(self, rec: RecommendationRecord) -> bool:
        badge = status_label_zh(rec.status)
        score_str = f"{rec.home_goals} - {rec.away_goals}" if rec.home_goals is not None else "取消"
        profit_str = f"{rec.profit_units:+.2f}u" if rec.profit_units is not None else "0.00u"
        text = (
            f"<b>🏁 賽果結算｜{badge}</b>\n"
            f"<b>賽事：</b>{html.escape(rec.home_team_ch)} {score_str} {html.escape(rec.away_team_ch)}\n"
            f"<b>原推薦：</b>{html.escape(rec.pick_team)} {format_line(rec.pick_line)} @ {rec.avg_bookmaker_odds:.2f}\n"
            f"<b>參考盈虧：</b>{profit_str}"
        )
        return self.send_message(text)

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        if not self._base_url:
            return
        import httpx

        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(
                    f"{self._base_url}/answerCallbackQuery",
                    json={"callback_query_id": callback_query_id, "text": text},
                )
        except Exception:
            pass


class TelegramCommandListener:
    """Background polling thread for Telegram buttons and /status, /stats, /scan commands."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        notifier: TelegramNotifier,
        on_scan_now: Callable[[], str],
        on_test_ai: Optional[Callable[[], str]] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.notifier = notifier
        self.on_scan_now = on_scan_now
        self.on_test_ai = on_test_ai
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"

    def start(self) -> None:
        if not self.notifier.is_configured or not self.settings.enable_telegram_commands:
            return
        self._thread = threading.Thread(target=self._loop, name="tg-listener", daemon=True)
        self._thread.start()
        logger.info("Telegram 指令監聽執行緒已啟動（支援 /status, /stats, /scan 與記賬按鈕）")

    def stop(self) -> None:
        self._stop_event.set()

    def _loop(self) -> None:
        import httpx

        offset = int(self.db.get_state("tg_update_offset", "0") or "0")
        while not self._stop_event.is_set():
            try:
                with httpx.Client(timeout=30.0) as client:
                    resp = client.get(
                        f"{self._base_url}/getUpdates",
                        params={"timeout": 20, "offset": offset},
                    )
                    if resp.status_code != 200:
                        time.sleep(5)
                        continue
                    data = resp.json()

                for upd in data.get("result") or []:
                    offset = max(offset, int(upd["update_id"]) + 1)
                    self.db.set_state("tg_update_offset", str(offset))
                    self._handle_update(upd)
            except Exception as exc:
                logger.debug("Telegram polling 暫時異常：%s", exc)
                time.sleep(5)

    def _handle_update(self, upd: dict) -> None:
        cb = upd.get("callback_query")
        if cb:
            chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
            if chat_id != self.settings.telegram_chat_id:
                return
            data_str = str(cb.get("data", ""))
            parts = data_str.split(":")
            if len(parts) == 3 and parts[0] == "act":
                action, rec_id_str = parts[1], parts[2]
                if action in {"BET", "SKIP"} and rec_id_str.isdigit():
                    self.db.update_user_action(int(rec_id_str), action)
                    label = "✅ 已記錄：落注" if action == "BET" else "⏭️ 已記錄：略過"
                    self.notifier.answer_callback(cb["id"], label)
            return

        msg = upd.get("message")
        if not msg:
            return
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        if chat_id != self.settings.telegram_chat_id:
            return
        text = str(msg.get("text", "")).strip()
        if not text.startswith("/"):
            return

        cmd = text.split()[0].lower()
        if cmd in {"/help", "/start"}:
            self.notifier.send_message(
                "<b>🤖 亞盤深度解盤 AI 助手 (v2) 指令</b>\n"
                "/status — 查看追蹤中的馬會讓球賽事與今日 API 額度\n"
                "/stats — 查看近 7 日及歷史命中率統計\n"
                "/scan — 立即重新同步馬會讓球盤場次\n"
                "/testai — 測試 AI 模型連線是否正常"
            )
        elif cmd == "/testai":
            if self.on_test_ai:
                self.notifier.send_message("🧪 正在測試 AI 模型連線，請稍候...")
                self.notifier.send_message(self.on_test_ai())
            else:
                self.notifier.send_message("此環境未掛載 AI 測試功能。")
        elif cmd == "/stats":
            report = format_stats_report(self.db.get_stats(days=7), self.db.get_stats(days=None))
            self.notifier.send_message(report)
        elif cmd == "/status":
            now = datetime.now(self.settings.tz)
            matches = self.db.get_upcoming_tracked_matches(now)
            used_quota = self.db.get_daily_api_calls(now)
            header = f"📊 今日 API-Football 額度已用：<b>{used_quota} / 100</b>\n"
            if not matches:
                self.notifier.send_message(header + "目前暫無即將開賽的已追蹤賽事（可輸入 /scan 立即同步）。")
                return
            lines = [header + f"<b>📅 已追蹤即將開賽賽事（共 {len(matches)} 場）</b>"]
            for m in matches[:15]:
                tag = "🌟五大" if m.is_big5 else "☀️日間"
                has_early = "📸" if self.db.get_odds_snapshot(m.fixture_id, "EARLY") else ""
                lines.append(
                    f"• {m.kickoff.strftime('%m-%d %H:%M')} [{tag}]{has_early} "
                    f"{html.escape(m.home_team_ch)} vs {html.escape(m.away_team_ch)}"
                )
            lines.append("\n<i>（📸 表示已拍下早盤威廉與亞盤快照）</i>")
            self.notifier.send_message("\n".join(lines))
        elif cmd == "/scan":
            self.notifier.send_message("🔄 正在同步馬會讓球盤場次並補拍早盤快照，請稍候...")
            summary = self.on_scan_now()
            self.notifier.send_message(summary)
