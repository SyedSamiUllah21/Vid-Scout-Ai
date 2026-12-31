"""Live keyword data for the Keyword Explorer — real numbers only, no AI guesses.

Sources (all fetched at request time):
  * YouTube search results page — the top ~20 videos for the keyword with their real
    view counts, upload age and channel (no API quota used).
  * YouTube autocomplete — the related searches YouTube itself suggests, in its order.
  * Google Trends (YouTube search) — 12-month interest curve for the trend direction,
    when Google answers (it rate-limits automated requests).

What is NOT available from any free source is an exact "monthly searches" number (that
needs a Google Ads account). Instead, demand is measured from what people actually
watch for the keyword: the median views of its top videos and how fast recent uploads
gain views.

Scores are simple formulas over those numbers (see score_keyword) so every value on
the page can be explained.
"""
from __future__ import annotations

import json
import logging
import math
import re
import statistics
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

logger = logging.getLogger("yt-researcher.keyword_data")

_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}
_COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAI"}   # skip the EU cookie-consent page
_VIDEOS_ONLY = "EgIQAQ%253D%253D"                    # YouTube search filter: Type = Video

_session = requests.Session()
_session.headers.update(_HEADERS)


# ── Parsing helpers (unit-tested) ─────────────────────────────────────────────

def parse_views(text: str | None) -> int | None:
    """'3,688,621 views' -> 3688621, '1.2M views' -> 1200000, 'No views' -> 0."""
    if not text:
        return None
    t = text.lower().replace(",", "").strip()
    if t.startswith("no view"):
        return 0
    m = re.search(r"([\d.]+)\s*([kmb]?)", t)
    if not m:
        return None
    n = float(m.group(1))
    n *= {"k": 1e3, "m": 1e6, "b": 1e9}.get(m.group(2), 1)
    return int(n)


_AGE_UNITS = {"second": 1 / 86400, "minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7,
              "month": 30.4, "mo": 30.4, "year": 365, "y": 365, "d": 1, "w": 7, "h": 1 / 24}


def parse_age_days(text: str | None) -> float | None:
    """'5mo ago' -> 152, '2 weeks ago' -> 14, 'Streamed 3 days ago' -> 3, '1y ago' -> 365."""
    if not text:
        return None
    m = re.search(r"(\d+)\s*(second|minute|hour|day|week|month|year|mo|y|d|w|h)s?\b", text.lower())
    if not m:
        return None
    return int(m.group(1)) * _AGE_UNITS[m.group(2)]


def fmt_count(n: float | int | None) -> str:
    """1234 -> '1.2K', 3688621 -> '3.7M'."""
    if n is None:
        return "n/a"
    n = float(n)
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            v = n / div
            return f"{v:.1f}".rstrip("0").rstrip(".") + suf
    return str(int(n))


def _walk_videos(obj, out: list):
    if isinstance(obj, dict):
        if "videoRenderer" in obj:
            out.append(obj["videoRenderer"])
            return
        for v in obj.values():
            _walk_videos(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_videos(v, out)


def parse_search_page(html: str) -> dict:
    """Pull the video list out of a YouTube results page."""
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        raise ValueError("YouTube results page had no ytInitialData")
    data = json.loads(m.group(1))
    renderers: list = []
    _walk_videos(data, renderers)
    videos = []
    for v in renderers:
        views = parse_views((v.get("viewCountText") or {}).get("simpleText")
                            or "".join(r.get("text", "") for r in (v.get("viewCountText") or {}).get("runs", [])))
        age = parse_age_days((v.get("publishedTimeText") or {}).get("simpleText"))
        if views is None:
            continue                      # live streams / upcoming premieres have no view count
        videos.append({
            "title":   "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs", [])),
            "channel": ((v.get("ownerText") or {}).get("runs") or [{}])[0].get("text", ""),
            "views":   views,
            "age_days": age,
            "video_id": v.get("videoId", ""),
        })
    est = data.get("estimatedResults")
    return {"estimated_results": int(est) if str(est or "").isdigit() else None, "videos": videos}


# ── Live fetchers ─────────────────────────────────────────────────────────────

def youtube_search(query: str, timeout: float = 10) -> dict:
    url = ("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query)
           + "&sp=" + _VIDEOS_ONLY)
    resp = _session.get(url, cookies=_COOKIES, timeout=timeout)
    resp.raise_for_status()
    return parse_search_page(resp.text)


def youtube_autocomplete(query: str, timeout: float = 5) -> list[str]:
    resp = _session.get("https://suggestqueries.google.com/complete/search",
                        params={"client": "firefox", "ds": "yt", "q": query}, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    return [s for s in (data[1] if len(data) > 1 else []) if isinstance(s, str)]


def google_trends_change(keyword: str) -> dict | None:
    """12-month YouTube-search interest from Google Trends. Returns the % change of the
    last 4 weeks vs the 8 weeks before, or None if Google refused (it rate-limits)."""
    try:
        from pytrends.request import TrendReq
        py = TrendReq(hl="en-US", tz=0, timeout=(5, 10), retries=0)
        py.build_payload([keyword[:100]], timeframe="today 12-m", gprop="youtube")
        df = py.interest_over_time()
        if df is None or df.empty or keyword[:100] not in df:
            return None
        series = [float(x) for x in df[keyword[:100]].tolist()]
        if len(series) < 12 or max(series) == 0:
            return None
        recent, before = series[-4:], series[-12:-4]
        before_avg = sum(before) / len(before)
        recent_avg = sum(recent) / len(recent)
        change = None if before_avg == 0 else round((recent_avg - before_avg) / before_avg * 100)
        return {"change_pct": change, "interest_now": round(recent_avg), "peak": max(series),
                "url": "https://trends.google.com/trends/explore?date=today%2012-m&gprop=youtube&q="
                       + urllib.parse.quote(keyword)}
    except Exception as exc:
        logger.info(f"[KeywordData] Google Trends unavailable for '{keyword}': {exc}")
        return None


# ── Scoring (unit-tested) ─────────────────────────────────────────────────────

def _log_scale(v: float, lo: float = 2, hi: float = 7) -> float:
    """100 views -> 0, 10M views -> 100 (log10 scale)."""
    if v <= 0:
        return 0.0
    return max(0.0, min(100.0, (math.log10(v) - lo) / (hi - lo) * 100))


def score_keyword(videos: list[dict]) -> dict:
    """Turn the top search results into demand / competition / freshness / opportunity.

    demand       = log scale of the MEDIAN views of the top results (100 -> 0, 10M -> 100)
    competition  = 60% log scale of the 75th-percentile views + 40% share of results with 100K+ views
    freshness    = share of the top results uploaded in the last 90 days
    opportunity  = 45% demand + 30% freshness + 25% (100 - competition)
    """
    views = sorted(v["views"] for v in videos)
    if not views:
        return {"n": 0}
    n = len(views)
    median = statistics.median(views)
    p75 = views[min(n - 1, int(round(0.75 * (n - 1))))]
    big = sum(1 for v in views if v >= 100_000)
    recent = [v for v in videos if v.get("age_days") is not None and v["age_days"] <= 90]
    per_day = [v["views"] / max(v["age_days"], 1) for v in recent]
    demand = _log_scale(median)
    competition = 0.6 * _log_scale(p75) + 0.4 * (big / n * 100)
    freshness = len(recent) / n * 100
    opportunity = 0.45 * demand + 0.30 * freshness + 0.25 * (100 - competition)
    return {
        "n": n, "median_views": int(median), "p75_views": int(p75), "big_videos": big,
        "recent_videos": len(recent),
        "recent_views_per_day": int(statistics.median(per_day)) if per_day else 0,
        "demand": round(demand), "competition": round(competition),
        "freshness": round(freshness), "opportunity": round(opportunity),
    }


def demand_label(score: int) -> str:
    return "Very High" if score >= 70 else "High" if score >= 50 else "Medium" if score >= 30 else "Low"


def competition_label(score: int) -> str:
    return "High" if score >= 65 else "Medium" if score >= 40 else "Low"


def opportunity_label(score: int) -> str:
    return ("Great opportunity" if score >= 65 else "Good opportunity" if score >= 50
            else "Fair opportunity" if score >= 35 else "Tough keyword")


def trend_from(trends: dict | None, stats: dict) -> tuple[str, str]:
    """Rising / Stable / Declining, from Google Trends when available, otherwise from how
    many top results are fresh uploads."""
    if trends and trends.get("change_pct") is not None:
        c = trends["change_pct"]
        status = "Rising" if c >= 15 else "Declining" if c <= -15 else "Stable"
        return status, f"{'+' if c >= 0 else ''}{c}% YouTube searches, last 4 weeks vs the 8 before (Google Trends)"
    n, r = stats.get("n", 0), stats.get("recent_videos", 0)
    if not n:
        return "Unknown", "No results to measure"
    status = "Rising" if r / n >= 0.4 else "Stable" if r / n >= 0.15 else "Declining"
    return status, f"{r} of the top {n} videos were uploaded in the last 90 days"


# ── Public entry point ────────────────────────────────────────────────────────

def explore_keyword(keyword: str, max_related: int = 8, fallback_search=None) -> dict:
    keyword = keyword.strip()
    source = "YouTube search results (live)"
    try:
        seed_search = youtube_search(keyword)
        if not seed_search["videos"]:
            raise ValueError("no videos on the results page")
    except Exception as exc:
        # YouTube refuses some server IPs: use the caller's API search instead
        if fallback_search is None:
            raise
        logger.warning(f"[KeywordData] Results page failed ({exc}); using the YouTube API")
        seed_search, source = fallback_search(keyword), "YouTube Data API (live)"
    try:
        suggestions = youtube_autocomplete(keyword)
    except Exception as exc:
        logger.warning(f"[KeywordData] Autocomplete failed: {exc}")
        suggestions = []
    related_terms = [s for s in suggestions if s.lower().strip() != keyword.lower()][:max_related]

    with ThreadPoolExecutor(max_workers=8) as ex:
        trends_future = ex.submit(google_trends_change, keyword)
        rel_futures = {term: ex.submit(youtube_search, term) for term in related_terms}
        related = []
        for rank, term in enumerate(related_terms, 1):
            try:
                st = score_keyword(rel_futures[term].result(timeout=20)["videos"])
            except Exception as exc:
                logger.info(f"[KeywordData] Search failed for '{term}': {exc}")
                continue
            if not st.get("n"):
                continue
            related.append({
                "keyword": term,
                "search_volume": f"{fmt_count(st['median_views'])} median views",
                "median_views": st["median_views"],
                "competition": competition_label(st["competition"]),
                "overall_score": st["opportunity"],
                "difficulty": st["competition"],
                "recent_videos": st["recent_videos"],
                "autocomplete_rank": rank,
            })
        trends = trends_future.result(timeout=30) if trends_future else None

    st = score_keyword(seed_search["videos"])
    if not st.get("n"):
        raise ValueError("YouTube returned no videos for this keyword")
    trend_status, trend_details = trend_from(trends, st)
    est = seed_search.get("estimated_results")
    sources = [source, "YouTube autocomplete"]
    if trends:
        sources.append("Google Trends")
    return {
        "seed_keyword": keyword,
        "search_volume": demand_label(st["demand"]),
        "search_volume_details": (f"Top {st['n']} videos: median {fmt_count(st['median_views'])} views"
                                  + (f" · {fmt_count(est)} results" if est else "")),
        "competition": competition_label(st["competition"]),
        "competition_details": f"{st['big_videos']} of top {st['n']} videos have 100K+ views",
        "overall_score": st["opportunity"],
        "overall_score_details": (f"{opportunity_label(st['opportunity'])} · demand {st['demand']}, "
                                  f"freshness {st['freshness']}, competition {st['competition']}"),
        "trending_status": trend_status,
        "trending_details": trend_details,
        "related_keywords": sorted(related, key=lambda r: r["overall_score"], reverse=True),
        "stats": st,
        "top_videos": sorted(seed_search["videos"], key=lambda v: v["views"], reverse=True)[:5],
        "trends": trends,
        "data_sources": sources,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
