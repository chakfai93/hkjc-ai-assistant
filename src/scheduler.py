"""Core orchestrator and APScheduler daemon (v2: 3-stage full-market snapshots + deep AI + skipped briefs)."""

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

from .ai_analyzer import AIAnalyzer
from .config import BIG5_LEAGUE_IDS, FALLBACK_DAYTIME_LEAGUE_IDS, Settings
from .db import Database
from .football_api import APIFootballClient, APIQuotaExceeded
from .hkjc_client import HKJCClient, HKJCClientError
from .models import OddsSnapshot, RecommendationRecord, Side, TrackedMatch
from .quant_filter import evaluate_quant_signal, format_line
from .settlement import settle_asian_handicap
from .team_matcher import is_big5_match, is_eligible_match, match_hkjc_to_fixtures
from .telegram_bot import TelegramCommandListener, TelegramNotifier, format_stats_report

logger = logging.getLogger(__name__)


def _side_avg_odds(snapshot: OddsSnapshot, consensus_home_line: float, side: Side, fallback: float) -> float:
    same_line = [q for q in snapshot.quotes if abs(q.home_line - consensus_home_line) < 1e-6]
    if not same_line:
        return fallback
    tw = sum(q.weight for q in same_line)
    if tw <= 0:
        return fallback
    val = sum((q.home_odds if side == "HOME" else q.away_odds) * q.weight for q in same_line) / tw
    return round(val, 2)


class AssistantOrchestrator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path, settings.tz)
        self.hkjc = HKJCClient(settings.tz)
        self.football_api = APIFootballClient(settings, self.db)
        self.analyzer = AIAnalyzer(settings)
        self.notifier = TelegramNotifier(settings)
        self.scheduler: Optional[BlockingScheduler] = None

    def sync_schedule(self) -> str:
        """Sync HKJC HDC matches, capture EARLY full-market snapshots, and schedule T-50m / T-15m jobs."""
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

        # Prioritize Big 5 first so they always get EARLY snapshots before quota tightens
        tracked.sort(key=lambda m: (0 if m.is_big5 else 1, m.kickoff))

        # 3. Save upcoming matches, capture EARLY snapshots, and schedule dynamic jobs
        scheduled_count = 0
        early_captured = 0
        for m in tracked:
            if m.kickoff <= now + timedelta(minutes=2):
                continue
            self.db.upsert_tracked_match(m)

            # Capture EARLY full-market snapshot (William Hill 1X2 + AH + O/U) once per match
            if (
                m.kickoff > now + timedelta(minutes=self.settings.snapshot_before_minutes + 15)
                and self.db.get_odds_snapshot(m.fixture_id, "EARLY") is None
            ):
                if self._capture_early_snapshot(m):
                    early_captured += 1

            if self.scheduler is not None:
                self._schedule_match_jobs(m, now)
            scheduled_count += 1

        used_quota = self.db.get_daily_api_calls(now)
        status_line = (
            f"✅ 同步完成：已追蹤 {scheduled_count} 場賽事"
            f"（本次補拍 {early_captured} 場早盤威廉/亞盤快照｜今日 API 額度已用 {used_quota}/100）。"
        )
        if not hkjc_ok:
            status_line += "\n⚠️ 注意：本次馬會連線異常，已觸發提醒。"
        logger.info(status_line)
        return status_line

    def _capture_early_snapshot(self, match: TrackedMatch) -> bool:
        prio = "HIGH" if match.is_big5 else "NORMAL"
        try:
            snap = self.football_api.fetch_full_market_odds(match.fixture_id, stage="EARLY", priority=prio)
            if snap.quotes or snap.euro_quotes:
                self.db.save_odds_snapshot(snap)
                logger.info(
                    "[早盤快照] %s vs %s：亞盤 %d 條 / 歐賠 %d 間 / 大小球 %d 間",
                    match.home_team_ch,
                    match.away_team_ch,
                    len(snap.quotes),
                    len(snap.euro_quotes),
                    len(snap.ou_quotes),
                )
                return True
        except APIQuotaExceeded as exc:
            logger.info("[早盤節流] %s (%s vs %s)", exc, match.home_team_ch, match.away_team_ch)
        except Exception as exc:
            logger.warning("早盤快照失敗 (fixture=%s)：%s", match.fixture_id, exc)
        return False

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
            f"建議檢查 Zeabur 區域節點，或在環境變數開啟 <code>ALLOW_FALLBACK_WITHOUT_HKJC=true</code> 作為備援。"
        )

    def _schedule_match_jobs(self, match: TrackedMatch, now: datetime) -> None:
        assert self.scheduler is not None
        snap_time = match.kickoff - timedelta(minutes=self.settings.snapshot_before_minutes)
        decide_time = match.kickoff - timedelta(minutes=self.settings.notify_before_minutes)

        if snap_time > now:
            self.scheduler.add_job(
                self.run_t50_snapshot,
                trigger=DateTrigger(run_date=snap_time),
                args=[match.fixture_id],
                id=f"t50_{match.fixture_id}",
                replace_existing=True,
                misfire_grace_time=300,
            )
        elif decide_time > now + timedelta(minutes=3) and self.db.get_odds_snapshot(match.fixture_id, "T50") is None:
            self.scheduler.add_job(
                self.run_t50_snapshot,
                trigger=DateTrigger(run_date=now + timedelta(seconds=15)),
                args=[match.fixture_id],
                id=f"t50_{match.fixture_id}",
                replace_existing=True,
                misfire_grace_time=120,
            )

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
        """Capture T-50m full-market snapshot (AH + William Hill 1X2 + O/U)."""
        match = self.db.get_tracked_match(fixture_id)
        if not match:
            return
        prio = "HIGH" if match.is_big5 else "NORMAL"
        try:
            snapshot = self.football_api.fetch_full_market_odds(fixture_id, stage="T50", priority=prio)
            self.db.save_odds_snapshot(snapshot)
            logger.info(
                "[T-%dm 快照] %s vs %s：亞盤 %d 條 / 歐賠 %d 間 / 大小球 %d 間",
                self.settings.snapshot_before_minutes,
                match.home_team_ch,
                match.away_team_ch,
                len(snapshot.quotes),
                len(snapshot.euro_quotes),
                len(snapshot.ou_quotes),
            )
        except APIQuotaExceeded as exc:
            logger.info("[T-50m 節流] %s", exc)
        except Exception as exc:
            logger.warning("T-50m 快照失敗 (fixture=%s)：%s", fixture_id, exc)

    def run_t15_decision(self, fixture_id: int) -> None:
        """Run T-15m full-market check -> Deep Fundamentals -> Deep AI -> Pick Card or Skipped Brief."""
        if self.db.has_been_analyzed(fixture_id):
            return
        match = self.db.get_tracked_match(fixture_id)
        if not match:
            return

        logger.info(
            "[T-%dm 深度解盤] 開始分析 %s vs %s",
            self.settings.notify_before_minutes,
            match.home_team_ch,
            match.away_team_ch,
        )

        try:
            current_snap = self.football_api.fetch_full_market_odds(fixture_id, stage="T15", priority="CRITICAL")
            self.db.save_odds_snapshot(current_snap)
        except Exception as exc:
            logger.error("T-15m 全市場賠率抓取失敗 (fixture=%s)：%s", fixture_id, exc)
            return

        early_snap = self.db.get_odds_snapshot(fixture_id, stage="EARLY")
        t50_snap = self.db.get_odds_snapshot(fixture_id, stage="T50")
        quant = evaluate_quant_signal(
            current_snap,
            t50_snap,
            self.settings,
            early=early_snap,
            hkjc_hdc_line=match.hkjc_hdc_line,
        )

        if not quant.has_valid_odds:
            logger.info("[略過 - 無外圍亞盤] %s vs %s：%s", match.home_team_ch, match.away_team_ch, quant.reject_reason)
            return

        if not self.settings.analyze_every_match and not quant.passed:
            logger.info(
                "[略過 - 量化未過] %s vs %s（評分 %d）：%s",
                match.home_team_ch,
                match.away_team_ch,
                quant.score,
                quant.reject_reason,
            )
            return

        fundamentals = self.football_api.fetch_fundamentals(
            fixture_id=match.fixture_id,
            league_id=match.league_id,
            season=match.season,
            home_team=match.home_team,
            away_team=match.away_team,
            is_big5=match.is_big5,
        )

        try:
            ai_res = self.analyzer.analyze(match, quant, fundamentals)
        except Exception as exc:
            logger.error("AI 深度解盤失敗 (fixture=%s)：%s", fixture_id, exc)
            self._notify_ai_error_throttled(f"{match.home_team_ch} vs {match.away_team_ch}", str(exc))
            return

        now = datetime.now(self.settings.tz)
        minutes_left = int((match.kickoff - now).total_seconds() // 60)

        if not ai_res.approved:
            self.db.mark_analyzed(fixture_id, "SKIPPED", ai_res.confidence_score, ai_res.veto_reason or ai_res.summary)
            logger.info(
                "[⏭️ AI 建議略過] %s vs %s（信心 %d）：%s",
                match.home_team_ch,
                match.away_team_ch,
                ai_res.confidence_score,
                ai_res.veto_reason or ai_res.summary,
            )
            if self.settings.send_skipped_brief:
                self.notifier.send_skipped_brief(match, quant, ai_res, minutes_left)
            return

        # Compute exact line & average bookmaker odds for AI's chosen side
        pick_side = ai_res.recommended_side
        pick_line = quant.consensus_home_line if pick_side == "HOME" else round(-quant.consensus_home_line, 2)
        if abs(pick_line) < 1e-9:
            pick_line = 0.0
        pick_odds = _side_avg_odds(current_snap, quant.consensus_home_line, pick_side, quant.avg_pick_odds)
        pick_team = match.home_team_ch if pick_side == "HOME" else match.away_team_ch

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
            pick_side=pick_side,
            pick_team=pick_team,
            pick_line=pick_line,
            avg_bookmaker_odds=pick_odds,
            quant_score=quant.score,
            ai_confidence=ai_res.confidence_score,
            summary=ai_res.summary,
            reasons_json=json.dumps(ai_res.key_reasons, ensure_ascii=False),
            risks_json=json.dumps(ai_res.risk_warnings, ensure_ascii=False),
            created_at=now,
        )
        rec_id = self.db.save_recommendation(rec)
        self.db.mark_analyzed(fixture_id, "APPROVED", ai_res.confidence_score, ai_res.summary)
        self.notifier.send_recommendation(
            rec_id, match, quant, ai_res, minutes_left, pick_odds_override=pick_odds
        )
        logger.info(
            "[✅ 已推送推薦] %s vs %s -> %s %s @ %.2f (量化 %d / AI %d)",
            match.home_team_ch,
            match.away_team_ch,
            pick_team,
            format_line(pick_line),
            pick_odds,
            quant.score,
            ai_res.confidence_score,
        )

    def run_settlement_batch(self) -> int:
        """Free-plan-safe batch settlement using cached date queries (eliminates blocked fixtures?ids= leak)."""
        now = datetime.now(self.settings.tz)
        cutoff = now - timedelta(minutes=145)
        pending = self.db.get_pending_settlements(cutoff)
        if not pending:
            return 0

        # Group pending matches by HKT date; void anything older than 36h (outside API-Football 3-day free window)
        active_pending: list[RecommendationRecord] = []
        dates_to_fetch: set[str] = set()
        for rec in pending:
            if (now - rec.kickoff) > timedelta(hours=36):
                self.db.settle_recommendation(rec.id or 0, "VOID", None, None, 0.0)
                continue
            active_pending.append(rec)
            dates_to_fetch.add(rec.kickoff.strftime("%Y-%m-%d"))

        if not active_pending:
            return 0

        fixtures = self.football_api.fetch_fixtures_by_dates(sorted(dates_to_fetch))
        by_id = {int((fx.get("fixture") or {}).get("id", 0)): fx for fx in fixtures}
        settled_count = 0

        for rec in active_pending:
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

    def _notify_ai_error_throttled(self, match_label: str, err_msg: str) -> None:
        now = datetime.now(self.settings.tz)
        last_alert = self.db.get_state("last_ai_alert_at", "")
        if last_alert:
            try:
                last_dt = datetime.fromisoformat(last_alert).astimezone(self.settings.tz)
                if (now - last_dt) < timedelta(hours=2):
                    return
            except ValueError:
                pass
        self.db.set_state("last_ai_alert_at", now.isoformat())
        self.notifier.send_message(
            f"⚠️ <b>AI 解盤呼叫失敗</b>\n"
            f"場次：{match_label}\n"
            f"原因：<code>{err_msg[:280]}</code>\n"
            f"請檢查 Zeabur 的 <code>AI_MODEL</code> 與 <code>AI_API_KEY</code>，或傳送 /testai 測試連線。"
        )

    def test_ai_connection(self) -> str:
        ok, detail = self.analyzer.health_check()
        if ok:
            logger.info("✅ AI 連線自檢成功，實際回應模型：%s", detail)
            return f"✅ AI 連線正常（實際模型：<code>{detail}</code>）"
        logger.error("❌ AI 連線自檢失敗：%s", detail)
        return f"❌ AI 連線失敗：<code>{detail[:260]}</code>"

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
        self.scheduler.add_job(
            self.run_settlement_batch,
            trigger=IntervalTrigger(minutes=60),
            id="periodic_settlement",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self.send_weekly_report,
            trigger=CronTrigger(day_of_week="mon", hour=9, minute=0, timezone=self.settings.tz),
            id="weekly_report",
            replace_existing=True,
        )

        listener = TelegramCommandListener(
            settings=self.settings,
            db=self.db,
            notifier=self.notifier,
            on_scan_now=self.sync_schedule,
            on_test_ai=self.test_ai_connection,
        )
        listener.start()

        ai_status = self.test_ai_connection()
        startup_summary = self.sync_schedule()
        self.notifier.send_message(
            f"🚀 <b>亞盤深度解盤 AI 助手 (v3 聯網專業版) 已啟動</b>\n"
            f"• 範圍：五大聯賽全時段 + 日間讓球盤（{self.settings.daytime_start_hour:02d}:00-"
            f"{self.settings.daytime_end_hour:02d}:59）\n"
            f"• 盤口引擎：全場多莊亞盤（返還率數學驗證）＋威廉希爾歐賠三段追蹤＋馬會主盤錨點\n"
            f"• AI 模式：五段式專業長評{'＋即時聯網查最新近況/傷停' if self.settings.ai_enable_web_search else ''}\n"
            f"• 推送：開賽前 {self.settings.notify_before_minutes} 分鐘（含略過場次簡報）\n"
            f"• {ai_status}\n"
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
