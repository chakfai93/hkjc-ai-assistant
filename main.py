"""CLI entrypoint for HKJC Asian Handicap High-Hit-Rate AI Assistant."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from src.config import load_settings
from src.mock_data import run_mock_demo
from src.telegram_bot import TelegramNotifier


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC 亞盤高命中率 AI 投注助手")
    parser.add_argument("--mock", action="store_true", help="執行零 API Key 全流程模擬測試")
    parser.add_argument("--test-tg", action="store_true", help="發送一則測試訊息到 Telegram")
    parser.add_argument("--scan-now", action="store_true", help="立即執行一次馬會場次同步並列印名單")
    parser.add_argument("--settle-now", action="store_true", help="立即執行一次賽後結算")
    args = parser.parse_args()

    settings = load_settings()
    _setup_logging(settings.log_level)

    if args.mock:
        run_mock_demo(settings)
        return

    if args.test_tg:
        notifier = TelegramNotifier(settings)
        ok = notifier.send_message(
            "✅ <b>Telegram 連線測試成功！</b>\n"
            f"設定時間：{datetime.now(settings.tz).strftime('%Y-%m-%d %H:%M:%S')} (HKT)\n"
            f"推送提前時間：開賽前 {settings.notify_before_minutes} 分鐘"
        )
        print("Telegram 測試訊息已發送！" if ok else "發送失敗，請檢查 TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID。")
        sys.exit(0 if ok else 1)

    from src.scheduler import AssistantOrchestrator

    orchestrator = AssistantOrchestrator(settings)

    if args.scan_now:
        summary = orchestrator.sync_schedule()
        print(summary)
        upcoming = orchestrator.db.get_upcoming_tracked_matches(datetime.now(settings.tz))
        for m in upcoming:
            tag = "五大聯賽" if m.is_big5 else "日間賽事"
            print(f"  - {m.kickoff.strftime('%m-%d %H:%M')} [{tag}] {m.home_team_ch} vs {m.away_team_ch} ({m.league_name})")
        return

    if args.settle_now:
        count = orchestrator.run_settlement_batch()
        print(f"本次結算完成：{count} 場")
        return

    # Default: 24/7 cloud daemon mode (Zeabur)
    orchestrator.start_daemon()


if __name__ == "__main__":
    main()
