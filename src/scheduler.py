"""Core orchestrator and APScheduler daemon for automated pre-match analysis and settlement."""

from __future__ import annotations

import json
import logging
import signal
from datetime import datetime, timedelta
from typing import Optional

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .ai_analyzer import GeminiAnalyzer
from .config import BIG5_LEAGUE_IDS, FALLBACK_DAYTIME_LEAGUE_IDS, Settings
from .db import Database
from .football_api import APIFootballClient
from .hkjc_client import HKJCClient, HKJCClientError
from .models import RecommendationRecord, TrackedMatch
from .quant_filter import evaluate_quant_signal, format_line
from .settlement import settle_asian_handicap
from .team_matcher import is_big5_match, is_eligible_match, match_hkjc_to_fixtures
from .telegram_bot import TelegramCommandListener, TelegramNotifier, format_stats_report

logger = logging.getLogger(__name__)


class AssistantOrchestrator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path, settings.tz)
        self.hkjc = HKJCClient(settings.tz)
        self.football_api = APIFootballClient(settings, self.db)
        self.analyzer = GeminiAnalyzer(settings)
        self.notifier = TelegramNotifier(settings)
        self.scheduler: Optional[BlockingScheduler] = None

    def sync_schedule(self) -> str:
        """Sync HKJC HDC matches, align with API-Football, and register T-50m / T-15m jobs."""
        now = datetime.now(self.settings.tz)
        today_str = now.strftime("%Y-%m-%d")
        tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

        # 1. Fetch cached global fixtures for today & tomorrow (1-2 API calls total)
        try:
            fixtures = self.football_api.fetch_fixtures_by_date(today_str)
            fixtures.extend(self.football_api.fetch_fixtures_by_date(tomorrow_str))
        except Exception as exc:
            msg = f"⚠️ 同步 API-Football 賽程失敗：{exc}"
            logger.error(msg)
            return msg

        # 2. Fetch HKJC HDC eligibility list
        tracked: list[TrackedMatch] = []
        hkjc_ok = True
        try:
            hkjc_matches = self.hkjc.fetch_hdc_matches()
            tracked = match_hkjc_to_fixtures(hkjc_matches, fixtures, self.settings)
        except HKJCClientError as exc:
            hkjc_ok = False
            logger.error("馬會賽事清單取得失敗：%s", exc)
            self._notify_hkjc_error_throttled(str(exc))
            if self.settings.allow_fallback_without_hkjc:
                tracked = self._build_fallback_matches(fixtures)
                logger.warning("已啟用備援模式，改由 API-Football 主流聯賽建立 %d 場追蹤名單", len(tracked))

        # 3. Save upcoming matches and schedule dynamic jobs
        scheduled_count = 0
        for m in tracked:
            if m.kickoff <= now + timedelta(minutes=2):
                continue
            self.db.upsert_tracked_match(m)
            if self.scheduler is not None:
                self._schedule_match_jobs(m, now)
            scheduled_count += 1

        status_line = (
            f"✅ 同步完成：已追蹤 {scheduled_count} 場符合條件的賽事"
            f"（五大聯賽全時段 + 日間 {self.settings.daytime_start_hour:02d}:00-"
            f"{self.settings.daytime_end_hour:02d}:59）。"
        )
        if not hkjc_ok:
            status_line += "\n⚠️ 注意：本次馬會連線異常，已觸發提醒。"
        logger.info(status_line)
        return status_line

    def _build_fallback_matches(self, fixtures: list[dict]) -> list[TrackedMatch]:
        results: list[TrackedMatch] = []
        for fx in fixtures:
            league = fx.get("league") or {}
            league_id = int(league.get("id", 0))
            if league_id not in FALLBACK_DAYTIME_LEAGUE_IDS:
                continue
            fixture = fx.get("fixture") or {}
            date_raw = fixture.get("date")
            if not date_raw:
                continue
            kickoff = datetime.fromisoformat(date_raw.replace("Z", "+00:00")).astimezone(self.settings.tz)
            league_name = str(league.get("name", ""))
            big5 = is_big5_match(league_id, league_name)
            if not is_eligible_match(kickoff, big5, league_name, self.settings):
                continue
            teams = fx.get("teams") or {}
            home = str((teams.get("home") or {}).get("name", ""))
            away = str((teams.get("away") or {}).get("name", ""))
            results.append(
                TrackedMatch(
                    fixture_id=int(fixture["id"]),
                    league_id=league_id,
                    league_name=BIG5_LEAGUE_IDS.get(league_id, league_name),
                    season=int(league.get("season", kickoff.year)),
                    home_team=home,
                    away_team=away,
                    home_team_ch=home,
                    away_team_ch=away,
                    kickoff=kickoff,
                    is_big5=big5,
                    hkjc_verified=False,
                )
            )
        return results

    def _notify_hkjc_error_throttled(self, err_msg: str) -> None:
        now = datetime.now(self.settings.tz)
        last_alert = self.db.get_state("last_hkjc_alert_at", "")
        if last_alert:
            try:
                last_dt = datetime.fromisoformat(last_alert).astimezone(self.settings.tz)
                if (now - last_dt) < timedelta(hours=6):
                    return
            except ValueError:
                pass
        self.db.set_state("last_hkjc_alert_at", now.isoformat())
        self.notifier.send_message(
            f"⚠️ <b>馬會讓球盤清單抓取失敗</b>\n"
            f"原因：<code>{err_msg[:300]}</code>\n"
            f"建議檢查 Zeabur 區域節點（推薦香港/新加坡/東京），或在環境變數開啟 "
            f"<code>ALLOW_FALLBACK_WITHOUT_HKJC=true</code> 作為備援。"
        )

    def _schedule_match_jobs(self, match: TrackedMatch, now: datetime) -> None:
        assert self.scheduler is not None
        snap_time = match.kickoff - timedelta(minutes=self.settings.snapshot_before_minutes)
        decide_time = match.kickoff - timedelta(minutes=self.settings.notify_before_minutes)

        # Schedule T-50m snapshot (or run soon if we're between T-50m and T-20m)
        if snap_time > now:
            self.scheduler.add_job(
                self.run_t50_snapshot,
                trigger=DateTrigger(run_date=snap_time),
                args=[match.fixture_id],
                id=f"t50_{match.fixture_id}",
                replace_existing=True,
                misfire_grace_time=300,
            )
        elif decide_time > now + timedelta(minutes=3):
            self.scheduler.add_job(
                self.run_t50_snapshot,
                trigger=DateTrigger(run_date=now + timedelta(seconds=15)),
                args=[match.fixture_id],
                id=f"t50_{match.fixture_id}",
                replace_existing=True,
                misfire_grace_time=120,
            )

        # Schedule T-15m final analysis & notification
        if decide_time > now:
            self.scheduler.add_job(
                self.run_t15_decision,
                trigger=DateTrigger(run_date=decide_time),
                args=[match.fixture_id],
                id=f"t15_{match.fixture_id}",
                replace_existing=True,
                misfire_grace_time=300,
            )

    def run_t50_snapshot(self, fixture_id: int) -> None:
        """Capture early major bookmaker Asian Handicap snapshot at T-50m."""
        match = self.db.get_tracked_match(fixture_id)
        if not match:
            return
        try:
            snapshot = self.football_api.fetch_asian_handicap_odds(fixture_id, stage="T50")
            self.db.save_odds_snapshot(snapshot)
            logger.info(
                "[T-%dm 快照] %s vs %s：取得 %d 條大莊亞盤報價",
                self.settings.snapshot_before_minutes,
                match.home_team_ch,
                match.away_team_ch,
                len(snapshot.quotes),
            )
        except Exception as exc:
            logger.warning("T-50m 快照失敗 (fixture=%s)：%s", fixture_id, exc)

    def run_t15_decision(self, fixture_id: int) -> None:
        """Run T-15m final odds check -> Quant filter -> Fundamentals -> Gemini veto -> Telegram push."""
        if self.db.has_recommendation(fixture_id):
            return
        match = self.db.get_tracked_match(fixture_id)
        if not match:
            return

        logger.info("[T-%dm 複檢] 開始分析 %s vs %s", self.settings.notify_before_minutes, match.home_team_ch, match.away_team_ch)

        try:
            current_snap = self.football_api.fetch_asian_handicap_odds(fixture_id, stage="T15")
            self.db.save_odds_snapshot(current_snap)
        except Exception as exc:
            logger.error("T-15m 賠率抓取失敗 (fixture=%s)：%s", fixture_id, exc)
            return

        earlier_snap = self.db.get_odds_snapshot(fixture_id, stage="T50")
        quant = evaluate_quant_signal(current_snap, earlier_snap, self.settings)

        if not quant.passed or quant.recommended_side is None:
            logger.info(
                "[略過 - 量化未過] %s vs %s（評分 %d）：%s",
                match.home_team_ch,
                match.away_team_ch,
                quant.score,
                quant.reject_reason,
            )
            return

        # Only fetch lineups/injuries/standings & invoke Gemini AFTER Quant filter passes!
        fundamentals = self.football_api.fetch_fundamentals(
            fixture_id=match.fixture_id,
            league_id=match.league_id,
            season=match.season,
            home_team=match.home_team,
            away_team=match.away_team,
        )

        try:
            ai_res = self.analyzer.analyze(match, quant, fundamentals)
        except Exception as exc:
            logger.error("Gemini AI 分析失敗 (fixture=%s)：%s", fixture_id, exc)
            return

        if not ai_res.approved:
            logger.info(
                "[略過 - AI 否決] %s vs %s（信心 %d）：%s",
                match.home_team_ch,
                match.away_team_ch,
                ai_res.confidence_score,
                ai_res.veto_reason or ai_res.summary,
            )
            return

        pick_team = match.home_team_ch if ai_res.recommended_side == "HOME" else match.away_team_ch
        now = datetime.now(self.settings.tz)
        minutes_left = int((match.kickoff - now).total_seconds() // 60)

        rec = RecommendationRecord(
            id=None,
            fixture_id=match.fixture_id,
            hkjc_front_end_id=match.hkjc_front_end_id,
            league_name=match.league_name,
            home_team=match.home_team,
            away_team=match.away_team,
            home_team_ch=match.home_team_ch,
            away_team_ch=match.away_team_ch,
            kickoff=match.kickoff,
            pick_side=ai_res.recommended_side,
            pick_team=pick_team,
            pick_line=quant.recommended_line,
            avg_bookmaker_odds=quant.avg_pick_odds,
            quant_score=quant.score,
            ai_confidence=ai_res.confidence_score,
            summary=ai_res.summary,
            reasons_json=json.dumps(ai_res.key_reasons, ensure_ascii=False),
            risks_json=json.dumps(ai_res.risk_warnings, ensure_ascii=False),
            created_at=now,
        )
        rec_id = self.db.save_recommendation(rec)
        self.notifier.send_recommendation(rec_id, match, quant, ai_res, minutes_left)
        logger.info(
            "[✅ 已推送] %s vs %s -> %s %s @ %.2f (量化 %d / AI %d)",
            match.home_team_ch,
            match.away_team_ch,
            pick_team,
            format_line(quant.recommended_line),
            quant.avg_pick_odds,
            quant.score,
            ai_res.confidence_score,
        )

    def run_settlement_batch(self) -> int:
        """Batch settle finished matches in 1 API call and notify results."""
        cutoff = datetime.now(self.settings.tz) - timedelta(minutes=145)
        pending = self.db.get_pending_settlements(cutoff)
        if not pending:
            return 0

        fixture_ids = [r.fixture_id for r in pending]
        try:
            fixtures = self.football_api.fetch_fixtures_by_ids(fixture_ids)
        except Exception as exc:
            logger.warning("批量抓取結算賽果失敗：%s", exc)
            return 0

        by_id = {int((fx.get("fixture") or {}).get("id", 0)): fx for fx in fixtures}
        settled_count = 0

        for rec in pending:
            fx = by_id.get(rec.fixture_id)
            if not fx:
                continue
            status_short = str(((fx.get("fixture") or {}).get("status") or {}).get("short", ""))
            if status_short in {"CANC", "ABD", "PST"}:
                self.db.settle_recommendation(rec.id or 0, "VOID", None, None, 0.0)
                rec.status = "VOID"
                rec.profit_units = 0.0
                self.notifier.send_settlement(rec)
                settled_count += 1
                continue

            if status_short not in {"FT", "AET", "PEN"}:
                continue

            # Asian Handicap settles on 90-minute regular time score (fulltime) when available
            score_info = fx.get("score") or {}
            ft_score = score_info.get("fulltime") or {}
            goals_info = fx.get("goals") or {}
            h_goals = ft_score.get("home") if ft_score.get("home") is not None else goals_info.get("home")
            a_goals = ft_score.get("away") if ft_score.get("away") is not None else goals_info.get("away")
            if h_goals is None or a_goals is None:
                continue

            outcome, profit = settle_asian_handicap(
                rec.pick_side, rec.pick_line, rec.avg_bookmaker_odds, int(h_goals), int(a_goals)
            )
            self.db.settle_recommendation(rec.id or 0, outcome, int(h_goals), int(a_goals), profit)
            rec.status = outcome
            rec.home_goals = int(h_goals)
            rec.away_goals = int(a_goals)
            rec.profit_units = profit
            self.notifier.send_settlement(rec)
            settled_count += 1

        if settled_count:
            logger.info("本次共完成結算 %d 場推薦賽事", settled_count)
        return settled_count

    def send_weekly_report(self) -> None:
        report = format_stats_report(
            self.db.get_stats(days=7),
            self.db.get_stats(days=None),
            title="📈 每週亞盤命中率覆盤報告",
        )
        self.notifier.send_message(report)

    def start_daemon(self) -> None:
        """Start 24/7 scheduler + Telegram command listener (Zeabur main entrypoint)."""
        self.scheduler = BlockingScheduler(timezone=self.settings.tz)

        # Daily 06:30 HKT + every 4 hours schedule sync
        self.scheduler.add_job(
            self.sync_schedule,
            trigger=CronTrigger(hour=6, minute=30, timezone=self.settings.tz),
            id="daily_morning_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self.sync_schedule,
            trigger=IntervalTrigger(hours=4),
            id="periodic_sync",
            replace_existing=True,
        )
        # Settle finished matches every 30 minutes
        self.scheduler.add_job(
            self.run_settlement_batch,
            trigger=IntervalTrigger(minutes=30),
            id="periodic_settlement",
            replace_existing=True,
        )
        # Weekly report every Monday at 09:00 HKT
        self.scheduler.add_job(
            self.send_weekly_report,
            trigger=CronTrigger(day_of_week="mon", hour=9, minute=0, timezone=self.settings.tz),
            id="weekly_report",
            replace_existing=True,
        )

        # Start Telegram interactive command listener
        listener = TelegramCommandListener(
            settings=self.settings,
            db=self.db,
            notifier=self.notifier,
            on_scan_now=self.sync_schedule,
        )
        listener.start()

        # Run initial schedule sync immediately on startup
        startup_summary = self.sync_schedule()
        self.notifier.send_message(
            f"🚀 <b>亞盤高命中投注助手已啟動</b>\n"
            f"• 範圍：五大聯賽全時段 + 日間讓球盤（{self.settings.daytime_start_hour:02d}:00-"
            f"{self.settings.daytime_end_hour:02d}:59）\n"
            f"• 推送時間：開賽前 {self.settings.notify_before_minutes} 分鐘\n"
            f"• {startup_summary}"
        )

        def _shutdown(signum, _frame):
            logger.info("收到停止訊號 (%s)，正在安全關閉排程器...", signum)
            listener.stop()
            if self.scheduler:
                self.scheduler.shutdown(wait=False)

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

        logger.info("排程服務運行中（Ctrl+C 停止）...")
        self.scheduler.start()
