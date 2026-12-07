"""Client to fetch HKJC Football matches that offer Asian Handicap (HDC / 讓球盤)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from .models import HKJCMatch

logger = logging.getLogger(__name__)

HKJC_GRAPHQL_URL = "https://info.cld.hkjc.com/graphql/base/"

# GraphQL query for active HKJC football matches with HDC (讓球盤) pool
HKJC_HDC_QUERY = """
query matchList($startIndex: Int, $endIndex: Int, $oddsTypes: [OddsType]) {
  matches: matchList(
    startIndex: $startIndex
    endIndex: $endIndex
    oddsTypes: $oddsTypes
    featuredMatchesOnly: false
    tournIds: null
    fbOddsTypes: $oddsTypes
  ) {
    id
    frontEndId
    kickOffTime
    status
    homeTeam {
      name_ch
      name_en
    }
    awayTeam {
      name_ch
      name_en
    }
    tournament {
      code
      name_ch
      name_en
    }
    foPools(oddsTypes: $oddsTypes, filters: ["top"]) {
      oddsType
      status
      lines(status: ["DEFINED"]) {
        condition
      }
    }
  }
}
"""

DEFAULT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://bet.hkjc.com",
    "Referer": "https://bet.hkjc.com/ch/football/hdc",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


class HKJCClientError(RuntimeError):
    """Raised when HKJC match list cannot be retrieved."""


class HKJCClient:
    """Fetches only the match eligibility list (matches offering HDC) from HKJC."""

    def __init__(self, tz: ZoneInfo, timeout_seconds: float = 20.0) -> None:
        self.tz = tz
        self.timeout = timeout_seconds

    def fetch_hdc_matches(self, max_matches: int = 120) -> list[HKJCMatch]:
        """Return all upcoming HKJC football matches with an active HDC (讓球盤) pool."""
        payload = {
            "operationName": "matchList",
            "variables": {
                "startIndex": 1,
                "endIndex": max_matches,
                "oddsTypes": ["HDC"],
            },
            "query": HKJC_HDC_QUERY,
        }

        try:
            with httpx.Client(timeout=self.timeout, headers=DEFAULT_HEADERS, follow_redirects=True) as client:
                resp = client.post(HKJC_GRAPHQL_URL, json=payload)
                resp.raise_for_status()
                body = resp.json()
        except Exception as exc:
            raise HKJCClientError(f"無法連線馬會 GraphQL 介面：{exc}") from exc

        if "errors" in body and body["errors"]:
            raise HKJCClientError(f"馬會 GraphQL 回傳錯誤：{body['errors']}")

        raw_matches = (body.get("data") or {}).get("matches")
        if raw_matches is None:
            raise HKJCClientError("馬會回應格式異常：缺少 data.matches 欄位")

        results: list[HKJCMatch] = []
        for item in raw_matches:
            parsed = self._parse_match(item)
            if parsed is not None:
                results.append(parsed)

        logger.info("成功從馬會取得 %d 場有提供讓球盤 (HDC) 的賽事", len(results))
        return results

    def _parse_match(self, item: dict) -> Optional[HKJCMatch]:
        kickoff_raw = item.get("kickOffTime")
        if not kickoff_raw:
            return None

        pools = item.get("foPools") or []
        hdc_pool = next((p for p in pools if p.get("oddsType") == "HDC"), None)
        if not hdc_pool:
            return None

        try:
            kickoff = datetime.fromisoformat(kickoff_raw.replace("Z", "+00:00")).astimezone(self.tz)
        except ValueError:
            logger.debug("略過無法解析開賽時間的馬會賽事：%s", kickoff_raw)
            return None

        lines = hdc_pool.get("lines") or []
        hkjc_line = lines[0].get("condition") if lines and isinstance(lines[0], dict) else None

        home = item.get("homeTeam") or {}
        away = item.get("awayTeam") or {}
        tourn = item.get("tournament") or {}

        return HKJCMatch(
            hkjc_id=str(item.get("id", "")),
            front_end_id=str(item.get("frontEndId", "")),
            tournament_ch=str(tourn.get("name_ch", "")),
            tournament_en=str(tourn.get("name_en", "")),
            home_ch=str(home.get("name_ch", "")),
            home_en=str(home.get("name_en", "")),
            away_ch=str(away.get("name_ch", "")),
            away_en=str(away.get("name_en", "")),
            kickoff=kickoff,
            has_hdc=True,
            hkjc_hdc_line=str(hkjc_line) if hkjc_line else None,
        )
