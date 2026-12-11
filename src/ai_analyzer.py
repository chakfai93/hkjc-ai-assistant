"""v3 Deep Professional Football Analyst (DeepSeek / OpenRouter + Live Web Search).

Performs a rigorous 5-part pre-match Asian Handicap & European Odds analysis:
1. Fundamentals, 2026 standings/form, H2H, lineups & live web-searched injury/team news
2. William Hill (威廉希爾) European 1X2 trajectory & risk-management intent
3. Multi-bookmaker full-time Asian Handicap consensus, water movement & Euro-Asian conversion
4. Match script & Asian Handicap outcome/risk simulation (贏全/贏半/走盤/輸盤)
5. High-hit-rate final verdict (approves high-conviction picks; gives serious analytical brief for skipped games)
"""

from __future__ import annotations

import json
import logging
import re

from .config import Settings
from .models import AIAnalysisResult, MatchFundamentals, QuantSignal, TrackedMatch
from .quant_filter import describe_handicap_zh, format_line, parse_hkjc_hdc_condition

logger = logging.getLogger(__name__)


SYSTEM_INSTRUCTION = """你是一位資深職業足球亞盤（讓球盤）與歐賠首席解盤師，以邏輯嚴謹、實事求是、絕不敷衍著稱。
用戶在香港透過馬會投注，重視「高命中率」並接受低水，要求你對每一場比賽都做出**認真、有深度、有理有據的五維專業剖析**，絕不可用幾句空洞套話交差。

你的五步解盤框架（每步都必須認真分析）：
1. 【基本面、近況與最新情報】：
   - 優先結合已提供的結構化數據（主客場戰績、近 5 場得失球、H2H、官方首發與傷停）；
   - 若已啟用聯網搜尋，**請主動檢索兩隊當前賽季最新聯賽積分榜排名、近 5 場實際比分、最新臨場傷停／停賽、賽程密集度與戰意（爭冠／護級／盃賽留力）**，明確寫出具體事實與數據，不說空話。
2. 【威廉希爾（William Hill）歐賠變賠深度拆解】：
   - 重點觀察威廉希爾初盤→中盤→臨場的主勝、和局、客勝三項聯動：
     - 降主勝＋抬平負 → 真實看高主隊；
     - 降主勝同時壓低和賠 → 莊家在防平局，讓深盤須極度警惕「贏波輸盤或悶和」；
     - 升強隊勝賠＋降弱隊不敗賠率 → 強隊存在輪換、體能或基本面硬傷。
3. 【多間外圍大莊亞盤升降盤與歐亞轉換驗證】：
   - 對比 Pinnacle、Bet365、SBO、Marathonbet、1xBet 等多間主流大莊的全場亞盤共識與水位變化，並核對馬會官方主盤口。
   - 比較「威廉歐賠折算理論盤口」與「外圍多莊實際主盤口」：
     - 歐亞共振（威廉降勝賠＋多莊同步升盤或降水）→ 高勝算信號；
     - 開深阻上 vs 開淺誘上 → 必須結合基本面與水位變化分辨真偽，不可見到差異就盲目喊誘盤。
4. 【比賽劇本與亞盤風險推演】：
   - 推演雙方戰術風格（控球壓迫 vs 防守反擊、結合大小球盤口判斷節奏）、最可能比分區間，並指出在當前讓球盤口下「贏全／贏半／走盤／輸盤」的最大風險點。
5. 【高命中率最終決策（寧缺毋濫但評分客觀）】：
   - 嚴格遵守亞盤正負號：**負數（如 -0.25、-0.75、-1.5）永遠是讓球方（上盤）；正數（如 +0.25、+0.75）永遠是受讓方（下盤），嚴禁顛倒！**
   - 你可以推薦上盤讓球方，也可以在數據支持時推薦下盤受讓方。
   - 信心分數請根據真實證據客觀給分（例如 45–92 分），**不要輕易打 0 分**，除非完全沒有任何賠率與基本面資訊。
   - 只有當基本面、威廉歐賠與多莊亞盤高度共振且無致命紅旗時才設 `approved: true`（信心 >= 76）；否則設 `approved: false` 並寫出有參考價值的專業略過分析。

輸出規定：
- 全部文字使用專業、流暢的香港繁體中文足球術語。
- 嚴格輸出純 JSON（不加 Markdown 圍欄或額外文字），各分析欄位請寫得紮實具體（每欄 80–160 字為佳，絕不敷衍）。"""


def _build_prompt(
    match: TrackedMatch,
    quant: QuantSignal,
    fundamentals: MatchFundamentals,
) -> str:
    home_line_str = format_line(quant.consensus_home_line)
    away_line_val = round(-quant.consensus_home_line, 2)
    away_line_str = format_line(0.0 if abs(away_line_val) < 1e-9 else away_line_val)
    handicap_desc = describe_handicap_zh(match.home_team_ch, match.away_team_ch, quant.consensus_home_line)
    hkjc_line_parsed = parse_hkjc_hdc_condition(match.hkjc_hdc_line)
    hkjc_anchor_txt = (
        f"馬會官方讓球主盤：{match.hkjc_hdc_line}（{describe_handicap_zh(match.home_team_ch, match.away_team_ch, hkjc_line_parsed)}）"
        if match.hkjc_hdc_line and hkjc_line_parsed is not None
        else "馬會官方讓球盤口：暫未提供參考值"
    )

    home_lineup_txt = (
        f"陣型 {fundamentals.home_lineup.formation} | 首發：{', '.join(fundamentals.home_lineup.starters)}"
        if fundamentals.home_lineup and fundamentals.home_lineup.starters
        else "API 暫未回傳官方首發（若可聯網請查最新預測首發／陣容新聞）"
    )
    away_lineup_txt = (
        f"陣型 {fundamentals.away_lineup.formation} | 首發：{', '.join(fundamentals.away_lineup.starters)}"
        if fundamentals.away_lineup and fundamentals.away_lineup.starters
        else "API 暫未回傳官方首發（若可聯網請查最新預測首發／陣容新聞）"
    )

    home_inj = ", ".join(fundamentals.home_injuries) if fundamentals.home_injuries else "API 暫無傷停紀錄（請結合聯網新聞核實）"
    away_inj = ", ".join(fundamentals.away_injuries) if fundamentals.away_injuries else "API 暫無傷停紀錄（請結合聯網新聞核實）"

    home_standing = (
        f"排名第 {fundamentals.home_rank}，積分 {fundamentals.home_points}，"
        f"得失球差 {fundamentals.home_goals_diff}，近期戰績 {fundamentals.home_form or '未知'}"
        if fundamentals.home_rank is not None
        else f"近期戰績 {fundamentals.home_form or 'API 免費版暫無本季積分榜，請主動聯網搜尋最新聯賽排名與近5場戰績'}"
    )
    away_standing = (
        f"排名第 {fundamentals.away_rank}，積分 {fundamentals.away_points}，"
        f"得失球差 {fundamentals.away_goals_diff}，近期戰績 {fundamentals.away_form or '未知'}"
        if fundamentals.away_rank is not None
        else f"近期戰績 {fundamentals.away_form or 'API 免費版暫無本季積分榜，請主動聯網搜尋最新聯賽排名與近5場戰績'}"
    )

    h2h_text = "；".join(fundamentals.h2h_records) if fundamentals.h2h_records else "API 暫無對賽紀錄（可聯網補充近期交鋒）"

    return f"""請對以下馬會讓球賽事進行**認真、紮實的五維深度解盤**（如系統已開啟聯網功能，請先檢索 `{match.home_team} vs {match.away_team}` 最新積分榜、近況、傷停與戰意新聞），並嚴格按指定 JSON 格式回覆：

【一、賽事基本資料與主盤口（已做數學返還率驗證）】
- 聯賽：{match.league_name}（{'五大聯賽' if match.is_big5 else '日間讓球賽事'}）
- 主隊：{match.home_team_ch} ({match.home_team})
- 客隊：{match.away_team_ch} ({match.away_team})
- 開賽時間（香港時間）：{match.kickoff.strftime('%Y-%m-%d %H:%M')}
- 【外圍多莊全場主盤口（嚴禁顛倒讓球與受讓）】：{handicap_desc}
- {hkjc_anchor_txt}

【二、威廉希爾歐賠 ＋ 多間主流大莊全場亞盤走勢】
- 多莊全場亞盤三段軌跡（早盤→中盤→臨場）：{quant.ah_trajectory}
- 威廉希爾歐賠（1X2）走勢：{quant.william_hill_trajectory}
- 主流歐賠均價走勢：{quant.euro_consensus_trajectory}
- 歐亞轉換對照：{quant.euro_asian_comparison}
- 大小球市場背景：{quant.ou_summary}
- 臨場各間主流大莊亞盤報價（不限單一公司）：{' | '.join(quant.quotes_summary)}
- 量化初評指標：{quant.score}/100（低水傾向方：{quant.recommended_side or '無'}，均賠 {quant.avg_pick_odds:.2f}；{'；'.join(quant.reasons) or '盤口平穩'}）

【三、API 基本面、主客分拆與對賽往績】
- 主隊積分與近況：{home_standing}
- 主隊主場分拆：{fundamentals.home_home_record or '暫無'}
- 主隊近 5 場攻防：{fundamentals.home_last5_summary or '暫無'}
- 客隊積分與近況：{away_standing}
- 客隊客場分拆：{fundamentals.away_away_record or '暫無'}
- 客隊近 5 場攻防：{fundamentals.away_last5_summary or '暫無'}
- 攻防數據對比：{fundamentals.comparison_summary or '暫無'}
- 統計模型參考：{fundamentals.prediction_percents or '暫無'}（{fundamentals.prediction_advice or '無'}）
- 歷史交鋒 (H2H)：{h2h_text}

【四、臨場首發與傷停】
- 主隊首發：{home_lineup_txt}
- 客隊首發：{away_lineup_txt}
- 主隊傷停：{home_inj}
- 客隊傷停：{away_inj}

請輸出純 JSON（所有欄位必填，內容務必具體深入，不可敷衍）：
{{
  "approved": true 或 false,
  "confidence_score": 0 到 100 的客觀整數（勿隨意給 0）,
  "confidence_tier": "HIGH" 或 "MEDIUM" 或 "REJECT",
  "recommended_side": "HOME" 或 "AWAY",
  "recommended_line": "{home_line_str}（若選主隊）或 {away_line_str}（若選客隊）",
  "summary": "精煉核心判斷結論（50-70字）",
  "fundamentals_note": "詳細剖析雙方最新積分排名、主客近5場狀態、得失球、H2H、首發傷停與戰意（100-160字）",
  "odds_intent_note": "詳細拆解威廉希爾主/和/客三項變賠意圖，以及多間大莊亞盤早盤到臨場的升降盤與歐亞轉換邏輯（100-160字）",
  "match_script_note": "推演比賽節奏、最可能比分區間，以及本讓球盤口下的贏全/贏半/走盤/爆冷風險（80-120字）",
  "key_reasons": ["核心理據1（具體數據或盤口證據）", "核心理據2", "核心理據3"],
  "risk_warnings": ["具體風險點1", "具體風險點2"],
  "veto_reason": "若 approved=false，明確說明哪一項關鍵因素令這場未達高命中標準（60-100字）；若 approved=true 留空字串"
}}"""


def _extract_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


class AIAnalyzer:
    """Supports OpenRouter (+ optional live web search plugin), DeepSeek, Groq, OpenAI, and Gemini."""

    def __init__(self, settings: Settings, timeout_seconds: float = 95.0) -> None:
        self.settings = settings
        self.timeout = timeout_seconds
        self._gemini_client = None

    def _use_gemini(self) -> bool:
        return self.settings.ai_provider == "gemini"

    def _call_openai_compatible(
        self,
        prompt: str,
        system_instruction: str = SYSTEM_INSTRUCTION,
        enable_web: bool = False,
    ) -> tuple[str, str]:
        if not self.settings.ai_api_key:
            raise RuntimeError("尚未設定 AI_API_KEY（可使用 OpenRouter / DeepSeek / Groq 金鑰）")

        import httpx

        url = f"{self.settings.ai_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.ai_api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/hkjc-ai-assistant",
            "X-Title": "HKJC Asian Handicap Assistant",
        }

        is_openrouter = "openrouter.ai" in self.settings.ai_base_url.lower()
        models_to_try = [self.settings.ai_model]
        if is_openrouter and "openrouter/free" not in models_to_try:
            models_to_try.append("openrouter/free")

        last_error: Exception | None = None
        for model_slug in models_to_try:
            payload: dict = {
                "model": model_slug,
                "temperature": 0.25,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": prompt},
                ],
            }
            if enable_web and is_openrouter and self.settings.ai_enable_web_search:
                payload["plugins"] = [{"id": "web", "max_results": self.settings.ai_web_max_results}]

            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(url, headers=headers, json=payload)

                    # Gracefully retry without plugins or response_format if a provider rejects either
                    if resp.status_code == 400 and (
                        "plugins" in resp.text.lower() or "web" in resp.text.lower()
                    ):
                        logger.warning("模型 %s 暫不支援 web plugin，改以純數據模式重試", model_slug)
                        payload.pop("plugins", None)
                        resp = client.post(url, headers=headers, json=payload)

                    if resp.status_code == 400 and (
                        "response_format" in resp.text or "json" in resp.text.lower()
                    ):
                        payload.pop("response_format", None)
                        resp = client.post(url, headers=headers, json=payload)

                    if resp.status_code in {404, 429, 502, 503} and model_slug != models_to_try[-1]:
                        logger.warning(
                            "AI 模型 %s 回傳 HTTP %d (%s)，自動切換至備援模型...",
                            model_slug,
                            resp.status_code,
                            resp.text[:160],
                        )
                        continue

                    if resp.status_code >= 400:
                        logger.error(
                            "AI 呼叫失敗 (model=%s, HTTP %d)：%s",
                            model_slug,
                            resp.status_code,
                            resp.text[:300],
                        )
                    resp.raise_for_status()
                    data = resp.json()

                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError(f"AI 回應缺少 choices：{data}")
                content = (choices[0].get("message") or {}).get("content") or "{}"
                actual_model = str(data.get("model") or model_slug)
                return str(content), actual_model
            except Exception as exc:
                last_error = exc
                if model_slug != models_to_try[-1]:
                    logger.warning("AI 模型 %s 呼叫異常 (%s)，改試備援模型...", model_slug, exc)
                    continue
                raise

        assert last_error is not None
        raise last_error

    def _call_gemini(self, prompt: str) -> tuple[str, str]:
        api_key = self.settings.gemini_api_key or self.settings.ai_api_key
        if not api_key:
            raise RuntimeError("尚未設定 GEMINI_API_KEY")
        from google import genai
        from google.genai import types

        if self._gemini_client is None:
            self._gemini_client = genai.Client(api_key=api_key)
        model_name = self.settings.gemini_model or self.settings.ai_model
        response = self._gemini_client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                temperature=0.25,
            ),
        )
        return str(response.text or "{}"), model_name

    def health_check(self) -> tuple[bool, str]:
        """Run a tiny JSON ping (without web search) to verify AI API key & model are live."""
        ping_prompt = '請只回覆純 JSON：{"ok": true}'
        try:
            if self._use_gemini():
                raw, used_model = self._call_gemini(ping_prompt)
            else:
                raw, used_model = self._call_openai_compatible(
                    ping_prompt,
                    system_instruction="你是一個測試助手，只輸出合法 JSON。",
                    enable_web=False,
                )
            parsed = _extract_json(raw)
            if parsed.get("ok") is True or isinstance(parsed, dict):
                return True, used_model
            return False, f"回應格式異常：{raw[:120]}"
        except Exception as exc:
            return False, str(exc)

    def analyze(
        self,
        match: TrackedMatch,
        quant: QuantSignal,
        fundamentals: MatchFundamentals,
    ) -> AIAnalysisResult:
        prompt = _build_prompt(match, quant, fundamentals)

        if self._use_gemini():
            raw_text, used_model = self._call_gemini(prompt)
        else:
            raw_text, used_model = self._call_openai_compatible(prompt, enable_web=True)

        parsed = _extract_json(raw_text)

        approved = bool(parsed.get("approved", False))
        confidence = int(parsed.get("confidence_score", 0))
        confidence = max(0, min(100, confidence))
        tier = str(parsed.get("confidence_tier", "REJECT")).upper()
        if tier not in {"HIGH", "MEDIUM", "REJECT"}:
            tier = "HIGH" if confidence >= 85 else ("MEDIUM" if approved else "REJECT")

        if not approved or confidence < self.settings.min_ai_confidence:
            approved = False
            tier = "REJECT"

        raw_side = str(parsed.get("recommended_side") or quant.recommended_side or "HOME").upper()
        side = "AWAY" if raw_side == "AWAY" else "HOME"

        expected_line = (
            quant.consensus_home_line if side == "HOME" else round(-quant.consensus_home_line, 2)
        )
        if abs(expected_line) < 1e-9:
            expected_line = 0.0
        line_str = format_line(expected_line)

        return AIAnalysisResult(
            approved=approved,
            confidence_score=confidence,
            confidence_tier=tier,  # type: ignore[arg-type]
            recommended_side=side,  # type: ignore[arg-type]
            recommended_line=line_str,
            summary=str(parsed.get("summary") or "完成五維深度解盤分析。"),
            fundamentals_note=str(parsed.get("fundamentals_note") or ""),
            odds_intent_note=str(parsed.get("odds_intent_note") or ""),
            match_script_note=str(parsed.get("match_script_note") or ""),
            key_reasons=[str(x) for x in (parsed.get("key_reasons") or [])][:4],
            risk_warnings=[str(x) for x in (parsed.get("risk_warnings") or [])][:3],
            veto_reason=str(parsed.get("veto_reason") or ""),
            raw_model=used_model,
        )


# Backward-compatible alias
GeminiAnalyzer = AIAnalyzer
