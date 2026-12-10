"""v2 Deep AI Football Analyst (OpenRouter / DeepSeek / OpenAI / Gemini).

Performs comprehensive 5-dimension pre-match analysis:
1. Fundamentals & home/away split form + H2H
2. Official starting lineups & injuries
3. Asian Handicap 3-stage line/water movement
4. William Hill & European 1X2 odds adjustment intent (Euro-Asian comparison: 阻上/誘下/共振)
5. High-hit-rate risk vetting (approves only high-conviction picks; generates clear brief for skipped matches)
"""

from __future__ import annotations

import json
import logging
import re

from .config import Settings
from .models import AIAnalysisResult, MatchFundamentals, QuantSignal, TrackedMatch
from .quant_filter import describe_handicap_zh, format_line, parse_hkjc_hdc_condition

logger = logging.getLogger(__name__)


SYSTEM_INSTRUCTION = """你是一位資深職業足球亞盤（讓球盤）與歐賠解盤分析師，專精於結合「基本面、主客近況、歷史交鋒（H2H）、首發傷停、亞盤三段升降盤，以及威廉希爾（William Hill）與主流歐賠的變賠意圖」來篩選高命中率場次。

你的工作流程（必須逐項嚴謹推理）：
1. 【基本面與近況】：對比雙方聯賽排名、主場／客場分拆表現、近 5 場攻防效率與入失球、歷史交鋒往績（H2H）及戰意。
2. 【首發與傷停】：核對官方首發陣容與傷停名單，判斷強隊有否大幅輪換、核心攻防球員是否缺陣。
3. 【亞盤升降盤解讀】：觀察早盤→中盤→臨場的讓球盤口與水錢變化，辨識真實資金流入（一致降水／升盤）還是退盤升水。
4. 【威廉希爾與歐亞轉換意圖】：重點剖析威廉希爾（或主流歐賠）主勝／和局／客勝的調整方向與聯動關係，並對照「歐賠折算理論盤口 vs 實際亞盤深淺」：
   - 歐賠降勝賠＋抬平負賠，且亞盤同步降水／升盤 → 真實看好（歐亞共振）；
   - 歐賠不動或升勝賠，但亞盤強行升盤／低水 → 警惕造熱誘上；
   - 歐賠壓低和局賠率，但強隊讓球偏深 → 需防平局失分或贏波輸盤。
5. 【高命中率決策（寧缺毋濫）】：
   - 用戶追求高命中率、接受低水，只在乎買中率高、爆冷機率低。
   - 若基本面、盤口與威廉變賠意圖**高度一致且無重大紅旗** → `approved: true`，可自由選擇你認為勝算最高的一方（主隊或客隊皆可，不必盲從低水方！若下盤受讓更穩亦可推薦受讓方），並給出 76–95 信心分。
   - 若盤口模糊、歐亞矛盾、威廉變賠有誘盤嫌疑、首發輪換或基本面不穩 → 果斷設 `approved: false`，並在 `veto_reason` 與 `odds_intent_note` 寫清楚為何略過，這段內容會作為「略過場次簡報」推給用戶參考。

輸出規定：
- 【嚴格防錯規則】亞盤正負號不可搞反：負數（如 -0.75、-1.25）永遠代表「讓球方（上盤）」；正數（如 +0.75、+1.25）永遠代表「受讓方（下盤）」。請嚴格依照下方【讓球／受讓關係】欄位作答，嚴禁顛倒主客讓球方！
- 全部文字使用專業、簡潔的香港繁體中文足球術語（如「讓球盤」、「上盤／下盤」、「主客和」、「威廉希爾」、「升盤降水」、「阻上」、「誘盤」）。
- 嚴格輸出純 JSON，不要附加任何額外解釋或 Markdown 圍欄。"""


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
        else "暫未公佈官方首發"
    )
    away_lineup_txt = (
        f"陣型 {fundamentals.away_lineup.formation} | 首發：{', '.join(fundamentals.away_lineup.starters)}"
        if fundamentals.away_lineup and fundamentals.away_lineup.starters
        else "暫未公佈官方首發"
    )

    home_inj = ", ".join(fundamentals.home_injuries) if fundamentals.home_injuries else "無已知重大傷停"
    away_inj = ", ".join(fundamentals.away_injuries) if fundamentals.away_injuries else "無已知重大傷停"

    home_standing = (
        f"排名第 {fundamentals.home_rank}，積分 {fundamentals.home_points}，"
        f"得失球差 {fundamentals.home_goals_diff}，近期戰績 {fundamentals.home_form or '未知'}"
        if fundamentals.home_rank is not None
        else f"近期戰績 {fundamentals.home_form or '暫無積分榜資料'}"
    )
    away_standing = (
        f"排名第 {fundamentals.away_rank}，積分 {fundamentals.away_points}，"
        f"得失球差 {fundamentals.away_goals_diff}，近期戰績 {fundamentals.away_form or '未知'}"
        if fundamentals.away_rank is not None
        else f"近期戰績 {fundamentals.away_form or '暫無積分榜資料'}"
    )

    h2h_text = "；".join(fundamentals.h2h_records) if fundamentals.h2h_records else "暫無近期對賽紀錄"

    return f"""請對以下馬會讓球賽事進行全面深度解盤，並嚴格按指定 JSON 格式回覆：

【一、賽事基本資料】
- 聯賽：{match.league_name}（{'五大聯賽' if match.is_big5 else '日間讓球賽事'}）
- 主隊：{match.home_team_ch} ({match.home_team})
- 客隊：{match.away_team_ch} ({match.away_team})
- 開賽時間（香港時間）：{match.kickoff.strftime('%Y-%m-%d %H:%M')}
- 【讓球／受讓關係（外圍主盤，嚴禁顛倒）】：{handicap_desc}
- {hkjc_anchor_txt}

【二、亞盤升降、威廉希爾與歐亞賠率走勢】
- 亞盤三段軌跡（早盤→中盤→臨場）：{quant.ah_trajectory}
- 威廉希爾歐賠走勢：{quant.william_hill_trajectory}
- 主流歐賠均價走勢：{quant.euro_consensus_trajectory}
- 歐亞轉換對照：{quant.euro_asian_comparison}
- 大小球市場背景：{quant.ou_summary}
- 當前各大莊亞盤報價：{' | '.join(quant.quotes_summary)}
- 量化初評參考：{quant.score}/100（低水傾向方：{quant.recommended_side or '無'}，均賠 {quant.avg_pick_odds:.2f}；{'；'.join(quant.reasons) or '無特別異動'}）

【三、基本面、主客近況與對賽往績】
- 主隊總排名與近況：{home_standing}
- 主隊主場分拆：{fundamentals.home_home_record or '暫無'}
- 主隊近 5 場表現：{fundamentals.home_last5_summary or '暫無'}
- 客隊總排名與近況：{away_standing}
- 客隊客場分拆：{fundamentals.away_away_record or '暫無'}
- 客隊近 5 場表現：{fundamentals.away_last5_summary or '暫無'}
- 雙方攻防與數據對比：{fundamentals.comparison_summary or '暫無'}
- 統計模型勝率分佈：{fundamentals.prediction_percents or '暫無'}（參考建議：{fundamentals.prediction_advice or '無'}）
- 歷史交鋒 (H2H)：{h2h_text}

【四、臨場首發與傷停】
- 主隊首發：{home_lineup_txt}
- 客隊首發：{away_lineup_txt}
- 主隊傷停：{home_inj}
- 客隊傷停：{away_inj}

請輸出純 JSON（所有欄位必填）：
{{
  "approved": true 或 false,
  "confidence_score": 0 到 100 的整數,
  "confidence_tier": "HIGH" 或 "MEDIUM" 或 "REJECT",
  "recommended_side": "HOME" 或 "AWAY",
  "recommended_line": "對應所選方向的讓球盤口，例如 {home_line_str}（若選主隊）或 {away_line_str}（若選客隊）",
  "summary": "一句話總結核心結論（40字內）",
  "fundamentals_note": "精準簡評雙方主客近況、攻防差距、H2H 與首發傷停（60字內）",
  "odds_intent_note": "精準剖析亞盤升降盤與威廉希爾／歐賠變賠意圖（阻上、誘盤、防平或歐亞共振，70字內）",
  "key_reasons": ["重點理據1", "重點理據2", "重點理據3"],
  "risk_warnings": ["主要風險點1", "主要風險點2"],
  "veto_reason": "若 approved=false，具體說明為何建議略過（50字內）；若 approved=true 留空字串"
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
    """Supports any OpenAI-compatible API (OpenRouter, DeepSeek, Groq, Qwen) plus Gemini."""

    def __init__(self, settings: Settings, timeout_seconds: float = 55.0) -> None:
        self.settings = settings
        self.timeout = timeout_seconds
        self._gemini_client = None

    def _use_gemini(self) -> bool:
        return self.settings.ai_provider == "gemini"

    def _call_openai_compatible(
        self,
        prompt: str,
        system_instruction: str = SYSTEM_INSTRUCTION,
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

        # Build candidate models: configured model first, plus automatic OpenRouter free router fallback
        models_to_try = [self.settings.ai_model]
        if "openrouter.ai" in self.settings.ai_base_url.lower() and "openrouter/free" not in models_to_try:
            models_to_try.append("openrouter/free")

        last_error: Exception | None = None
        for model_slug in models_to_try:
            payload = {
                "model": model_slug,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": prompt},
                ],
            }
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(url, headers=headers, json=payload)
                    # Some free models reject response_format; retry once without it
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

    def health_check(self) -> tuple[bool, str]:
        """Run a tiny JSON ping to verify AI API key & model are live."""
        ping_prompt = '請只回覆純 JSON：{"ok": true}'
        try:
            if self._use_gemini():
                raw, used_model = self._call_gemini(ping_prompt)
            else:
                raw, used_model = self._call_openai_compatible(
                    ping_prompt, system_instruction="你是一個測試助手，只輸出合法 JSON。"
                )
            parsed = _extract_json(raw)
            if parsed.get("ok") is True or isinstance(parsed, dict):
                return True, used_model
            return False, f"回應格式異常：{raw[:120]}"
        except Exception as exc:
            return False, str(exc)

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
                temperature=0.2,
            ),
        )
        return str(response.text or "{}"), model_name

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
            raw_text, used_model = self._call_openai_compatible(prompt)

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
            summary=str(parsed.get("summary") or "完成深度解盤分析。"),
            fundamentals_note=str(parsed.get("fundamentals_note") or ""),
            odds_intent_note=str(parsed.get("odds_intent_note") or ""),
            key_reasons=[str(x) for x in (parsed.get("key_reasons") or [])][:4],
            risk_warnings=[str(x) for x in (parsed.get("risk_warnings") or [])][:3],
            veto_reason=str(parsed.get("veto_reason") or ""),
            raw_model=used_model,
        )


# Backward-compatible alias
GeminiAnalyzer = AIAnalyzer
