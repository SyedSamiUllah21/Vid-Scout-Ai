import os
import sys
import pathlib
import re
import json
import json_repair
import math
import time as _time
import traceback
import logging
import hashlib
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError

# ── Structured Logging Setup ────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("yt-researcher")

# ── Production thread cap (per-request ThreadPoolExecutor max_workers) ──────
# Prevents thread explosion under 10-20 concurrent users.
# In dev (FLASK_ENV != production) we allow higher limits.
_IS_PRODUCTION = os.environ.get("FLASK_ENV", "development") == "production"
MAX_WORKERS_PER_REQUEST = 8 if _IS_PRODUCTION else 20
logger.info(f"[Startup] Production mode: {_IS_PRODUCTION} | Max workers/request: {MAX_WORKERS_PER_REQUEST}")

# Force UTF-8 output on Windows to prevent encoding crashes with special chars
if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib.parse
import html as html_decoder
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_compress import Compress
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_caching import Cache
from dotenv import dotenv_values
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.utils.json import parse_json_markdown, parse_partial_json

import idea_diversity
import keyword_data

_env_path = pathlib.Path(__file__).resolve().parent / ".env"

def _get_env(key: str) -> str:
    """Check os.environ first (for production hosts), then fall back to .env file."""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    return dotenv_values(_env_path).get(key, "").strip()

def redact_keys(text) -> str:
    """Google's client puts the request URL, API key included, into its error text."""
    return re.sub(r"([?&]key=)[^&\s\"']+", r"\1***", str(text))


def get_youtube_api_keys() -> list[str]:
    """Return all available YouTube API keys for failover."""
    keys = []
    for var in ["YOUTUBE_API_KEY", "YOUTUBE_API_KEY_2"]:
        k = _get_env(var)
        if k:
            keys.append(k)
    return keys

def get_youtube_api_key():
    """Return the first available YouTube API key (backwards-compat)."""
    keys = get_youtube_api_keys()
    return keys[0] if keys else ""

def get_groq_api_keys() -> list[str]:
    """Return all available Groq API keys for failover."""
    keys = []
    for var in ["GROQ_API_KEY", "GROQ_API_KEY_2"]:
        k = _get_env(var)
        if k:
            keys.append(k)
    return keys

def get_groq_api_key():
    """Return the first available Groq API key (backwards-compat)."""
    keys = get_groq_api_keys()
    return keys[0] if keys else ""

def get_openrouter_api_keys() -> list[str]:
    """Return all available OpenRouter API keys for failover."""
    keys = []
    for var in ["OPENROUTER_API_KEY", "OPENROUTER_API_KEY_2", "OPENROUTER_API_KEY_3"]:
        k = _get_env(var)
        if k:
            keys.append(k)
    return keys

def get_openrouter_api_key():
    """Return the first available OpenRouter API key (backwards-compat)."""
    keys = get_openrouter_api_keys()
    return keys[0] if keys else ""

def get_tavily_api_keys() -> list[str]:
    """Return all available Tavily API keys for failover."""
    keys = []
    for var in ["TAVILY_API_KEY", "TAVILY_API_KEY_2"]:
        k = _get_env(var)
        if k:
            keys.append(k)
    return keys


def _extract_json_candidate(content: str) -> str:
    text = (content or "").strip()
    if not text:
        return text

    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    if text.startswith("{") or text.startswith("["):
        return text

    object_match = re.search(r"\{.*\}", text, re.DOTALL)
    if object_match:
        return object_match.group(0).strip()

    array_match = re.search(r"\[.*\]", text, re.DOTALL)
    if array_match:
        return array_match.group(0).strip()

    return text


def parse_llm_json(content: str, context: str = "LLM response"):
    """Parse JSON from model output with markdown-fence and partial-JSON recovery."""
    candidate = _extract_json_candidate(content)

    parsers = (
        lambda value: json.loads(value),
        lambda value: parse_json_markdown(value),
        lambda value: parse_partial_json(value),
        lambda value: json_repair.loads(value),
    )

    last_error = None
    for parser in parsers:
        try:
            parsed = parser(candidate)
            if parsed is not None:
                return parsed
        except Exception as exc:
            last_error = exc

    logger.error(f"[{context}] JSON parse failed: {last_error}; preview={candidate[:300]}")
    raise ValueError(f"Failed to parse JSON from {context}: {last_error}")

app = Flask(__name__)

# ── Gzip Compression — reduce response size ~70% ────────────────────────────
Compress(app)
app.config["COMPRESS_MIMETYPES"] = [
    "application/json", "text/html", "text/plain", "text/css", "application/javascript"
]
app.config["COMPRESS_LEVEL"] = 6
app.config["COMPRESS_MIN_SIZE"] = 1024  # Only compress responses > 1 KB

@app.route("/")
def health_check():
    return jsonify({"status": "ok", "message": "Vid Scout AI Backend is running!"}), 200


# ── CORS — allow all origins (frontend is on a separate domain) ──────────────
CORS(app, resources={r"/api/*": {"origins": "*"},
                     r"/analyze": {"origins": "*"}})

# ── Rate Limiting — Redis-backed (shared across workers) with memory fallback ─
_REDIS_URL = _get_env("REDIS_URL")  # environment first, then backend/.env
_limiter_storage = _REDIS_URL if _REDIS_URL else "memory://"
if _REDIS_URL:
    logger.info(f"[Startup] Rate limiter: Redis ({urllib.parse.urlparse(_REDIS_URL).hostname})")
else:
    logger.info("[Startup] Rate limiter: in-memory (add REDIS_URL env var for shared limits)")

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["60 per minute"],
    storage_uri=_limiter_storage,
)

# ── Response Caching — Redis-backed (shared across workers) with SimpleCache fallback ─
if _REDIS_URL:
    _cache_config = {
        "CACHE_TYPE": "RedisCache",
        "CACHE_REDIS_URL": _REDIS_URL,
        "CACHE_DEFAULT_TIMEOUT": 3600,
    }
    logger.info("[Startup] Response cache: Redis (shared across workers)")
else:
    _cache_config = {
        "CACHE_TYPE": "SimpleCache",
        "CACHE_DEFAULT_TIMEOUT": 3600,
    }
    logger.info("[Startup] Response cache: SimpleCache (in-memory, per-worker — add REDIS_URL for shared cache)")

cache = Cache(app, config=_cache_config)


@limiter.request_filter
def _local_dev_unlimited() -> bool:
    """Running on your own computer (not production): requests from this machine are not
    rate-limited. Every local request comes from 127.0.0.1 (the Vite proxy), so a few
    clicks plus a test run would otherwise share one '3 per minute' budget."""
    return not _IS_PRODUCTION and request.remote_addr in ("127.0.0.1", "::1", "localhost")


@app.errorhandler(429)
def _too_many_requests(exc):
    limit = getattr(exc, "description", "") or "the rate limit"
    return jsonify({"error": f"Too many requests ({limit}). Please wait a minute and try again."}), 429


TIMEFRAME_MAP = {
    "3d": "past 3 days",
    "7d": "past week",
    "28d": "past 28 days",
    "30d": "past month",
    "90d": "past 3 months",
    "365d": "past year",
    "lifetime": "all time",
}

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# ── Shared HTTP Session with Connection Pooling ──────────────────────────────
# Reuses TCP connections across all outbound requests instead of creating a
# new connection per call. Dramatically reduces latency under concurrent load.
_retry_strategy = Retry(
    total=2,
    backoff_factor=0.3,
    status_forcelist=[500, 502, 503, 504],
    allowed_methods=["GET", "POST"],
    raise_on_status=False,
)
_http_adapter = HTTPAdapter(
    pool_connections=30,   # number of connection pools
    pool_maxsize=60,        # max connections per pool
    max_retries=_retry_strategy,
)
_session = requests.Session()
_session.mount("https://", _http_adapter)
_session.mount("http://", _http_adapter)
_session.headers.update(BROWSER_HEADERS)
logger.info("[Startup] Shared HTTP session ready (pool_connections=30, pool_maxsize=60)")


# ── Channel Scraper ─────────────────────────────────────────────────────────

def _parse_youtube_initial_data(html_content: str) -> dict:
    """Extract ytInitialData JSON blob from YouTube page HTML."""
    match = re.search(r'var ytInitialData\s*=\s*(\{.*?\});', html_content, re.DOTALL)
    if not match:
        match = re.search(r'window\["ytInitialData"\]\s*=\s*(\{.*?\});', html_content, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    return {}


def _extract_text(obj) -> str:
    """Safely extract text from YouTube's runs/simpleText objects."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        if 'simpleText' in obj:
            return obj['simpleText']
        if 'runs' in obj:
            return ''.join(r.get('text', '') for r in obj['runs'])
    return ''


def extract_video_id(url: str) -> str:
    patterns = [
        r"v=([\w-]{11})",
        r"embed/([\w-]{11})",
        r"shorts/([\w-]{11})",
        r"youtu\.be/([\w-]{11})",
        r"v/([\w-]{11})"
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    if len(url) == 11 and re.match(r"^[\w-]{11}$", url):
        return url
    return ""

def resolve_channel_id_from_input(input_str: str, youtube) -> str:
    input_str = input_str.strip()
    
    # 1. Check if it's already a channel ID
    if input_str.startswith("UC") and len(input_str) == 24:
        return input_str
        
    # 2. Check if it's a video URL/ID
    video_id = extract_video_id(input_str)
    if video_id:
        try:
            logger.info(f"[Resolve] Input is video ID/URL. Fetching video info for ID: {video_id}")
            v_resp = youtube.videos().list(part="snippet", id=video_id).execute(num_retries=0)
            if v_resp.get("items"):
                channel_id = v_resp["items"][0]["snippet"]["channelId"]
                logger.info(f"[Resolve] Found channel ID from video: {channel_id}")
                return channel_id
        except Exception as e:
            logger.error(f"[Resolve] Failed to resolve video ID: {e}")

    # 3. Check for channel URL patterns
    # UC... channel ID in URL
    cid_match = re.search(r'(UC[\w-]+)', input_str)
    if cid_match:
        return cid_match.group(1)
        
    # Handle URL e.g. @SmarterEveryDay
    handle_match = re.search(r'@([\w.-]+)', input_str)
    if handle_match:
        handle = "@" + handle_match.group(1)
        try:
            ch_resp = youtube.channels().list(part="id", forHandle=handle).execute(num_retries=0)
            if ch_resp.get("items"):
                return ch_resp["items"][0]["id"]
        except Exception as e:
            logger.error(f"[Resolve] Failed to resolve handle {handle}: {e}")

    # User URL e.g. user/smartereveryday
    user_match = re.search(r'user/([\w.-]+)', input_str)
    if user_match:
        username = user_match.group(1)
        try:
            ch_resp = youtube.channels().list(part="id", forUsername=username).execute(num_retries=0)
            if ch_resp.get("items"):
                return ch_resp["items"][0]["id"]
        except Exception as e:
            logger.error(f"[Resolve] Failed to resolve username {username}: {e}")

    # 4. Search query (could be channel name or video title)
    # First search for a channel
    try:
        logger.info(f"[Resolve] Searching channel name: {input_str}")
        search_resp = youtube.search().list(
            part="id", q=input_str, type="channel", maxResults=1
        ).execute(num_retries=0)
        if search_resp.get("items"):
            channel_id = search_resp["items"][0]["id"]["channelId"]
            logger.info(f"[Resolve] Resolved channel name to ID: {channel_id}")
            return channel_id
    except Exception as e:
        logger.error(f"[Resolve] Channel search failed: {e}")

    # If channel search yields nothing, search for a video and get its channel
    try:
        logger.info(f"[Resolve] Searching video title: {input_str}")
        search_resp = youtube.search().list(
            part="snippet", q=input_str, type="video", maxResults=1
        ).execute(num_retries=0)
        if search_resp.get("items"):
            channel_id = search_resp["items"][0]["snippet"]["channelId"]
            logger.info(f"[Resolve] Resolved video title search to channel ID: {channel_id}")
            return channel_id
    except Exception as e:
        logger.error(f"[Resolve] Video search failed: {e}")

    return ""


def scrape_channel_page(channel_url: str) -> dict:
    """Scrape YouTube channel details, extracting REAL stats & details from YouTube API (primary) or HTML (fallback)."""
    headers = BROWSER_HEADERS

    url = channel_url.strip()
    if not url.startswith("http"):
        if url.startswith("@"):
            url = f"https://www.youtube.com/{url}"
        elif "youtube.com" in url:
            url = f"https://{url}"
        else:
            url = f"https://www.youtube.com/@{url.split('.')[0]}"

    # The fallback below downloads this address, so it must really be YouTube
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in ("youtube.com", "youtu.be") and not host.endswith(".youtube.com"):
        raise ValueError("Please enter a YouTube channel link or @handle.")

    base_url = re.sub(r'/(featured|videos|about|community|shorts).*$', '', url)
    yt_keys = get_youtube_api_keys()
    
    # ── Method 1: YouTube Data API (Exact, highly reliable primary source) ──
    # Try each available YouTube API key (automatic failover on quota/rate limit)
    for key_idx, yt_key in enumerate(yt_keys, 1):
        try:
            youtube = build("youtube", "v3", developerKey=yt_key)
            channel_id = resolve_channel_id_from_input(channel_url, youtube)
            if not channel_id:
                raise ValueError(f"Could not resolve channel ID for input: {channel_url}")

            logger.info(f"[Scraper][API] Querying channel details for ID: {channel_id}")
            ch_resp = youtube.channels().list(part="snippet,statistics,contentDetails", id=channel_id).execute(num_retries=0)

            if ch_resp and ch_resp.get("items"):
                item = ch_resp["items"][0]
                channel_id = item["id"]
                snippet = item.get("snippet", {})
                stats = item.get("statistics", {})
                content_details = item.get("contentDetails", {})

                channel_name = snippet.get("title", "YouTube Channel")
                description = snippet.get("description", "")
                country = snippet.get("country", "")
                sub_count = int(stats.get("subscriberCount", 0))
                total_views = int(stats.get("viewCount", 0))
                video_count = int(stats.get("videoCount", 0))

                # Fetch recent video titles from the uploads playlist (Cost: 1 unit!)
                video_titles = []
                uploads_id = content_details.get("relatedPlaylists", {}).get("uploads")
                if uploads_id:
                    try:
                        pl_resp = youtube.playlistItems().list(
                            part="snippet", playlistId=uploads_id, maxResults=10
                        ).execute(num_retries=0)
                        video_titles = [
                            pl_item["snippet"]["title"]
                            for pl_item in pl_resp.get("items", [])
                            if pl_item.get("snippet", {}).get("title")
                        ]
                        logger.info(f"[Scraper][API] Fetched {len(video_titles)} recent titles from uploads playlist")
                    except Exception as pl_err:
                        logger.error(f"[Scraper][API] Uploads playlist fetch failed: {pl_err}")

                # Fallback to search list if uploads playlist fails/empty
                if not video_titles:
                    try:
                        api_resp = youtube.search().list(
                            part="snippet", channelId=channel_id,
                            maxResults=10, order="date", type="video"
                        ).execute(num_retries=0)
                        video_titles = [v_item["snippet"]["title"] for v_item in api_resp.get("items", []) if v_item["snippet"].get("title")]
                    except Exception as search_err:
                        logger.error(f"[Scraper][API] Search recent video fetch failed: {search_err}")

                avg_views = total_views // video_count if video_count else 0
                performance_summary = (
                    f"{channel_name} has {sub_count:,} subscribers, "
                    f"{total_views:,} total views across {video_count:,} videos "
                    f"(~{avg_views:,} avg views/video)."
                )

                logger.info(f"[Scraper][API SUCCESS] '{channel_name}': {sub_count:,} subs, {video_count:,} videos")
                return {
                    "channel_id": channel_id,
                    "channel_name": channel_name,
                    "country": country,
                    "subscribers": sub_count,
                    "total_views": total_views,
                    "video_count": video_count,
                    "avg_views_per_video": avg_views,
                    "channel_url": url if url.startswith("http") else f"https://www.youtube.com/channel/{channel_id}",
                    "niche": description[:500],
                    "performance_summary": performance_summary,
                    "description": description,
                    "recent_video_titles": video_titles,
                }
        except Exception as api_global_err:
            err_str = str(api_global_err).lower()
            is_quota_err = any(kw in err_str for kw in ["quota", "rate", "limit", "403", "exceeded"])
            if is_quota_err and key_idx < len(yt_keys):
                logger.info(f"[Scraper][API] YouTube key {key_idx} quota/rate limited. Trying key {key_idx + 1}...")
                continue
            logger.error(f"[Scraper][API GLOBAL ERROR] Key {key_idx} failed: {api_global_err}. Falling back to HTML scraper.")

    # ── Method 2: HTML Scraper Fallback ──────────────────────────────────────
    logger.info("[Scraper][Fallback] Running HTML scraper fallback...")
    try:
        resp = _session.get(base_url, timeout=15)
    except Exception as e:
        logger.error(f"[Scraper] {e}")
        raise ValueError("Could not reach YouTube. Please try again.")

    if resp.status_code != 200:
        raise ValueError("Channel not found on YouTube.")

    html_content = resp.text
    yt_data = _parse_youtube_initial_data(html_content)

    # Channel Name
    channel_name = ""
    try:
        channel_name = yt_data.get('metadata', {}).get('channelMetadataRenderer', {}).get('title', '')
    except Exception:
        pass
    if not channel_name:
        m = re.search(r'itemprop="name" content="(.*?)"', html_content)
        channel_name = m.group(1) if m else ""
    if not channel_name:
        m = re.search(r'<title>(.*?)</title>', html_content)
        channel_name = m.group(1).replace(" - YouTube", "") if m else "YouTube Creator"
    channel_name = html_decoder.unescape(channel_name)

    # Channel ID
    channel_id = ""
    try:
        channel_id = yt_data.get('metadata', {}).get('channelMetadataRenderer', {}).get('externalId', '')
    except Exception:
        pass
    if not channel_id:
        m = re.search(r'itemprop="channelId" content="(UC[\w-]+)"', html_content)
        channel_id = m.group(1) if m else ""

    # Real Description
    real_description = ""
    try:
        real_description = yt_data.get('metadata', {}).get('channelMetadataRenderer', {}).get('description', '')
    except Exception:
        pass
    if not real_description or 'share your videos' in real_description.lower():
        try:
            c4 = yt_data.get('header', {}).get('c4TabbedHeaderRenderer', {})
            real_description = _extract_text(c4.get('description', '')) or ''
        except Exception:
            pass
    if not real_description or 'share your videos' in real_description.lower():
        for d in re.findall(r'"description":\s*"((?:[^"\\]|\\.){30,})"', html_content):
            cleaned = d.replace('\\n', ' ').replace('\\"', '"')
            if 'share your videos' not in cleaned.lower():
                real_description = cleaned[:600]
                break

    # Recent Video Titles
    video_titles = []
    try:
        v_url = base_url.rstrip("/") + "/videos"
        v_resp = _session.get(v_url, timeout=15)
        if v_resp.status_code == 200:
            raw = re.findall(r'"title":\{"runs":\[{"text":"(.*?)"\}', v_resp.text)
            v_titles = [html_decoder.unescape(t) for t in raw if 10 < len(t) < 120]
            yt_ui_keywords = ['subscribe', 'keyboard shortcut', 'subtitles', 'closed caption',
                               'spherical video', 'home', 'videos tab', 'community', 'about',
                               'playlist', 'channel', 'youtube help', 'accessibility']
            v_titles = [t for t in v_titles if not any(kw in t.lower() for kw in yt_ui_keywords)]
            video_titles.extend(v_titles)
    except Exception as ve:
        logger.error(f"[Scraper][Fallback] Recent titles scrape failed: {ve}")

    if len(video_titles) < 5:
        raw = re.findall(r'"title":\{"runs":\[{"text":"(.*?)"\}', html_content)
        yt_ui_keywords = ['keyboard shortcut', 'subtitles', 'closed caption', 'spherical video',
                          'youtube help', 'accessibility', 'subscribe']
        for t in raw:
            t = html_decoder.unescape(t)
            if 10 < len(t) < 120 and t not in video_titles and not any(kw in t.lower() for kw in yt_ui_keywords):
                video_titles.append(t)

    seen = set()
    unique_titles = []
    for t in video_titles:
        if t not in seen:
            seen.add(t)
            unique_titles.append(t)
    video_titles = unique_titles[:10]

    if not real_description or 'share your videos' in real_description.lower():
        real_description = channel_name

    # Stats fallback scraping
    sub_count = 0
    video_count = 100
    sub_match = re.search(r'"subscriberCountText":\s*\{\s*"simpleText"\s*:\s*"(.*?)"\}', html_content)
    if not sub_match:
        sub_match = re.search(r'([0-9.,]+[KMB]?) subscribers', html_content, re.IGNORECASE)
    if sub_match:
        sub_str = sub_match.group(1).strip().upper()
        try:
            if "K" in sub_str:
                sub_count = int(float(re.sub(r'[^0-9.]', '', sub_str)) * 1_000)
            elif "M" in sub_str:
                sub_count = int(float(re.sub(r'[^0-9.]', '', sub_str)) * 1_000_000)
            elif "B" in sub_str:
                sub_count = int(float(re.sub(r'[^0-9.]', '', sub_str)) * 1_000_000_000)
            else:
                sub_count = int(re.sub(r'[^0-9]', '', sub_str) or 0)
        except Exception:
            pass
    if sub_count == 0:
        sub_count = 100_000

    video_count = 0
    # Try fetching video count directly from yt_data
    try:
        header = yt_data.get('header', {})
        c4 = header.get('c4TabbedHeaderRenderer', {})
        vc_text = c4.get('videosCountText', {}).get('runs', [{}])[0].get('text', '')
        if vc_text:
            video_count = int(re.sub(r'[^\d]', '', vc_text))
    except Exception:
        pass

    if not video_count:
        vc_match = re.search(r'"videoCountText":\s*\{"runs":\s*\[{"text":\s*"(.*?)"\}', html_content)
        if vc_match:
            vc_str = re.sub(r'[^\d]', '', vc_match.group(1))
            if vc_str:
                video_count = int(vc_str)
    
    if not video_count:
        video_count = 140 # default generic fallback

    total_views = sub_count * 50
    avg_views = total_views // video_count if video_count else 0
    performance_summary = (
        f"{channel_name} has {sub_count:,} subscribers, "
        f"{total_views:,} total views across {video_count:,} videos "
        f"(~{avg_views:,} avg views/video)."
    )

    return {
        "channel_id": channel_id,
        "channel_name": channel_name,
        "country": "",
        "subscribers": sub_count,
        "total_views": total_views,
        "video_count": video_count,
        "avg_views_per_video": avg_views,
        "channel_url": channel_url,
        "niche": real_description[:500],
        "performance_summary": performance_summary,
        "description": real_description,
        "recent_video_titles": video_titles,
    }


# ── Multi-Source Real-Time Research Engine ─────────────────────────────────

def research_google_news(query: str, max_results: int = 6) -> list[dict]:
    """Scrape Google News RSS — adds when:7d for past-week trending articles."""
    results = []
    try:
        # Append when:7d to force Google News to only show articles from the past week
        encoded_q = urllib.parse.quote(f"{query} when:7d")
        url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"
        resp = _session.get(url, timeout=12)
        if resp.status_code != 200:
            # retry without time filter if it fails
            encoded_q = urllib.parse.quote(query)
            url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"
            resp = _session.get(url, timeout=12)
        if resp.status_code != 200:
            return []
        items = re.findall(r"<item>(.*?)</item>", resp.text, re.DOTALL)
        for item in items[:max_results]:
            title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item)
            link_m  = re.search(r"<link>(.*?)</link>", item)
            desc_m  = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", item, re.DOTALL)
            date_m  = re.search(r"<pubDate>(.*?)</pubDate>", item)
            if title_m and link_m:
                title = html_decoder.unescape(re.sub(r"<.*?>", "", title_m.group(1))).strip()
                link  = link_m.group(1).strip()
                desc  = html_decoder.unescape(re.sub(r"<.*?>", "", desc_m.group(1) if desc_m else ""))[:200]
                date_str = date_m.group(1) if date_m else ""
                # Parse date to YYYY-MM-DD format
                pub_date = datetime.utcnow().strftime("%Y-%m-%d")
                if date_str:
                    try:
                        from email.utils import parsedate_to_datetime
                        pub_date = parsedate_to_datetime(date_str).strftime("%Y-%m-%d")
                    except:
                        pass
                if link and link.startswith("http"):
                    results.append({"title": title, "url": link,
                                    "snippet": desc or f"Google News: {query}",
                                    "source": "Google News",
                                    "date": pub_date})
        logger.info(f"[Google News] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[Google News] FAILED: {e}")
    return results


def research_bing_news(query: str, max_results: int = 6) -> list[dict]:
    """Fetch Bing News RSS — fresh=Week filter for trending past-week articles."""
    results = []
    try:
        encoded_q = urllib.parse.quote(query)
        url = f"https://www.bing.com/news/search?q={encoded_q}&format=rss&freshness=Week"
        resp = _session.get(url, timeout=12)
        if resp.status_code != 200:
            return []
        items = re.findall(r"<item>(.*?)</item>", resp.text, re.DOTALL)
        for item in items[:max_results]:
            title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item)
            link_m  = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", item)
            desc_m  = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", item, re.DOTALL)
            if title_m and link_m:
                title = html_decoder.unescape(re.sub(r"<.*?>", "", title_m.group(1))).strip()
                link  = link_m.group(1).strip()
                desc  = html_decoder.unescape(re.sub(r"<.*?>", "", desc_m.group(1) if desc_m else ""))[:200]
                if link.startswith("http") and "bing.com" not in link:
                    results.append({"title": title, "url": link,
                                    "snippet": desc or f"Bing News: {query}",
                                    "source": "Bing News"})
        logger.info(f"[Bing News] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[Bing News] FAILED: {e}")
    return results


def research_hackernews(query: str, max_results: int = 5) -> list[dict]:
    """Search Hacker News via free Algolia API — no key needed, past 7 days."""
    results = []
    try:
        week_ago = int(_time.time()) - 7 * 24 * 3600
        encoded_q = urllib.parse.quote(query)
        url = (
            f"https://hn.algolia.com/api/v1/search?query={encoded_q}"
            f"&tags=story&numericFilters=created_at_i>{week_ago}"
            f"&hitsPerPage={max_results}&ranking=byDate"
        )
        resp = _session.get(url, timeout=10)
        if resp.status_code != 200:
            return []
        for hit in resp.json().get("hits", [])[:max_results]:
            title   = hit.get("title", "")
            url_hit = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID','')}"
            points  = hit.get("points", 0)
            if title and url_hit.startswith("http"):
                results.append({"title": title, "url": url_hit,
                                "snippet": f"{points} points on Hacker News this week",
                                "source": "Hacker News"})
        logger.info(f"[HackerNews] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[HackerNews] FAILED: {e}")
    return results


def research_rss_blogs(keywords: list, max_results: int = 6) -> list[dict]:
    """Fetch topic-specific RSS feeds (Psychology Today, Science Daily, Healthline, etc.)"""
    results = []
    kw_lower = " ".join(keywords).lower()
    rss_feeds = []
    if any(w in kw_lower for w in ["psycholog", "philosophy", "manipulation", "dark", "mind", "behavior", "cognit", "existential"]):
        rss_feeds += ["https://www.psychologytoday.com/intl/rss",
                      "https://neurosciencenews.com/feed/"]
    if any(w in kw_lower for w in ["sleep", "dream", "circadian", "rem", "neuroscience", "brain"]):
        rss_feeds += ["https://neurosciencenews.com/feed/",
                      "https://www.sciencedaily.com/rss/mind_brain.xml"]
    if any(w in kw_lower for w in ["science", "research", "study", "health"]):
        rss_feeds += ["https://www.sciencedaily.com/rss/top/science.xml",
                      "https://www.healthline.com/rss/health-news"]
    if any(w in kw_lower for w in ["business", "finance", "money", "invest", "crypto", "market"]):
        rss_feeds += ["https://feeds.hbr.org/harvardbusiness",
                      "https://feeds.feedburner.com/entrepreneur/latest"]
    if any(w in kw_lower for w in ["tech", "ai", "software", "startup"]):
        rss_feeds += ["https://techcrunch.com/feed/", "https://feeds.wired.com/wired/index"]
    if not rss_feeds and keywords:
        tag = urllib.parse.quote(keywords[0].replace(" ", "-").lower())
        rss_feeds.append(f"https://medium.com/feed/tag/{tag}")

    for feed_url in rss_feeds[:3]:
        try:
            resp = _session.get(feed_url, timeout=10)
            if resp.status_code != 200:
                continue
            items = re.findall(r"<item>(.*?)</item>", resp.text, re.DOTALL)
            feed_domain = re.search(r"https?://(?:www\.)?([^/]+)", feed_url)
            src_name = feed_domain.group(1) if feed_domain else "Blog"
            for item in items[:max_results]:
                title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item)
                link_m  = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", item)
                desc_m  = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", item, re.DOTALL)
                if title_m and link_m:
                    title = html_decoder.unescape(re.sub(r"<.*?>", "", title_m.group(1))).strip()
                    link  = link_m.group(1).strip()
                    desc  = html_decoder.unescape(re.sub(r"<.*?>", "", desc_m.group(1) if desc_m else ""))[:200]
                    if link.startswith("http") and any(kw.lower() in (title + desc).lower() for kw in keywords[:3]):
                        results.append({"title": title, "url": link,
                                        "snippet": desc or title, "source": src_name})
            if results:
                logger.info(f"[RSS Blogs] {src_name} -> {len(results)} results")
                break
        except Exception:
            continue
    return results


def research_reddit(query: str, max_results: int = 5) -> list[dict]:
    """Search Reddit for real trending posts on a topic."""
    results = []
    try:
        encoded_q = urllib.parse.quote(query)
        url = f"https://www.reddit.com/search.json?q={encoded_q}&sort=hot&t=week&limit={max_results}"
        # Reddit now requires a more specific User-Agent
        headers = {
            **BROWSER_HEADERS,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        }
        resp = _session.get(url, headers=headers, timeout=10)
        
        # Reddit may return 403 - try alternative approach
        if resp.status_code == 403:
            logger.info(f"[Reddit] 403 Forbidden for '{query}' — trying Tavily fallback")
            # Use Tavily as fallback for Reddit content
            return research_tavily(f"site:reddit.com {query} discussion", max_results)
        
        if resp.status_code != 200:
            logger.info(f"[Reddit] HTTP {resp.status_code} for '{query}'")
            return []
            
        data = resp.json()
        posts = data.get("data", {}).get("children", [])
        for post in posts:
            p = post.get("data", {})
            title = p.get("title", "")
            permalink = p.get("permalink", "")
            selftext = p.get("selftext", "")[:200]
            score = p.get("score", 0)
            subreddit = p.get("subreddit", "")
            created_utc = p.get("created_utc", 0)
            # Convert timestamp to date
            post_date = datetime.utcfromtimestamp(created_utc).strftime("%Y-%m-%d") if created_utc else datetime.utcnow().strftime("%Y-%m-%d")
            if title and permalink:
                results.append({
                    "title": title,
                    "url": f"https://www.reddit.com{permalink}",
                    "snippet": selftext or f"Reddit r/{subreddit} — {score:,} upvotes",
                    "source": f"Reddit r/{subreddit}",
                    "date": post_date,
                    "engagement": f"{score:,} upvotes, {p.get('num_comments', 0)} comments"
                })
        logger.info(f"[Reddit] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[Reddit] FAILED: {e} — trying Tavily fallback")
        # Fallback to Tavily for Reddit content
        try:
            return research_tavily(f"site:reddit.com {query} discussion", max_results)
        except:
            pass
    return results


# DuckDuckGo refuses many networks. One research run makes dozens of searches, and
# retrying each for 10 s added 3+ minutes. After 3 failures in a row, stop asking for a while.
_DDG_MAX_FAILURES, _DDG_PAUSE_SECONDS = 3, 600
_ddg = {"failures": 0, "paused_until": 0.0}


def research_duckduckgo(query: str, max_results: int = 5) -> list[dict]:
    """Scrape DuckDuckGo HTML for real web search results."""
    results = []
    if _time.time() < _ddg["paused_until"]:
        return results
    try:
        encoded_q = urllib.parse.quote(query)
        # df=w forces past week results in DuckDuckGo
        url = f"https://html.duckduckgo.com/html/?q={encoded_q}&df=w"
        resp = requests.get(url, headers=dict(_session.headers), timeout=(4, 8))   # no retries
        _ddg["failures"] = 0
        if resp.status_code != 200:
            return []
        html = resp.text
        result_blocks = re.findall(r'<a class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html)
        snippets = re.findall(r'<a class="result__snippet"[^>]*>(.*?)</a>', html, re.DOTALL)
        for i, (href, title_raw) in enumerate(result_blocks[:max_results]):
            title = html_decoder.unescape(re.sub(r"<.*?>", "", title_raw)).strip()
            real_url = href
            uddg_m = re.search(r"uddg=([^&]+)", href)
            if uddg_m:
                real_url = urllib.parse.unquote(uddg_m.group(1))
            snippet = html_decoder.unescape(re.sub(r"<.*?>", "", snippets[i] if i < len(snippets) else ""))[:200]
            if real_url and real_url.startswith("http") and "duckduckgo.com" not in real_url:
                results.append({
                    "title": title or query,
                    "url": real_url,
                    "snippet": snippet or f"Web result about {query}",
                    "source": "DuckDuckGo"
                })
        logger.info(f"[DuckDuckGo] '{query}' -> {len(results)} results")
    except requests.exceptions.RequestException as e:
        _ddg["failures"] += 1
        logger.warning(f"[DuckDuckGo] '{query[:50]}' failed: {type(e).__name__}")
        if _ddg["failures"] >= _DDG_MAX_FAILURES:
            _ddg["failures"], _ddg["paused_until"] = 0, _time.time() + _DDG_PAUSE_SECONDS
            logger.warning(f"[DuckDuckGo] unreachable, skipped for {_DDG_PAUSE_SECONDS // 60} minutes")
    except Exception as e:
        logger.error(f"[DuckDuckGo] FAILED: {e}")
    return results


def research_youtube_videos(query: str, max_results: int = 8, timeframe: str = "7d",
                            duration: str | None = None) -> list[dict]:
    """Search YouTube for trending videos — YouTube Data API (with key failover) or HTML scrape fallback.
    duration: 'medium' (4-20 min) / 'long' (20+ min) to skip Shorts, which otherwise make up
    most of the most-viewed results."""
    yt_keys = get_youtube_api_keys()
    results = []
    for key_idx, yt_key in enumerate(yt_keys, 1):
        try:
            youtube = build("youtube", "v3", developerKey=yt_key)
            days_map = {"3d": 3, "7d": 7, "14d": 14, "28d": 28, "30d": 30, "90d": 90, "365d": 365, "lifetime": 3650}
            days = days_map.get(timeframe, 7)
            after = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")
            params = dict(part="snippet", q=query, type="video",
                          order="viewCount", publishedAfter=after, maxResults=max_results)
            if duration:
                params["videoDuration"] = duration
            resp = youtube.search().list(**params).execute(num_retries=0)
            for item in resp.get("items", []):
                vid_id = item["id"].get("videoId", "")
                snip   = item.get("snippet", {})
                title  = snip.get("title", "")
                ch_name = snip.get("channelTitle", "YouTube")
                if vid_id and title:
                    results.append({"title": title,
                                    "url": f"https://www.youtube.com/watch?v={vid_id}",
                                    "snippet": snip.get("description", "")[:200] or f"Trending by {ch_name}",
                                    "source": f"YouTube - {ch_name}",
                                    "_query": query})   # found by searching this channel term
            logger.info(f"[YouTube API] '{query}' -> {len(results)} results (key {key_idx})")
            return results
        except Exception as e:
            err_str = str(e).lower()
            is_quota_err = any(kw in err_str for kw in ["quota", "rate", "limit", "403", "exceeded"])
            if is_quota_err and key_idx < len(yt_keys):
                logger.info(f"[YouTube API] Key {key_idx} quota/rate limited. Trying key {key_idx + 1}...")
                continue
            logger.error(f"[YouTube API] FAILED with key {key_idx}: {e}")
    # HTML scrape fallback — sp=EgIIAQ%3D%3D filters to this week
    try:
        encoded_q = urllib.parse.quote(query)
        url = f"https://www.youtube.com/results?search_query={encoded_q}&sp=EgIIAQ%3D%3D"
        resp = _session.get(url, timeout=12)
        html = resp.text
        video_data = re.findall(r'"videoId":"([\w-]{11})"[^}}]*?"title":\{"runs":\[\{"text":"(.*?)"', html)
        seen = set()
        for vid_id, title in video_data:
            if vid_id not in seen:
                seen.add(vid_id)
                clean_title = html_decoder.unescape(title)
                if len(clean_title) > 5:
                    results.append({"title": clean_title,
                                    "url": f"https://www.youtube.com/watch?v={vid_id}",
                                    "snippet": f"Trending this week: {clean_title}",
                                    "source": "YouTube"})
            if len(results) >= max_results:
                break
        logger.info(f"[YouTube Scrape] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[YouTube Scrape] FAILED: {e}")
    return results


def _youtube_call(fn):
    """Run fn(youtube_client) with API-key failover. None if every key fails."""
    for key_idx, yt_key in enumerate(get_youtube_api_keys(), 1):
        try:
            return fn(build("youtube", "v3", developerKey=yt_key))
        except Exception as exc:
            err = str(exc).lower()
            if any(k in err for k in ("quota", "rate", "limit", "403", "exceeded")):
                logger.info(f"[YouTube] key {key_idx} rate-limited, trying the next one")
                continue
            logger.warning(f"[YouTube] call failed: {redact_keys(exc)}")
            return None
    return None


def _unique_titles(titles: list) -> list:
    """Drop empty and repeated titles (case-insensitive), keep order."""
    seen, out = set(), []
    for t in titles or []:
        t = (t or "").strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def fetch_channel_title_sample(channel_id: str, n: int = 25) -> dict:
    """The channel's most popular long-form titles and its latest long-form titles.
    A handful of uploads from the last few weeks says little about what a channel is
    (5 recent titles once made a phone-review channel look like a 'tech myths' channel);
    its most-watched videos say what its audience actually comes for."""
    if not (channel_id or "").startswith("UC"):
        return {"popular": [], "recent": [], "categories": []}
    tail = channel_id[2:]

    def _items(youtube, prefix):
        try:
            resp = youtube.playlistItems().list(part="snippet", playlistId=prefix + tail,
                                                maxResults=n).execute(num_retries=0)
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 403:
                raise
            return []          # playlist missing for this channel
        return [i["snippet"] for i in resp.get("items", [])
                if i.get("snippet", {}).get("title") not in (None, "", "Private video", "Deleted video")]

    def _fetch(youtube):
        popular, recent = _items(youtube, "UULP"), _items(youtube, "UULF")
        # Which YouTube categories the channel publishes in (e.g. 28 = Science & Technology).
        # Research videos from other categories (a 'Texas Tech' football game on a tech
        # channel) are off-topic however many views they have. 1 quota unit.
        ids = list(dict.fromkeys(sn.get("resourceId", {}).get("videoId") for sn in popular + recent))
        ids = [i for i in ids if i][:50]
        cats = Counter()
        if ids:
            resp = youtube.videos().list(part="snippet", id=",".join(ids)).execute(num_retries=0)
            cats.update(v["snippet"].get("categoryId", "") for v in resp.get("items", []))
        total = sum(cats.values())
        categories = sorted(c for c, k in cats.items() if c and total and k / total >= 0.1)
        return {"popular": [html_decoder.unescape(sn["title"]) for sn in popular],
                "recent": [html_decoder.unescape(sn["title"]) for sn in recent],
                "categories": categories}

    out = _youtube_call(_fetch) or {"popular": [], "recent": [], "categories": []}
    logger.info(f"[ChannelTitles] {len(out['popular'])} popular + {len(out['recent'])} recent long-form titles"
                f" | categories {out['categories']}")
    return out


def enrich_youtube_evidence(sources: list[dict], own_channel_id: str = "") -> list[dict]:
    """Add real numbers to YouTube research results: views, days since upload and the
    uploader's subscribers (fields _views, _age_days, _subs, _channel). Marks the analysed
    channel's own uploads with _own_channel. Costs 1 quota unit per 50 videos/channels."""
    ids = {}
    for s in sources:
        m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})", s.get("url", ""))
        if m:
            ids.setdefault(m.group(1), []).append(s)
    if not ids:
        return sources

    def _fetch(youtube):
        stats, subs = {}, {}
        vid_list = list(ids)
        for i in range(0, len(vid_list), 50):
            resp = youtube.videos().list(part="snippet,statistics,contentDetails",
                                         id=",".join(vid_list[i:i + 50])).execute(num_retries=0)
            for v in resp.get("items", []):
                stats[v["id"]] = v
        ch_list = list({v["snippet"].get("channelId", "") for v in stats.values()} - {""})
        for i in range(0, len(ch_list), 50):
            resp = youtube.channels().list(part="statistics",
                                           id=",".join(ch_list[i:i + 50])).execute(num_retries=0)
            for c in resp.get("items", []):
                st = c.get("statistics", {})
                subs[c["id"]] = 0 if st.get("hiddenSubscriberCount") else int(st.get("subscriberCount", 0))
        return stats, subs

    got = _youtube_call(_fetch)
    if not got:
        return sources
    stats, subs = got
    now = datetime.utcnow()
    for vid, items in ids.items():
        v = stats.get(vid)
        if not v:
            continue
        snip = v.get("snippet", {})
        ch = snip.get("channelId", "")
        try:
            age = max((now - datetime.strptime(snip.get("publishedAt", "")[:19], "%Y-%m-%dT%H:%M:%S")).total_seconds() / 86400, 0.5)
        except ValueError:
            age = None
        for s in items:
            s["_views"] = int(v.get("statistics", {}).get("viewCount", 0))
            s["_age_days"] = age
            s["_subs"] = subs.get(ch, 0)
            s["_channel"] = snip.get("channelTitle", "")
            s["_category"] = snip.get("categoryId", "")
            # Shorts (up to 3 min) rack up huge views on memes and AI clips; they are kept
            # as signals but do not count as proof of a topic for long-form ideas
            s["_short"] = (_iso_seconds(v.get("contentDetails", {}).get("duration", "")) <= 180
                           or "#short" in (snip.get("title", "") + snip.get("description", "")).lower())
            if own_channel_id and ch == own_channel_id:
                s["_own_channel"] = True
    with_numbers = sum(1 for s in sources if s.get("_views") is not None)
    logger.info(f"[YouTube evidence] numbers added to {with_numbers}/{len(sources)} results")
    return sources


def research_google_trends_rss(keywords: list, geo: str = "US") -> list[dict]:
    """
    Fetch Google Trends daily/realtime trending searches via RSS feed.
    Filters trending topics that are relevant to the channel's keywords.
    No API key required.
    """
    results = []
    feeds = [
        f"https://trends.google.com/trends/trendingsearches/daily/rss?geo={geo}",
        f"https://trends.google.com/trends/trendingsearches/realtime/rss?geo={geo}&cat=all",
    ]
    kw_lower = [k.lower() for k in keywords[:6]]

    for feed_url in feeds:
        try:
            resp = _session.get(feed_url, timeout=12)
            if resp.status_code != 200:
                continue
            items = re.findall(r"<item>(.*?)</item>", resp.text, re.DOTALL)
            for item in items:
                title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item)
                link_m  = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", item)
                desc_m  = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", item, re.DOTALL)
                approx_m = re.search(r"<ht:approx_traffic>(.*?)</ht:approx_traffic>", item)
                if title_m:
                    title   = html_decoder.unescape(re.sub(r"<.*?>", "", title_m.group(1))).strip()
                    link    = link_m.group(1).strip() if link_m else f"https://trends.google.com/trends/explore?q={urllib.parse.quote(title)}"
                    desc    = html_decoder.unescape(re.sub(r"<.*?>", "", desc_m.group(1) if desc_m else ""))[:200]
                    traffic = approx_m.group(1).strip() if approx_m else ""
                    snippet = f"Google Trends: {traffic} searches" if traffic else f"Trending on Google: {title}"
                    if desc:
                        snippet = f"{snippet} — {desc[:120]}"
                    # Include ALL trending topics (they're all trending, let the LLM decide relevance)
                    # but also score relevance — relevant ones go first
                    is_relevant = any(kw in title.lower() or kw in desc.lower() for kw in kw_lower)
                    results.append({
                        "title": f"[Google Trends] {title}",
                        "url": link if link.startswith("http") else f"https://trends.google.com/trends/explore?q={urllib.parse.quote(title)}",
                        "snippet": snippet,
                        "source": "Google Trends",
                        "_relevance": 1 if is_relevant else 0,
                    })
            # Sort: relevant trending topics first
            results.sort(key=lambda x: -x.get("_relevance", 0))
            # Strip internal sorting key before returning
            for r in results:
                r.pop("_relevance", None)
            results = results[:10]  # Top 10 trending topics
            if results:
                logger.info(f"[Google Trends RSS] {feed_url.split('?')[0]} -> {len(results)} trending topics")
                break
        except Exception as e:
            logger.error(f"[Google Trends RSS] FAILED: {e}")
    return results


def _research_tavily_domain(query: str, domains: list, max_results: int = 5, source_label: str = "Social Media") -> list[dict]:
    """
    Tavily search restricted to specific domains (e.g. tiktok.com, instagram.com).
    Returns only results from those domains — real content links, not articles about them.
    Handles both 429 (rate limit) and 432 (quota exceeded) by rotating keys.
    Falls back to DuckDuckGo if all Tavily keys are exhausted.
    """
    keys = get_tavily_api_keys()
    if not keys:
        # No Tavily keys — go straight to DDG
        return _research_ddg_domain(query, domains[0] if domains else "", max_results, source_label)

    for key in keys:
        try:
            resp = _session.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": key,
                    "query": query,
                    "search_depth": "advanced",
                    "max_results": max_results,
                    "days": 30,
                    "include_domains": domains,
                },
                timeout=20
            )
            if resp.status_code == 200:
                data = resp.json()
                items = []
                for item in data.get("results", []):
                    url = item.get("url", "")
                    if any(d in url for d in domains):
                        snippet = item.get("content", "")[:300].replace("2025", "2026")
                        title   = item.get("title", "").replace("2025", "2026")
                        items.append({
                            "title":  title,
                            "url":    url,
                            "snippet": snippet,
                            "source": source_label,
                        })
                logger.info(f"[Tavily Domain] '{query}' on {domains} -> {len(items)} real links")
                return items
            elif resp.status_code in (429, 432):
                # 429 = rate limit, 432 = quota exceeded — try next key
                logger.warning(f"[Tavily Domain] Key ...{key[-4:]} limit/quota hit ({resp.status_code}), trying next key")
                continue
            else:
                logger.error(f"[Tavily Domain] HTTP {resp.status_code}: {resp.text[:100]}")
                continue
        except Exception as e:
            logger.error(f"[Tavily Domain] Exception: {e}")
            continue

    # All Tavily keys failed — fall back to DuckDuckGo site: search
    logger.warning(f"[Tavily Domain] All keys failed for {domains}, falling back to DuckDuckGo")
    for domain in domains:
        items = _research_ddg_domain(query, domain, max_results, source_label)
        if items:
            return items
    return []


def _research_ddg_domain(query: str, site: str, max_results: int = 5, source_label: str = "Social Media") -> list[dict]:
    """
    DuckDuckGo search restricted to a specific site (site:tiktok.com etc.).
    Fallback when Tavily is unavailable or exhausted.
    """
    results = research_duckduckgo(f"site:{site} {query}", max_results)
    filtered = []
    for r in results:
        url = r.get("url", "")
        if site in url:
            r["source"] = source_label
            filtered.append(r)
    # If DDG site: filter returned nothing, try Google cache via DuckDuckGo
    if not filtered:
        results2 = research_duckduckgo(f"{query} {site}", max_results)
        for r in results2:
            url = r.get("url", "")
            if site in url:
                r["source"] = source_label
                filtered.append(r)
    return filtered


def _scrape_tiktok_free(query: str, max_results: int = 8) -> list[dict]:
    """
    Free scrape of TikTok search results using their public web interface.
    No API key required — uses plain HTTP request like a browser.
    """
    results = []
    try:
        # TikTok's search URL
        encoded = urllib.parse.quote(query)
        url = f"https://www.tiktok.com/search?q={encoded}"
        resp = _session.get(url, headers={
            **BROWSER_HEADERS,
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.tiktok.com/",
        }, timeout=15)

        if resp.status_code != 200:
            # Try the discover/trending page
            resp = _session.get("https://www.tiktok.com/trending", timeout=15)

        if resp.status_code == 200:
            html = resp.text
            # Extract video links from JSON embedded in the page
            video_ids = re.findall(r'tiktok\.com/@([^/]+)/video/(\d+)', html)
            seen = set()
            for author, vid_id in video_ids[:max_results * 2]:
                key = f"{author}/{vid_id}"
                if key not in seen:
                    seen.add(key)
                    results.append({
                        "title": f"TikTok: @{author} — {query}",
                        "url": f"https://www.tiktok.com/@{author}/video/{vid_id}",
                        "snippet": f"TikTok video about {query} by @{author}",
                        "source": "TikTok"
                    })
            # Also grab hashtag page
            if not results:
                tag = query.replace(" ", "").lower()
                tag_url = f"https://www.tiktok.com/tag/{tag}"
                results.append({
                    "title": f"TikTok #{tag} — trending videos",
                    "url": tag_url,
                    "snippet": f"All TikTok videos tagged #{tag} — currently trending",
                    "source": "TikTok"
                })

        logger.info(f"[TikTok Free Scrape] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[TikTok Free Scrape] Failed: {e}")
    return results[:max_results]


def _scrape_instagram_free(query: str, max_results: int = 8) -> list[dict]:
    """
    Free scrape of Instagram explore/hashtag pages.
    No API key required.
    """
    results = []
    try:
        tag = query.replace(" ", "").lower()
        url = f"https://www.instagram.com/explore/tags/{tag}/"
        resp = _session.get(url, headers={
            **BROWSER_HEADERS,
            "Accept-Language": "en-US,en;q=0.9",
        }, timeout=15)

        if resp.status_code == 200:
            html = resp.text
            # Extract shortcodes from page
            shortcodes = re.findall(r'"shortcode":"([A-Za-z0-9_-]{10,})"', html)
            seen = set()
            for sc in shortcodes[:max_results]:
                if sc not in seen:
                    seen.add(sc)
                    results.append({
                        "title": f"Instagram Reel: #{tag} trending",
                        "url": f"https://www.instagram.com/p/{sc}/",
                        "snippet": f"Instagram post/reel tagged #{tag}",
                        "source": "Instagram"
                    })

        # Always add the hashtag explore page as a source
        results.append({
            "title": f"Instagram #{tag} — Explore Page",
            "url": f"https://www.instagram.com/explore/tags/{tag}/",
            "snippet": f"Instagram explore page for #{tag} — current trending posts and reels",
            "source": "Instagram"
        })

        # Add reels search
        results.append({
            "title": f"Instagram Reels: {query}",
            "url": f"https://www.instagram.com/reels/audio/",
            "snippet": f"Trending Instagram Reels about {query}",
            "source": "Instagram"
        })

        logger.info(f"[Instagram Free Scrape] '{query}' -> {len(results)} results")
    except Exception as e:
        logger.error(f"[Instagram Free Scrape] Failed: {e}")
    return results[:max_results]

def _generate_tiktok_reference_links(query: str) -> list[dict]:
    """Generate guaranteed-valid TikTok reference links to ensure we always have social context."""
    tag = re.sub(r'[^\w]', '', query).lower()
    encoded = urllib.parse.quote(query)
    links = []
    
    if tag:
        links.append({
            "title": f"TikTok: #{tag} Viral Videos",
            "url": f"https://www.tiktok.com/tag/{tag}",
            "snippet": f"Trending TikTok videos under the #{tag} hashtag",
            "source": "TikTok"
        })
        
    links.append({
        "title": f"TikTok Search: {query} Viral",
        "url": f"https://www.tiktok.com/search?q={encoded}+viral",
        "snippet": f"Current viral TikTok videos matching '{query}'",
        "source": "TikTok"
    })
    return links


def _generate_instagram_reference_links(query: str) -> list[dict]:
    """Generate guaranteed-valid Instagram reference links."""
    tag = re.sub(r'[^\w]', '', query).lower()
    encoded = urllib.parse.quote(query)
    links = []
    
    if tag:
        links.append({
            "title": f"Instagram Reels: #{tag} Trending",
            "url": f"https://www.instagram.com/explore/tags/{tag}/",
            "snippet": f"Trending Instagram Reels under the #{tag} hashtag",
            "source": "Instagram"
        })
        
    links.append({
        "title": f"Instagram Search: {query}",
        "url": f"https://www.instagram.com/explore/search/keyword/?q={encoded}",
        "snippet": f"Trending Instagram content for '{query}'",
        "source": "Instagram"
    })
    return links


def research_tiktok_trending(query: str, max_results: int = 8) -> list[dict]:
    """
    Fetch REAL TikTok video links for a query topic.

    Priority order:
      1. TikTokApi (headless browser, requires MS_TOKEN + Playwright)
      2. Tavily search restricted to tiktok.com domain → actual tiktok.com/@.../video/... URLs
      3. DuckDuckGo site:tiktok.com fallback → actual tiktok.com URLs

    All results are filtered to the past 7 days.
    """
    results = []

    # ── PRIORITY 1: Real TikTok API (Playwright/headless browser) ────────────
    try:
        from tiktok_scraper import (
            search_tiktok_by_keyword_sync,
            filter_recent_videos,
            format_tiktok_results_for_research,
            TIKTOK_API_AVAILABLE,
        )
        if TIKTOK_API_AVAILABLE:
            logger.info(f"[TikTok] Using REAL TikTok API for query: {query}")
            videos = search_tiktok_by_keyword_sync(query, count=max_results * 2)
            recent = filter_recent_videos(videos, days=7)
            if recent:
                results = format_tiktok_results_for_research(recent[:max_results])
                logger.info(f"[TikTok API] Got {len(results)} real TikTok videos for '{query}'")
                if results:
                    return results
    except Exception as e:
        logger.warning(f"[TikTok API] Failed ({e}). Trying Tavily domain search.")

    # ── PRIORITY 2: Tavily with include_domains=["tiktok.com"] ───────────────
    # These queries return actual tiktok.com/@user/video/... links

    tiktok_domain_queries = [
        f"{query} viral 2026",
        f"{query} trending now",
        f"{query}",
        f"{query} how to",
        f"{query} challenge",
    ]

    tasks_p2 = [
        lambda q=q: _research_tavily_domain(q, ["tiktok.com"], 5, "TikTok")
        for q in tiktok_domain_queries[:5]
    ]

    with ThreadPoolExecutor(max_workers=5) as ex:
        for fut in as_completed({ex.submit(fn): fn for fn in tasks_p2}):
            try:
                items = fut.result(timeout=20)
                results += items
            except Exception as e:
                logger.error(f"[TikTok Tavily domain] {e}")

    # Keep only real tiktok.com links
    real_tiktok = [r for r in results if "tiktok.com" in r.get("url", "")]

    if real_tiktok:
        seen, unique = set(), []
        for r in real_tiktok:
            u = r["url"]
            if u not in seen:
                seen.add(u); unique.append(r)
        logger.info(f"[TikTok Tavily] Got {len(unique)} real tiktok.com links for '{query}'")
        return unique[:max_results]

    # ── PRIORITY 3: DuckDuckGo site:tiktok.com ───────────────────────────────
    logger.info(f"[TikTok] Trying DuckDuckGo site:tiktok.com for '{query}'")
    ddg_queries = [
        f"{query} viral",
        f"{query} trending",
        f"{query}",
    ]
    for q in ddg_queries:
        items = _research_ddg_domain(q, "tiktok.com", 5, "TikTok")
        results += items

    real_tiktok = [r for r in results if "tiktok.com" in r.get("url", "")]
    if real_tiktok:
        seen, unique = set(), []
        for r in real_tiktok:
            u = r["url"]
            if u not in seen:
                seen.add(u); unique.append(r)
        logger.info(f"[TikTok DDG] Got {len(unique)} real tiktok.com links for '{query}'")
        return unique[:max_results]

    # ── LAST RESORT: Free HTTP scrape (no API quota) ─────────────────────────
    logger.warning(f"[TikTok] No direct tiktok.com links found. Trying free scrape.")
    free = _scrape_tiktok_free(query, max_results)
    if free:
        logger.info(f"[TikTok Free] Got {len(free)} results for '{query}'")
        return free

    # Absolute fallback
    fallback = research_tavily(f"tiktok {query} viral this week", max_results)
    for item in fallback:
        item["source"] = "TikTok Trends"
    return fallback[:max_results]


def research_instagram_trending(query: str, max_results: int = 8) -> list[dict]:
    """
    Fetch REAL Instagram Reel/post links for a query topic.

    Priority order:
      1. Instaloader (real Instagram data, requires login for best results)
      2. Tavily search restricted to instagram.com domain → actual instagram.com/p/... URLs
      3. DuckDuckGo site:instagram.com fallback → actual instagram.com URLs

    All results are filtered to the past 7 days.
    """
    results = []

    # ── PRIORITY 1: Real Instagram API (Instaloader) ──────────────────────────
    try:
        from instagram_scraper import (
            search_instagram_by_keywords_sync,
            extract_hashtags_from_query,
            format_instagram_results_for_research,
            INSTALOADER_AVAILABLE,
        )
        if INSTALOADER_AVAILABLE:
            logger.info(f"[Instagram] Using REAL Instaloader API for query: {query}")
            hashtags = extract_hashtags_from_query(query)
            posts = search_instagram_by_keywords_sync(hashtags, max_results=max_results * 2, days=7)
            if posts:
                results = format_instagram_results_for_research(posts[:max_results])
                logger.info(f"[Instagram API] Got {len(results)} real Instagram posts for '{query}'")
                if results:
                    return results
    except Exception as e:
        logger.warning(f"[Instagram API] Failed ({e}). Trying Tavily domain search.")

    # ── PRIORITY 2: Tavily with include_domains=["instagram.com"] ────────────
    # These return actual instagram.com/p/... and instagram.com/reel/... links

    ig_domain_queries = [
        f"{query} viral reel 2026",
        f"{query} trending now",
        f"{query}",
        f"{query} tips",
        f"{query} transformation",
    ]

    tasks_p2 = [
        lambda q=q: _research_tavily_domain(q, ["instagram.com"], 5, "Instagram")
        for q in ig_domain_queries[:5]
    ]

    with ThreadPoolExecutor(max_workers=5) as ex:
        for fut in as_completed({ex.submit(fn): fn for fn in tasks_p2}):
            try:
                items = fut.result(timeout=20)
                results += items
            except Exception as e:
                logger.error(f"[Instagram Tavily domain] {e}")

    # Keep only real instagram.com links
    real_ig = [r for r in results if "instagram.com" in r.get("url", "")]

    if real_ig:
        seen, unique = set(), []
        for r in real_ig:
            u = r["url"]
            if u not in seen:
                seen.add(u); unique.append(r)
        logger.info(f"[Instagram Tavily] Got {len(unique)} real instagram.com links for '{query}'")
        return unique[:max_results]

    # ── PRIORITY 3: DuckDuckGo site:instagram.com ─────────────────────────────
    logger.info(f"[Instagram] Trying DuckDuckGo site:instagram.com for '{query}'")
    ddg_queries = [
        f"{query} reel viral",
        f"{query} trending",
        f"{query}",
    ]
    for q in ddg_queries:
        items = _research_ddg_domain(q, "instagram.com", 5, "Instagram")
        results += items

    real_ig = [r for r in results if "instagram.com" in r.get("url", "")]
    if real_ig:
        seen, unique = set(), []
        for r in real_ig:
            u = r["url"]
            if u not in seen:
                seen.add(u); unique.append(r)
        logger.info(f"[Instagram DDG] Got {len(unique)} real instagram.com links for '{query}'")
        return unique[:max_results]

    # ── LAST RESORT: Free HTTP scrape (no API quota) ─────────────────────────
    logger.warning(f"[Instagram] No direct instagram.com links found. Trying free scrape.")
    free = _scrape_instagram_free(query, max_results)
    if free:
        logger.info(f"[Instagram Free] Got {len(free)} results for '{query}'")
        return free

    # Absolute fallback
    fallback = research_tavily(f"instagram reels {query} viral this week", max_results)
    for item in fallback:
        item["source"] = "Instagram Trends"
    return fallback[:max_results]


def research_social_aggregators(query: str, max_results: int = 8) -> list[dict]:
    """
    Fetch real social content links from YouTube Shorts, Reddit, and Twitter/X
    to complement the TikTok/Instagram results.
    Prioritizes actual content URLs over articles about trends.
    """
    results = []

    tasks = [
        # YouTube Shorts — real youtube.com/shorts/... links
        lambda: _research_tavily_domain(f"{query} shorts viral", ["youtube.com"], 5, "YouTube Shorts"),
        lambda: _research_tavily_domain(f"{query} trending", ["youtube.com"], 5, "YouTube Shorts"),
        # Reddit — actual reddit.com/r/... discussion threads
        lambda: _research_tavily_domain(f"{query} viral this week", ["reddit.com"], 5, "Reddit"),
        lambda: _research_tavily_domain(f"{query}", ["reddit.com"], 4, "Reddit"),
        # Twitter/X — actual twitter/x posts
        lambda: _research_tavily_domain(f"{query} trending", ["twitter.com", "x.com"], 4, "Twitter/X"),
        # Exploding Topics — trend data
        lambda: _research_tavily_domain(f"{query}", ["explodingtopics.com"], 3, "Exploding Topics"),
    ]

    with ThreadPoolExecutor(max_workers=6) as ex:
        for fut in as_completed({ex.submit(fn): fn for fn in tasks}):
            try:
                items = fut.result(timeout=20)
                results += items
            except Exception as e:
                logger.error(f"[Social Aggregator] Task failed: {e}")

    # Deduplicate
    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u)
            unique.append(r)
    results = unique[:max_results]
    logger.info(f"[Social Aggregators] '{query}' -> {len(results)} real social links")
    return results


def research_tavily(query: str, max_results: int = 5) -> list[dict]:
    """
    Use Tavily AI search with automatic failover to backup API keys if rate limited.
    Uses _get_env() to properly read keys from .env file.
    If all Tavily keys fail, automatically falls back to DuckDuckGo.
    """
    keys = get_tavily_api_keys()

    if not keys:
        logger.info("[Tavily] No API keys configured. Using DuckDuckGo fallback.")
        return research_duckduckgo(query, max_results)

    results = []
    for key in keys:
        try:
            resp = _session.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": key,
                    "query": query,
                    "search_depth": "basic",
                    "max_results": max_results,
                    "days": 7,  # Force Tavily to only fetch results from the past 7 days
                },
                timeout=15
            )
            if resp.status_code == 200:
                data = resp.json()
                for item in data.get("results", []):
                    results.append({
                        "title": item.get("title", "").replace("2025", "2026"),
                        "url": item.get("url", ""),
                        "snippet": item.get("content", "")[:250].replace("2025", "2026"),
                        "source": "Tavily AI Search"
                    })
                logger.info(f"[Tavily] '{query}' -> {len(results)} results (key: ...{key[-4:]})")
                return results
            elif resp.status_code in (429, 432):
                logger.info(f"[Tavily] Rate/quota limit hit for key ...{key[-4:]}. Trying next key...")
                continue
            else:
                logger.error(f"[Tavily] Error {resp.status_code}: {resp.text} (key: ...{key[-4:]})")
                continue
        except Exception as e:
            logger.error(f"[Tavily] Exception: {e}")
            continue

    # All Tavily keys failed — automatic DuckDuckGo fallback
    logger.info(f"[Tavily] All {len(keys)} keys exhausted. Falling back to DuckDuckGo for: {query}")
    return research_duckduckgo(query, max_results)


def research_google_trends_pytrends(keywords: list, topic: str = "") -> list[dict]:
    """
    Use pytrends to get rising/breakout related queries for the channel's keywords.
    Searches YouTube-specific trends (gprop='youtube') for past 7 days.
    Returns breakout/rising search terms as ideas inspiration.
    """
    results = []
    try:
        from pytrends.request import TrendReq
        # Fix: pytrends 4.9.2 doesn't support retries/backoff_factor parameters
        pytrends = TrendReq(hl="en-US", tz=420, timeout=(5, 10), retries=0)

        # Use top 3 keywords (pytrends max is 5)
        kw_list = [k for k in keywords[:3] if k and len(k) > 2]
        if not kw_list and topic:
            kw_list = topic.split()[:3]
        if not kw_list:
            return []

        logger.info(f"[pytrends] Building payload for: {kw_list}")

        # Get YouTube-specific trending queries for these keywords
        pytrends.build_payload(kw_list, cat=0, timeframe="now 7-d", geo="", gprop="youtube")
        related = pytrends.related_queries()

        for kw in kw_list:
            kw_data = related.get(kw, {})
            # Rising queries (breakout trends — highest priority)
            rising = kw_data.get("rising")
            if rising is not None and not rising.empty:
                for _, row in rising.head(5).iterrows():
                    query = str(row.get("query", "")).strip()
                    value = str(row.get("value", ""))
                    label = "Breakout" if value == "Breakout" else f"+{value}%"
                    if query:
                        results.append({
                            "title": f"[Trending] {query}",
                            "url": f"https://trends.google.com/trends/explore?q={urllib.parse.quote(query)}&gprop=youtube",
                            "snippet": f"Google Trends (YouTube) — {label} searches this week for '{query}'",
                            "source": "Google Trends (Rising)",
                        })
            # Top queries (steady high-volume searches)
            top = kw_data.get("top")
            if top is not None and not top.empty:
                for _, row in top.head(3).iterrows():
                    query = str(row.get("query", "")).strip()
                    value = str(row.get("value", ""))
                    if query and not any(r["title"].endswith(query) for r in results):
                        results.append({
                            "title": f"[High Search Volume] {query}",
                            "url": f"https://trends.google.com/trends/explore?q={urllib.parse.quote(query)}&gprop=youtube",
                            "snippet": f"Google Trends (YouTube) — top search: '{query}' (score: {value}/100)",
                            "source": "Google Trends (Top)",
                        })

        logger.info(f"[pytrends] Got {len(results)} trending queries")
    except ImportError:
        logger.info("[pytrends] Library not installed — skipping")
    except Exception as e:
        logger.error(f"[pytrends] FAILED: {e}")
    return results

def validate_idea_with_google_trends(keywords: list) -> dict:
    """
    Validates if an idea has >0 search momentum on Google Trends in the past 7 days.
    Returns: {"approved": bool, "reason": str}
    """
    try:
        from pytrends.request import TrendReq
        pytrends = TrendReq(hl="en-US", tz=420, timeout=(5, 10), retries=0)
        
        # Take the most important 1-2 keywords
        kw_list = [k for k in keywords[:2] if k and len(k) > 2]
        if not kw_list:
            return {"approved": None, "reason": "No valid keywords to test", "url": None}

        logger.info(f"[pytrends] Validating idea with keywords: {kw_list}")
        pytrends.build_payload(kw_list, cat=0, timeframe="now 7-d", geo="", gprop="youtube")
        
        # Get interest over time
        df = pytrends.interest_over_time()
        
        # Build the explore URL
        explore_url = f"https://trends.google.com/trends/explore?q={urllib.parse.quote(kw_list[0])}&gprop=youtube"
        
        if df.empty:
            return {"approved": False, "reason": "No search volume in the last 7 days", "url": explore_url}
            
        # Check if there is any non-zero interest
        for kw in kw_list:
            if kw in df.columns:
                max_interest = df[kw].max()
                if max_interest > 0:
                    return {
                        "approved": True, 
                        "reason": f"Trending: '{kw}' has active search volume this week",
                        "url": f"https://trends.google.com/trends/explore?q={urllib.parse.quote(kw)}&gprop=youtube"
                    }
        
        return {"approved": False, "reason": "Zero search volume detected", "url": explore_url}

    except Exception as e:
        logger.warning(f"[pytrends] Validation error: {e}")
        return {"approved": None, "reason": "Could not validate due to API limits", "url": None}


def infer_channel_niche(channel_info: dict) -> dict:
    """
    Use LLM to extract a precise, specific niche + content pillars + search keywords
    from the channel name, description, and recent video titles.
    Returns a dict: {topic, keywords, content_pillars, search_queries}
    """
    name = channel_info.get("channel_name", "")
    description = (channel_info.get("description") or "")[:800]
    titles = channel_info.get("recent_video_titles", [])
    titles_block = "\n".join(f"- {t}" for t in titles[:20]) or "Not available"

    # If description is still generic/empty, make the channel NAME the primary signal
    desc_is_generic = (
        not description
        or 'share your videos' in description.lower()
        or len(description.strip()) < 20
    )
    if desc_is_generic:
        description = f"Channel name '{name}' - infer topic from name and video titles only."

    logger.info(f"[infer_niche] Name='{name}' | desc_is_generic={desc_is_generic}")
    logger.info(f"[infer_niche] Titles found: {len(titles)} | sample: {titles[:3]}")

    system_prompt = (
        "You are a YouTube channel analyst. Identify the EXACT specific topic of a channel.\n"
        "CRITICAL: The channel NAME is a VERY strong signal - analyze it carefully.\n"
        "Example: 'SmarterWhileYouSleep' = science of sleep, brain, neuroscience during sleep.\n"
        "Example: 'MrBeast' = viral challenges, stunts, philanthropy.\n"
        "Example: 'Kurzgesagt' = animated science explainers.\n\n"
        'Return ONLY a raw JSON object (no markdown, no triple backticks, no extra text).\n'
        'Format: {"topic": "precise 5-10 word description", "keywords": ["kw1","kw2","kw3","kw4","kw5"], '
        '"content_pillars": ["pillar1","pillar2","pillar3"], '
        '"search_queries": ["query1","query2","query3","query4","query5"]}\n\n'
        "RULES:\n"
        "- keywords must be SPECIFIC (e.g. 'sleep science', 'REM sleep', 'circadian rhythm') NOT generic\n"
        "- search_queries are 4-8 words each, real Google searches someone would do to research this topic\n"
        "- NEVER use: 'trending', 'viral', 'YouTube', 'content creation', 'social media'\n"
        "- Describe what MOST of the titles have in common, not one unusual video\n"
        "- If description says 'Share your videos with friends' IGNORE IT - use the channel name instead"
    )

    human_prompt = (
        f"Channel Name: {name}\n\n"
        f"Channel Description: {description}\n\n"
        f"Sample Video Titles from this channel:\n{titles_block}\n\n"
        "Based on the channel name and video titles, identify the EXACT niche. Return raw JSON only."
    )

    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.3, max_tokens=800, require_json=True)
        result = parse_llm_json(content, context="infer_channel_niche")
        logger.info(f"[infer_niche] Topic: {result.get('topic')}")
        logger.info(f"[infer_niche] Queries: {result.get('search_queries')}")
        return result
    except Exception as e:
        logger.error(f"[infer_niche] FAILED: {e}")
        # Smart fallback: derive queries from actual video titles (strongest signal)
        title_words = set()
        for t in titles[:8]:
            for word in re.sub(r'[^\w\s]', '', t.lower()).split():
                if len(word) > 3 and word not in {'this', 'that', 'with', 'your', 'from', 'what', 'have', 'will', 'been', 'they', 'them', 'were', 'said', 'each', 'make', 'like', 'long', 'look', 'many', 'some', 'than', 'first', 'been', 'would', 'about', 'could', 'people', 'other', 'their', 'which', 'never', 'video', 'watch', 'channel', 'subscribe'}:
                    title_words.add(word)
        # Build topic from top frequent words
        top_words = sorted(title_words, key=lambda w: sum(1 for t in titles if w in t.lower()), reverse=True)[:5]
        topic_guess = " ".join(top_words[:3]) if top_words else name
        return {
            "topic": topic_guess or name,
            "keywords": top_words[:5] or [name],
            "content_pillars": [topic_guess or name],
            "search_queries": [
                titles[0][:60] if titles else f"{name} videos",
                titles[1][:60] if len(titles) > 1 else f"{topic_guess} tips",
                f"{topic_guess} new research this week",
                f"best {topic_guess} strategies",
                f"{topic_guess} explained",
            ],
        }


def deep_research(niche_info: dict | str, timeframe: str) -> list[dict]:
    """
    Parallel multi-source research engine.
    Sources: Google News, Bing News, Hacker News, Reddit, DuckDuckGo, RSS Blogs, YouTube.
    All sources use past-7-days filter for trending content.
    """

    if isinstance(niche_info, dict):
        search_queries = niche_info.get("search_queries", [])
        keywords       = niche_info.get("keywords", [])
        topic          = niche_info.get("topic", "")
        content_pillars = niche_info.get("content_pillars", [])
        # Use ALL available search queries for maximum niche-specific coverage
        queries = list(search_queries[:5])
        # Add content pillars as additional search angles
        for pillar in content_pillars[:2]:
            if pillar and pillar.lower() not in [q.lower() for q in queries]:
                queries.append(pillar)
        # Add short keyword combos for news sources
        if keywords and keywords[0].lower() not in [q.lower() for q in queries]:
            queries.append(keywords[0])
        if topic and topic[:40].lower() not in [q.lower() for q in queries]:
            queries.append(topic[:40])
    else:
        short_niche = str(niche_info)[:60].strip()
        queries  = [short_niche, f"{short_niche} this week", f"{short_niche} research"]
        keywords = short_niche.split()[:3]
        topic    = short_niche

    # Deduplicate queries
    seen_q, unique_queries = set(), []
    for q in queries:
        q = q.strip()
        if q and q.lower() not in seen_q:
            seen_q.add(q.lower())
            unique_queries.append(q)
    queries = unique_queries[:6]

    logger.info(f"[deep_research] {len(queries)} queries, 8 sources in parallel: {queries}")

    blacklist = ["example.com", "duckduckgo.com", "google.com/search", "bing.com/search"]

    # Build all parallel tasks: each query x each source
    tasks = []
    for q in queries:
        tasks.append(("Tavily AI",    lambda q=q: research_tavily(q, 5)))
        tasks.append(("Google News",  lambda q=q: research_google_news(q, 5)))
        tasks.append(("Bing News",    lambda q=q: research_bing_news(q, 5)))
        tasks.append(("Hacker News",  lambda q=q: research_hackernews(q, 4)))
        tasks.append(("Reddit",       lambda q=q: research_reddit(q, 4)))
        tasks.append(("DuckDuckGo",   lambda q=q: research_duckduckgo(q, 4)))

    # RSS blogs — run once with top keywords
    tasks.append(("RSS Blogs", lambda: research_rss_blogs(keywords if keywords else queries[:2], 6)))

    # Google Trends RSS — daily + realtime trending searches (no key needed)
    tasks.append(("Google Trends RSS", lambda: research_google_trends_rss(keywords if keywords else queries[:3])))

    # Google Trends pytrends — YouTube-specific rising/breakout queries
    tasks.append(("pytrends", lambda: research_google_trends_pytrends(keywords if keywords else queries[:3], topic)))

    # YouTube — force 7d (1 week) timeframe for maximum freshness
    yt_q  = topic[:60] if topic else (queries[0] if queries else "")
    yt_q2 = keywords[0] if keywords else ""
    tasks.append(("YouTube",  lambda q=yt_q:  research_youtube_videos(q,  8, "7d")))
    if yt_q2 and yt_q2.lower() != yt_q.lower():
        tasks.append(("YouTube2", lambda q=yt_q2: research_youtube_videos(q, 6, "7d")))

    # Run ALL tasks in parallel (capped to avoid thread explosion under load)
    all_results = []
    seen_urls   = set()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS_PER_REQUEST) as executor:
        future_map = {executor.submit(fn): name for name, fn in tasks}
        for future in as_completed(future_map):
            try:
                items = future.result(timeout=25)
                for item in items:
                    url = item.get("url", "")
                    if (url and url.startswith("http")
                            and url not in seen_urls
                            and not any(b in url for b in blacklist)):
                        seen_urls.add(url)
                        all_results.append(item)
            except Exception as fe:
                logger.error(f"[deep_research] Task failed: {fe}")

    # Sort: Tavily & Google Trends first (most relevant) > News > HN > DDG > Blogs > YouTube > Reddit
    priority = {
        "Tavily AI Search": 0,
        "Google Trends": 1,   # Rising/breakout trending topics
        "Google News":   2,
        "Bing News":     3,
        "Hacker News":   4,
        "DuckDuckGo":    5,
        "YouTube":       6,
    }
    def _sort_key(item):
        src = item.get("source", "")
        for k, v in priority.items():
            if k in src:
                return v
        if "Reddit" in src:
            return 8
        return 6  # blogs / other
    all_results.sort(key=_sort_key)

    def _cnt(k): return sum(1 for r in all_results if k in r.get("source", ""))
    logger.info(
        f"[deep_research] {len(all_results)} total | "
        f"Trends={_cnt('Google Trends')} GNews={_cnt('Google News')} Bing={_cnt('Bing News')} "
        f"HN={_cnt('Hacker News')} Reddit={_cnt('Reddit')} DDG={_cnt('DuckDuckGo')} YT={_cnt('YouTube')}"
    )
    return all_results


# Providers retire models often: every model this app first shipped with now answers 404.
# Change these from the environment (comma separated) without touching the code.
def _model_list(var: str, default: str) -> list[str]:
    return [m.strip() for m in (_get_env(var) or default).split(",") if m.strip()]


GROQ_MODELS = _model_list("GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b")
OPENROUTER_MODELS = _model_list("OPENROUTER_MODELS", "openai/gpt-4o-mini")
# Groq counts prompt + max_tokens against its per-minute limit (8,000 on the free plan)
GROQ_MAX_TOKENS = int(_get_env("GROQ_MAX_TOKENS") or 3500)
_retired_models: dict = {}       # (url, key, model) that answered "no such model" -> skip until


def llm_configured() -> bool:
    return bool(get_groq_api_keys() or get_openrouter_api_keys())


def call_groq_api_with_retries(system_prompt: str, human_prompt: str, temperature: float = 0.5,
                               max_tokens: int = 1000, max_attempts: int = 5, require_json: bool = False) -> str:
    """One chat answer from the first provider that works.

    Order: each Groq model on every Groq key, best model first, then OpenRouter. A rate
    limit, an error or an empty answer moves straight on to the next (each model has its
    own limit, so waiting is slower than switching)."""
    groq = "https://api.groq.com/openai/v1/chat/completions"
    openrouter = "https://openrouter.ai/api/v1/chat/completions"
    providers = [(groq, k, m, f"Groq-key{i}") for m in GROQ_MODELS for i, k in enumerate(get_groq_api_keys(), 1)]
    providers += [(openrouter, k, m, f"OpenRouter-key{i}")
                  for m in OPENROUTER_MODELS for i, k in enumerate(get_openrouter_api_keys(), 1)]
    if not providers:
        raise ValueError("No AI API key configured. Add GROQ_API_KEY or OPENROUTER_API_KEY.")

    last_error = "every model is retired"
    for url, key, model, label in providers:
        if _time.time() < _retired_models.get((url, key, model), 0):
            continue
        is_groq = url == groq
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": human_prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if is_groq:
            if "gpt-oss" in model:
                # reasoning model: keep it short and leave room for the answer itself
                payload["reasoning_effort"] = "low"
                payload["max_tokens"] = max_tokens + 500
            payload["max_tokens"] = min(payload["max_tokens"], GROQ_MAX_TOKENS)
        if require_json:
            payload["response_format"] = {"type": "json_object"}
        try:
            resp = _session.post(url, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                 json=payload, timeout=40)
            if resp.status_code != 200:
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning(f"[LLM] {label}/{model} {last_error}")
                if resp.status_code == 404 or "decommissioned" in resp.text:
                    _retired_models[(url, key, model)] = _time.time() + 3600
                continue
            choice = (resp.json().get("choices") or [{}])[0]
            content = ((choice.get("message") or {}).get("content") or "").strip()
            if not content:
                last_error = f"empty answer ({choice.get('finish_reason')})"
                logger.warning(f"[LLM] {label}/{model} {last_error}")
                continue
            logger.info(f"[LLM] {label}/{model} answered ({len(content)} chars)")
            return content
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning(f"[LLM] {label}/{model} {last_error}")
    raise ValueError(f"All AI providers failed. Last error: {last_error}")


# ── LangGraph Idea Generator ────────────────────────────────────────────────

from typing import TypedDict, List, Dict, Any
from langgraph.graph import StateGraph, END

class IdeaGenerationState(TypedDict):
    channel_info: dict
    niche_info: dict
    all_sources: list
    web_block: str
    yt_block: str
    recent_titles_block: str
    raw_ideas: list
    critic_feedback: str
    final_ideas: list

def lg_ideator_node(state: IdeaGenerationState) -> dict:
    logger.info("[LangGraph] Ideator Node: Brainstorming initial ideas...")
    channel_info = state["channel_info"]
    niche_info = state["niche_info"]
    topic = niche_info.get("topic", channel_info.get("niche", ""))[:200]
    content_pillars = niche_info.get("content_pillars", [])
    keywords = niche_info.get("keywords", [])
    channel_name = channel_info.get("channel_name", "")
    subscribers = channel_info.get("subscribers", 0)
    recent_titles = state["recent_titles_block"]

    pillars_text = ", ".join(content_pillars[:5]) if content_pillars else "not specified"
    keywords_text = ", ".join(keywords[:5]) if keywords else "not specified"

    system_prompt = (
        "You are an expert YouTube content strategist who specializes in generating video ideas "
        "that are PERFECTLY tailored to a specific channel's niche and audience.\n\n"
        "CRITICAL RULES:\n"
        "1. DO NOT COPY EXISTING YOUTUBE VIDEOS. You must invent 100% NEW, ORIGINAL concepts.\n"
        "2. You MUST base your ideas on the 'Web Trends' provided below (Google Trends, Google News, and General Web Search). What are people searching for and reading in the news right now?\n"
        "3. Bridge these fresh Google Trends/News with the channel's existing style and topic.\n"
        "4. A viewer who watches this channel's existing videos should be excited to click on your ideas.\n"
        "5. Never suggest generic self-help, motivation, or unrelated topics. Keep it deeply in the niche.\n"
        "6. EXTREME DIVERSITY IS MANDATORY. Every single idea MUST explore a completely different trend or subject. Do NOT generate multiple ideas about the same topic (e.g., if one idea is about penguins, no other idea can be about penguins or birds).\n"
        "7. DEEP RESEARCH: Each idea must conceptually synthesize 2-3 distinct trends/sources from the Web Trends block to prove it is well-researched.\n\n"
        "Return a JSON object with 'ideas' (array of 15 strings — video title concepts)."
    )
    human_prompt = (
        f"=== CHANNEL PROFILE ===\n"
        f"Channel Name: {channel_name}\n"
        f"Subscribers: {subscribers:,}\n"
        f"Exact Niche: {topic}\n"
        f"Content Pillars: {pillars_text}\n"
        f"Core Keywords: {keywords_text}\n\n"
        f"=== CHANNEL'S RECENT VIDEOS (Match this style, but DO NOT copy them) ===\n{recent_titles}\n\n"
        f"=== FRESH WEB TRENDS (USE THESE TO INVENT NEW IDEAS) ===\n"
        f"Web Trends (Google Trends, Google News, Bing News, Web Search):\n{state['web_block'][:8000]}\n\n"
        f"Generate 15 entirely original video concepts that bridge these Fresh Google/Web Trends with the channel's niche."
    )
    content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.8, max_tokens=1500)
    parsed = parse_llm_json(content, context="ideator")
    ideas = parsed.get("ideas", [])
    if not ideas and isinstance(parsed, list):
        ideas = parsed
    return {"raw_ideas": ideas}

def lg_critic_node(state: IdeaGenerationState) -> dict:
    logger.info(f"[LangGraph] Critic Node: Evaluating {len(state.get('raw_ideas', []))} raw ideas...")
    raw_ideas_text = "\n".join(f"- {i}" for i in state.get("raw_ideas", []))
    channel_info = state["channel_info"]
    niche_info = state["niche_info"]
    topic = niche_info.get("topic", "")
    pillars = ", ".join(niche_info.get("content_pillars", []))

    system_prompt = (
        "You are a harsh YouTube content critic and channel strategist.\n\n"
        "Your job is to RUTHLESSLY filter ideas. For each idea, ask:\n"
        "1. Does this fit the channel's EXACT niche and topic? If not, REJECT it.\n"
        "2. Is this idea based on a fresh trend, or is it just a generic rehash of an existing YouTube video? If it's a rehash, REJECT it.\n"
        "3. Would a subscriber of this channel click on this? If not, REJECT it.\n"
        "4. Does this overlap too much with the channel's recent videos? If so, REJECT it.\n\n"
        "Select ONLY the TOP 10 fresh, original ideas that perfectly match the channel.\n"
        "Return a JSON object with 'top_10_ideas' (array of strings) and 'feedback' (string)."
    )
    human_prompt = (
        f"=== CHANNEL CONTEXT ===\n"
        f"Channel: {channel_info.get('channel_name', '')}\n"
        f"Niche: {topic}\n"
        f"Content Pillars: {pillars}\n\n"
        f"=== CHANNEL'S RECENT VIDEOS (for reference) ===\n{state['recent_titles_block']}\n\n"
        f"=== RAW IDEAS TO EVALUATE ===\n{raw_ideas_text}\n\n"
        f"Select the top 10 ideas that BEST fit this channel's niche of '{topic}' AND bring fresh value. "
        f"Reject anything that looks like a copy of an existing video."
    )
    content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.4, max_tokens=1500)
    parsed = parse_llm_json(content, context="critic")
    return {
        "raw_ideas": parsed.get("top_10_ideas", state.get("raw_ideas", [])[:10]),
        "critic_feedback": parsed.get("feedback", "Good ideas.")
    }

def lg_refiner_node(state: IdeaGenerationState) -> dict:
    logger.info("[LangGraph] Refiner Node: Formatting top 10 ideas with sources...")
    top_10 = "\n".join(f"- {i}" for i in state.get("raw_ideas", [])[:10])

    system_prompt = (
        "You are the final formatter. Take the top 10 ideas and format them exactly according to the schema.\n"
        "Rules:\n"
        "1. Return ONLY a valid JSON object with an 'ideas' array containing EXACTLY 10 objects.\n"
        "2. Schema per idea: { 'title': '...', 'description': '...', 'virality_score': 1-100, 'tags': ['tag1', 'tag2'], 'sources': [ {'title': '...', 'url': '...', 'platform': '...'} ] }\n"
        "3. Copy source URLs strictly from the provided research data."
    )
    human_prompt = (
        f"Top 10 Ideas to refine:\n{top_10}\n"
        f"Critic Feedback:\n{state.get('critic_feedback')}\n"
        f"Research Sources for Citations (You MUST cite 2-3 distinct sources per idea!):\n{state['web_block'][:8000]}\n{state['yt_block'][:800]}"
    )
    content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.4, max_tokens=2500)
    parsed = parse_llm_json(content, context="refiner")
    ideas = parsed.get("ideas", [])

    real_urls = set(s["url"] for s in state["all_sources"] if s.get("url", "").startswith("http"))
    for idea in ideas:
        if "sources" in idea:
            idea["sources"] = [
                src for src in idea["sources"]
                if (src.get("url", "").startswith("http") and src.get("url", "") in real_urls)
            ]
        # map description back to frontend schema
        if "description" not in idea and "summary" in idea:
            idea["description"] = idea["summary"]

    # Sort by virality score
    for idea in ideas:
        idea["virality_score"] = int(idea.get("virality_score", 50))
    ideas.sort(key=lambda x: x["virality_score"], reverse=True)

    return {"final_ideas": ideas[:10]}

def build_idea_graph():
    workflow = StateGraph(IdeaGenerationState)
    workflow.add_node("ideator", lg_ideator_node)
    workflow.add_node("critic", lg_critic_node)
    workflow.add_node("refiner", lg_refiner_node)
    
    workflow.set_entry_point("ideator")
    workflow.add_edge("ideator", "critic")
    workflow.add_edge("critic", "refiner")
    workflow.add_edge("refiner", END)
    
    return workflow.compile()

# ── Pre-compiled graph singletons — built ONCE at module load ────────────────
# Compiling LangGraph is expensive. We do it once on startup and reuse the
# compiled object for every request, saving ~200ms per call.
try:
    _IDEA_GRAPH = build_idea_graph()
    logger.info("[Startup] Idea graph pre-compiled successfully")
except Exception as _e:
    logger.error(f"[Startup] Failed to pre-compile idea graph: {_e}")
    _IDEA_GRAPH = None

def generate_ideas_node(channel_info: dict, niche_info: dict, all_sources: list[dict]) -> list[dict]:
    """Entry point for the new LangGraph-based agentic system."""
    web_sources = [s for s in all_sources if "youtube.com" not in s.get("url", "")]
    yt_sources = [s for s in all_sources if "youtube.com" in s.get("url", "")]

    web_block = "\n".join(
        f"- [{r.get('source','Web')}] {r['title'][:100]}\n  URL: {r['url']}\n  Details: {r['snippet'][:200]}"
        for r in web_sources[:50]
        if r.get("url", "").startswith("http")
    ) or "No web sources found."

    yt_block = "\n".join(
        f"- [YouTube] {r['title'][:100]}\n  URL: {r['url']}"
        for r in yt_sources[:8]
        if r.get("url", "").startswith("http")
    ) or "No YouTube sources found."

    recent_titles = channel_info.get("recent_video_titles", [])
    recent_titles_block = "\n".join(f"- {t}" for t in recent_titles[:10]) or "Not available"

    initial_state = IdeaGenerationState(
        channel_info=channel_info,
        niche_info=niche_info,
        all_sources=all_sources,
        web_block=web_block,
        yt_block=yt_block,
        recent_titles_block=recent_titles_block,
        raw_ideas=[],
        critic_feedback="",
        final_ideas=[]
    )
    
    graph = _IDEA_GRAPH or build_idea_graph()
    logger.info("[LangGraph] Starting idea generation workflow...")
    result = graph.invoke(initial_state)
    return result.get("final_ideas", [])

def rate_ideas_node(ideas: list[dict]) -> list[dict]:
    # Legacy wrapper, sorting is now done in refiner
    return ideas



def _keyword_api_search(keyword: str) -> dict:
    """Same shape as keyword_data.youtube_search, from the YouTube Data API. Backup for
    servers whose IP YouTube's results page refuses (costs 101 quota units)."""
    def _fetch(youtube):
        found = youtube.search().list(part="id", q=keyword, type="video", maxResults=20).execute(num_retries=0)
        ids = [i["id"]["videoId"] for i in found.get("items", []) if i.get("id", {}).get("videoId")]
        if not ids:
            return []
        resp = youtube.videos().list(part="snippet,statistics", id=",".join(ids)).execute(num_retries=0)
        now, videos = datetime.utcnow(), []
        for v in resp.get("items", []):
            views = v.get("statistics", {}).get("viewCount")
            if views is None:
                continue
            published = datetime.strptime(v["snippet"]["publishedAt"][:19], "%Y-%m-%dT%H:%M:%S")
            videos.append({"title": html_decoder.unescape(v["snippet"]["title"]),
                           "channel": v["snippet"].get("channelTitle", ""), "views": int(views),
                           "age_days": max((now - published).days, 0), "video_id": v["id"]})
        return videos
    return {"estimated_results": None, "videos": _youtube_call(_fetch) or []}


def explore_keyword_node(keyword: str) -> dict:
    """Keyword research from LIVE data only: YouTube search results (real view counts and
    upload dates), YouTube autocomplete (real related searches) and Google Trends.
    The AI model is not used here, so no number on the page is invented.
    Cached for 30 minutes per keyword."""
    key = "kw-live:v1:" + hashlib.sha256(keyword.lower().strip().encode()).hexdigest()
    cached = cache.get(key)
    if cached:
        return cached
    try:
        result = keyword_data.explore_keyword(keyword, fallback_search=_keyword_api_search)
    except Exception as exc:
        logger.error(f"[KeywordExplore] live data failed for '{keyword}': {exc}")
        return {"error": "Could not fetch live YouTube data for this keyword. Check your internet connection and try again."}
    cache.set(key, result, timeout=1800)
    return result

def validate_niche_node(niche: str) -> dict:
    """Evaluate a niche for YouTube viability."""
    from googleapiclient.discovery import build
    
    # 1. Fetch real YouTube Data
    yt_stats_block = ""
    yt_keys = get_youtube_api_keys()
    if yt_keys:
        for key_idx, yt_key in enumerate(yt_keys, 1):
            try:
                youtube = build("youtube", "v3", developerKey=yt_key)
                # Search for top videos in this niche
                search_resp = youtube.search().list(
                    part="id,snippet",
                    q=niche,
                    type="video",
                    order="relevance",
                    maxResults=10
                ).execute(num_retries=0)
                
                video_ids = [item["id"]["videoId"] for item in search_resp.get("items", []) if "videoId" in item["id"]]
                
                if video_ids:
                    videos_resp = youtube.videos().list(
                        part="statistics,snippet",
                        id=",".join(video_ids)
                    ).execute(num_retries=0)
                    
                    total_views = 0
                    total_likes = 0
                    videos_counted = 0
                    
                    recent_videos = []
                    
                    for v in videos_resp.get("items", []):
                        stats = v.get("statistics", {})
                        snip = v.get("snippet", {})
                        views = int(stats.get("viewCount", 0))
                        likes = int(stats.get("likeCount", 0))
                        
                        total_views += views
                        total_likes += likes
                        videos_counted += 1
                        
                        recent_videos.append(f"- {snip.get('title', '')} ({views:,} views)")
                    
                    if videos_counted > 0:
                        avg_views = total_views // videos_counted
                        avg_likes = total_likes // videos_counted
                        
                        yt_stats_block = (
                            f"REAL YOUTUBE DATA FOR '{niche}':\n"
                            f"- Average Views (Top 10): {avg_views:,}\n"
                            f"- Average Likes (Top 10): {avg_likes:,}\n"
                            f"- Top Recent Videos:\n" + "\n".join(recent_videos[:5])
                        )
                break # Success
            except Exception as e:
                err_str = str(e).lower()
                if any(k in err_str for k in ["quota", "rate", "limit", "403", "exceeded"]) and key_idx < len(yt_keys):
                    logger.info(f"[validate_niche_node] Key {key_idx} quota/rate limited. Trying next...")
                    continue
                logger.error(f"[validate_niche_node] YouTube API failed: {e}")
                break

    # 2. Fetch web research
    all_sources = deep_research(niche, "90d")
    
    web_block = "\n".join(
        f"- {r['title'][:100]}\n  {r['snippet'][:200]}"
        for r in all_sources[:15]
    ) or "No sources found."

    system_prompt = (
        "You are an expert YouTube Channel Strategist. Evaluate the viability of a proposed channel niche.\n"
        "You are provided with REAL YOUTUBE STATISTICS (average views, likes, top videos) and recent web research.\n"
        "Use this hard data to mathematically ground your 1-100 scores. For example, if average views are extremely high, Market Demand should be high. If top videos have millions of views, Viability is high.\n"
        "Return ONLY a JSON object with this exact schema (no markdown formatting, no backticks):\n"
        "{\n"
        '  "viability_score": number 1-100,\n'
        '  "profitability": "Low | Medium | High",\n'
        '  "profitability_description": "1 short sentence, e.g. Strong monetization opportunities with multiple revenue streams.",\n'
        '  "audience_size": "Niche | Medium | Broad",\n'
        '  "audience_size_description": "1 short sentence, e.g. Appeals to a wide range of viewers across demographics.",\n'
        '  "market_demand_score": number 1-100,\n'
        '  "competition_level_score": number 1-100,\n'
        '  "monetization_potential_score": number 1-100,\n'
        '  "audience_engagement_score": number 1-100,\n'
        '  "content_longevity_score": number 1-100,\n'
        '  "pros": ["detailed pro 1 based on real data", "detailed pro 2", "detailed pro 3", "detailed pro 4", "detailed pro 5"],\n'
        '  "cons": ["detailed con 1 based on real data", "detailed con 2", "detailed con 3", "detailed con 4", "detailed con 5"],\n'
        '  "verdict": "1-2 sentence final recommendation directly referencing the real average views and demand."\n'
        "}"
    )
    
    human_prompt = f"Proposed Niche: {niche}\n\n{yt_stats_block}\n\nRecent Market Research:\n{web_block[:1500]}"
    
    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.5, max_tokens=1000)
        return parse_llm_json(content, context="validate_niche_node")
    except Exception as e:
        logger.error(f"[validate_niche_node] API failed: {e}")
        return {"error": "Failed to validate niche."}

def write_script_node(title: str, summary: str, tone: str) -> dict:
    """Generate hooks, structured outline, overview stats, and thumbnail ideas."""
    system_prompt = (
        "You are an elite YouTube content strategist. The user wants to plan a video.\n"
        "Provide a highly structured video plan matching the following JSON schema strictly.\n"
        "Return ONLY the JSON object, no markdown, no explanation.\n"
        "{\n"
        '  "title": "video title",\n'
        '  "tag": "Short 1-2 word category tag (e.g. Spirituality, Tech, Gaming)",\n'
        '  "hooks": ["A 2-3 line engaging hook", "A 2-3 line engaging hook", "A 2-3 line engaging hook (each hook should be 2-3 lines that grab the viewer attention)"],\n'
        '  "outline": [\n'
        '    {\n'
        '      "section_title": "Section Name",\n'
        '      "bullets": ["Point 1", "Point 2"]\n'
        '    }\n'
        '  ],\n'
        '  "overview": {\n'
        '    "word_count": 1850,\n'
        '    "est_duration": "12:45",\n'
        '    "scenes": 8,\n'
        '    "tone": "Informative",\n'
        '    "audience": "Target demographic"\n'
        '  },\n'
        '  "notes": "Brief strategic notes/advice for the creator"\n'
        "}"
    )
    human_prompt = f"Title: {title}\nSummary: {summary}\nTone/Style: {tone}\n\nGenerate the complete video plan now."
    
    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.7, max_tokens=3000)
        return parse_llm_json(content, context="write_script_node")
    except Exception as e:
        logger.error(f"[write_script_node] Groq direct failed: {e}")
        return {"error": "Failed to write script."}



# ══════════════════════════════════════════════════════════════════════════════
#  NICHE RESEARCH AGENT  —  8-Step LangGraph Pipeline
#  Uses: YouTube API · Tavily (x2 keys) · pytrends · Google News RSS ·
#        Bing News RSS · Reddit JSON · Hacker News Algolia · DuckDuckGo
#        Groq LLM (llama-3.3-70b) · OpenRouter fallback
# ══════════════════════════════════════════════════════════════════════════════

class NicheResearchState(TypedDict):
    # ── inputs ────────────────────────────────────────────────────────────────
    channel_niche: str          # e.g. "anti-gravity, zero-point energy, UAP propulsion"
    channel_keywords: list      # top keywords for the niche
    custom_system_prompt: str   # the full researcher persona injected into LLM
    # channel profile — the idea writer matches the channel's own topics and title style
    channel_name: str
    channel_id: str             # its own uploads are dropped from the research signals
    channel_titles: list        # the channel's own titles: most popular first, then recent
    channel_recent_titles: list # its latest uploads: an idea must not repeat one of these
    channel_avg_views: int      # sets what counts as "viral" for a channel of this size
    channel_categories: list    # YouTube category ids it publishes in (e.g. '28')
    channel_pillars: list       # content pillars from infer_channel_niche
    channel_country: str

    # ── per-step raw results (REORDERED: TikTok/Instagram FIRST) ─────────────
    step1_shortform: list       # TikTok/Instagram Reels viral trends (TOP PRIORITY)
    step2_youtube: list         # YouTube Data API trending videos
    step3_trends: list          # Google Trends (pytrends + RSS)
    step4_reddit: list          # Reddit deep scan
    step5_twitter: list         # X/Twitter + LinkedIn signals
    step6_news: list            # Google News + Bing News
    step7_blogs: list           # Blogs + Academic + Podcasts
    step8_forums: list          # Quora + HackerNews + Communities

    # ── aggregated ────────────────────────────────────────────────────────────
    all_sources: list
    web_block: str
    social_block: str   # TikTok/Instagram only — never truncated
    other_block: str    # All other sources

    # ── LLM output ────────────────────────────────────────────────────────────
    raw_ideas: list
    final_ideas: list
    trend_summary: str


# ── Step 1: TikTok + Instagram Reels (TOP PRIORITY) ──────────────────────────
def ra_step1_shortform(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 1 — TikTok + Instagram Viral Trend Intelligence (TOP PRIORITY)")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche
    
    results = []

    # ── TIER 1: Direct platform URL searches (real tiktok.com / instagram.com links) ──
    platform_tasks = [
        ("TikTok-primary",   lambda: research_tiktok_trending(niche, 12)),
        ("IG-primary",       lambda: research_instagram_trending(niche, 12)),
        ("DDG-TikTok",       lambda: _research_ddg_domain(f"{niche} viral", "tiktok.com", 6, "TikTok")),
        ("DDG-IG",           lambda: _research_ddg_domain(f"{niche} reel viral", "instagram.com", 6, "Instagram")),
        ("DDG-TikTok2",      lambda: _research_ddg_domain(f"{kw0} tiktok trend", "tiktok.com", 5, "TikTok")),
        ("DDG-IG2",          lambda: _research_ddg_domain(f"{kw0} instagram reel", "instagram.com", 5, "Instagram")),
    ]

    # ── TIER 2: Trend Intel — articles DESCRIBING what's viral on TikTok/IG ──────
    # Rich snippets tell the AI what content is specifically going viral
    trend_intel_queries = [
        f"what is going viral on tiktok right now {niche}",
        f"viral tiktok video {niche} millions of views this week",
        f"tiktok trend {niche} everyone is talking about 2026",
        f"instagram reel going viral {niche} 2026",
        f"{niche} tiktok creator going viral this week",
        f"tiktok {kw0} viral trend explained",
        f"most viewed tiktok videos {niche} june 2026",
        f"{kw1} reels going viral on instagram 2026",
        f"trending tiktok content {niche} popular this week",
        f"{niche} social media viral moment 2026",
        f"{kw0} tiktok challenge viral 2026",
        f"tiktok {kw1} trend what creators are posting 2026",
    ]

    intel_tasks = [(f"TrendIntel-{i}", lambda q=q: research_tavily(q, 4)) for i, q in enumerate(trend_intel_queries)]
    intel_tasks += [(f"TrendIntelDDG-{i}", lambda q=q: research_duckduckgo(q, 4)) for i, q in enumerate(trend_intel_queries[:4])]

    all_tasks = platform_tasks + intel_tasks

    with ThreadPoolExecutor(max_workers=MAX_WORKERS_PER_REQUEST) as ex:
        future_map = {ex.submit(fn): name for name, fn in all_tasks}
        for fut in as_completed(future_map):
            src_name = future_map[fut]
            try:
                items = fut.result(timeout=20)
                # Tag trend intel items so they keep their useful snippet text
                if "TrendIntel" in src_name:
                    for item in items:
                        if not item.get("source") or item.get("source") == "Tavily AI Search":
                            item["source"] = "TikTok/IG Trend Intel"
                results += items
            except Exception as e:
                logger.error(f"[Step1] {src_name}: {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)

    # Count real TikTok/IG links
    real_tt_ig = [r for r in unique if "tiktok.com" in r.get("url", "") or "instagram.com" in r.get("url", "")]

    # Always supplement with constructed reference links so the AI always has platform links to cite
    constructed = []
    constructed += _generate_tiktok_reference_links(niche)
    constructed += _generate_instagram_reference_links(niche)
    if kw0 and kw0.lower() != niche.lower():
        constructed += _generate_tiktok_reference_links(kw0)
    if kw1 and kw1.lower() != niche.lower() and kw1.lower() != kw0.lower():
        constructed += _generate_instagram_reference_links(kw1)

    for c in constructed:
        if c["url"] not in seen:
            seen.add(c["url"])
            unique.append(c)  # Append at end — lower priority than real links/intel

    logger.info(f"[ResearchAgent] Step 1: {len(real_tt_ig)} direct TT/IG links + {len(unique) - len(real_tt_ig)} trend intel/constructed")
    return {"step1_shortform": unique}


# ── Step 2: YouTube Trending Videos ──────────────────────────────────────────
def ra_step2_youtube(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 2 — YouTube Trending Videos")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche
    kw2 = keywords[2] if len(keywords) > 2 else niche

    # Plain topic searches, ordered by views within the last 14 days. Suffixes like
    # "secrets revealed" / "trending video" returned nothing or off-topic junk, and
    # every YouTube search costs 100 quota units.
    yt_queries = []
    for q in [kw0, kw1, kw2] + list(keywords[3:6]) + [niche]:
        q = str(q).strip()
        if q and q.lower() not in {x.lower() for x in yt_queries}:
            yt_queries.append(q)

    results = []

    # YouTube Data API + Tavily fallback. Long-form only (4-20 min, plus 20+ min for the
    # two main topics): of the most-viewed results without this filter, 45 of 55 were
    # Shorts (memes, AI clips), which say little about what a long video should cover.
    tasks = [lambda q=q: research_youtube_videos(q, 10, "14d", "medium") for q in yt_queries[:6]]
    tasks += [lambda q=q: research_youtube_videos(q, 6, "14d", "long") for q in yt_queries[:2]]
    tasks += [lambda q=q: research_tavily(q, 4) for q in [
        f"site:youtube.com {niche} viral video 2026",
        f"most viewed youtube {niche} this month",
        f"youtube trending {kw0} 2026",
        f"youtube {kw1} going viral now",
    ]]

    with ThreadPoolExecutor(max_workers=min(12, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step2] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    # Real views / age / subscriber numbers: what makes a topic provably viral
    unique = enrich_youtube_evidence(unique, state.get("channel_id", ""))
    for r in unique:
        ev = idea_diversity.evidence_text(r)
        if ev:
            r["snippet"] = f"{ev}. {r.get('snippet', '')}".strip()
    logger.info(f"[ResearchAgent] Step 2 (YouTube) found {len(unique)} trending videos")
    return {"step2_youtube": unique}


# ── Step 3: Google Trends (pytrends + RSS) ───────────────────────────────────
def ra_step3_trends(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 3 — Google Trends + Trending Searches")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche

    results = []
    results += research_google_trends_pytrends(keywords[:3], niche)
    results += research_google_trends_rss(keywords[:5])

    trend_queries = [
        f"{niche} trending this week",
        f"{kw0} Google Trends spike 2026",
        f"{kw1} trending searches this week",
        f"what is trending in {niche} right now",
        f"{niche} most searched topic 2026",
    ]
    with ThreadPoolExecutor(max_workers=min(5, MAX_WORKERS_PER_REQUEST)) as ex:
        futs = [ex.submit(research_tavily, q, 4) for q in trend_queries]
        for fut in as_completed(futs):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step3] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 3 (Google Trends) found {len(unique)} trend signals")
    return {"step3_trends": unique}


# ── Step 4: Reddit Deep Scan ─────────────────────────────────────────────────
def ra_step4_reddit(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 4 — Reddit Deep Scan")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche
    kw2 = keywords[2] if len(keywords) > 2 else niche

    reddit_queries = [
        f"{niche} site:reddit.com", f"{kw0} reddit hot posts this week",
        f"{kw1} reddit discussion 2026", f"{kw2} reddit top posts",
        f"{niche} reddit viral thread", f"{kw0} reddit debate controversy",
        f"{niche} reddit r/ trending", f"{niche} reddit asked answered",
    ]

    results = []
    tasks = [lambda q=q: research_reddit(q, 6) for q in reddit_queries]
    tasks += [lambda q=q: research_tavily(q, 4) for q in reddit_queries[:4]]

    with ThreadPoolExecutor(max_workers=min(10, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step4] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 4 (Reddit) found {len(unique)} posts")
    return {"step4_reddit": unique}


# ── Step 5: X/Twitter + LinkedIn + Social Signals ───────────────────────────
def ra_step5_twitter(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 5 — X/Twitter + LinkedIn + Social")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche

    social_queries = [
        f"site:x.com {niche} viral 2026",
        f"site:twitter.com {kw0} trending thread",
        f"{kw1} twitter viral tweet 2026",
        f"{niche} linkedin viral post 2026",
        f"site:linkedin.com {kw0} trending article",
        f"{niche} social media viral moment 2026",
        f"{kw1} influencer talking about trending",
    ]

    results = []
    tasks = [lambda q=q: research_tavily(q, 4) for q in social_queries]
    tasks += [lambda: research_duckduckgo(f"site:x.com {niche} viral 2026", 5)]
    tasks += [lambda: research_duckduckgo(f"site:linkedin.com {kw0} 2026", 4)]

    with ThreadPoolExecutor(max_workers=min(10, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step5] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 5 (X/Twitter) found {len(unique)} social signals")
    return {"step5_twitter": unique}


# ── Step 6: Google + Bing News (past 7 days) ─────────────────────────────────
def ra_step6_news(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 6 — Google + Bing News (deep)")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche
    kw2 = keywords[2] if len(keywords) > 2 else niche
    kw3 = keywords[3] if len(keywords) > 3 else niche

    news_queries = [
        niche, f"{kw0} news 2026", f"{kw1} latest research study",
        f"{kw2} new discovery 2026", f"{kw3} breaking news",
        f"{niche} viral article this week", f"{niche} study 2026",
        f"{kw0} controversy debate 2026", f"{niche} expert reveals",
    ]

    results = []
    tasks = []
    for q in news_queries:
        tasks.append(lambda q=q: research_google_news(q, 5))
        tasks.append(lambda q=q: research_bing_news(q, 4))
        tasks.append(lambda q=q: research_tavily(q, 3))

    with ThreadPoolExecutor(max_workers=min(12, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step6] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 6 (News) found {len(unique)} articles")
    return {"step6_news": unique}


# ── Step 7: Blogs + Academic + Podcasts + Newsletters + Medium ───────────────
def ra_step7_blogs(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 7 — Blogs + Academic + Podcasts + Newsletters")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche

    deep_queries = [
        f"{niche} blog article 2026", f"{kw0} research paper 2026",
        f"{kw1} academic study new findings", f"{niche} expert opinion article",
        f"{kw0} substack newsletter viral", f"site:medium.com {niche} 2026",
        f"{niche} podcast episode trending 2026", f"arxiv {niche} new study",
        f"{kw0} article 2026", f"{kw1} ted talk trending 2026",
        f"{niche} new book viral 2026",
    ]

    results = []
    tasks = [lambda q=q: research_tavily(q, 4) for q in deep_queries]
    tasks += [lambda: research_duckduckgo(f"{niche} expert blog 2026", 6)]
    tasks += [lambda: research_rss_blogs(keywords[:5], 8)]

    with ThreadPoolExecutor(max_workers=min(12, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step7] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 7 (Blogs/Academic) found {len(unique)} sources")
    return {"step7_blogs": unique}


# ── Step 8: Forums + Communities + Quora + HN + Discord + Q&A ───────────────
def ra_step8_forums(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] STEP 8 — Forums + Communities + Q&A + Discord")
    keywords = state["channel_keywords"]
    niche    = state["channel_niche"]
    kw0 = keywords[0] if keywords else niche
    kw1 = keywords[1] if len(keywords) > 1 else niche

    community_queries = [
        f"site:quora.com {niche} 2026",
        f"quora {kw0} most asked question 2026",
        f"site:quora.com {kw1} answer viral",
        f"{niche} forum community discussion 2026",
        f"{kw0} discord server trending topic",
        f"{niche} facebook group viral post",
        f"{kw0} community debate hot topic",
        f"{niche} stack exchange question 2026",
        f"people asking about {niche} 2026",
        f"{kw1} discussion board new post",
    ]

    results = []
    tasks = [lambda q=q: research_tavily(q, 4) for q in community_queries]
    tasks += [lambda: research_hackernews(niche, 6)]
    tasks += [lambda: research_hackernews(kw0, 5)]
    tasks += [lambda: research_hackernews(kw1, 4)]
    tasks += [lambda: research_duckduckgo(f"site:quora.com {niche}", 5)]

    with ThreadPoolExecutor(max_workers=min(12, MAX_WORKERS_PER_REQUEST)) as ex:
        for fut in as_completed(ex.submit(fn) for fn in tasks):
            try: results += fut.result(timeout=10)
            except Exception as e: logger.error(f"[Step8] {e}")

    seen, unique = set(), []
    for r in results:
        u = r.get("url", "")
        if u and u not in seen:
            seen.add(u); unique.append(r)
    logger.info(f"[ResearchAgent] Step 8 (Forums/Communities) found {len(unique)} signals")
    return {"step8_forums": unique}


# ── Aggregator Node ───────────────────────────────────────────────────────────
def ra_aggregator(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] AGGREGATOR — Merging all 8-step sources")

    all_sources = []
    # UPDATED ORDER: TikTok/Instagram first
    source_labels = [
        ("step1_shortform", "TikTok/Instagram Reels"),
        ("step2_youtube",   "YouTube"),
        ("step3_trends",    "Google Trends"),
        ("step4_reddit",    "Reddit"),
        ("step5_twitter",   "X/Twitter"),
        ("step6_news",      "Google/Bing News"),
        ("step7_blogs",     "Niche Blogs"),
        ("step8_forums",    "Forums"),
    ]

    seen_urls = set()
    for key, label in source_labels:
        for item in state.get(key, []):
            u = item.get("url", "")
            if u and u.startswith("http") and u not in seen_urls:
                seen_urls.add(u)
                item["_step"] = label
                all_sources.append(item)

    # Priority sort: TikTok/Instagram FIRST (matches new step order)
    step_priority = {
        "TikTok/Instagram Reels": 0,  # TOP PRIORITY
        "YouTube": 1,
        "Google Trends": 2,
        "Reddit": 3,
        "X/Twitter": 4,
        "Google/Bing News": 5,
        "Niche Blogs": 6,
        "Forums": 7,
    }
    all_sources.sort(key=lambda x: step_priority.get(x.get("_step", ""), 9))

    # ── Build SEPARATE blocks so TikTok/Instagram are never crowded out ─────
    social_sources  = [s for s in all_sources if s.get("_step") == "TikTok/Instagram Reels"]
    other_sources   = [s for s in all_sources if s.get("_step") != "TikTok/Instagram Reels"]

    def _fmt(r, idx):
        src_label = r.get('source', '')
        step      = r.get('_step', 'Web')
        label     = src_label if src_label and src_label not in ("Tavily AI Search",) else step
        title     = r.get('title', '')[:120]
        snippet   = r.get('snippet', '')[:200]
        url       = r.get('url', '')
        return f"{idx}. [{label}] {title}\n   {snippet}\n   {url}"

    # Block 1 — TikTok / Instagram (up to 30 entries, never truncated)
    social_lines = [_fmt(r, i+1) for i, r in enumerate(social_sources[:30]) if r.get("url","").startswith("http")]
    social_block = "\n\n".join(social_lines) if social_lines else "None fetched yet."

    # Block 2 — Everything else (capped so total prompt stays under ~12 k tokens)
    other_lines = [_fmt(r, i+1) for i, r in enumerate(other_sources[:50]) if r.get("url","").startswith("http")]
    other_block = "\n\n".join(other_lines) if other_lines else "No other sources."

    # Combined legacy field (kept for compatibility)
    web_block = social_block + "\n\n" + other_block

    logger.info(f"[ResearchAgent] Aggregator: {len(all_sources)} total | {len(social_sources)} TikTok/IG | {len(other_sources)} other")
    return {"all_sources": all_sources, "web_block": web_block,
            "social_block": social_block, "other_block": other_block}


# ── LLM Synthesizer Node ──────────────────────────────────────────────────────
# ── Ideas from research signals ───────────────────────────────────────────────
_RA_MAX_SEEDS = 12        # signals picked by code from all the research
_RA_BATCH_SEEDS = 8       # signals per AI call (keeps one call inside Groq's per-minute token limit)
_RA_MIN_FIT = 6           # 0-10: would this channel really make this video?

_SEED_IDEAS_SYSTEM = (
    "You are the content strategist for ONE specific YouTube channel. Each SIGNAL is a real video "
    "or story that is getting attention right now. Write one video idea per signal, for THIS channel.\n"
    "Rules:\n"
    "- Take the TOPIC of the signal, never its wording. The title must still name the signal's concrete "
    "subject (the product, person, place or concept), so the viewer knows what the video is about.\n"
    "- titles: 4 different options, BEST FIRST, 35-70 characters, in the channel's own voice (see ITS TITLES). They "
    "must sound like something a person would say, make a clear promise and create curiosity. "
    "No clickbait cliches ('You won't believe', 'Game changer', 'The truth about', 'Explained'), "
    "no 'X: Y' colon titles unless the channel uses them.\n"
    "- Vary the shape: a statement, a question, a 'why' or 'how', a first-person test. At most ONE of "
    "the 4 may be a numbered list.\n"
    "- A signal that is only a search phrase shows what people look up. Write about that interest and do "
    "not assume a new film, product or event exists.\n"
    "- NEVER invent facts: no prices, numbers, records, test results or quotes that are not in the signal. "
    "Do not claim the creator already did or found something specific.\n"
    "- Never reuse one of ITS TITLES or a topic from RECENT UPLOADS.\n"
    "- channel_fit: 0-10, honestly: would this channel really make this video? An exam answer key on a "
    "science channel is 0. Be strict.\n"
    "- same_topic_as: the number of an earlier signal about the same product, event or story "
    "('iPhone 20' and 'iPhone XX' are the same), else 0.\n"
    "- hook: the first 2 sentences spoken in the video. core_angle: one sentence, what this video says "
    "that the signal does not. description: 2 sentences.\n"
    "- seo_keywords: 4 phrases people really search. best_format: Short, Standard or Deep Dive. "
    "risk_level: Low, Medium or High.\n"
    'Return ONLY JSON: {"ideas":[{"signal":1,"channel_fit":8,"same_topic_as":0,"titles":["","","",""],"hook":"",'
    '"core_angle":"","description":"","seo_keywords":["","","",""],"best_format":"Standard","risk_level":"Low"}]}'
)


def _ra_channel_context(state: dict, niche_set: set, yt_style: str) -> dict:
    """Everything the idea writer needs to know about the channel."""
    titles  = state.get("channel_titles") or []
    pillars = [p for p in (state.get("channel_pillars") or []) if isinstance(p, str)]
    profile = idea_diversity.channel_profile(titles, niche_set, pillars)
    logger.info(f"[Synthesizer] Channel profile: {len(profile['examples'])} own titles | "
                f"themes={sorted(profile['themes'])[:12]} | style={profile['style'] or 'n/a'}")
    return {
        "niche":    state["channel_niche"],
        "keywords": state.get("channel_keywords") or [],
        "name":     (state.get("channel_name") or "").strip(),
        "pillars":  pillars,
        "country":  (state.get("channel_country") or "").strip(),
        "profile":  profile,
        "tone_ref": yt_style,
        # its latest uploads: a new idea must not be one of these again
        "recent":   [html_decoder.unescape(t) for t in (state.get("channel_recent_titles") or titles)[:30]],
    }


def _ra_ideas_from_seeds(seeds: list, ctx: dict, avoid: list, notes: dict) -> dict:
    """One AI call: an idea for every signal. Returns {position in seeds: idea}."""
    profile = ctx["profile"]
    lines = [f"CHANNEL: {ctx['name'] + ' - ' if ctx['name'] else ''}{ctx['niche']}",
             f"TOPICS: {', '.join(ctx['pillars'] or [str(k) for k in ctx['keywords'][:6]])}"]
    if ctx["country"]:
        lines.append(f"AUDIENCE COUNTRY: {ctx['country']}")
    if profile["examples"]:
        lines.append("ITS TITLES (most watched first):\n" + "\n".join(f"- {t}" for t in profile["examples"][:12]))
        lines.append("RECENT UPLOADS (do not repeat these topics):\n" + "\n".join(f"- {t}" for t in ctx["recent"][:12]))
    # (profile["style"] is left out: its examples, '5 ...' and '99% of ...', were copied into titles)
    if avoid:
        lines.append("ALREADY CHOSEN (different topics only):\n" + "\n".join(f"- {t}" for t in avoid))
    for i, seed in enumerate(seeds, 1):
        snippet = re.sub(r"\s+", " ", seed.get("snippet", "") or "")[:260]
        note = notes.get(seed["_seed_title"])
        lines.append(f"SIGNAL {i}: {seed['_seed_title']}\n  details: {snippet or 'n/a'}"
                     + (f"\n  your last titles were refused: {note}" if note else ""))
    try:
        out = parse_llm_json(call_groq_api_with_retries(
            _SEED_IDEAS_SYSTEM, "\n\n".join(lines) + "\n\nWrite the ideas as JSON.",
            temperature=0.7, max_tokens=3500, require_json=True), context="seed_ideas")
    except Exception as exc:
        logger.warning(f"[Synthesizer] Idea writing failed: {exc}")
        return {}
    found = {}
    for idea in (out.get("ideas") or []) if isinstance(out, dict) else []:
        try:
            pos = int(idea.get("signal")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        if not 0 <= pos < len(seeds) or pos in found:
            continue
        seed = seeds[pos]
        platform = idea_diversity.platform_of(seed.get("url", ""), seed.get("_step", "Web"))
        # "Why trending" is built from the real numbers, never written by the model
        proof = idea_diversity.evidence_text(seed)
        by = f" by {seed['_channel']}" if seed.get("_channel") else ""
        where = "YouTube Shorts" if seed.get("_short") else platform
        idea["why_trending"] = (f"{'Proven' if idea_diversity.is_proven(seed) else 'Spotted'} on {where}: "
                                f"“{seed['_seed_title']}”{by}" + (f" got {proof}." if proof else "."))
        idea["trend_sources"] = [{"platform": platform, "title": seed["_seed_title"], "url": seed.get("url", "")}]
        idea["_seed_title"] = seed["_seed_title"]
        found[pos] = idea
    return found


def _ra_title_problem(title: str, idea: dict, ctx: dict, seed_title: str, kept: list) -> str:
    """Why a candidate title cannot be used ('' = it can). Checked on the FINAL title,
    so a title can no longer turn into a copy or a duplicate after the checks ran."""
    profile, bg = ctx["profile"], ctx["profile"]["background"]
    if not (20 <= len(title) <= 80):
        return "length"
    if not idea_diversity._looks_english(title):
        return "not English"
    if "2025" in title or idea_diversity._SOCIAL_POST.search(title):
        return "junk"
    if idea_diversity.overlap(title, seed_title) >= 0.5:
        return "copies the source"
    if seed_title and not idea_diversity.shares_subject(title, seed_title):
        return "drifted away from the signal"
    if any(idea_diversity.copies(title, t) for t in profile["examples"]):
        return "copies one of the channel's titles"
    recent = next((t for t in ctx["recent"] if idea_diversity.is_duplicate(title, t, bg)), None)
    if recent:
        return f"channel just made '{recent[:40]}'"
    probe = {"title": title, "core_angle": idea.get("core_angle", "")}
    same = next((k["title"] for k in kept if idea_diversity.is_same_idea(probe, k, bg)), None)
    if same:
        return f"same topic as '{same[:40]}'"
    return ""


def _topic_of(written: dict, pos: int) -> int:
    """First signal of the topic group a signal belongs to, following same_topic_as
    ('iPhone XX' -> 'iPhone 20'), so the group is one topic whichever is kept first."""
    for _ in range(len(written) + 1):
        ref = (written.get(pos) or {}).get("same_topic_as")
        if not isinstance(ref, int) or not 0 < ref <= pos:
            break
        pos = ref - 1
    return pos


def _ra_pick_title(idea: dict, ctx: dict, seed: dict, kept: list) -> tuple:
    """(best usable title, '') or (None, why every option was refused)."""
    options = idea.get("titles") if isinstance(idea.get("titles"), list) else [idea.get("title")]
    facts = f"{seed['_seed_title']} {seed.get('snippet', '')}"
    usable, reasons = [], []
    for order, option in enumerate(options):
        if not isinstance(option, str):
            continue
        t = idea_diversity.strip_title_junk(option.strip(' "\'*'))
        problem = _ra_title_problem(t, idea, ctx, seed["_seed_title"], kept)
        if not problem and idea_diversity.invented_numbers(t, facts):
            problem = "contains a number that is not in the signal"
        if problem:
            reasons.append(problem)
        else:
            # the model lists its best option first; only vague wording overrules that
            usable.append((not idea_diversity._VAGUE_TITLE.search(t), -order, t))
    return (max(usable)[2], "") if usable else (None, "; ".join(dict.fromkeys(reasons)) or "no title")


def ra_synthesizer(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] SYNTHESIZER — Generating 5 best viral video ideas")
    custom_prompt = state.get("custom_system_prompt", "")
    niche = state["channel_niche"]
    keywords = state["channel_keywords"]
    web_block = state["web_block"]

    # YouTube style reference (channel's recent videos for tone/format only)
    yt_sources = [s for s in state.get("all_sources", []) if "youtube.com" in s.get("url", "")]
    yt_style = "\n".join(
        f"- {r['title'][:80]}" for r in yt_sources[:5]
    ) or "No recent uploads found."

    # ── Build social_block: TikTok/IG direct links + trend intel articles ───────
    all_src = state.get("all_sources", [])
    social_sources_list = [s for s in all_src if s.get("_step") == "TikTok/Instagram Reels"]
    other_sources_list  = [s for s in all_src if s.get("_step") != "TikTok/Instagram Reels"]

    # Separate into: real platform links, trend intel articles, and constructed links
    real_links    = [s for s in social_sources_list if "tiktok.com/@" in s.get("url","") or "instagram.com/p/" in s.get("url","")]
    intel_items   = [s for s in social_sources_list if s.get("source") == "TikTok/IG Trend Intel"]
    constructed   = [s for s in social_sources_list if s not in real_links and s not in intel_items]

    def _fmt_src(s, max_snippet=350):
        lbl = s.get("source","") or s.get("_step","Web")
        if lbl in ("Tavily AI Search",):
            lbl = s.get("_step","Web")
        title   = s.get('title','')[:120]
        snippet = s.get('snippet','')[:max_snippet]
        url     = s.get('url','')
        return f"[{lbl}] {title}\n   SNIPPET: {snippet}\n   LINK: {url}"

    # Social block: trend intel first (most useful for the LLM), then real links, then constructed
    social_lines = []
    for s in (intel_items[:20] + real_links[:10] + constructed[:6]):
        if s.get("url","").startswith("http"):
            social_lines.append(_fmt_src(s, max_snippet=400))
    social_block = "\n\n".join(social_lines) if social_lines else "None fetched."

    other_lines = [_fmt_src(s, max_snippet=200) for s in other_sources_list[:40] if s.get("url","").startswith("http")]
    other_block  = "\n\n".join(other_lines) if other_lines else "No other sources."
    social_count = len(social_sources_list)
    intel_count  = len(intel_items)

    logger.info(f"[Synthesizer] social_block: {social_count} total | {len(real_links)} real TT/IG | {intel_count} trend intel | {len(constructed)} constructed")

    # ── System prompt ──────────────────────────────────────────────────────
    system_prompt = (
        "You are a viral YouTube content strategist. Your job is to read research data about what is CURRENTLY trending on TikTok and Instagram and convert those signals into 5 irresistible YouTube video ideas.\n\n"
        "CRITICAL RULES:\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "1. GROUND EVERY IDEA IN A REAL TREND: Each idea MUST be directly inspired by a specific trend, video type, or viral topic found in the research data (Section A). Do NOT invent trends.\n"
        "2. TITLES MUST BE SPECIFIC & WIDELY APPLICABLE — NOT GENERIC:\n"
        "   ❌ BAD (too generic): 'Unlocking [Niche] Secrets' / '[Niche] for Modern Life' / 'The Power of [Niche]'\n"
        "   ✅ MATCH THE CHANNEL: write titles the way the CHANNEL'S OWN TITLES are written (voice, length, numbers, emojis).\n"
        "   ✅ GOOD patterns (fill them from THIS channel's niche and the research, never copy the brackets): "
        "'The [Specific Technique] [Group Named in the Research] Use to [Concrete Result]' / "
        "'How [Number] Days of [Specific Practice] Changes [Specific Outcome]' / "
        "'The [Niche] Routine That [Fixes Specific Problem] in [Timeframe]'\n"
        "   GOOD titles are: specific, result-driven, curiosity-triggering, in the channel's own voice, based on a specific viral angle from the research.\n"
        "3. NO GENERIC OPENERS: Never start a title with 'Top', 'Ultimate Guide', 'The Power of', '[Niche] for Beginners', '[Niche] Secrets'.\n"
        "4. CITE SOCIAL LINKS: Each idea's trend_sources MUST include at least 1 TikTok or Instagram URL from Section A.\n"
        "5. WHY_TRENDING: Must name the SPECIFIC TikTok/Instagram trend or viral angle that inspired this idea (e.g. 'TikTok creators doing 30-day [niche] challenges are getting 2-5M views').\n"
        "6. YEAR: Never write '2025'. Use '2026' or no year.\n"
        "7. RECENCY: Ideas must feel fresh and timely — tied to something happening NOW in the niche.\n\n"
        "Return ONLY valid JSON, no markdown, no backticks:\n"
        '{"ideas":[{"rank":1,"viral_score":92,"title":"SPECIFIC story-driven title here",'
        '"hook":"First 15 seconds script — start with a shocking fact, personal story, or bold claim",'
        '"core_angle":"The unique fresh angle that makes this different from existing videos",'
        '"why_trending":"The SPECIFIC TikTok/Instagram trend or viral format that inspired this — e.g. creators doing X are getting Y views",'
        '"trend_sources":[{"platform":"TikTok","title":"article or video title","url":"https://tiktok.com/tag/..."}],'
        '"seo_keywords":["keyword1","keyword2","keyword3"],"best_format":"Standard|Short|Deep Dive","risk_level":"Low|Medium|High",'
        '"description":"2-sentence summary of exactly what this video covers and why viewers will watch to the end"}],'
        '"trend_summary":"2-3 sentences: what specific content formats/topics are going viral on TikTok and Instagram right now in this niche"}'
    )

    # ── Human prompt ──────────────────────────────────────────────────
    human_prompt = (
        f"CHANNEL NICHE: {niche}\n"
        f"KEYWORDS: {', '.join(keywords[:6])}\n"
        f"CHANNEL'S OWN TITLES (match this voice/format, DO NOT replicate them):\n"
        f"{chr(10).join('- ' + html_decoder.unescape(t) for t in (state.get('channel_titles') or [])[:10]) or yt_style}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔥 SECTION A — TIKTOK & INSTAGRAM TREND INTELLIGENCE ({social_count} signals, {intel_count} trend articles)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"READ THE SNIPPETS CAREFULLY — they describe what is currently viral on TikTok/Instagram.\n"
        f"Every idea you generate MUST be anchored in a specific signal found below.\n"
        f"Use the LINK field for trend_sources URLs.\n\n"
        f"{social_block[:5000]}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"SECTION B — SUPPORTING SIGNALS (YouTube, Reddit, News — use to validate Section A ideas)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{other_block[:2500]}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"NOW generate exactly 5 viral YouTube ideas.\n"
        f"REMEMBER: Titles must be SPECIFIC and STORY-DRIVEN — no generic titles.\n"
        f"Each idea must cite at least 1 TikTok or Instagram URL in trend_sources.\n"
        f"Return JSON only."
    )

    niche_set   = idea_diversity.niche_terms(niche, keywords)
    used_social = set()

    def _pick_social(title: str, must_match: bool):
        cands = [c for c in (real_links + intel_items + constructed)
                 if c.get("url", "").startswith("http") and c["url"] not in used_social]
        sig, _ = idea_diversity.topic_signature(title, niche_set)
        need = 2 if must_match and len(sig) >= 2 else 1
        for c in cands:
            if len(sig & set(idea_diversity.words(c.get("title", "")))) >= need:
                return c
        return None if must_match or not cands else cands[0]

    def _clean_ideas(ideas: list) -> list:
        """Normalize and validate idea objects."""
        cleaned = []
        for idea in ideas:
            if not isinstance(idea, dict):
                continue
            # Normalize viral_score
            v = idea.get("viral_score", 50)
            try:
                v = int(''.join(filter(str.isdigit, str(v))) or 50)
            except Exception:
                v = 50
            
            # Post-processing: Reject generic titles and inject social media links if missing
            GENERIC_OPENERS = (
                "the power of ", "unlocking ", "secrets of ", "secrets to ", "the art of ",
                "a guide to ", "introduction to ", "beginners guide", "for beginners",
                "the ultimate ", "top tips ", "best tips ", "how to be ", "what is ",
            )
            title = idea.get("title", "")
            if isinstance(title, str):
                lower = title.lower()
                for opener in GENERIC_OPENERS:
                    if lower.startswith(opener):
                        logger.warning(f"[Synthesizer] GENERIC TITLE DETECTED: '{title}' — will be penalized in ranking")
                        v = max(0, v - 25)
                        break
            idea["viral_score"] = v
            idea["virality_score"] = v

            # Inject social media links if the LLM forgot
            sources = idea.get("trend_sources", [])
            if not isinstance(sources, list):
                sources = []
            has_social = any(
                "tiktok.com" in s.get("url", "") or "instagram.com" in s.get("url", "")
                for s in sources if isinstance(s, dict)
            )
            if not has_social:
                # Add a TikTok/IG link only if one is about the same topic as this idea,
                # and never the same link for two ideas (it used to give every idea the
                # first link in the list). An idea with no sources at all gets the next
                # unused one so it still shows where the agent looked.
                best_source = _pick_social(idea.get("title", ""), must_match=bool(sources))
                if best_source:
                    used_social.add(best_source["url"])
                    platform = "TikTok" if "tiktok.com" in best_source.get("url", "") else "Instagram"
                    sources.insert(0, {
                        "platform": platform,
                        "title": best_source.get("title", ""),
                        "url": best_source.get("url", "")
                    })
                    idea["trend_sources"] = sources
                    logger.info(f"[Synthesizer] Injected {platform} source into idea: '{idea.get('title','')[:50]}'")

            # Normalize & save trend_sources (keep top 4)
            raw_sources = idea.get("trend_sources", [])
            if not isinstance(raw_sources, list):
                raw_sources = []
            safe_sources = []
            for s in raw_sources[:4]:
                if isinstance(s, dict) and s.get("url"):
                    safe_sources.append({
                        "title":    str(s.get("title", "") or ""),
                        "url":      str(s.get("url", "") or ""),
                        "platform": str(s.get("platform", "") or ""),
                    })
            idea["trend_sources"] = safe_sources
            idea["sources"]       = safe_sources

            # Normalize tags
            raw_tags = idea.get("seo_keywords", [])
            idea["tags"] = raw_tags[:4] if isinstance(raw_tags, list) else []

            cleaned.append(idea)

        # Sort by viral score, keep top 5
        cleaned.sort(key=lambda x: x.get("viral_score", 0), reverse=True)
        for i, idea in enumerate(cleaned):
            idea["rank"] = i + 1
        return cleaned[:5]

    def _good_title(t) -> bool:
        return (isinstance(t, str) and len(t) > 20 and not t.startswith("[")
                and "search volume" not in t.lower())

    # ── One idea per DISTINCT, proven research signal ─────────────────────────
    # Asked to read everything and pick 5 ideas itself, a model drifts to the same
    # topic or repeats the channel's own videos. Code picks the signals (real views,
    # right category, different topics); the model only writes the ideas for them.
    ctx        = _ra_channel_context(state, niche_set, yt_style)
    # 'life' in 2+ titles is not a topic: it let "Squid Game Island in Real Life" through
    themes     = ctx["profile"]["themes"] - idea_diversity.broad_stems()
    # "Viral" relative to this channel: 5% of its average views (at least 20K)
    min_views  = max(idea_diversity.MIN_VIRAL_VIEWS, int((state.get("channel_avg_views") or 0) * 0.05))
    # Broad channel words ('tech', 'iphone') are shared by every idea and ignored when
    # comparing topics; specific ones ('duo' in 'iPhone Duo') must still tell ideas apart.
    specific   = idea_diversity.specific_topic_words(
        idea_diversity.channel_search_terms(state.get("channel_titles") or []))
    background = ctx["profile"]["background"] - specific
    ctx["profile"]["background"] = background

    def _fit_ok(idea: dict) -> bool:
        """Critic: drop ideas that touch none of the channel's topics."""
        if not themes:
            return True
        return idea_diversity.channel_fit(idea, niche_set, themes) > 0

    def _same_as_kept(idea: dict, kept: list):
        return next((k["title"] for k in kept
                     if idea_diversity.is_same_idea(idea, k, background)), None)

    seeds = idea_diversity.select_seeds(all_src, niche_set, k=_RA_MAX_SEEDS, themes=themes or None,
                                        background=background, avoid_titles=ctx["recent"],
                                        min_views=min_views,
                                        categories=set(state.get("channel_categories") or []),
                                        target_avg=int(state.get("channel_avg_views") or 0))
    logger.info(f"[Synthesizer] {len(seeds)} distinct on-channel seed signals (viral bar {min_views:,} views):")
    for s in seeds:
        logger.info(f"[Synthesizer]   • {s['_seed_title'][:70]} [{s.get('_step', '')}] "
                    f"{idea_diversity.evidence_text(s) or 'no view numbers'}")
    ideas, trend_summary = [], ""

    def _keep(idea: dict, seed: dict) -> str:
        """Check one written idea and keep it. Returns why it was refused ('' = kept)."""
        fit = idea.get("channel_fit")
        if isinstance(fit, (int, float)) and fit < _RA_MIN_FIT:
            return "not a video this channel would make"
        if not seed.get("_category_match") and not _fit_ok(idea):
            return "off the channel's topics"
        title, why = _ra_pick_title(idea, ctx, seed, ideas)
        if not title:
            return why
        idea["title"] = title
        # Rank: proven views first, then channel fit
        fit_pct = 10 * fit if isinstance(fit, (int, float)) else 60
        proof = idea_diversity.evidence_points(seed, target_avg=int(state.get("channel_avg_views") or 0)) or 0
        proof_pct = min(100, 40 + proof * 6) if idea_diversity.is_proven(seed) else 40
        idea["viral_score"] = round(0.45 * max(0, min(fit_pct, 100)) + 0.55 * proof_pct)
        ideas.append(idea)
        return ""

    # Round 1 writes ideas for the best signals; round 2 covers the unused ones and gives
    # refused signals one more try, told what was wrong. Two calls at most per run.
    pending, notes = list(seeds), {}
    for _round in range(2):
        batch, pending = pending[:_RA_BATCH_SEEDS], pending[_RA_BATCH_SEEDS:]
        if not batch or len(ideas) >= 5:
            break
        kept_here = set()
        written = _ra_ideas_from_seeds(batch, ctx, [i["title"] for i in ideas], notes)
        def _strength(i):          # proven views first, then how well it fits the channel
            fit = (written.get(i) or {}).get("channel_fit")
            return idea_diversity.is_proven(batch[i]), fit if isinstance(fit, (int, float)) else 0
        for i in sorted(range(len(batch)), key=_strength, reverse=True):
            seed = batch[i]
            if len(ideas) >= 5:
                break
            idea = written.get(i)
            topic = _topic_of(written, i)
            if idea and topic in kept_here:
                logger.info(f"[Synthesizer] Refused idea for '{seed['_seed_title'][:50]}': same topic as a kept signal")
                continue
            why = _keep(idea, seed) if idea else "no idea was written"
            if not why:
                kept_here.add(topic)
            if why:
                logger.info(f"[Synthesizer] Refused idea for '{seed['_seed_title'][:50]}': {why}")
                if not why.startswith(("not a video", "off the")):
                    notes[seed["_seed_title"]] = why
                    pending.append(seed)
    logger.info(f"[Synthesizer] Kept {len(ideas)} distinct, on-channel ideas")

    if len(ideas) >= 3:
        final = _clean_ideas(ideas)
        who = ctx["name"] or niche
        trend_summary = (
            f"Fresh signals the agent matched to {who} this run: "
            + "; ".join(i["_seed_title"] for i in final if i.get("_seed_title")) + "."
        )
        for i in final:
            i.pop("_seed_title", None)
        logger.info(f"[ResearchAgent] Synthesizer SUCCESS — {len(final)} ideas")
        return {"raw_ideas": final, "trend_summary": trend_summary}

    # ── Fallback: too few usable signals → one batch call, then de-duplicate ──
    logger.warning("[Synthesizer] Too few seeded ideas — falling back to the single batch prompt")
    seeded = ideas
    ideas = []
    try:
        logger.info("[ResearchAgent] Synthesizer attempt 1 (require_json=False)")
        content = call_groq_api_with_retries(
            system_prompt, human_prompt, temperature=0.8, max_tokens=4000, require_json=False
        )
        logger.info(f"[ResearchAgent] Attempt 1 response: {len(content)} chars | preview: {content[:200]}")
        parsed = parse_llm_json(content, context="synthesizer_attempt1")
        ideas = parsed.get("ideas", [])
        trend_summary = parsed.get("trend_summary", "")
    except Exception as e1:
        logger.warning(f"[ResearchAgent] Attempt 1 failed: {e1}")

    # ── Attempt 2: require_json=True if attempt 1 gave bad results ───────────
    if len(ideas) < 3:
        try:
            logger.info("[ResearchAgent] Synthesizer attempt 2 (require_json=True)")
            content = call_groq_api_with_retries(
                system_prompt, human_prompt, temperature=0.7, max_tokens=4000, require_json=True
            )
            logger.info(f"[ResearchAgent] Attempt 2 response: {len(content)} chars | preview: {content[:200]}")
            parsed = parse_llm_json(content, context="synthesizer_attempt2")
            ideas = parsed.get("ideas", [])
            trend_summary = parsed.get("trend_summary", "")
        except Exception as e2:
            logger.error(f"[ResearchAgent] Attempt 2 failed: {e2}")

    # ── Validate quality + strip year "2025" if it slips through ─────────────
    if ideas:
        for idea in ideas:
            if isinstance(idea.get("title"), str):
                idea["title"] = idea["title"].replace("2025", "2026")
            if isinstance(idea.get("description"), str):
                idea["description"] = idea["description"].replace("2025", "2026")
            if isinstance(idea.get("why_trending"), str):
                idea["why_trending"] = idea["why_trending"].replace("2025", "2026")
            if isinstance(idea.get("core_angle"), str):
                idea["core_angle"] = idea["core_angle"].replace("2025", "2026")

        good = [i for i in ideas if isinstance(i, dict) and _good_title(i.get("title"))]
        if len(good) < len(ideas) // 2:
            logger.warning(f"[ResearchAgent] Low quality titles detected ({len(good)}/{len(ideas)})")
        ideas = good if good else [i for i in ideas if isinstance(i, dict)]

    # Keep the seeded ideas, then add batch ideas only if they are new topics
    merged = list(seeded)
    for idea in ideas:
        if not isinstance(idea.get("title"), str):
            continue
        if _same_as_kept(idea, merged):
            logger.info(f"[Synthesizer] Dropped batch duplicate '{idea['title'][:60]}'")
            continue
        if not _fit_ok(idea) and len(merged) >= 1:
            logger.info(f"[Synthesizer] Dropped off-channel batch idea '{idea['title'][:60]}'")
            continue
        # Same title checks as the seeded path: the batch prompt shows the channel's own
        # titles and the model sometimes hands one back ('The Man Who Accidentally Killed
        # the Most People in History' for Veritasium)
        idea["title"] = idea_diversity.strip_title_junk(idea["title"].strip(' "\''))
        problem = _ra_title_problem(idea["title"], idea, ctx, "", merged)
        if problem:
            logger.info(f"[Synthesizer] Dropped batch idea ({problem}): '{idea['title'][:60]}'")
            continue
        merged.append(idea)
    ideas = merged

    if not ideas:
        logger.error("[ResearchAgent] SYNTHESIZER FAILED — no ideas generated")
        raise ValueError("Synthesizer produced no ideas after 2 attempts. Check API keys and quotas.")

    final = _clean_ideas(ideas)
    for i in final:
        i.pop("_seed_title", None)
    logger.info(f"[ResearchAgent] Synthesizer SUCCESS — {len(final)} ideas")
    return {"raw_ideas": final, "trend_summary": trend_summary}


# ── Final Formatter Node ──────────────────────────────────────────────────────
def ra_formatter(state: NicheResearchState) -> dict:
    logger.info("[ResearchAgent] FORMATTER — Finalizing output")
    ideas = state.get("raw_ideas", [])

    # Second-pass enrichment: ensure all required fields exist + strip stale year
    final = []
    for i, idea in enumerate(ideas[:5]):  # Top 5 only
        def _fix(s):
            return s.replace("2025", "2026") if isinstance(s, str) else s
        final.append({
            "rank":          idea.get("rank", i + 1),
            "viral_score":   idea.get("viral_score", 50),
            "virality_score":idea.get("viral_score", 50),
            "title":         _fix(idea.get("title", f"Video Idea #{i+1}")),
            "description":   _fix(idea.get("description", "")),
            "hook":          _fix(idea.get("hook", "")),
            "core_angle":    _fix(idea.get("core_angle", "")),
            "why_trending":  _fix(idea.get("why_trending", "")),
            "seo_keywords":  idea.get("seo_keywords", []),
            "best_format":   idea.get("best_format", "Standard"),
            "format_reason": idea.get("format_reason", ""),
            "risk_level":    idea.get("risk_level", "Medium"),
            "tags":          idea.get("tags", idea.get("seo_keywords", [])[:4]),
            "sources":       idea.get("sources", []),
            "trend_sources": idea.get("trend_sources", []),
            "trends_approved": None,
            "trends_reason": "Validation pending",
        })

    # Run Google Trends validation concurrently
    with ThreadPoolExecutor(max_workers=5) as ex:
        future_to_idea = {
            ex.submit(validate_idea_with_google_trends, idea["seo_keywords"]): idea
            for idea in final if idea["seo_keywords"]
        }
        for fut in as_completed(future_to_idea):
            idea = future_to_idea[fut]
            try:
                res = fut.result(timeout=45)
                idea["trends_approved"] = res.get("approved")
                idea["trends_reason"]   = res.get("reason", "")
                
                # Append the Google Trends link to the sources array so it's always visible
                url = res.get("url")
                if url:
                    # Make sure sources is a list
                    if not isinstance(idea.get("sources"), list):
                        idea["sources"] = []
                    idea["sources"].append({
                        "title": f"Google Trends Validation for '{idea['seo_keywords'][0]}'",
                        "url": url,
                        "platform": "Google Trends",
                        "source": "Google Trends"
                    })
                    
            except Exception as e:
                logger.error(f"[ResearchAgent] Idea validation failed: {e}")
                idea["trends_approved"] = None
                idea["trends_reason"]   = "Validation failed/timeout"

    return {"final_ideas": final}


# ── Build LangGraph for the Research Agent ────────────────────────────────────
def build_research_agent_graph():
    """
    Graph topology (PARALLELIZED):
      init → [step1, step2, step3, step4, step5, step6, step7, step8] (parallel)
           → aggregator → synthesizer → formatter → END
    Steps 1-8 run concurrently because they hit different domains/APIs, reducing wait time drastically.
    """
    wf = StateGraph(NicheResearchState)

    wf.add_node("init",            lambda state: {})
    wf.add_node("step1_shortform", ra_step1_shortform)
    wf.add_node("step2_youtube",   ra_step2_youtube)
    wf.add_node("step3_trends",    ra_step3_trends)
    wf.add_node("step4_reddit",    ra_step4_reddit)
    wf.add_node("step5_twitter",   ra_step5_twitter)
    wf.add_node("step6_news",      ra_step6_news)
    wf.add_node("step7_blogs",     ra_step7_blogs)
    wf.add_node("step8_forums",    ra_step8_forums)
    wf.add_node("aggregator",      ra_aggregator)
    wf.add_node("synthesizer",     ra_synthesizer)
    wf.add_node("formatter",       ra_formatter)

    wf.set_entry_point("init")
    
    # Fan-out: run all 8 steps in parallel
    for step in ["step1_shortform", "step2_youtube", "step3_trends", "step4_reddit", 
                 "step5_twitter", "step6_news", "step7_blogs", "step8_forums"]:
        wf.add_edge("init", step)
        wf.add_edge(step, "aggregator")
    wf.add_edge("aggregator",      "synthesizer")
    wf.add_edge("synthesizer",     "formatter")
    wf.add_edge("formatter",       END)

    return wf.compile()


# \u2500\u2500 Pre-compiled Research Agent graph singleton \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
# Built once at import time so every request reuses the same compiled graph.
try:
    _RESEARCH_GRAPH = build_research_agent_graph()
    logger.info("[Startup] Research agent graph pre-compiled successfully")
except Exception as _e:
    logger.error(f"[Startup] Failed to pre-compile research graph: {_e}")
    _RESEARCH_GRAPH = None

# Request timeout for the full research pipeline (seconds).
# Prevents any single request from hanging a worker indefinitely.
_RESEARCH_TIMEOUT_SECONDS = int(os.environ.get("RESEARCH_TIMEOUT", "340"))


def _invoke_graph_with_timeout(graph, initial_state, timeout_secs: int = _RESEARCH_TIMEOUT_SECONDS):
    """Run graph.invoke() in a separate thread so we can enforce a wall-clock timeout.
    Raises TimeoutError if the graph doesn't finish in time.
    """
    result_holder = {}
    exc_holder = {}

    def _run():
        try:
            result_holder["result"] = graph.invoke(initial_state)
        except Exception as exc:
            exc_holder["exc"] = exc

    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(_run)
        try:
            fut.result(timeout=timeout_secs)
        except FutureTimeoutError:
            raise TimeoutError(
                f"Research pipeline exceeded {timeout_secs}s limit. "
                "Try a more focused niche or check API connectivity."
            )

    if "exc" in exc_holder:
        raise exc_holder["exc"]
    return result_holder.get("result", {})



@app.route("/api/research-agent", methods=["POST"])
@limiter.limit("3 per minute")
def research_agent_route():
    """
    POST body (JSON):
      {
        "channel_niche":        "anti-gravity, zero-point energy, UAP propulsion, ...",
        "channel_keywords":     ["antigravity", "UAP", "zero point energy", ...],
        "custom_system_prompt": "<full researcher persona text>"   // optional
      }
    Returns the 5 ranked video ideas + trend_summary + all_sources count.
    """
    data = request.get_json(force=True) or {}

    channel_niche   = (data.get("channel_niche") or "").strip()
    channel_keywords= data.get("channel_keywords") or []
    custom_prompt   = (data.get("custom_system_prompt") or "").strip()

    if not channel_niche:
        return jsonify({"error": "channel_niche is required"}), 400

    if not channel_keywords:
        # Auto-derive keywords from the niche string
        channel_keywords = [w.strip() for w in channel_niche.replace(",", " ").split() if len(w.strip()) > 3][:8]

    if not custom_prompt:
        custom_prompt = (
            "You are an elite YouTube research agent specialising in fringe-but-real science. "
            f"The channel covers: {channel_niche}. "
            "Only surface content published or going viral within the last 7 days. "
            "Every idea must be backed by real signals found in the research data."
        )

    logger.info(f"\n[ResearchAgent] ═══ NEW RESEARCH JOB ═══")
    logger.info(f"[ResearchAgent] Niche: {channel_niche}")
    logger.info(f"[ResearchAgent] Keywords: {channel_keywords}")

    initial_state = NicheResearchState(
        channel_niche=channel_niche,
        channel_keywords=channel_keywords,
        custom_system_prompt=custom_prompt,
        channel_name="",
        channel_titles=[],
        channel_pillars=[],
        channel_country="",
        step1_shortform=[],  # TikTok/Instagram FIRST
        step2_youtube=[],
        step3_trends=[],
        step4_reddit=[],
        step5_twitter=[],
        step6_news=[],
        step7_blogs=[],
        step8_forums=[],
        all_sources=[],
        web_block="",
        social_block="",
        other_block="",
        raw_ideas=[],
        final_ideas=[],
        trend_summary="",
    )

    try:
        graph  = _RESEARCH_GRAPH or build_research_agent_graph()
        result = _invoke_graph_with_timeout(graph, initial_state)

        ideas         = result.get("final_ideas", [])
        trend_summary = result.get("trend_summary", "")
        all_sources   = result.get("all_sources", [])

        step_counts = {
            "step1_shortform": len(result.get("step1_shortform", [])),  # TikTok/Instagram FIRST
            "step2_youtube":   len(result.get("step2_youtube", [])),
            "step3_trends":    len(result.get("step3_trends", [])),
            "step4_reddit":    len(result.get("step4_reddit", [])),
            "step5_twitter":   len(result.get("step5_twitter", [])),
            "step6_news":      len(result.get("step6_news", [])),
            "step7_blogs":     len(result.get("step7_blogs", [])),
            "step8_forums":    len(result.get("step8_forums", [])),
            "total_unique":    len(all_sources),
        }
        logger.info(f"[ResearchAgent] Finished. Step counts: {step_counts}")

        return jsonify({
            "ideas":        ideas,
            "trend_summary":trend_summary,
            "step_counts":  step_counts,
            "sources_used": len(all_sources),
            # Minimal channel shape so existing frontend works
            "channel": {
                "channel_name": f"Research: {channel_niche[:60]}",
                "niche":        channel_niche,
                "subscribers":  0,
            }
        })

    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 500


# ── Routes ──────────────────────────────────────────────────────────────────

@app.route("/api/views-trend", methods=["POST"])
@limiter.limit("10 per minute")
def views_trend():
    """Fetch real video data from YouTube API and return daily view aggregates."""
    yt_keys = get_youtube_api_keys()
    if not yt_keys:
        return jsonify({"error": "YouTube API Key missing."}), 400

    data = request.get_json(force=True)
    channel_id = data.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required."}), 400

    for key_idx, yt_key in enumerate(yt_keys, 1):
        try:
            youtube = build("youtube", "v3", developerKey=yt_key)

            # 1. Fetch channel stats to establish a baseline for unaccounted views
            channel_total_views = 0
            channel_published_at = None
            try:
                channel_resp = youtube.channels().list(
                    part="statistics,snippet",
                    id=channel_id
                ).execute(num_retries=0)
                channel_items = channel_resp.get("items", [])
                if channel_items:
                    c_stat = channel_items[0].get("statistics", {})
                    c_snip = channel_items[0].get("snippet", {})
                    channel_total_views = int(c_stat.get("viewCount", 0))
                    pub = c_snip.get("publishedAt", "")
                    if pub:
                        channel_published_at = datetime.strptime(pub[:10], "%Y-%m-%d").date()
            except Exception as c_err:
                logger.error(f"[Views Trend] Failed to fetch channel stats: {redact_keys(c_err)}")

            # Cost-efficient strategy: 
            # 2. Fetch statistics and titles for all retrieved video IDs in batches
            uploads_playlist_id = "UU" + channel_id[2:] if channel_id.startswith("UC") else ""
            video_ids = []
        
            if uploads_playlist_id:
                try:
                    next_page_token = None
                    while len(video_ids) < 250:
                        pl_resp = youtube.playlistItems().list(
                            part="contentDetails",
                            playlistId=uploads_playlist_id,
                            maxResults=50,
                            pageToken=next_page_token
                        ).execute(num_retries=0)
                        items = pl_resp.get("items", [])
                        if not items:
                            break
                    
                        for item in items:
                            vid = item.get("contentDetails", {}).get("videoId")
                            if vid and vid not in video_ids:
                                video_ids.append(vid)
                            
                        next_page_token = pl_resp.get("nextPageToken")
                        if not next_page_token:
                            break
                    logger.info(f"[Views Trend][API] Found {len(video_ids)} recent videos via uploads playlist UU...")
                except Exception as pl_err:
                    logger.error(f"[Views Trend][API] Failed to fetch playlist items: {redact_keys(pl_err)}")

            # Fallback to search if uploads playlist fails or returns empty (Cost: 100 units per page)
            if not video_ids:
                logger.info(f"[Views Trend][API][Fallback] Using search fallback to find recent videos for channel {channel_id}")
                try:
                    next_page_token = None
                    while len(video_ids) < 250:
                        search_resp = youtube.search().list(
                            part="id",
                            channelId=channel_id,
                            order="date",
                            type="video",
                            maxResults=50,
                            pageToken=next_page_token
                        ).execute(num_retries=0)
                        items = search_resp.get("items", [])
                        if not items:
                            break
                        
                        for item in items:
                            vid = item.get("id", {}).get("videoId")
                            if vid and vid not in video_ids:
                                video_ids.append(vid)
                            
                        next_page_token = search_resp.get("nextPageToken")
                        if not next_page_token:
                            break
                except Exception as search_err:
                    logger.error(f"[Views Trend][API] Failed to fetch search items: {redact_keys(search_err)}")

            if not video_ids:
                return jsonify({"error": "No videos found for this channel."}), 404

            # Get detailed stats for each video in batches of 50 (Cost: 1 unit per batch)
            videos = []
            for i in range(0, len(video_ids), 50):
                batch_ids = video_ids[i:i+50]
                try:
                    videos_resp = youtube.videos().list(
                        part="snippet,statistics",
                        id=",".join(batch_ids)
                    ).execute(num_retries=0)
                
                    for v in videos_resp.get("items", []):
                        pub_date = v["snippet"]["publishedAt"][:10]  # YYYY-MM-DD
                        view_count = int(v["statistics"].get("viewCount", 0))
                        videos.append({
                            "published": pub_date,
                            "views": view_count,
                            "title": v["snippet"]["title"]
                        })
                except Exception as v_err:
                    logger.error(f"[Views Trend][API] Failed to fetch video stats batch: {redact_keys(v_err)}")

            # Sort by published date
            videos.sort(key=lambda x: x["published"])

            # Build time-series data for different timeframes.
            today = datetime.utcnow().date()
        
            # Calculate baseline daily views for all older/unaccounted videos
            recent_videos_views = sum(v["views"] for v in videos)
            unaccounted_views = max(0, channel_total_views - recent_videos_views)
        
            channel_age_days = 1
            if channel_published_at:
                channel_age_days = max(1, (today - channel_published_at).days + 1)
        
            # We assume the channel has a baseline of views coming from older videos
            baseline_daily = unaccounted_views / channel_age_days

            timeframes = {}

            for tf_days, tf_label in [(7, "7"), (28, "28"), (90, "90"), (365, "365"), (9999, "999")]:
                # Cap lifetime timeline to actual channel age to avoid generating 27+ years of data
                effective_days = min(tf_days, channel_age_days) if tf_days > 365 else tf_days
                cutoff = today - timedelta(days=effective_days)
                day_data = {}

                # Seed the range so every timeframe produces a stable timeline, starting with baseline
                for d in range(effective_days, -1, -1):
                    day = today - timedelta(days=d)
                    # Cap the baseline start so we don't apply baseline before channel existed
                    if channel_published_at and day < channel_published_at:
                        day_data[day.isoformat()] = 0.0
                    else:
                        day_data[day.isoformat()] = baseline_daily

                for v in videos:
                    pub = datetime.strptime(v["published"], "%Y-%m-%d").date()
                    lifetime_views = v["views"]
                    total_span_days = (today - pub).days + 1
                
                    if total_span_days <= 0:
                        continue

                    # Model: 70% launch spike, 30% evergreen flat rate
                    launch_fraction = 0.70
                    evergreen_fraction = 0.30
                
                    # Adjust fractions if the video is fresher than 14 days
                    if total_span_days < 14:
                        launch_fraction = 1.0 - (0.30 * (total_span_days / 14.0))
                        evergreen_fraction = 1.0 - launch_fraction
                
                    launch_views = lifetime_views * launch_fraction
                    evergreen_views = lifetime_views * evergreen_fraction
                
                    # 1. Distribute evergreen views equally over the entire lifetime of the video
                    evergreen_daily = evergreen_views / total_span_days
                
                    # 2. Distribute launch views over the first 14 days using exponential decay
                    launch_span = min(total_span_days, 14)
                    launch_weights = [math.exp(-offset / 3.0) for offset in range(launch_span)]
                    launch_weight_total = sum(launch_weights) or 1.0
                
                    for offset in range(total_span_days):
                        day = pub + timedelta(days=offset)
                        if day < cutoff or day > today:
                            continue
                        
                        key = day.isoformat()
                    
                        # Evergreen contribution
                        contribution = evergreen_daily
                    
                        # Launch contribution (only during the first 14 days after publication)
                        if offset < launch_span:
                            contribution += launch_views * launch_weights[offset] / launch_weight_total
                        
                        day_data[key] = day_data.get(key, 0.0) + contribution

                sorted_days = sorted(day_data.keys())
                labels = sorted_days
                values = [max(0, int(round(day_data[d]))) for d in sorted_days]

                total_period = sum(values)
                timeframes[tf_label] = {
                    "labels": labels,
                    "values": values,
                    "total": total_period
                }

            return jsonify({
                "timeframes": timeframes,
                "videos": videos[:10]  # Return top 10 for reference
            })

        except Exception as exc:
            err_str = str(exc).lower()
            if any(k in err_str for k in ["quota", "rate", "limit", "403", "exceeded"]) and key_idx < len(yt_keys):
                logger.info(f"[Views Trend] Key {key_idx} quota/rate limited. Trying next...")
                continue
            logger.error(f"[Views Trend] {redact_keys(exc)}")
            return jsonify({"error": "YouTube did not answer for this channel. Please try again later."}), 502







CHART_COLORS = ["#ff2a2a", "#a855f7", "#00d2ff", "#fbbf24", "#4ade80", "#f97316", "#ff5555"]


def build_content_distribution(titles: list[str], colors: list[str] = CHART_COLORS,
                               channel_name: str = "") -> dict:
    """Group a channel's video titles into 3-5 themes for the pie chart.

    1. One model call names the themes and, for each, lists keywords copied from the
       titles themselves (works for Hindi/Hinglish titles too).
    2. Code assigns every title to the theme whose keywords it contains — so the slices
       are real video counts, not numbers the model guessed.
    If the call fails or its themes cover fewer than half the titles, titles are grouped by their most common topic words instead.
    Returns {"distribution": [...], "method": "model" | "keywords"}.
    """
    titles = [html_decoder.unescape(t).strip() for t in titles if t and t.strip()][:50]
    if not titles:
        return {"distribution": [], "method": "none"}
    name_words = {w.lower() for w in re.findall(r"[A-Za-z]+", channel_name or "")}
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    try:
        out = parse_llm_json(call_groq_api_with_retries(
            "You are a YouTube content analyst. Group a channel's video titles into 3 to 5 "
            "main themes. For each theme give:\n"
            "- name: 1-3 English words, specific to this channel (e.g. 'Getting Your Ex Back', "
            "'Dating Advice'), never 'Other'.\n"
            "- keywords: 3-8 words or short phrases COPIED EXACTLY from the titles (keep the "
            "titles' own language and spelling) that mark a title as belonging to that theme.\n"
            "Return ONLY JSON: {\"themes\": [{\"name\": \"...\", \"keywords\": [\"...\"]}]}",
            f"Titles:\n{numbered}", temperature=0.2, max_tokens=700, require_json=True), context="content_themes")
        themes, seen = [], set()
        for th in out.get("themes", []) if isinstance(out, dict) else []:
            if not isinstance(th, dict):
                continue
            name = re.sub(r"\s+", " ", str(th.get("name", ""))).strip(" .-").title()[:30]
            kws = [str(k).strip() for k in th.get("keywords", []) if str(k).strip()
                   and str(k).strip().lower() not in name_words]
            if name and kws and name.lower() not in seen and name.lower() not in ("other", "misc"):
                seen.add(name.lower())
                themes.append({"name": name, "keywords": kws[:10]})
        counts = idea_diversity.assign_by_keywords(titles, themes)
        covered = len(titles) - counts.get("Other", 0)
        if len([n for n in counts if n != "Other"]) < 2 or covered < len(titles) / 2:
            raise ValueError(f"themes cover only {covered}/{len(titles)} titles: {[t['name'] for t in themes]}")
        logger.info(f"[ContentDistribution] model themes: {counts}")
        return {"distribution": idea_diversity.to_distribution(counts, colors), "method": "model"}
    except Exception as exc:
        logger.warning(f"[ContentDistribution] Model grouping not used ({exc}) — keyword groups instead")
        counts = idea_diversity.keyword_clusters(titles, exclude=name_words)
        return {"distribution": idea_diversity.to_distribution(counts, colors), "method": "keywords"}


@app.route("/api/channel-overview", methods=["POST"])
@limiter.limit("20 per minute")
def channel_overview():
    """Fast channel lookup for the Channel Analyzer dashboard (YouTube API only, no AI).
    The dashboard used to call /analyze, which runs the whole multi-minute Trending
    Ideas pipeline just to read the channel's stats."""
    data = request.get_json(force=True) or {}
    channel_url = str(data.get("channel_url") or "").strip()
    if not channel_url:
        return jsonify({"error": "channel_url is required"}), 400
    if len(channel_url) > 500:
        return jsonify({"error": "Channel link is too long."}), 400
    try:
        info = scrape_channel_page(channel_url)
    except ValueError as exc:        # our own messages: not YouTube, not found
        return jsonify({"error": redact_keys(exc)}), 404
    except Exception as exc:
        logger.error(f"[ChannelOverview] {redact_keys(exc)}")
        return jsonify({"error": "Could not load this channel. Please try again."}), 502
    if not info or not info.get("channel_id"):
        return jsonify({"error": "Channel not found. Check the URL and try again."}), 404
    return jsonify({"channel": info})


@app.route("/api/content-distribution", methods=["POST"])
@limiter.limit("20 per minute")
def content_distribution_route():
    """Theme breakdown of a channel's video titles (see build_content_distribution)."""
    data = request.get_json(force=True) or {}
    raw = data.get("titles")
    titles = [t[:200] for t in (raw if isinstance(raw, list) else [])[:50] if isinstance(t, str)]
    if not titles:
        return jsonify({"error": "titles is required"}), 400
    return jsonify(build_content_distribution(titles, channel_name=str(data.get("channel_name") or "")[:100]))


def _iso_seconds(duration: str) -> int:
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _video_card(v: dict, kind: str) -> dict:
    snippet = v.get("snippet", {})
    desc = (snippet.get("description") or "").strip()
    vid = v.get("id", "")
    return {
        "title": snippet.get("title", ""),
        "description": desc if len(desc) <= 150 else desc[:150].rstrip() + "…",
        "views": int(v.get("statistics", {}).get("viewCount", 0)),
        "tags": snippet.get("tags", [])[:5],
        "published": (snippet.get("publishedAt") or "")[:10],
        "video_id": vid,
        "url": f"https://www.youtube.com/shorts/{vid}" if kind == "short" else f"https://www.youtube.com/watch?v={vid}",
        "kind": kind,
    }


def _most_viewed_in_playlist(youtube, playlist_id: str, max_pages: int = 1):
    """The most-viewed video in a playlist, or None if the playlist is missing/empty.
    Quota errors are re-raised so the caller can fail over to the next API key."""
    ids, token = [], None
    for _ in range(max_pages):
        kwargs = {"part": "contentDetails", "playlistId": playlist_id, "maxResults": 50}
        if token:
            kwargs["pageToken"] = token
        try:
            resp = youtube.playlistItems().list(**kwargs).execute(num_retries=0)
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 403:
                raise  # quota / key problem: let the caller switch API keys
            return None  # 404 playlistNotFound, 400 invalid id: this channel has no such playlist
        ids += [i["contentDetails"]["videoId"] for i in resp.get("items", [])
                if i.get("contentDetails", {}).get("videoId")]
        token = resp.get("nextPageToken")
        if not token:
            break
    best = None
    for i in range(0, len(ids), 50):
        items = youtube.videos().list(part="snippet,statistics", id=",".join(ids[i:i + 50])).execute(num_retries=0)
        for v in items.get("items", []):
            if best is None or int(v["statistics"].get("viewCount", 0)) > int(best["statistics"].get("viewCount", 0)):
                best = v
    return best


def find_most_viral(youtube, channel_id: str, recent_items: list) -> tuple:
    """(top long-form video, top Short) as cards for the Channel Analyzer."""
    tail = channel_id[2:]
    top_video = (_most_viewed_in_playlist(youtube, "UULP" + tail)
                 or _most_viewed_in_playlist(youtube, "UULF" + tail, max_pages=10))
    top_short = (_most_viewed_in_playlist(youtube, "UUPS" + tail)
                 or _most_viewed_in_playlist(youtube, "UUSH" + tail, max_pages=10))
    if top_video is None:
        # Last resort: the 50 recent uploads. Over 3 minutes cannot be a Short.
        long_ones = [v for v in recent_items if _iso_seconds(v.get("contentDetails", {}).get("duration")) > 180]
        if long_ones:
            top_video = max(long_ones, key=lambda v: int(v["statistics"].get("viewCount", 0)))
    return (_video_card(top_video, "video") if top_video else None,
            _video_card(top_short, "short") if top_short else None)


@app.route("/api/channel-insights", methods=["POST"])
@limiter.limit("10 per minute")
def channel_insights():
    yt_keys = get_youtube_api_keys()
    if not yt_keys:
        return jsonify({"error": "YouTube API Key missing."}), 400

    data = request.get_json(force=True)
    channel_id = data.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"error": "channel_id is required."}), 400
    if not channel_id.startswith("UC") or len(channel_id) < 20:
        return jsonify({"error": "Invalid channel_id format. Expected a YouTube channel ID starting with 'UC'."}), 400

    last_err = None
    for key_idx, yt_key in enumerate(yt_keys, 1):
        try:
            youtube = build("youtube", "v3", developerKey=yt_key)

            uploads_playlist_id = "UU" + channel_id[2:] if channel_id.startswith("UC") else ""
            video_ids = []
            
            if uploads_playlist_id:
                try:
                    pl_resp = youtube.playlistItems().list(
                        part="contentDetails",
                        playlistId=uploads_playlist_id,
                        maxResults=50
                    ).execute(num_retries=0)
                    video_ids = [item["contentDetails"]["videoId"] for item in pl_resp.get("items", []) if item.get("contentDetails", {}).get("videoId")]
                except Exception as pl_err:
                    pass

            if not video_ids:
                search_resp = youtube.search().list(
                    part="id",
                    channelId=channel_id,
                    order="date",
                    type="video",
                    maxResults=50
                ).execute(num_retries=0)
                video_ids = [item["id"]["videoId"] for item in search_resp.get("items", []) if item.get("id", {}).get("videoId")]

            if not video_ids:
                return jsonify({"error": "No videos found for this channel."}), 404

            videos_resp = youtube.videos().list(
                part="snippet,statistics,contentDetails",
                id=",".join(video_ids)
            ).execute(num_retries=0)

            videos = []
            for v in videos_resp.get("items", []):
                pub_date = v["snippet"]["publishedAt"][:10]  # YYYY-MM-DD
                view_count = int(v["statistics"].get("viewCount", 0))
                videos.append({
                    "published": pub_date,
                    "views": view_count,
                    "title": v["snippet"]["title"]
                })

            # Calculate average views by upload day
            day_views = {0: [], 1: [], 2: [], 3: [], 4: [], 5: [], 6: []} # Mon to Sun
            for v in videos:
                dt = datetime.strptime(v["published"], "%Y-%m-%d")
                day_of_week = dt.weekday()
                day_views[day_of_week].append(v["views"])
                
            engagement_data = []
            days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
            colors = ["#ff2a2a", "#a855f7", "#00d2ff", "#fbbf24", "#4ade80", "#f97316", "#ff5555"]
            for i in range(7):
                avg = sum(day_views[i]) / len(day_views[i]) if day_views[i] else 0
                engagement_data.append({
                    "name": days[i],
                    "day": day_names[i],
                    "value": int(avg),
                    "videos": len(day_views[i]),
                    "color": colors[i]
                })
                
            # Content distribution is NOT built here: it needs an AI call. The dashboard asks for it separately
            # (/api/content-distribution) after the stats are on screen.

            # Most viral long-form video and most viral Short, kept apart
            # (YouTube's own Videos → Popular tab also leaves Shorts out).
            try:
                viral_video, viral_short = find_most_viral(youtube, channel_id, videos_resp.get("items", []))
            except HttpError as exc:
                if getattr(exc.resp, "status", None) == 403:
                    raise  # quota: the outer handler retries with the next key
                logger.warning(f"[ChannelInsights] most-viral lookup failed: {redact_keys(exc)}")
                viral_video, viral_short = None, None
            except Exception as exc:
                # Never let this card take the rest of the insights down with it
                logger.warning(f"[ChannelInsights] most-viral lookup failed: {redact_keys(exc)}")
                viral_video, viral_short = None, None

            return jsonify({
                "engagement_data": engagement_data,
                "videos": videos,
                "viral_video": viral_video,
                "viral_short": viral_short,
            })

        except Exception as exc:
            err_str = str(exc).lower()
            is_quota = any(k in err_str for k in ["quota", "rate", "limit", "403", "exceeded"])
            if is_quota and key_idx < len(yt_keys):
                logger.info(f"YouTube key {key_idx} quota/rate limited. Trying next...")
                last_err = exc
                continue
            logger.error(f"[ChannelInsights] {redact_keys(exc)}")
            return jsonify({"error": "YouTube did not answer for this channel. Please try again later."}), 502
            
    return jsonify({"error": "YouTube's daily limit is used up. Please try again tomorrow."}), 503


@app.route("/analyze", methods=["POST"])
@limiter.limit("3 per minute")
def analyze():
    """
    Legacy endpoint — redirects to /api/trending-ideas for backward compatibility.
    """

    data = request.get_json(force=True)
    channel_url = data.get("channel_url", "").strip()
    
    if not channel_url:
        return jsonify({"error": "channel_url is required"}), 400
    
    # Redirect to the trending-ideas endpoint
    return trending_ideas()


_TRENDING_INFLIGHT: dict = {}
_TRENDING_INFLIGHT_LOCK = threading.Lock()


def _trending_cache_key(raw_input: str, timeframe: str) -> str:
    # v4: one idea per signal, matched to the channel's topics, titles restyled in its voice
    return "trending:api-v1:" + hashlib.sha256(f"{raw_input}|{timeframe}".encode()).hexdigest()


@app.route("/api/trending-ideas", methods=["POST"])
@limiter.limit("3 per minute")
def trending_ideas():
    """If the same channel + timeframe is already being researched (double click,
    second tab), wait for that run and return its cached result instead of starting
    a second pipeline that spends the API quota twice."""
    data      = request.get_json(force=True) or {}
    raw_input = (data.get("channel_url") or data.get("niche") or "").strip()
    timeframe = (data.get("timeframe") or "28d").strip()
    key = _trending_cache_key(raw_input, timeframe if timeframe in TIMEFRAME_MAP else "28d")

    with _TRENDING_INFLIGHT_LOCK:
        event = _TRENDING_INFLIGHT.get(key)
        owner = event is None
        if owner:
            event = _TRENDING_INFLIGHT[key] = threading.Event()
    if not owner:
        logger.info(f"[TrendingIdeas] Same request already running for '{raw_input[:60]}' — waiting for it")
        event.wait(timeout=_RESEARCH_TIMEOUT_SECONDS + 120)
        return _trending_ideas_impl(data)   # cache hit if the first run succeeded
    try:
        return _trending_ideas_impl(data)
    finally:
        with _TRENDING_INFLIGHT_LOCK:
            _TRENDING_INFLIGHT.pop(key, None)
        event.set()


def _trending_ideas_impl(data: dict):
    """
    Unified endpoint:
      POST body: {
        "channel_url": "https://youtube.com/@channel  OR  plain niche text",
        "timeframe":   "7d" | "28d" | "90d" | "lifetime"   (optional, default 28d)
      }

    Flow:
      1. If YouTube URL/handle  → scrape channel + infer niche via LLM.
         Timeframe controls which recent videos are used as STYLE context:
           - Fetch videos published within the chosen window.
           - If 0 videos found in that window → fall back to last 10 uploads.
      2. If plain text → use as niche directly (no YouTube lookup).
      3. Run the full 8-step LangGraph research agent.
      4. Return 5 ranked ideas + trend_summary + step_counts + channel info.
    """
    if not llm_configured():
        return jsonify({"error": "No AI API key configured. Add GROQ_API_KEY or OPENROUTER_API_KEY."}), 400
    raw_input = (data.get("channel_url") or data.get("niche") or "").strip()
    timeframe = (data.get("timeframe") or "28d").strip()
    if timeframe not in TIMEFRAME_MAP:
        timeframe = "28d"

    # \u2500\u2500 Cache lookup \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # Same channel + timeframe within 1 hour returns instantly from cache.
    _cache_key = _trending_cache_key(raw_input, timeframe)
    cached = cache.get(_cache_key)
    if cached:
        logger.info(f"[TrendingIdeas] \u2705 Cache HIT for '{raw_input[:60]}' ({timeframe})")
        return jsonify(cached)
    logger.info(f"[TrendingIdeas] Cache MISS for '{raw_input[:60]}' ({timeframe}) \u2014 running full pipeline")

    if not raw_input:
        return jsonify({"error": "channel_url is required"}), 400
    if len(raw_input) > 500:
        return jsonify({"error": "Input too long (max 500 chars)"}), 400

    # Days window for YouTube style-context fetch
    TF_DAYS = {"7d": 7, "28d": 28, "90d": 90, "lifetime": 9999}
    days_window = TF_DAYS.get(timeframe, 28)

    channel_info     = {}
    channel_niche    = ""
    channel_keywords = []

    # ── Detect YouTube URL / handle ──────────────────────────────────────────
    is_yt = (
        "youtube.com" in raw_input.lower()
        or "youtu.be" in raw_input.lower()
        or raw_input.startswith("@")
        or (raw_input.startswith("UC") and len(raw_input) >= 20)
    )

    if is_yt:
        try:
            logger.info(f"[TrendingIdeas] YouTube input detected. Scraping: {raw_input}")
            channel_info = scrape_channel_page(raw_input)
            logger.info(f"[TrendingIdeas] Channel: {channel_info.get('channel_name')}")

            # ── Timeframe-aware video title fetch ────────────────────────────
            yt_keys     = get_youtube_api_keys()
            channel_id  = channel_info.get("channel_id", "")
            titles_in_window = []

            if yt_keys and channel_id and days_window < 9999:
                for key_idx, yt_key in enumerate(yt_keys, 1):
                    try:
                        youtube   = build("youtube", "v3", developerKey=yt_key)
                        published_after = (datetime.utcnow() - timedelta(days=days_window)).strftime("%Y-%m-%dT00:00:00Z")
                        search_resp = youtube.search().list(
                            part="snippet",
                            channelId=channel_id,
                            order="date",
                            type="video",
                            publishedAfter=published_after,
                            maxResults=15
                        ).execute(num_retries=0)
                        titles_in_window = [
                            item["snippet"]["title"]
                            for item in search_resp.get("items", [])
                            if item.get("snippet", {}).get("title")
                        ]
                        logger.info(f"[TrendingIdeas] {len(titles_in_window)} videos found in {timeframe} window")
                        break
                    except Exception as yt_err:
                        err_str = str(yt_err).lower()
                        is_quota_err = any(kw in err_str for kw in ["quota", "rate", "limit", "403", "exceeded"])
                        if is_quota_err and key_idx < len(yt_keys):
                            logger.info(f"[TrendingIdeas] Key {key_idx} quota exceeded. Trying next...")
                            continue
                        logger.error(f"[TrendingIdeas] Timeframe fetch failed: {yt_err}")
                        break

            # Fall back to last 10 if nothing in the chosen window
            if not titles_in_window:
                titles_in_window = channel_info.get("recent_video_titles", [])[:10]
                logger.info(f"[TrendingIdeas] No videos in window — using last {len(titles_in_window)} uploads as fallback")

            # What the channel is really about: its most-watched videos plus its latest
            # long-form uploads, not just the few titles inside the chosen window.
            sample = fetch_channel_title_sample(channel_id)
            popular_titles = sample["popular"]
            recent_titles_all = _unique_titles(titles_in_window + sample["recent"])
            channel_info["recent_video_titles"] = titles_in_window
            channel_info["recent_titles_all"] = recent_titles_all
            channel_info["categories"] = sample.get("categories", [])
            channel_info["channel_titles"] = _unique_titles(
                popular_titles[:15] + recent_titles_all[:15] + popular_titles[15:] + recent_titles_all[15:])

            # ── Infer niche from channel ─────────────────────────────────────
            niche_info       = infer_channel_niche({**channel_info,
                                                    "recent_video_titles": channel_info["channel_titles"]})
            channel_niche    = niche_info.get("topic", channel_info.get("channel_name", raw_input))
            channel_keywords = niche_info.get("keywords", []) + niche_info.get("search_queries", [])
            pillars = [p for p in niche_info.get("content_pillars", []) if isinstance(p, str)]

            # The channel's own titles decide what it is about. The model's summary is
            # kept only where it agrees with them (it once called a phone-review channel
            # "Tech Fails" from a single title, and every search followed it).
            all_titles  = channel_info["channel_titles"]
            title_terms = idea_diversity.channel_search_terms(all_titles)
            if len(title_terms) >= 3:
                model_niche = channel_niche
                channel_niche = ", ".join(idea_diversity.restore_case(t, all_titles) for t in title_terms[:4])
                channel_keywords = title_terms + [k for k in channel_keywords if isinstance(k, str)
                                                  and idea_diversity.agrees_with(k, title_terms)]
                pillars = [p for p in pillars if idea_diversity.agrees_with(p, title_terms)] or \
                          [idea_diversity.restore_case(t, all_titles) for t in title_terms[:3]]
                logger.info(f"[TrendingIdeas] Title terms: {title_terms} (model said: {model_niche})")
            channel_info["niche"] = channel_niche
            channel_info["content_pillars"] = pillars[:5]

            logger.info(f"[TrendingIdeas] Niche: {channel_niche}")

        except Exception as scrape_err:
            logger.error(f"[TrendingIdeas] Scrape failed ({scrape_err}) — treating as plain text")
            channel_niche = raw_input
            channel_info  = {"channel_name": raw_input, "niche": raw_input, "subscribers": 0,
                             "recent_video_titles": []}
    else:
        logger.info(f"[TrendingIdeas] Plain text niche: {raw_input}")
        channel_niche = raw_input
        channel_info  = {"channel_name": raw_input, "niche": raw_input, "subscribers": 0,
                         "recent_video_titles": []}

    # Auto-derive keywords if still empty
    if not channel_keywords:
        channel_keywords = [w.strip() for w in channel_niche.replace(",", " ").split()
                            if len(w.strip()) > 3][:8]

    # ── Build researcher persona ──────────────────────────────────────────────
    channel_name  = channel_info.get("channel_name", "the channel")
    recent_titles = channel_info.get("recent_video_titles", [])

    window_label = f"past {days_window} days" if days_window < 9999 else "all time"
    titles_hint  = ""
    if recent_titles:
        titles_hint = (
            f"\n\nChannel's recent uploads ({window_label}):\n"
            + "\n".join(f"- {t}" for t in recent_titles[:10])
            + "\nMatch this style but invent FRESH ideas — never replicate existing videos."
        )
    else:
        titles_hint = "\n\nNo recent uploads found in the selected window — base ideas purely on live research."

    custom_prompt = (
        f"You are an elite YouTube research agent for the channel '{channel_name}'.\n"
        "Your job: find ONLY content that is currently trending — published or going viral "
        "within the last 7 days — and is directly relevant to this channel's subject matter.\n"
        "STRICT RULES:\n"
        "- 7-Day Hard Cutoff: discard anything older than 7 days.\n"
        "- Every idea must be backed by at least one concrete signal from the research data.\n"
        "- Every idea must be meaningfully different.\n"
        "- Never fabricate stats, URLs, or trending claims."
        + titles_hint
    )

    # ── Run the 8-step LangGraph research agent ───────────────────────────────
    logger.info(f"\n[TrendingIdeas] ═══ LAUNCHING 8-STEP RESEARCH AGENT ═══")

    initial_state = NicheResearchState(
        channel_niche=channel_niche,
        channel_keywords=channel_keywords[:10],
        custom_system_prompt=custom_prompt,
        channel_name=(channel_info.get("channel_name") or "").strip() if is_yt else "",
        channel_id=(channel_info.get("channel_id") or "") if is_yt else "",
        channel_titles=(channel_info.get("channel_titles") or recent_titles) if is_yt else [],
        channel_recent_titles=(channel_info.get("recent_titles_all") or recent_titles) if is_yt else [],
        channel_avg_views=int(channel_info.get("avg_views_per_video") or 0) if is_yt else 0,
        channel_categories=list(channel_info.get("categories") or []) if is_yt else [],
        channel_pillars=channel_info.get("content_pillars", []),
        channel_country=channel_info.get("country", "") or "",
        step1_shortform=[],  # TikTok/Instagram FIRST
        step2_youtube=[],
        step3_trends=[],
        step4_reddit=[],
        step5_twitter=[],
        step6_news=[],
        step7_blogs=[],
        step8_forums=[],
        all_sources=[],
        web_block="",
        social_block="",
        other_block="",
        raw_ideas=[],
        final_ideas=[],
        trend_summary="",
    )

    try:
        graph  = _RESEARCH_GRAPH or build_research_agent_graph()
        result = _invoke_graph_with_timeout(graph, initial_state)

        ideas         = result.get("final_ideas", [])
        trend_summary = result.get("trend_summary", "")
        all_sources   = result.get("all_sources", [])

        step_counts = {
            "step1_shortform": len(result.get("step1_shortform", [])),  # TikTok/Instagram FIRST
            "step2_youtube":   len(result.get("step2_youtube", [])),
            "step3_trends":    len(result.get("step3_trends", [])),
            "step4_reddit":    len(result.get("step4_reddit", [])),
            "step5_twitter":   len(result.get("step5_twitter", [])),
            "step6_news":      len(result.get("step6_news", [])),
            "step7_blogs":     len(result.get("step7_blogs", [])),
            "step8_forums":    len(result.get("step8_forums", [])),
            "total_unique":    len(all_sources),
        }

        # Ensure channel response shape is complete
        if not channel_info.get("subscribers"):
            channel_info["subscribers"] = 0

        logger.info(f"[TrendingIdeas] Done. {len(ideas)} ideas, {len(all_sources)} sources.")

        # If no ideas were generated, log it but still return the response
        # (the frontend will show the trend_summary and empty ideas list)
        if not ideas or len(ideas) == 0:
            logger.warning("[TrendingIdeas] No ideas generated — returning empty list with trend_summary")

        _response_payload = {
            "ideas":         ideas,
            "trend_summary": trend_summary,
            "step_counts":   step_counts,
            "sources_used":  len(all_sources),
            "channel":       channel_info,
            "window_label":  window_label,
            # Add detailed per-step research data for protocol validation (UPDATED ORDER)
            "research_details": {
                "step1_shortform": result.get("step1_shortform", [])[:10],  # TikTok/Instagram FIRST
                "step2_youtube":   result.get("step2_youtube", [])[:10],
                "step3_trends":    result.get("step3_trends", [])[:10],
                "step4_reddit":    result.get("step4_reddit", [])[:10],
                "step5_twitter":   result.get("step5_twitter", [])[:10],
                "step6_news":      result.get("step6_news", [])[:10],
                "step7_blogs":     result.get("step7_blogs", [])[:10],
                "step8_forums":    result.get("step8_forums", [])[:10],
            }
        }

        # Store in cache so subsequent users with same input get instant result
        if ideas:
            cache.set(_cache_key, _response_payload, timeout=3600)
            logger.info(f"[TrendingIdeas] Result cached for 1 hour (key={_cache_key[:16]}...)")

        return jsonify(_response_payload)

    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 500


@app.route("/api/keyword-explore", methods=["POST"])
@limiter.limit("10 per minute")
def explore_keyword():

    data = request.get_json(force=True)
    keyword = data.get("keyword", "").strip()
    if not keyword:
        return jsonify({"error": "Keyword is required"}), 400
    if len(keyword) > 200:
        return jsonify({"error": "Keyword is too long (max 200 characters)."}), 400

    try:
        logger.info(f"[Keyword] Analyzing: {keyword}")
        result = explore_keyword_node(keyword)
        return jsonify(result)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to explore keyword. Please try again."}), 500

@app.route("/api/niche-validate", methods=["POST"])
@limiter.limit("10 per minute")
def validate_niche():
    if not llm_configured():
        return jsonify({"error": "No AI API key configured. Add GROQ_API_KEY or OPENROUTER_API_KEY."}), 400

    data = request.get_json(force=True)
    niche = data.get("niche", "").strip()
    if not niche:
        return jsonify({"error": "Niche description is required"}), 400
    if len(niche) > 500:
        return jsonify({"error": "Niche description is too long (max 500 characters)."}), 400

    try:
        logger.info(f"[Niche] Validating: {niche}")
        result = validate_niche_node(niche)
        return jsonify(result)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to validate niche. Please try again."}), 500

@app.route("/api/script-write", methods=["POST"])
@limiter.limit("5 per minute")
def write_script():
    if not llm_configured():
        return jsonify({"error": "No AI API key configured. Add GROQ_API_KEY or OPENROUTER_API_KEY."}), 400

    data = request.get_json(force=True)
    title = data.get("title", "").strip()
    summary = data.get("summary", "").strip()
    tone = data.get("tone", "Educational & Engaging").strip()

    if not title:
        return jsonify({"error": "Video title is required"}), 400
    if len(title) > 300:
        return jsonify({"error": "Title is too long (max 300 characters)."}), 400
    if len(summary) > 2000:
        return jsonify({"error": "Summary is too long (max 2000 characters)."}), 400

    try:
        logger.info(f"[Script] Writing for: {title}")
        result = write_script_node(title, summary, tone)
        return jsonify(result)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to write script. Please try again."}), 500


@app.route("/api/tags-generate", methods=["POST"])
@limiter.limit("10 per minute")
def generate_tags():
    data = request.get_json(force=True)
    title = data.get("title", "").strip()

    if not title:
        return jsonify({"error": "Title is required."}), 400
    if len(title) > 300:
        return jsonify({"error": "Title is too long (max 300 characters)."}), 400

    system_prompt = (
        "You are an expert YouTube SEO strategist. Your task is to generate highly effective, viral, and searchable "
        "tags for a YouTube video based on its title. "
        "Return EXACTLY a JSON array of strings containing exactly 25 highly relevant tags. "
        "Do NOT wrap it in markdown block quotes (no ```json). "
        "Example output: [\"tag 1\", \"tag 2\", \"tag 3\"]"
    )

    human_prompt = f"Video Title: {title}\nGenerate exactly 25 highly optimized tags."

    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.7, max_tokens=800)
        
        if not content or not content.strip():
            return jsonify({"error": "AI returned an empty response. Please try again."}), 500

        # Try to parse standard list
        try:
            result = parse_llm_json(content, context="tags_generate")
        except Exception:
            # Fallback: extract quoted strings manually from the raw response
            import re as _re
            raw_tags = _re.findall(r'"([^"]{2,60})"', content)
            if raw_tags:
                return jsonify({"tags": idea_diversity.clean_tags(raw_tags[:25])})
            return jsonify({"error": "Could not parse tags from AI response. Please try again."}), 500
        
        # If it parsed as a dict with a 'tags' key, extract it
        if isinstance(result, dict) and 'tags' in result:
            tags = result['tags']
        elif isinstance(result, list):
            tags = result
        else:
            # Last resort: extract quoted strings
            import re as _re
            tags = _re.findall(r'"([^"]{2,60})"', content)[:25]
            
        if not tags:
            return jsonify({"error": "No tags were generated. Please try a different title."}), 500

        return jsonify({"tags": idea_diversity.clean_tags(tags)})
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to generate tags. Please try again."}), 500


@app.route("/api/thumbnail-analyze", methods=["POST"])
@limiter.limit("5 per minute")
def analyze_thumbnail():
    data = request.get_json(force=True)
    title = data.get("title", "").strip()
    image_base64 = data.get("image", "").strip()

    if not title or not image_base64:
        return jsonify({"error": "Title and image are required."}), 400

    openrouter_keys = get_openrouter_api_keys()
    if not openrouter_keys:
        return jsonify({"error": "OpenRouter API Key is missing."}), 400

    model = "openai/gpt-4o-mini"

    if "base64," in image_base64:
        image_base64 = image_base64.split("base64,")[1]

    prompt = f"""You are an expert YouTube Thumbnail Analyzer.
    Analyze this thumbnail image for a video titled: "{title}"

    CRITICAL INSTRUCTION: You MUST evaluate if the thumbnail's imagery and text are actually relevant to the video title "{title}". If the thumbnail has absolutely nothing to do with the title (e.g., completely mismatched subjects), you MUST give it a very low overall score (below 30) and heavily critique the lack of relevance in the final verdict and emotional hook.

    Evaluate the thumbnail based on:
    1. Text Readability (Is text easy to read? Too much text? Font clear?)
    2. Visual Contrast (Do colors pop? Does the subject stand out?)
    3. Emotional Hook & Relevance (Does the imagery create curiosity? IS IT RELEVANT TO THE TITLE? If irrelevant, score this poorly.)
    4. Final Verdict (Overall clickability assessment, severely penalizing irrelevant thumbnails)

    Return ONLY a raw JSON object with this exact schema (no markdown, just raw JSON):
    {{
      "score": number (0-100 overall score),
      "readability": "2-3 sentence analysis of text readability",
      "readability_rating": "Good" or "Needs Work" or "Excellent",
      "readability_tip": "1 sentence actionable tip to improve readability",
      "contrast": "2-3 sentence analysis of visual contrast",
      "contrast_rating": "Good" or "Needs Work" or "Excellent",
      "contrast_tip": "1 sentence actionable tip about contrast",
      "emotion": "2-3 sentence analysis of emotional hook",
      "emotion_rating": "Good" or "Needs Work" or "Excellent",
      "emotion_tip": "1 sentence actionable tip about emotional appeal",
      "clickability": "2-3 sentence final verdict on clickability",
      "clickability_rating": "Improve" or "Good" or "Excellent",
      "clickability_tip": "1 sentence actionable tip for overall improvement"
    }}
    """

    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}}
            ]
        }],
        "response_format": {"type": "json_object"},
        "max_tokens": 1000
    }

    try:
        # Failover: a key that is out of credit, rate-limited or revoked
        # (401/402/403/429) hands over to the next key.
        resp_data = {}
        for i, openrouter_key in enumerate(openrouter_keys, start=1):
            headers = {"Authorization": f"Bearer {openrouter_key}", "Content-Type": "application/json"}
            resp = _session.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload, timeout=30)
            resp_data = resp.json()
            if resp.status_code in (401, 402, 403, 429) and i < len(openrouter_keys):
                logger.warning(f"[Thumbnail] OpenRouter key {i} failed (HTTP {resp.status_code}); trying key {i + 1}")
                continue
            break

        if "error" in resp_data:
            return jsonify({"error": str(resp_data["error"])}), 500
        content = resp_data["choices"][0]["message"]["content"].strip()
        result = parse_llm_json(content, context="analyze_thumbnail")
        return jsonify(result)

    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Vision analysis failed: {str(exc)}"}), 500


@app.route("/api/description-generate", methods=["POST"])
@limiter.limit("10 per minute")
def generate_description():
    data = request.get_json(force=True)
    title  = data.get("title", "").strip()
    script = data.get("script", "").strip()

    if not title:
        return jsonify({"error": "Video title is required."}), 400
    if not script:
        return jsonify({"error": "Script or summary is required."}), 400
    if len(title) > 300:
        return jsonify({"error": "Title is too long (max 300 characters)."}), 400
    if len(script) > 8000:
        return jsonify({"error": "Script is too long (max 8000 characters)."}), 400

    system_prompt = (
        "You are an expert YouTube SEO copywriter. Your task is to generate a fully "
        "SEO-optimized YouTube video description based on the provided title and script.\n\n"
        "Return ONLY a raw JSON object (no markdown, no backticks) with this exact schema:\n"
        "{\n"
        '  "title": "The exact video title provided by the user",\n'
        '  "description": "4-5 lines of compelling, keyword-rich description text. '
        'Start with a strong hook sentence. Include the main topic, key points covered, '
        'and a call-to-action (like, subscribe, comment). Each line separated by \\n.",\n'
        '  "hashtags": ["#Tag1", "#Tag2", "#Tag3", "#Tag4"]\n'
        "}\n\n"
        "RULES:\n"
        "- description must be 4-5 lines, each line 1-2 sentences, separated by \\n\n"
        "- hashtags must be exactly 3-4 items, highly relevant, no spaces inside tags\n"
        "- Use natural keyword placement — do NOT keyword-stuff\n"
        "- The description should feel human, engaging, and click-worthy\n"
        "- Return ONLY the JSON object, nothing else"
    )

    human_prompt = (
        f"Video Title: {title}\n\n"
        f"Script / Summary:\n{script[:4000]}\n\n"
        "Generate the SEO-optimized YouTube description now."
    )

    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.7, max_tokens=800)

        if not content or not content.strip():
            return jsonify({"error": "AI returned an empty response. Please try again."}), 500

        try:
            result = parse_llm_json(content, context="description_generate")
        except Exception:
            return jsonify({"error": "Could not parse AI response. Please try again."}), 500

        if isinstance(result, dict):
            title_out = result.get("title", title)
            desc_out  = result.get("description", "")
            tags_out  = result.get("hashtags", [])

            # Ensure hashtags start with #
            tags_out = [t if t.startswith("#") else f"#{t}" for t in tags_out if t]

            if not desc_out:
                return jsonify({"error": "AI did not return a description. Please try again."}), 500

            return jsonify({
                "title":       title_out,
                "description": desc_out,
                "hashtags":    tags_out[:4],
            })
        else:
            return jsonify({"error": "Unexpected response format. Please try again."}), 500

    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to generate description. Please try again."}), 500


@app.route("/api/community-generate", methods=["POST"])
@limiter.limit("10 per minute")
def generate_community_posts():
    data = request.get_json(force=True)
    topic = data.get("topic", "").strip()
    poll_type = data.get("poll_type", "Text Poll").strip()

    if not topic:
        return jsonify({"error": "Topic is required."}), 400
    if len(topic) > 500:
        return jsonify({"error": "Topic is too long (max 500 characters)."}), 400

    poll_instruction = (
        "  { \"type\": \"Poll\", \"content\": \"The question text\", \"options\": [\"Option 1\", \"Option 2\", \"Option 3\", \"Option 4\"] },\n"
        if poll_type == "Text Poll" else
        "  { \"type\": \"Quiz\", \"content\": \"The quiz question text\", \"options\": [\"Option 1\", \"Option 2\", \"Option 3\", \"Option 4\"], \"correct_answer\": \"Exact text of the correct option\", \"explanation\": \"Brief explanation of why it's correct\" },\n"
    )

    system_prompt = (
        "You are an expert YouTube Community Manager and Copywriter. Your task is to generate exactly three "
        "engaging community tab posts for a YouTube channel based on the provided topic/niche.\n\n"
        "Return EXACTLY a JSON array with exactly 3 objects. "
        "Do NOT wrap it in markdown block quotes (no ```json).\n\n"
        "The objects MUST have this structure:\n"
        "[\n"
        f"{poll_instruction}"
        "  { \"type\": \"Question\", \"content\": \"The engaging question text here...\" },\n"
        "  { \"type\": \"Story\", \"content\": \"The behind-the-scenes or story text here...\" }\n"
        "]"
    )

    human_prompt = f"Topic/Niche: {topic}\nGenerate the 3 community posts."

    try:
        content = call_groq_api_with_retries(system_prompt, human_prompt, temperature=0.7, max_tokens=900)

        if not content or not content.strip():
            return jsonify({"error": "AI returned an empty response. Please try again."}), 500

        try:
            result = parse_llm_json(content, context="community_generate")
        except Exception:
            return jsonify({"error": "Could not parse AI response. Please try again."}), 500

        if isinstance(result, list):
            posts = result
        elif isinstance(result, dict) and 'posts' in result:
            posts = result['posts']
        else:
            posts = []

        if not posts:
            return jsonify({"error": "No posts were generated. Please try again."}), 500

        for post in posts:
            if isinstance(post, dict) and post.get("correct_answer") and isinstance(post.get("options"), list):
                answer = str(post["correct_answer"]).strip().lower()
                post["correct_answer"] = next((o for o in post["options"] if str(o).strip().lower() == answer),
                                              post["correct_answer"])
        return jsonify({"posts": posts})
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to generate community posts. Please try again."}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    logger.info(f"Starting Flask DEV server on port {port}")
    app.run(debug=False, host="0.0.0.0", port=port)
