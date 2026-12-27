"""Active network health & real Google GeoIP probe for Antigravity Net Guard."""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Iterable

import requests

GEMINI_WEB_URL = "https://gemini.google.com/"
GOOGLE_AI_URLS = (
    "https://daily-cloudcode-pa.googleapis.com/",
    "https://generativelanguage.googleapis.com/",
)
TRACE_URLS = (
    "https://www.cloudflare.com/cdn-cgi/trace",
    "https://1.1.1.1/cdn-cgi/trace",
)
GEO_BLOCK_BODY_MARKERS = (
    "user location is not supported",
    "region is not supported",
    "location is not supported for the api use",
    "isn't currently supported in your country",
    "gemini isn't available",
)

# Google WIZ_global_data embeds ISO 3166-1 alpha-3 country codes as 2,1,200,"USA"
GOOGLE_WIZ_ALPHA3_RE = re.compile(r'2,1,200,"([A-Z]{3})"')

ALPHA3_TO_ALPHA2: dict[str, str] = {
    "IRN": "IR",
    "CHN": "CN",
    "HKG": "HK",
    "MAC": "MO",
    "RUS": "RU",
    "PRK": "KP",
    "SYR": "SY",
    "BLR": "BY",
    "CUB": "CU",
    "USA": "US",
    "JPN": "JP",
    "SGP": "SG",
    "TWN": "TW",
    "KOR": "KR",
    "GBR": "GB",
    "DEU": "DE",
    "FRA": "FR",
    "NLD": "NL",
    "CAN": "CA",
    "AUS": "AU",
    "IND": "IN",
    "BRA": "BR",
    "MYS": "MY",
    "THA": "TH",
    "VNM": "VN",
    "PHL": "PH",
    "IDN": "ID",
    "TUR": "TR",
    "ARE": "AE",
    "CHE": "CH",
    "SWE": "SE",
    "NOR": "NO",
    "FIN": "FI",
    "IRL": "IE",
    "ITA": "IT",
    "ESP": "ES",
    "POL": "PL",
    "UKR": "UA",
    "ZAF": "ZA",
    "MEX": "MX",
    "ARG": "AR",
    "NZL": "NZ",
}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class ProbeResult:
    ok: bool
    kind: str  # "ok" | "geo_blocked" | "google_unreachable" | "proxy_error" | "timeout"
    country: str = ""
    ip: str = ""
    latency_ms: int = 0
    detail: str = ""


def _parse_cf_trace(text: str) -> tuple[str, str]:
    loc = ""
    ip = ""
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if k == "loc":
            loc = v.upper()
        elif k == "ip":
            ip = v
    return loc, ip


def parse_google_country_from_html(html: str) -> tuple[str, str]:
    """Extract Google's own GeoIP country from gemini.google.com HTML.

    Returns (alpha2, alpha3), e.g. ('IR', 'IRN') or ('US', 'USA'), or ('', '').
    """
    m = GOOGLE_WIZ_ALPHA3_RE.search(html or "")
    if not m:
        return "", ""
    alpha3 = m.group(1).upper()
    alpha2 = ALPHA3_TO_ALPHA2.get(alpha3, alpha3[:2])
    return alpha2, alpha3


def _request_with_tun_fallback(
    session: requests.Session,
    url: str,
    proxies: dict[str, str],
    timeout_sec: float,
    allow_direct_fallback: bool = True,
) -> tuple[requests.Response, bool]:
    """Perform GET via explicit proxy; if proxy port refuses connection, optionally fall back to TUN direct."""
    try:
        resp = session.get(url, proxies=proxies, timeout=timeout_sec)
        return resp, False
    except requests.exceptions.ProxyError:
        if allow_direct_fallback and proxies:
            resp = session.get(url, proxies={}, timeout=timeout_sec)
            return resp, True
        raise


def probe_health(
    proxy_url: str,
    blocked_countries: Iterable[str],
    timeout_sec: float = 6.0,
) -> ProbeResult:
    """Verify Google's OWN GeoIP region (via gemini.google.com) and Google AI API reachability."""
    blocked_set = {c.strip().upper() for c in blocked_countries if c and c.strip()}
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}
    start_ts = time.perf_counter()

    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": BROWSER_UA})

    used_tun_fallback = False
    google_country = ""
    google_alpha3 = ""
    ip = ""

    try:
        # 1. Primary truth: ask Google Gemini directly for Google's own GeoIP verdict.
        # This catches datacenter IPs that Cloudflare thinks are US/SG while Google flags as IRN/CHN/HKG.
        try:
            gem_resp, used_tun_fallback = _request_with_tun_fallback(
                session,
                GEMINI_WEB_URL,
                proxies=proxies,
                timeout_sec=timeout_sec,
                allow_direct_fallback=True,
            )
            elapsed_ms = int((time.perf_counter() - start_ts) * 1000)
            final_url = (gem_resp.url or "").lower()
            if "/sorry/" in final_url:
                return ProbeResult(
                    ok=False,
                    kind="geo_blocked",
                    country="CAPTCHA",
                    ip=ip,
                    latency_ms=elapsed_ms,
                    detail="Google flagged IP with /sorry captcha",
                )
            body = gem_resp.text or ""
            body_lower = body.lower()

            google_country, google_alpha3 = parse_google_country_from_html(body)
            if google_country and (
                google_country in blocked_set or google_alpha3 in blocked_set
            ):
                return ProbeResult(
                    ok=False,
                    kind="geo_blocked",
                    country=google_country,
                    ip=ip,
                    latency_ms=elapsed_ms,
                    detail=f"Google GeoIP blocked: {google_alpha3} ({google_country})",
                )

            if any(marker in body_lower for marker in GEO_BLOCK_BODY_MARKERS):
                return ProbeResult(
                    ok=False,
                    kind="geo_blocked",
                    country=google_country or "BLOCKED",
                    ip=ip,
                    latency_ms=elapsed_ms,
                    detail=f"Gemini page reports unsupported region ({google_alpha3 or '?'})",
                )

            if gem_resp.status_code >= 500:
                return ProbeResult(
                    ok=False,
                    kind="google_unreachable",
                    country=google_country,
                    ip=ip,
                    latency_ms=elapsed_ms,
                    detail=f"gemini.google.com HTTP {gem_resp.status_code}",
                )
        except requests.exceptions.ProxyError as exc:
            return ProbeResult(
                ok=False,
                kind="proxy_error",
                latency_ms=int((time.perf_counter() - start_ts) * 1000),
                detail=f"Proxy error on gemini.google.com: {exc}",
            )
        except requests.RequestException as exc:
            err_str = str(exc)
            if "/sorry/" in err_str.lower():
                return ProbeResult(
                    ok=False,
                    kind="geo_blocked",
                    country="CAPTCHA",
                    latency_ms=int((time.perf_counter() - start_ts) * 1000),
                    detail=f"Google /sorry captcha during TLS/redirect: {err_str[:120]}",
                )
            return ProbeResult(
                ok=False,
                kind="timeout",
                latency_ms=int((time.perf_counter() - start_ts) * 1000),
                detail=f"gemini.google.com unreachable: {exc}",
            )

        active_proxies = {} if used_tun_fallback else proxies

        # 2. If Google did not embed a country code, fall back to Cloudflare trace for geo check.
        if not google_country:
            for trace_url in TRACE_URLS:
                try:
                    trace_resp = session.get(trace_url, proxies=active_proxies, timeout=timeout_sec)
                    if trace_resp.status_code == 200 and "loc=" in trace_resp.text:
                        cf_country, ip = _parse_cf_trace(trace_resp.text)
                        google_country = cf_country
                        if cf_country and cf_country in blocked_set:
                            return ProbeResult(
                                ok=False,
                                kind="geo_blocked",
                                country=cf_country,
                                ip=ip,
                                latency_ms=int((time.perf_counter() - start_ts) * 1000),
                                detail=f"Blocked exit country (CF fallback): {cf_country}",
                            )
                        break
                except requests.RequestException:
                    continue

        # 3. Verify Google AI / CloudCode API endpoint TLS + non-5xx reachability
        ai_last_err = ""
        for ai_url in GOOGLE_AI_URLS:
            try:
                ai_resp = session.get(ai_url, proxies=active_proxies, timeout=timeout_sec)
                body_lower = (ai_resp.text or "").lower()
                total_ms = int((time.perf_counter() - start_ts) * 1000)

                if any(marker in body_lower for marker in GEO_BLOCK_BODY_MARKERS):
                    return ProbeResult(
                        ok=False,
                        kind="geo_blocked",
                        country=google_country,
                        ip=ip,
                        latency_ms=total_ms,
                        detail=f"Google AI geo-blocked ({google_alpha3 or google_country}, HTTP {ai_resp.status_code})",
                    )

                if ai_resp.status_code < 500:
                    mode_note = " via TUN" if used_tun_fallback else ""
                    region_label = google_alpha3 or google_country or "?"
                    return ProbeResult(
                        ok=True,
                        kind="ok",
                        country=google_country,
                        ip=ip,
                        latency_ms=total_ms,
                        detail=f"OK (Google GeoIP={region_label}, HTTP {ai_resp.status_code}{mode_note})",
                    )
                ai_last_err = f"{ai_url} returned HTTP {ai_resp.status_code}"
            except requests.RequestException as exc:
                ai_last_err = f"{ai_url} error: {exc}"

        return ProbeResult(
            ok=False,
            kind="google_unreachable",
            country=google_country,
            ip=ip,
            latency_ms=int((time.perf_counter() - start_ts) * 1000),
            detail=f"Google AI endpoints unreachable: {ai_last_err}",
        )
    finally:
        session.close()
