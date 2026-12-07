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

# Exact whitelisted HKJC Football GraphQL query (do NOT strip fields — HKJC enforces query whitelisting)
HKJC_HDC_QUERY = """query matchList($startIndex: Int, $endIndex: Int,$startDate: String, $endDate: String, $matchIds: [String], $tournIds: [String], $fbOddsTypes: [FBOddsType]!, $fbOddsTypesM: [FBOddsType]!, $inplayOnly: Boolean, $featuredMatchesOnly: Boolean, $frontEndIds: [String], $earlySettlementOnly: Boolean, $showAllMatch: Boolean) {
    matches(startIndex: $startIndex,endIndex: $endIndex, startDate: $startDate, endDate: $endDate, matchIds: $matchIds, tournIds: $tournIds, fbOddsTypes: $fbOddsTypesM, inplayOnly: $inplayOnly, featuredMatchesOnly: $featuredMatchesOnly, frontEndIds: $frontEndIds, earlySettlementOnly: $earlySettlementOnly, showAllMatch: $showAllMatch) {
      id
      frontEndId
      matchDate
      kickOffTime
      status
      updateAt
      sequence
      esIndicatorEnabled
      homeTeam {
        id
        name_en
        name_ch
      }
      awayTeam {
        id
        name_en
        name_ch
      }
      tournament {
        id
        frontEndId
        nameProfileId
        isInteractiveServiceAvailable
        code
        name_en
        name_ch
      }
      isInteractiveServiceAvailable
      inplayDelay
      venue {
        code
        name_en
        name_ch
      }
      tvChannels {
        code
        name_en
        name_ch
      }
      liveEvents {
        id
        code
      }
      featureStartTime
      featureMatchSequence
      poolInfo {
        normalPools
        inplayPools
        sellingPools
        ntsInfo
        entInfo
        definedPools
      }
      runningResult {
        homeScore
        awayScore
        corner
        homeCorner
        awayCorner
      }
      runningResultExtra {
        homeScore
        awayScore
        corner
        homeCorner
        awayCorner
      }
      adminOperation {
        remark {
          typ
        }
      }
      foPools(fbOddsTypes: $fbOddsTypes) {
        id
        status
        oddsType
        instNo
        inplay
        name_ch
        name_en
        updateAt
        expectedSuspendDateTime
        lines {
          lineId
          status
          condition
          main
          combinations {
            combId
            str
            status
            offerEarlySettlement
            currentOdds
            selections {
              selId
              str
              name_ch
              name_en
            }
          }
        }
      }
    }
  }"""

DEFAULT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
}


class HKJCClientError(RuntimeError):
    """Raised when HKJC match list cannot be retrieved."""


class HKJCClient:
    """Fetches only the match eligibility list (matches offering HDC) from HKJC."""

    def __init__(self, tz: ZoneInfo, timeout_seconds: float = 25.0) -> None:
        self.tz = tz
        self.timeout = timeout_seconds

    def fetch_hdc_matches(self) -> list[HKJCMatch]:
        """Return all upcoming HKJC football matches with an active HDC (讓球盤) pool."""
        payload = {
            "query": HKJC_HDC_QUERY,
            "variables": {
                "fbOddsTypes": ["HDC"],
                "fbOddsTypesM": ["HDC"],
                "startDate": None,
                "endDate": None,
                "tournIds": None,
                "matchIds": None,
                "featuredMatchesOnly": False,
                "frontEndIds": None,
                "earlySettlementOnly": False,
                "showAllMatch": False,
                "startIndex": None,
                "endIndex": None,
            },
        }

        try:
            with httpx.Client(timeout=self.timeout, headers=DEFAULT_HEADERS, follow_redirects=True) as client:
                resp = client.post(HKJC_GRAPHQL_URL, json=payload)
                if resp.status_code >= 400:
                    raise HKJCClientError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                body = resp.json()
        except HKJCClientError:
            raise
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
        pool_info = item.get("poolInfo") or {}
        selling_pools = pool_info.get("sellingPools") or []
        normal_pools = pool_info.get("normalPools") or []

        if not hdc_pool and "HDC" not in selling_pools and "HDC" not in normal_pools:
            return None

        try:
            kickoff = datetime.fromisoformat(kickoff_raw.replace("Z", "+00:00")).astimezone(self.tz)
        except ValueError:
            logger.debug("略過無法解析開賽時間的馬會賽事：%s", kickoff_raw)
            return None

        hkjc_line: Optional[str] = None
        if hdc_pool:
            lines = hdc_pool.get("lines") or []
            main_line = next((ln for ln in lines if isinstance(ln, dict) and ln.get("main")), None)
            chosen = main_line or (lines[0] if lines and isinstance(lines[0], dict) else None)
            if chosen and chosen.get("condition"):
                hkjc_line = str(chosen["condition"])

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
            hkjc_hdc_line=hkjc_line,
        )
