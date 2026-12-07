"""Universal AI strict veto & fundamental analyzer (OpenRouter / DeepSeek / OpenAI / Gemini)."""

from __future__ import annotations

import json
import logging
import re

from .config import Settings
from .models import AIAnalysisResult, MatchFundamentals, QuantSignal, TrackedMatch
from .quant_filter import format_line

logger = logging.getLogger(__name__)


SYSTEM_INSTRUCTION = """你是一位極度重視「命中率」與「防爆冷排雷」的職業足球亞盤（讓球盤）分析審查官。
你的任務不是硬推比賽，而是根據外圍大莊賠率走勢、臨場首發名單、傷停紀錄與聯賽積分近況，判斷這場候選賽事是否值得推送給用戶。

審查原則（嚴格遵守）：
1. 用戶追求「高命中率」，接受低水，不考慮馬會水錢或滑價，只在乎「大莊共識 + 基本面 + 首發陣容」三方高度一致、爆冷機率低的場次。
2. 你擁有「一票否決權」：只要發現以下任一重大紅旗，請果斷設 approved=false 否決：
   - 推薦方臨場大幅輪換（主力前鋒/核心中場/主力門將休戰）
   - 推薦方有嚴重關鍵傷停，或對手雖排名較低但近況極強且全主力出擊
   - 強隊賽程極度密集（明顯留力）而盤口支撐不夠強
   - 基本面與外圍大莊推薦方向存在嚴重矛盾
3. 如果數據顯示三方一致且無明顯地雷，才設 approved=true，並給予客觀的信心分數（75-95）。
4. 所有文字輸出必須使用簡潔、專業的繁體中文（香港足球慣用語，如「讓球盤」、「主隊」、「客隊」、「首發」、「傷停」）。
5. 必須嚴格輸出純 JSON，不要附加任何額外解釋或 Markdown 圍欄。"""


def _build_prompt(
    match: TrackedMatch,
    quant: QuantSignal,
    fundamentals: MatchFundamentals,
) -> str:
    pick_team_name = (
        f"{match.home_team_ch} ({match.home_team})"
        if quant.recommended_side == "HOME"
        else f"{match.away_team_ch} ({match.away_team})"
    )
    pick_line_str = format_line(quant.recommended_line)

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
        f"得失球差 {fundamentals.home_goals_diff}，近況 {fundamentals.home_form or '未知'}"
        if fundamentals.home_rank is not None
        else "暫無積分榜資料"
    )
    away_standing = (
        f"排名第 {fundamentals.away_rank}，積分 {fundamentals.away_points}，"
        f"得失球差 {fundamentals.away_goals_diff}，近況 {fundamentals.away_form or '未知'}"
        if fundamentals.away_rank is not None
        else "暫無積分榜資料"
    )

    return f"""請審查以下亞盤候選賽事，並嚴格按指定 JSON 結構回覆：

【賽事資訊】
- 聯賽：{match.league_name}（{'五大聯賽' if match.is_big5 else '日間讓球賽事'}）
- 對賽：{match.home_team_ch} ({match.home_team}) vs {match.away_team_ch} ({match.away_team})
- 開賽時間（香港時間）：{match.kickoff.strftime('%Y-%m-%d %H:%M')}

【外圍大莊量化訊號】
- 候選方向：{quant.recommended_side} -> {pick_team_name} {pick_line_str}
- 大莊平均賠率：{quant.avg_pick_odds:.2f}（共 {quant.bookmaker_count} 間大莊，價差 {quant.odds_spread:.2f}）
- 臨場賠率變化（T-50m -> T-15m）：{'已升盤支持' if quant.line_upgraded else f'賠率下降 {quant.odds_drop:+.2f}'}
- 各大莊報價：{' | '.join(quant.quotes_summary)}
- 量化初篩評分：{quant.score} / 100
- 量化亮點：{'；'.join(quant.reasons)}

【基本面與臨場陣容】
- 主隊積分與近況：{home_standing}
- 客隊積分與近況：{away_standing}
- 主隊首發：{home_lineup_txt}
- 客隊首發：{away_lineup_txt}
- 主隊傷停：{home_inj}
- 客隊傷停：{away_inj}

請輸出以下 JSON 格式：
{{
  "approved": true 或 false,
  "confidence_score": 0 到 100 的整數,
  "confidence_tier": "HIGH" 或 "MEDIUM" 或 "REJECT",
  "recommended_side": "{quant.recommended_side}",
  "recommended_line": "{pick_line_str}",
  "summary": "一句話總結核心判斷（35字內）",
  "key_reasons": ["重點理由1", "重點理由2", "重點理由3"],
  "risk_warnings": ["主要風險點1（如無重大風險可寫防範早段意外等）"],
  "veto_reason": "若 approved=false 請說明具體否決原因，否則留空字串"
}}"""


def _extract_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    # Fallback: locate the first JSON object if extra prose surrounds it
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


class AIAnalyzer:
    """Supports any OpenAI-compatible API (OpenRouter, DeepSeek, Groq, Qwen) plus Gemini."""

    def __init__(self, settings: Settings, timeout_seconds: float = 45.0) -> None:
        self.settings = settings
        self.timeout = timeout_seconds
        self._gemini_client = None

    def _use_gemini(self) -> bool:
        if self.settings.ai_provider == "gemini":
            return True
        # Auto-detect legacy Gemini-only config if AI_API_KEY was not explicitly provided
        return bool(self.settings.gemini_api_key and self.settings.ai_api_key == self.settings.gemini_api_key and self.settings.ai_provider == "gemini")

    def _call_openai_compatible(self, prompt: str) -> tuple[str, str]:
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
        payload = {
            "model": self.settings.ai_model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_INSTRUCTION},
                {"role": "user", "content": prompt},
            ],
        }

        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            # Some free OpenRouter models reject response_format; retry once without it
            if resp.status_code == 400 and "response_format" in resp.text:
                payload.pop("response_format", None)
                resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"AI 回應缺少 choices：{data}")
        content = (choices[0].get("message") or {}).get("content") or "{}"
        return str(content), self.settings.ai_model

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
        assert quant.recommended_side is not None, "QuantSignal must have a recommended_side"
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

        side = quant.recommended_side
        line_str = str(parsed.get("recommended_line") or format_line(quant.recommended_line))

        return AIAnalysisResult(
            approved=approved,
            confidence_score=confidence,
            confidence_tier=tier,  # type: ignore[arg-type]
            recommended_side=side,
            recommended_line=line_str,
            summary=str(parsed.get("summary") or "外圍大莊與基本面一致支持。"),
            key_reasons=[str(x) for x in (parsed.get("key_reasons") or [])][:4],
            risk_warnings=[str(x) for x in (parsed.get("risk_warnings") or [])][:3],
            veto_reason=str(parsed.get("veto_reason") or ""),
            raw_model=used_model,
        )


# Backward-compatible alias
GeminiAnalyzer = AIAnalyzer
