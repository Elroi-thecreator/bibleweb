import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import random
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional

START_TIME = time.time()

try:
    import brotli
    HAS_BROTLI_LIB = True
except ImportError:
    HAS_BROTLI_LIB = False
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from gtts import gTTS
try:
    import edge_tts
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False

try:
    from brotli_asgi import BrotliMiddleware
    HAS_BROTLI = True
except ImportError:
    HAS_BROTLI = False

from fastapi.middleware.gzip import GZipMiddleware

from app.db import (
    BIBLE_BOOKS,
    DEUTEROCANONICAL_BOOKS,
    CATHOLIC_BOOKS,
    BOOK_MAP,
    CATHOLIC_BOOK_MAP,
    DB_PATH,
    SONGS_DB_PATH,
    THIRUVIVILIAM_DB_PATH,
    get_book_info,
    get_book_map,
    get_books,
    get_chapter_verses,
    search_verses,
    is_thiruviviliam_installed,
    get_song_books,
    get_song_volumes,
    get_songs_list,
    get_song_by_id,
    check_database_health,
    close_thread_connections,
)
from app.plans_data import READING_PLANS
from app.quiz_data import QUIZ_CATEGORIES, QUIZ_QUESTIONS
from app.version import APP_VERSION, APP_NAME

# Absolute cross-platform path resolution (supports source & frozen PyInstaller exe)
if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", sys.executable)).resolve()
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
PLANS_DIR = STATIC_DIR / "plans"

if os.getenv("AUDIO_CACHE_DIR"):
    AUDIO_CACHE_DIR = Path(os.environ["AUDIO_CACHE_DIR"]).resolve()
elif getattr(sys, "frozen", False):
    AUDIO_CACHE_DIR = Path(os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))) / "HolyBible" / "audio_cache"
else:
    AUDIO_CACHE_DIR = BASE_DIR / ".audio_cache"

URL_PREFIX = os.getenv("URL_PREFIX", os.getenv("ROOT_PATH", "")).strip().rstrip("/")
if URL_PREFIX and not URL_PREFIX.startswith("/"):
    URL_PREFIX = "/" + URL_PREFIX


def prefix_html(text: str, prefix: str) -> str:
    """Rewrites root-relative URLs in rendered HTML to ensure flawless subpath navigation.
    Guaranteed 100% idempotent: running multiple passes will never produce duplicate prefixes.
    """
    if not prefix:
        return text
    clean_p = prefix.strip().strip("/")
    if not clean_p:
        return text
    neg = rf"(?!/|{re.escape(clean_p)}(?:/|[`'\"#?]|$))"

    # 1. HTML attributes (excluding protocol-relative // and already prefixed URLs)
    text = re.sub(rf'href=([`\'"])/{neg}', rf'href=\1/{clean_p}/', text)
    text = re.sub(rf'src=([`\'"])/{neg}', rf'src=\1/{clean_p}/', text)
    text = re.sub(rf'action=([`\'"])/{neg}', rf'action=\1/{clean_p}/', text)

    # 2. JavaScript fetch and location
    text = re.sub(rf'fetch\(([`\'"])/{neg}', rf'fetch(\1/{clean_p}/', text)
    text = re.sub(rf'window\.location\.href\s*=\s*([`\'"])/{neg}', rf'window.location.href = \1/{clean_p}/', text)

    # 3. Quoted API, static, and route paths inside JS strings or HTML attributes
    routes = (
        "static/", "api/", "read/", "present/", "read-along/",
        "plans", "quiz", "songs", "search", "admin", "whatsapp",
        "sync", "ask-ai", "privacy", "bookmarks", "progress", "book/"
    )
    for seg in routes:
        text = re.sub(rf'([`\'"])/(?!{re.escape(clean_p)}/){re.escape(seg)}', rf'\1/{clean_p}/{seg}', text)

    # 4. CSS url()
    text = re.sub(rf'url\(([`\'"]?)/{neg}', rf'url(\1/{clean_p}/', text)
    return text


class CachedPage:
    """Pre-rendered HTML payload with pre-compressed Brotli and Gzip buffers."""
    __slots__ = ("raw", "br", "gzip")

    def __init__(self, raw: bytes):
        self.raw = raw
        if HAS_BROTLI_LIB and len(raw) >= 1000:
            try:
                self.br = brotli.compress(raw, quality=4)
            except Exception:
                self.br = None
        else:
            self.br = None

        if len(raw) >= 1000:
            try:
                self.gzip = gzip.compress(raw, compresslevel=5)
            except Exception:
                self.gzip = None
        else:
            self.gzip = None


class BoundedHTMLCache:
    """Bounded thread-safe LRU cache for pre-rendered and pre-compressed HTML responses.
    Completely eliminates CPU-bound Jinja2 template rendering AND Brotli recompression.
    """
    def __init__(self, maxsize: int = 512):
        self.maxsize = maxsize
        self._cache = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get_response(self, key: str, request: Request, headers: dict | None = None) -> Response | None:
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self.hits += 1
            else:
                self.misses += 1
                return None

        accept_enc = request.headers.get("accept-encoding", "").lower()
        resp_headers = dict(headers or {})
        resp_headers["Vary"] = "Accept-Encoding"
        resp_headers["X-Page-Cache"] = "HIT"

        # Serve pre-compressed Brotli payload directly (0 CPU work in BrotliMiddleware)
        if cached.br and "br" in accept_enc:
            resp_headers["Content-Encoding"] = "br"
            return Response(content=cached.br, media_type="text/html; charset=utf-8", headers=resp_headers)

        # Serve pre-compressed Gzip payload directly
        if cached.gzip and "gzip" in accept_enc:
            resp_headers["Content-Encoding"] = "gzip"
            return Response(content=cached.gzip, media_type="text/html; charset=utf-8", headers=resp_headers)

        # Fallback to uncompressed raw HTML
        return Response(content=cached.raw, media_type="text/html; charset=utf-8", headers=resp_headers)

    def set(self, key: str, value: bytes) -> None:
        if URL_PREFIX:
            try:
                decoded = value.decode("utf-8", errors="replace")
                value = prefix_html(decoded, URL_PREFIX).encode("utf-8")
            except Exception as e:
                print(f"[PrefixMiddleware] Error rewriting body: {e}", flush=True)
        cached_page = CachedPage(value)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = cached_page
            if len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)

    def size(self) -> int:
        with self._lock:
            return len(self._cache)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict:
        with self._lock:
            tot = self.hits + self.misses
            ratio = (self.hits / tot * 100.0) if tot > 0 else 0.0
            return {
                "size": len(self._cache),
                "maxsize": self.maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "hit_ratio_pct": round(ratio, 2),
            }


PAGE_CACHE_SIZE = int(os.getenv("PAGE_CACHE_SIZE", "128" if os.getenv("RENDER") else "512"))
HTML_PAGE_CACHE = BoundedHTMLCache(maxsize=PAGE_CACHE_SIZE)


class BoundedAudioCache:
    """Thread-safe bounded LRU cache with disk persistence for generated TTS audio byte buffers."""
    def __init__(self, maxsize: int = 500, cache_dir: Path | None = None):
        self.maxsize = maxsize
        self.cache_dir = cache_dir
        self._cache = OrderedDict()
        self._lock = threading.Lock()
        if self.cache_dir:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"[AudioCache] Warning creating cache dir: {e}")

    def get(self, key: str) -> bytes | None:
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached

        # Check persistent disk cache if available
        if self.cache_dir:
            fpath = self.cache_dir / f"{key}.mp3"
            if fpath.is_file():
                try:
                    data = fpath.read_bytes()
                    if len(data) > 0:
                        with self._lock:
                            self._cache[key] = data
                            if len(self._cache) > self.maxsize:
                                self._cache.popitem(last=False)
                        return data
                except Exception as e:
                    print(f"[AudioCache] Disk read error for {key}: {e}")
        return None

    def set(self, key: str, value: bytes) -> None:
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = value
            if len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)

        # Write to persistent disk cache
        if self.cache_dir and len(value) > 0:
            fpath = self.cache_dir / f"{key}.mp3"
            tmp_path = self.cache_dir / f"{key}.tmp"
            try:
                tmp_path.write_bytes(value)
                tmp_path.replace(fpath)
            except Exception as e:
                print(f"[AudioCache] Disk write error for {key}: {e}")

    def __contains__(self, key: str) -> bool:
        with self._lock:
            if key in self._cache:
                return True
        if self.cache_dir:
            fpath = self.cache_dir / f"{key}.mp3"
            return fpath.is_file() and fpath.stat().st_size > 0
        return False

    def __getitem__(self, key: str) -> bytes:
        val = self.get(key)
        if val is not None:
            return val
        raise KeyError(key)

    def __setitem__(self, key: str, value: bytes) -> None:
        self.set(key, value)

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)

    def clear(self, purge_disk: bool = False) -> None:
        """Purges memory cache and optionally clears on-disk audio segments."""
        with self._lock:
            self._cache.clear()
        if purge_disk and self.cache_dir and self.cache_dir.is_dir():
            for f in self.cache_dir.glob("*.mp3"):
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass

    def stats(self) -> dict:
        """Returns in-memory item count, maxsize, disk file count and disk usage in MB."""
        disk_files = 0
        disk_bytes = 0
        if self.cache_dir and self.cache_dir.is_dir():
            for f in self.cache_dir.glob("*.mp3"):
                disk_files += 1
                try:
                    disk_bytes += f.stat().st_size
                except Exception:
                    pass
        with self._lock:
            mem_size = len(self._cache)
        return {
            "memory_items": mem_size,
            "maxsize": self.maxsize,
            "disk_files": disk_files,
            "disk_size_mb": round(disk_bytes / (1024 * 1024), 2),
        }



@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle manager warming up thread-local SQLite connections and releasing resources upon exit."""
    # Fast startup verification (pings read-only databases)
    await asyncio.to_thread(check_database_health)

    # Initialize unified admin settings database and load into running app memory
    try:
        from app.settings_db import init_settings_db, load_all_settings_into_app
        await asyncio.to_thread(init_settings_db)
        await asyncio.to_thread(load_all_settings_into_app)
    except Exception as db_err:
        print(f"[SettingsDB] Lifespan init/load warning: {db_err}", flush=True)

    # Initialize and start WhatsApp RabbitMQ queue manager (if enabled)
    try:
        from whatsapp_gateway.queue.manager import queue_manager
        await queue_manager.start()
    except Exception as q_err:
        print(f"[WhatsAppQueue] Lifespan start warning: {q_err}", flush=True)

    # Initialize and start WhatsApp Devotional Scheduler (checks reminder times, e.g. default 05:00 AM)
    try:
        from whatsapp_gateway.scheduler.runner import devotional_scheduler
        await devotional_scheduler.start()
    except Exception as s_err:
        print(f"[DevotionalScheduler] Lifespan start warning: {s_err}", flush=True)

    # Windows Process Registry & Telemetry Registration
    try:
        import psutil
        proc = psutil.Process()
        loop = asyncio.get_running_loop()
        loop_name = loop.__class__.__name__
        handles = proc.num_handles() if hasattr(proc, "num_handles") else 0
        threads = proc.num_threads()
        mem_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        print(f"[Process Registry] Worker Started | PID={proc.pid} | Loop={loop_name} | Handles={handles} | Threads={threads} | RSS={mem_mb}MB", flush=True)
    except Exception as e:
        print(f"[Process Registry] Telemetry warning: {e}", flush=True)

    yield

    # Graceful shutdown: close cached thread-local connections
    await asyncio.to_thread(close_thread_connections)
    try:
        from whatsapp_gateway.queue.manager import queue_manager
        await queue_manager.stop()
    except Exception:
        pass
    try:
        from whatsapp_gateway.scheduler.runner import devotional_scheduler
        await devotional_scheduler.stop()
    except Exception:
        pass
    try:
        import psutil
        proc = psutil.Process()
        handles = proc.num_handles() if hasattr(proc, "num_handles") else 0
        mem_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        print(f"[Process Registry] Worker Terminating | PID={proc.pid} | Final Handles={handles} | Final RSS={mem_mb}MB", flush=True)
    except Exception:
        pass


app = FastAPI(title="Holy Bible - வேதம்", lifespan=lifespan)

# 1. HTTP Compression Middleware (Brotli with automatic Gzip fallback, minimum payload 1000 bytes)
if HAS_BROTLI:
    app.add_middleware(BrotliMiddleware, minimum_size=1000)
else:
    app.add_middleware(GZipMiddleware, minimum_size=1000)


# 2. Security Headers & Static Asset Caching Middleware
@app.middleware("http")
async def security_and_cache_middleware(request: Request, call_next):
    """Enforces essential OWASP security headers and aggressive static asset caching."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-XSS-Protection", "1; mode=block")

    # Static assets (JS, CSS, icons, images, fonts) cached aggressively for 7 days
    req_path = request.url.path
    if req_path.startswith("/static/") or (URL_PREFIX and req_path.startswith(f"{URL_PREFIX}/static/")):
        response.headers.setdefault("Cache-Control", "public, max-age=604800, immutable")

    return response


class PrefixedTemplates(Jinja2Templates):
    """Custom Jinja2Templates that automatically rewrites URLs when URL_PREFIX is configured."""
    def TemplateResponse(self, *args, **kwargs):
        context = kwargs.get("context")
        if context is not None and "is_desktop" not in context:
            context["is_desktop"] = bool(os.getenv("HOLY_BIBLE_DESKTOP") == "1" or getattr(sys, "frozen", False))
        resp = super().TemplateResponse(*args, **kwargs)
        if URL_PREFIX and resp.body:
            decoded = resp.body.decode("utf-8", errors="replace")
            prefixed = prefix_html(decoded, URL_PREFIX).encode("utf-8")
            resp.body = prefixed
            resp.headers["content-length"] = str(len(prefixed))
        return resp


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = PrefixedTemplates(directory=str(TEMPLATES_DIR))
templates.env.globals["URL_PREFIX"] = URL_PREFIX
templates.env.globals["prefix"] = URL_PREFIX
templates.env.globals["app_version"] = APP_VERSION
templates.env.globals["APP_VERSION"] = APP_VERSION
templates.env.globals["app_name"] = APP_NAME
templates.env.globals["is_desktop"] = bool(os.getenv("HOLY_BIBLE_DESKTOP") == "1" or getattr(sys, "frozen", False))


# 3. Custom Branded Exception Handlers
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Renders branded Tamil/English error templates for 404/client errors, or JSON for API calls."""
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    
    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)
    template_name = "404.html" if exc.status_code == 404 else "500.html"
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context={**canon_ctx, "request": request, "detail": exc.detail},
        status_code=exc.status_code,
    )


@app.exception_handler(Exception)
async def custom_unhandled_exception_handler(request: Request, exc: Exception):
    """Graceful degradation for uncaught 500 errors preventing raw stacktraces from leaking."""
    print(f"[Unhandled Server Error] {request.method} {request.url.path}: {exc}")
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
    
    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="500.html",
        context={**canon_ctx, "request": request, "error_msg": str(exc)},
        status_code=500,
    )

START_TIME = time.time()
AUDIO_CACHE_SIZE = int(os.getenv("AUDIO_CACHE_SIZE", "200" if os.getenv("RENDER") else "1000"))
AUDIO_CACHE = BoundedAudioCache(maxsize=AUDIO_CACHE_SIZE, cache_dir=AUDIO_CACHE_DIR)
AUDIO_SYNTHESIS_SEMAPHORE = asyncio.Semaphore(2)


DAILY_VERSE_PROTESTANT = {
    "ref_en": "John 3:16",
    "ref_ta": "யோவான் 3:16",
    "text_en": (
        "For God so loved the world, that he gave his only begotten Son, "
        "that whosoever believeth in him should not perish, but have everlasting life."
    ),
    "text_ta": (
        "தேவன், தம்முடைய ஒரேபேறான குமாரனை விசுவாசிக்கிறவன் எவனோ அவன் கெட்டுப்போகாமல் "
        "நித்தியஜீவனை அடையும்படிக்கு, அவரைத் தந்தருளி, இவ்வளவாய் உலகத்தில் அன்புகூர்ந்தார்."
    ),
    "link": "/read/43/1?mode=bilingual&canon=protestant",
}

DAILY_VERSE_CATHOLIC = {
    "ref_en": "John 3:16",
    "ref_ta": "யோவான் 3:16",
    "text_en": (
        "For God so loved the world, as to give his only begotten Son; "
        "that whosoever believeth in him, may not perish, but may have life everlasting."
    ),
    "text_ta": (
        "தேவன், தம்முடைய ஒரேபேறான குமாரனை விசுவாசிக்கிறவன் எவனோ அவன் கெட்டுப்போகாமல் "
        "நித்தியஜீவனை பெறும்படிக்கு, அவரைக் கொடுத்து, இவ்வளவாய் உலகத்தில் அன்பு செலுத்தினார்."
    ),
    "link": "/read/43/1?mode=bilingual&canon=catholic",
}

def get_daily_verse(canon: str = "protestant"):
    if canon and str(canon).lower() == "catholic":
        return DAILY_VERSE_CATHOLIC
    return DAILY_VERSE_PROTESTANT

DAILY_VERSE = DAILY_VERSE_PROTESTANT


# ==========================================
# 1. Google Site Verification Route
# ==========================================

@app.get("/google032292dfbea249aa.html", response_class=PlainTextResponse)
async def google_site_verification():
    """Serves the Google Search Console / OAuth domain verification token."""
    return "google-site-verification: google032292dfbea249aa.html"


@app.get("/googlelhNgNv8UtvvFhU68w6Dc63w4DETZXfgsTt_VaYW5AFA.html", response_class=PlainTextResponse)
async def google_site_verification_html():
    return "google-site-verification: googlelhNgNv8UtvvFhU68w6Dc63w4DETZXfgsTt_VaYW5AFA.html"


@app.get("/google-site-verification=lhNgNv8UtvvFhU68w6Dc63w4DETZXfgsTt_VaYW5AFA", response_class=PlainTextResponse)
async def google_site_verification_token():
    return "google-site-verification=lhNgNv8UtvvFhU68w6Dc63w4DETZXfgsTt_VaYW5AFA"


# ==========================================
# 2. PWA Service Worker Route
# ==========================================

@app.get("/sw.js")
async def service_worker():
    """Serves the Service Worker at root scope so it can cache all application paths."""
    return FileResponse("static/sw.js", media_type="application/javascript")


# ==========================================
# 3. Audio Streaming Engine (Microsoft Neural Edge-TTS + gTTS Fallback)
# ==========================================

VOICE_CONFIG = {
    "ta": {
        "default": "ta-LK-KumarNeural",
        "male": "ta-LK-KumarNeural",
        "kumar": "ta-LK-KumarNeural",
        "bass": "ta-LK-KumarNeural",
        "base": "ta-LK-KumarNeural",
        "deep": "ta-LK-KumarNeural",
        "deep_bass": "ta-LK-KumarNeural",
        "heavy_bass": "ta-LK-KumarNeural",
        "high_bass": "ta-LK-KumarNeural",
        "valluvar": "ta-IN-ValluvarNeural",
        "anbu": "ta-SG-AnbuNeural",
        "surya": "ta-MY-SuryaNeural",
        "female": "ta-IN-PallaviNeural",
        "pallavi": "ta-IN-PallaviNeural",
        "venba": "ta-SG-VenbaNeural",
        "kani": "ta-MY-KaniNeural",
    },
    "en": {
        "default": "en-US-ChristopherNeural",
        "male": "en-US-ChristopherNeural",
        "christopher": "en-US-ChristopherNeural",
        "bass": "en-US-ChristopherNeural",
        "base": "en-US-ChristopherNeural",
        "deep": "en-US-ChristopherNeural",
        "deep_bass": "en-US-ChristopherNeural",
        "heavy_bass": "en-US-ChristopherNeural",
        "high_bass": "en-US-ChristopherNeural",
        "brian": "en-US-BrianNeural",
        "guy": "en-US-GuyNeural",
        "female": "en-US-JennyNeural",
        "jenny": "en-US-JennyNeural",
        "neerja": "en-IN-NeerjaNeural",
    },
}

MALE_VOICE_FALLBACKS = {
    "ta": ["ta-LK-KumarNeural", "ta-IN-ValluvarNeural", "ta-SG-AnbuNeural", "ta-MY-SuryaNeural"],
    "en": ["en-US-ChristopherNeural", "en-US-BrianNeural", "en-US-GuyNeural"],
}

FEMALE_VOICE_FALLBACKS = {
    "ta": ["ta-IN-PallaviNeural", "ta-SG-VenbaNeural", "ta-MY-KaniNeural", "ta-LK-SaranyaNeural"],
    "en": ["en-US-JennyNeural", "en-IN-NeerjaNeural", "en-US-AriaNeural"],
}


def normalize_speech_rate(raw_rate: str) -> str:
    """Normalizes playback rates for scripture reading into Edge-TTS rate string."""
    if not raw_rate:
        return "-4%"
    rate_str = str(raw_rate).strip()
    if rate_str.endswith("%"):
        return rate_str
    try:
        val = float(rate_str)
        # Slower by 4% relative to 1.0 for solemn scripture meditation
        pct_diff = int(round((val - 1.0) * 100)) - 4
        return f"+{pct_diff}%" if pct_diff >= 0 else f"{pct_diff}%"
    except (ValueError, TypeError):
        return "-4%"


def normalize_speech_pitch(raw_pitch: str) -> str:
    r"""Normalizes pitch parameter into valid Edge-TTS pitch string (^[+-]\d+Hz$)."""
    if not raw_pitch:
        return "-8Hz"
    pitch_str = str(raw_pitch).strip().lower()
    preset_map = {
        "normal": "+0Hz",
        "default": "+0Hz",
        "standard": "+0Hz",
        "std": "+0Hz",
        "warm_bass": "-4Hz",
        "warm": "-4Hz",
        "low": "-5Hz",
        "low_bass": "-4Hz",
        "bass": "-8Hz",
        "base": "-8Hz",
        "deep": "-8Hz",
        "deep_bass": "-8Hz",
        "more_base": "-10Hz",
        "more_bass": "-10Hz",
        "extra_bass": "-12Hz",
        "heavy_bass": "-12Hz",
        "heavy": "-12Hz",
        "high_bass": "-12Hz",
        "high": "-12Hz",
    }
    if pitch_str in preset_map:
        return preset_map[pitch_str]

    match = re.match(r"^([+-]?\d+)\s*(?:hz)?$", pitch_str, re.IGNORECASE)
    if match:
        val = int(match.group(1))
        return f"{val:+d}Hz"
    return "-8Hz"


def resolve_voice_name(lang: str, voice_param: str = None) -> str:
    """Maps voice alias or parameter to valid neural voice name with strict language affinity."""
    lang_key = "ta" if lang == "ta" else "en"
    cfg = VOICE_CONFIG.get(lang_key, VOICE_CONFIG["ta"])
    if not voice_param:
        return cfg["default"]
    clean_v = str(voice_param).strip().lower()
    if clean_v in cfg:
        return cfg[clean_v]
    if "neural" in str(voice_param).lower():
        raw_v = str(voice_param).strip()
        # Ensure voice language prefix matches requested language
        if raw_v.lower().startswith(f"{lang_key}-"):
            return raw_v
        # Voice belongs to different language family, fallback to language default
        return cfg["default"]
    return cfg["default"]


def preprocess_scripture_text(text: str, lang: str = "ta") -> str:
    """Refines scripture text with natural breath pauses and pronunciation cleanups."""
    clean = text.strip()
    # Strip footnote markers
    clean = re.sub(r"[\*†‡]", "", clean)
    # Completely strip anything inside square brackets [] or curly braces {} (e.g. [1-2], [1], [notes], {annotations})
    clean = re.sub(r"\[[\s\S]*?\]", "", clean)
    clean = re.sub(r"\{[\s\S]*?\}", "", clean)
    clean = re.sub(r"[—–]", " - ", clean)
    # Clean up redundant whitespace and spaces before punctuation
    clean = re.sub(r"\s+", " ", clean).strip()
    clean = re.sub(r"\s+([.,;:!?])", r"\1", clean)
    if not clean:
        # Fallback to stripped raw text without bracket symbols if verse text was entirely enclosed in brackets
        clean = re.sub(r"[\[\]\{\}]", "", text).strip()

    if lang == "ta":
        # Expand common Tamil Bible book abbreviations
        abbrevs = {
            r"\bஆதி\.": "ஆதியாகமம்",
            r"\bயாத்\.": "யாத்திராகமம்",
            r"\bலேவி\.": "லேவியராகமம்",
            r"\bஎண்\.": "எண்ணாகமம்",
            r"\bஉபா\.": "உபாகமம்",
            r"\bயோசு\.": "யோசுவா",
            r"\bநியாயா\.": "நியாயாதிபதிகள்",
            r"\bசங்\.": "சங்கீதம்",
            r"\bநீதி\.": "நீதிமொழிகள்",
            r"\bஏசா\.": "ஏசாயா",
            r"\bமத்\.": "மத்தேயு",
            r"\bமாற்\.": "மாற்கு",
            r"\bலூக்\.": "லூக்கா",
            r"\bயோவா\.": "யோவான்",
            r"\bஅப்\.": "அப்போஸ்தலர் நடபடிகள்",
            r"\bரோம\.": "ரோமர்",
            r"\bவெளி\.": "வெளிப்படுத்தின விசேஷம்",
            r"\bதோபி\.": "தோபித்து",
            r"\bயூதி\.": "யூதித்து",
            r"\bசீரா\.": "சீராக்",
            r"\bபாரூ\.": "பாரூக்",
            r"\bமக்க\.": "மக்கபேயர்",
            r"\bதொ\.நூ\.": "தொடக்க நூல்",
            r"\bவி\.ப\.": "விடுதலைப் பயணம்",
            r"\bஇணை\.": "இணைச் சட்டம்",
            r"\bதி\.பா\.": "திருப்பாடல்கள்",
            r"\bதி\.பணி\.": "திருத்தூதர் பணிகள்",
            r"\bதி\.வெளி\.": "திருவெளிப்பாடு",
        }
        for pat, repl in abbrevs.items():
            clean = re.sub(pat, repl, clean)
        # Semicolons and colons create natural breathing pauses in Tamil
        clean = clean.replace(";", ", ").replace(":", ", ")
    return clean


@app.get("/api/audio/stream")
async def stream_audio(
    text: Optional[str] = Query(None),
    book_id: Optional[int] = Query(None),
    chapter: Optional[int] = Query(None),
    canon: Optional[str] = Query(None),
    lang: str = Query("ta"),
    voice: str = Query(None),
    rate: str = Query(None),
    pitch: str = Query(None),
):
    target_lang = "ta" if lang == "ta" else "en"

    # Support chapter lookup if text is omitted
    if not text:
        if book_id and chapter:
            active_canon = canon or ("catholic" if book_id in CATHOLIC_BOOK_MAP else "protestant")
            verses = await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon)
            if not verses:
                raise HTTPException(status_code=404, detail="Chapter verses not found")
            text_field = "text_ta" if target_lang == "ta" else "text_en"
            text = " ".join([v.get(text_field, "") for v in verses if v.get(text_field)])
        else:
            raise HTTPException(status_code=400, detail="Either 'text' or ('book_id' and 'chapter') must be provided")

    clean_text = preprocess_scripture_text(text, target_lang)
    target_voice = resolve_voice_name(target_lang, voice)
    target_rate = normalize_speech_rate(rate)
    target_pitch = normalize_speech_pitch(pitch)

    # If user explicitly requested bass/base/deep/high_bass alias without specifying pitch, apply deep/heavy bass tone
    if voice and str(voice).strip().lower() in ["bass", "base", "deep", "deep_bass"] and not pitch:
        target_pitch = "-8Hz"
    elif voice and str(voice).strip().lower() in ["heavy_bass", "high_bass", "heavy", "high", "extra_bass"] and not pitch:
        target_pitch = "-12Hz"

    cache_key = hashlib.md5(f"{target_voice}:{target_rate}:{target_pitch}:{clean_text}".encode("utf-8")).hexdigest()

    if cache_key in AUDIO_CACHE:
        return Response(
            content=AUDIO_CACHE[cache_key],
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "public, max-age=604800, immutable",
                "X-TTS-Engine": "cache",
                "X-TTS-Voice": target_voice,
                "X-TTS-Pitch": target_pitch,
            },
        )

    # 1. Primary Engine: Microsoft Neural Edge-TTS (Natural Human Cadence)
    if HAS_EDGE_TTS:
        candidate_voices = [target_voice]
        if target_voice in MALE_VOICE_FALLBACKS.get(target_lang, []):
            for alt_v in MALE_VOICE_FALLBACKS[target_lang]:
                if alt_v not in candidate_voices:
                    candidate_voices.append(alt_v)
        elif target_voice in FEMALE_VOICE_FALLBACKS.get(target_lang, []):
            for alt_v in FEMALE_VOICE_FALLBACKS[target_lang]:
                if alt_v not in candidate_voices:
                    candidate_voices.append(alt_v)

        async with AUDIO_SYNTHESIS_SEMAPHORE:
            for v_name in candidate_voices:
                # Retry target voice up to 2 times for transient WebSocket resilience
                max_retries = 2 if v_name == target_voice else 1
                for attempt in range(max_retries):
                    try:
                        communicate = edge_tts.Communicate(
                            text=clean_text,
                            voice=v_name,
                            rate=target_rate,
                            pitch=target_pitch,
                        )
                        fp = io.BytesIO()
                        async for chunk in communicate.stream():
                            if chunk["type"] == "audio":
                                fp.write(chunk["data"])
                        audio_bytes = fp.getvalue()
                        if len(audio_bytes) > 0:
                            AUDIO_CACHE[cache_key] = audio_bytes
                            return Response(
                                content=audio_bytes,
                                media_type="audio/mpeg",
                                headers={
                                    "Cache-Control": "public, max-age=604800, immutable",
                                    "X-TTS-Engine": "edge-neural",
                                    "X-TTS-Voice": v_name,
                                    "X-TTS-Pitch": target_pitch,
                                },
                            )
                    except Exception as neural_err:
                        print(f"[Audio Stream] Edge-TTS error for voice {v_name} (attempt {attempt+1}/{max_retries}): {neural_err}")
                        if attempt < max_retries - 1:
                            await asyncio.sleep(0.25)

    # 2. Fallback Engine: gTTS (Emergency fallback only - NEVER poison AUDIO_CACHE)
    try:
        tts = gTTS(text=clean_text, lang=target_lang, slow=False)
        fp = io.BytesIO()
        tts.write_to_fp(fp)
        audio_bytes = fp.getvalue()

        # IMPORTANT: NEVER cache gTTS fallback into AUDIO_CACHE under the male/bass cache key!
        # Do not return immutable cache header so browser does not lock in female voice.
        return Response(
            content=audio_bytes,
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "X-TTS-Engine": "gtts-fallback",
                "X-TTS-Voice": "gtts-fallback",
                "X-TTS-Pitch": "none",
            },
        )
    except Exception as fallback_err:
        return JSONResponse(content={"error": str(fallback_err)}, status_code=500)


# ==========================================
# 4. Status & Health (Zero-DB Touch)
# ==========================================

@app.get("/api/health")
async def api_health(deep: bool = Query(False, description="Run database connectivity verification")):
    uptime_sec = int(time.time() - START_TIME)
    payload = {
        "status": "ok",
        "uptime_seconds": uptime_sec,
        "version": APP_VERSION,
        "app_name": APP_NAME,
    }
    if deep:
        db_health = await asyncio.to_thread(check_database_health)
        payload["databases"] = db_health
        all_ok = all(db_health.values())
        payload["status"] = "ok" if all_ok else "degraded"
        return JSONResponse(content=payload, status_code=200 if all_ok else 503)
    return JSONResponse(content=payload, status_code=200)


# In-memory update check cache (avoids GitHub API rate limiting)
_UPDATE_CACHE = {
    "checked_at": 0.0,
    "data": None,
}


@app.get("/api/app/check-update")
async def api_check_update(request: Request, force: bool = Query(False, description="Bypass cached release metadata")):
    """Checks GitHub Releases for new Holy Bible versions (Desktop and Web).
    Caches successful checks for 15 minutes to respect GitHub rate limits.
    """
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and (now - _UPDATE_CACHE["checked_at"] < 900):
        return JSONResponse(_UPDATE_CACHE["data"])

    repo = "Elroi-thecreator/bibleweb"
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "User-Agent": f"HolyBible-Desktop/{APP_VERSION}",
        "Accept": "application/vnd.github.v3+json",
    }

    try:
        import httpx
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                rel = resp.json()
                latest_tag = rel.get("tag_name", "").lstrip("v")

                def _parse_semver(v_str):
                    tokens = []
                    for t in v_str.split("."):
                        try:
                            tokens.append(int(t))
                        except ValueError:
                            tokens.append(0)
                    while len(tokens) < 4:
                        tokens.append(0)
                    return tuple(tokens[:4])

                is_desktop_server = bool(os.getenv("HOLY_BIBLE_DESKTOP") == "1" or getattr(sys, "frozen", False))
                client_param = request.query_params.get("client")
                is_desktop_client = is_desktop_server or (client_param == "desktop")

                has_update = is_desktop_client and (_parse_semver(latest_tag) > _parse_semver(APP_VERSION))
                download_url = None
                for asset in rel.get("assets", []):
                    if asset.get("name") == "HolyBible-Portable.exe":
                        download_url = asset.get("browser_download_url")
                        break
                if not download_url:
                    download_url = rel.get("html_url") or f"https://github.com/{repo}/releases/latest"

                result = {
                    "current_version": APP_VERSION,
                    "latest_version": latest_tag,
                    "has_update": has_update,
                    "release_name": rel.get("name") or f"Holy Bible v{latest_tag}",
                    "release_notes": rel.get("body", ""),
                    "published_at": rel.get("published_at"),
                    "html_url": rel.get("html_url") or f"https://github.com/{repo}/releases/latest",
                    "download_url": download_url,
                    "winget_package_id": "ElroiTheCreator.HolyBible",
                    "winget_command": "winget upgrade ElroiTheCreator.HolyBible",
                    "status": "success",
                }
                _UPDATE_CACHE["checked_at"] = now
                _UPDATE_CACHE["data"] = result
                return JSONResponse(result)
            elif resp.status_code == 404:
                return JSONResponse({
                    "current_version": APP_VERSION,
                    "latest_version": APP_VERSION,
                    "has_update": False,
                    "status": "up_to_date",
                    "winget_command": "winget upgrade ElroiTheCreator.HolyBible",
                })
            else:
                return JSONResponse({
                    "current_version": APP_VERSION,
                    "latest_version": APP_VERSION,
                    "has_update": False,
                    "status": f"rate_limited_or_upstream_{resp.status_code}",
                    "winget_command": "winget upgrade ElroiTheCreator.HolyBible",
                })
    except Exception as exc:
        return JSONResponse({
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
            "has_update": False,
            "status": "offline",
            "winget_command": "winget upgrade ElroiTheCreator.HolyBible",
        })


# ==========================================
# 4a. WinGet In-App Upgrade & Exit Trigger
# ==========================================

@app.post("/api/app/winget-upgrade")
async def api_winget_upgrade(request: Request):
    """Spawns an independent detached WinGet upgrade process and closes the desktop application.
    Enforces loopback-only execution (127.0.0.1 / localhost) to guarantee complete security.
    """
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="WinGet upgrade is restricted to local desktop clients only.")

    is_windows = sys.platform == "win32"
    if is_windows:
        import tempfile
        import subprocess

        current_exe = sys.executable if getattr(sys, "frozen", False) else ""
        safe_exe = current_exe.replace("/", "\\") if current_exe else ""

        bat_content = f"""@echo off
title Holy Bible - WinGet Upgrade
color 0b
cls
echo =========================================================
echo    Holy Bible (வேதம்) - Automatic WinGet Upgrade
echo =========================================================
echo.
echo [1/3] Waiting for Holy Bible to close and release file locks...
timeout /t 2 /nobreak >nul
echo.
echo [2/3] Executing: winget upgrade ElroiTheCreator.HolyBible
echo.
winget upgrade ElroiTheCreator.HolyBible --accept-source-agreements --accept-package-agreements
set WINGET_STATUS=%ERRORLEVEL%
echo.
if %WINGET_STATUS% EQU 0 (
    echo =========================================================
    echo [3/3] Upgrade complete! Relaunching Holy Bible...
    echo =========================================================
    timeout /t 2 /nobreak >nul
) else (
    echo =========================================================
    echo [NOTE] WinGet finished with exit code %WINGET_STATUS%.
    echo If update failed or is already current, check details above.
    echo =========================================================
    echo Press any key to relaunch Holy Bible...
    pause >nul
)

echo Launching Holy Bible...
set LAUNCHED=0
if exist "%LOCALAPPDATA%\\Microsoft\\WinGet\\Links\\holybible.exe" (
    start "" "%LOCALAPPDATA%\\Microsoft\\WinGet\\Links\\holybible.exe"
    set LAUNCHED=1
)
if "%LAUNCHED%"=="0" if exist "%LOCALAPPDATA%\\Microsoft\\WindowsApps\\holybible.exe" (
    start "" "%LOCALAPPDATA%\\Microsoft\\WindowsApps\\holybible.exe"
    set LAUNCHED=1
)
if "%LAUNCHED%"=="0" if exist "%ProgramFiles%\\WinGet\\Links\\holybible.exe" (
    start "" "%ProgramFiles%\\WinGet\\Links\\holybible.exe"
    set LAUNCHED=1
)
"""
        if safe_exe:
            bat_content += f"""if "%LAUNCHED%"=="0" if exist "{safe_exe}" (
    start "" "{safe_exe}"
    set LAUNCHED=1
)
"""
        bat_content += """if "%LAUNCHED%"=="0" (
    start "" "holybible" 2>nul
    set LAUNCHED=1
)
timeout /t 1 /nobreak >nul
exit
"""
        bat_path = os.path.join(tempfile.gettempdir(), "holybible_winget_upgrade.bat")
        with open(bat_path, "w", encoding="utf-8") as f:
            f.write(bat_content)

        # Launch detached visible command prompt window running the updater batch script
        try:
            os.startfile(bat_path)
        except Exception:
            creationflags = 0
            if hasattr(subprocess, "CREATE_NEW_CONSOLE"):
                creationflags |= subprocess.CREATE_NEW_CONSOLE
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "Holy Bible Updater", bat_path],
                shell=True,
                creationflags=creationflags,
                close_fds=True,
            )

        loop = asyncio.get_running_loop()
        loop.call_later(0.6, lambda: os._exit(0))
        return JSONResponse({
            "status": "upgrading",
            "message": "WinGet upgrade started. Closing application...",
            "platform": "windows"
        })
    else:
        return JSONResponse({
            "status": "simulated",
            "message": "WinGet upgrade is designed for Windows desktop. Simulated upgrade triggered.",
            "platform": sys.platform
        })


# ==========================================
# 4b. Installed WebApp Offline Package Endpoints
# ==========================================

@app.get("/api/offline/info")
async def api_offline_info():
    """Returns database sizes, version, and canon structures for installed offline webapps."""
    bible_size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    songs_size = os.path.getsize(SONGS_DB_PATH) if os.path.exists(SONGS_DB_PATH) else 0
    return JSONResponse({
        "status": "ready",
        "version": APP_VERSION,
        "app_name": APP_NAME,
        "bible_db_size": bible_size,
        "songs_db_size": songs_size,
        "total_bytes": bible_size + songs_size,
        "has_thiruviviliam": os.path.exists(THIRUVIVILIAM_DB_PATH),
        "protestant_books": [
            {"id": b[0], "name_en": b[1], "name_ta": b[2], "total_chapters": b[3]}
            for b in (BIBLE_BOOKS + DEUTEROCANONICAL_BOOKS)
        ],
        "catholic_books": [
            {"id": b[0], "name_en": b[1], "name_ta": b[2], "total_chapters": b[3]}
            for b in CATHOLIC_BOOKS
        ]
    })


@app.api_route("/api/offline/bible-db", methods=["GET", "HEAD"])
async def api_offline_bible_db():
    """Streams bible.sqlite.db for installed PWA local storage."""
    if not os.path.exists(DB_PATH):
        raise HTTPException(status_code=404, detail="Scripture database not found")
    return FileResponse(
        path=DB_PATH,
        filename="bible.sqlite.db",
        media_type="application/vnd.sqlite3",
        headers={
            "Cache-Control": "public, max-age=604800, immutable",
            "Accept-Ranges": "bytes",
        }
    )


@app.api_route("/api/offline/songs-db", methods=["GET", "HEAD"])
async def api_offline_songs_db():
    """Streams songs.sqlite.db for installed PWA local storage."""
    if not os.path.exists(SONGS_DB_PATH):
        raise HTTPException(status_code=404, detail="Songs database not found")
    return FileResponse(
        path=SONGS_DB_PATH,
        filename="songs.sqlite.db",
        media_type="application/vnd.sqlite3",
        headers={
            "Cache-Control": "public, max-age=604800, immutable",
            "Accept-Ranges": "bytes",
        }
    )


@app.get("/api/system/process-registry")
async def api_process_registry():
    """Returns real-time Windows process registry, OS handles, event loop type, and memory metrics."""
    loop = asyncio.get_running_loop()
    loop_class = loop.__class__.__name__

    try:
        import psutil
        curr_proc = psutil.Process()

        # Query current process and any sibling worker processes under the supervisor
        workers_info = []
        try:
            parent = curr_proc.parent()
            candidates = parent.children(recursive=False) if parent else [curr_proc]
        except Exception:
            candidates = [curr_proc]

        total_handles = 0
        total_rss_bytes = 0

        for p in candidates:
            try:
                with p.oneshot():
                    p_mem = p.memory_info()
                    p_handles = p.num_handles() if hasattr(p, "num_handles") else 0
                    p_threads = p.num_threads()
                    p_cpu = p.cpu_percent(interval=None)

                    total_handles += p_handles
                    total_rss_bytes += p_mem.rss

                    workers_info.append({
                        "pid": p.pid,
                        "is_current": (p.pid == curr_proc.pid),
                        "handles": p_handles,
                        "threads": p_threads,
                        "cpu_percent": p_cpu,
                        "rss_mb": round(p_mem.rss / (1024 * 1024), 2),
                        "vms_mb": round(p_mem.vms / (1024 * 1024), 2),
                    })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        payload = {
            "status": "ok",
            "platform": sys.platform,
            "event_loop": loop_class,
            "is_iocp_proactor": (loop_class == "ProactorEventLoop"),
            "worker_count": len(workers_info),
            "total_handles": total_handles,
            "total_rss_mb": round(total_rss_bytes / (1024 * 1024), 2),
            "page_cache": HTML_PAGE_CACHE.stats(),
            "workers": workers_info,
            "timestamp": time.time(),
        }
    except Exception as e:
        payload = {
            "status": "degraded",
            "platform": sys.platform,
            "event_loop": loop_class,
            "error": str(e),
            "timestamp": time.time(),
        }
    return JSONResponse(content=payload, status_code=200)


@app.get("/status", response_class=HTMLResponse)
async def status_page():
    uptime_sec = int(time.time() - START_TIME)
    hours, remainder = divmod(uptime_sec, 3600)
    minutes, seconds = divmod(remainder, 60)
    uptime_str = f"{hours}h {minutes}m {seconds}s"

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>System Status</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, monospace;
            background: #0f172a;
            color: #e2e8f0;
            display: flex;
            align-items: center;
            justify-content: center;
            height: 100vh;
            margin: 0;
        }}
        .card {{
            background: #1e293b;
            border: 1px solid #334155;
            border-radius: 10px;
            padding: 24px;
            width: 320px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.3);
        }}
        .header {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 16px;
            padding-bottom: 10px;
            border-bottom: 1px solid #334155;
        }}
        .pulse {{
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: #22c55e;
            display: inline-block;
            margin-right: 6px;
        }}
        .badge {{
            font-size: 11px;
            font-weight: bold;
            color: #22c55e;
            background: rgba(34, 197, 94, 0.15);
            padding: 2px 8px;
            border-radius: 99px;
        }}
        .row {{
            display: flex;
            justify-content: space-between;
            font-size: 13px;
            padding: 6px 0;
        }}
        .label {{ color: #94a3b8; }}
        .val {{ font-weight: 600; font-family: monospace; }}
        .actions {{
            margin-top: 16px;
            display: flex;
            gap: 8px;
        }}
        .btn {{
            flex: 1;
            text-align: center;
            padding: 6px 0;
            font-size: 12px;
            color: #38bdf8;
            background: #0f172a;
            border: 1px solid #334155;
            border-radius: 6px;
            text-decoration: none;
        }}
        .btn:hover {{ background: #1e293b; border-color: #38bdf8; }}
    </style>
</head>
<body>
    <div class="card">
        <div class="header">
            <span style="font-weight: bold; font-size: 14px;"><span class="pulse"></span>Service Active</span>
            <span class="badge">ONLINE</span>
        </div>
        <div class="row">
            <span class="label">Uptime</span>
            <span class="val">{uptime_str}</span>
        </div>
        <div class="row">
            <span class="label">Audio Engine</span>
            <span class="val" style="color: #22c55e;">gTTS Streaming</span>
        </div>
        <div class="row">
            <span class="label">PWA / Offline</span>
            <span class="val" style="color: #38bdf8;">Service Worker Active</span>
        </div>
        <div class="row">
            <span class="label">Host</span>
            <span class="val">Render / Web</span>
        </div>
        <div class="actions">
            <a href="/api/health" class="btn" target="_blank">JSON</a>
            <a href="/" class="btn">Open Bible →</a>
        </div>
    </div>
</body>
</html>"""
    return HTMLResponse(content=html_content)


# ==========================================
# 5. Canon Helpers & Main Bible Pages
# ==========================================

def resolve_canon(request: Request, canon: str = None, book_id: int = None) -> str:
    """Resolves active canon ('protestant' or 'catholic') from query, current book, or cookie."""
    if canon and isinstance(canon, str) and canon.lower() in ("catholic", "protestant"):
        return canon.lower()
    if book_id is not None and isinstance(book_id, int) and book_id >= 67:
        return "catholic"
    cookie_canon = request.cookies.get("bible_canon")
    if cookie_canon and isinstance(cookie_canon, str) and cookie_canon.lower() in ("catholic", "protestant"):
        return cookie_canon.lower()
    return "protestant"


def resolve_catholic_version(request: Request, catholic_version: str = None) -> str:
    """Resolves active Catholic Tamil version ('thiruviviliam' or 'irv') from query or cookie."""
    if catholic_version and isinstance(catholic_version, str) and catholic_version.lower() in ("thiruviviliam", "poc", "irv", "tam2017"):
        return "irv" if catholic_version.lower() in ("irv", "tam2017") else "thiruviviliam"
    cookie_ver = request.cookies.get("bible_catholic_version")
    if cookie_ver and isinstance(cookie_ver, str) and cookie_ver.lower() in ("thiruviviliam", "poc", "irv", "tam2017"):
        return "irv" if cookie_ver.lower() in ("irv", "tam2017") else "thiruviviliam"
    return "thiruviviliam"


def get_canon_context(canon: str = "protestant", catholic_version: str = "thiruviviliam"):
    """Returns standardized book lists and chapter counts for template contexts."""
    is_catholic = (canon and str(canon).lower() == "catholic")
    canon_name = "catholic" if is_catholic else "protestant"
    books = CATHOLIC_BOOKS if is_catholic else BIBLE_BOOKS
    ot_books = [b for b in books if b[0] <= 39]
    nt_books = [b for b in books if 40 <= b[0] <= 66]
    dc_books = [b for b in books if b[0] >= 67] if is_catholic else DEUTEROCANONICAL_BOOKS
    
    total_chapters = 1326 if is_catholic else 1189
    ot_chapters = 1066 if is_catholic else 929
    dc_chapters = 137
    nt_chapters = 260

    return {
        "canon": canon_name,
        "is_catholic": is_catholic,
        "catholic_version": catholic_version,
        "thiruviviliam_installed": is_thiruviviliam_installed(),
        "books": books,
        "all_books": CATHOLIC_BOOKS,
        "ot_books": ot_books,
        "nt_books": nt_books,
        "deuterocanon_books": dc_books,
        "total_chapters": total_chapters,
        "ot_chapters": ot_chapters,
        "dc_chapters": dc_chapters,
        "nt_chapters": nt_chapters,
    }


@app.get("/", response_class=HTMLResponse)
async def landing_page(request: Request, canon: str = Query(None), catholic_version: str = Query(None)):
    active_canon = resolve_canon(request, canon)
    active_catholic_ver = resolve_catholic_version(request, catholic_version)
    is_desktop_mode = "desktop" if bool(os.getenv("HOLY_BIBLE_DESKTOP") == "1" or getattr(sys, "frozen", False)) else "web"
    cache_key = f"landing:{active_canon}:{active_catholic_ver}:{is_desktop_mode}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"Cache-Control": "public, max-age=3600, stale-while-revalidate=86400"}
    )
    if cached_resp is not None:
        return cached_resp

    canon_ctx = get_canon_context(active_canon, active_catholic_ver)
    resp = templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            **canon_ctx,
            "daily_verse": get_daily_verse(active_canon),
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/read/{book_id}/{chapter}", response_class=HTMLResponse)
async def reader(
    request: Request,
    book_id: int,
    chapter: int,
    mode: str = Query("bilingual"),
    canon: str = Query(None),
    catholic_version: str = Query(None),
):
    active_canon = resolve_canon(request, canon, book_id)
    active_catholic_ver = resolve_catholic_version(request, catholic_version)
    if book_id not in BOOK_MAP and book_id not in CATHOLIC_BOOK_MAP:
        book_id = 1
    current_book = get_book_info(book_id, canon=active_canon)
    if chapter < 1 or chapter > current_book["total_chapters"]:
        chapter = 1

    # Deterministic ETag: scripture text is immutable per version
    etag = f'"{book_id}-{chapter}-{active_canon}-{active_catholic_ver}-{mode}-v2"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
        )

    # In-Memory Pre-Rendered & Pre-Compressed Cache lookup (0 CPU Brotli overhead)
    cache_key = f"read:{book_id}:{chapter}:{active_canon}:{active_catholic_ver}:{mode}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"ETag": etag, "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
    )
    if cached_resp is not None:
        return cached_resp

    try:
        verses = (await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon, True, active_catholic_ver)) or []
    except Exception as e:
        print(f"Error fetching verses: {e}")
        verses = []

    prev_ch = chapter - 1 if chapter > 1 else None
    next_ch = chapter + 1 if chapter < current_book["total_chapters"] else None
    canon_ctx = get_canon_context(active_canon, active_catholic_ver)

    try:
        from ask_bible_ai.config import config as ai_config
        study_ai_enabled = bool(ai_config.enabled and ai_config.study_ai_enabled)
    except Exception:
        study_ai_enabled = True

    resp = templates.TemplateResponse(
        request=request,
        name="reader.html",
        context={
            **canon_ctx,
            "book": current_book,
            "chapter": chapter,
            "verses": verses,
            "mode": mode,
            "prev_ch": prev_ch,
            "next_ch": next_ch,
            "study_ai_enabled": study_ai_enabled,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/present/{book_id}/{chapter}", response_class=HTMLResponse)
async def presenter_mode(
    request: Request,
    book_id: int,
    chapter: int,
    canon: str = Query(None),
    catholic_version: str = Query(None),
):
    """Church / TV / Projector presentation mode with extra-large bilingual slides."""
    active_canon = resolve_canon(request, canon, book_id)
    active_catholic_ver = resolve_catholic_version(request, catholic_version)
    if book_id not in BOOK_MAP and book_id not in CATHOLIC_BOOK_MAP:
        book_id = 1
    current_book = get_book_info(book_id, canon=active_canon)
    if chapter < 1 or chapter > current_book["total_chapters"]:
        chapter = 1

    cache_key = f"present:{book_id}:{chapter}:{active_canon}:{active_catholic_ver}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
    )
    if cached_resp is not None:
        return cached_resp

    verses = await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon, True, active_catholic_ver)
    canon_ctx = get_canon_context(active_canon, active_catholic_ver)

    resp = templates.TemplateResponse(
        request=request,
        name="presenter.html",
        context={
            **canon_ctx,
            "book": current_book,
            "chapter": chapter,
            "verses": verses,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/plans", response_class=HTMLResponse)
async def plans_page(request: Request, canon: str = Query(None)):
    """Daily habit reading tracks with day-by-day progress checkoffs."""
    active_canon = resolve_canon(request, canon)
    cache_key = f"plans:{active_canon}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
    )
    if cached_resp is not None:
        return cached_resp

    canon_ctx = get_canon_context(active_canon)
    resp = templates.TemplateResponse(
        request=request,
        name="plans.html",
        context={
            **canon_ctx,
            "plans": READING_PLANS,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/progress", response_class=HTMLResponse)
async def progress_page(request: Request, canon: str = Query(None)):
    active_canon = resolve_canon(request, canon)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="progress.html",
        context=canon_ctx,
    )


@app.get("/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    q: str = Query("", description="Search query"),
    canon: str = Query(None),
    catholic_version: str = Query(None),
):
    active_canon = resolve_canon(request, canon)
    active_catholic_ver = resolve_catholic_version(request, catholic_version)
    clean_q = q.strip() if q else ""
    cache_key = f"search:{active_canon}:{active_catholic_ver}:{clean_q}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"Cache-Control": "public, max-age=3600, stale-while-revalidate=86400"}
    )
    if cached_resp is not None:
        return cached_resp

    canon_ctx = get_canon_context(active_canon, active_catholic_ver)
    results = (await asyncio.to_thread(search_verses, clean_q, active_canon, 60, active_catholic_ver)) if clean_q else []
    # If Protestant mode, filter out Deuterocanonical results (IDs > 66)
    if not canon_ctx["is_catholic"]:
        results = [r for r in results if r["book_id"] <= 66]

    resp = templates.TemplateResponse(
        request=request,
        name="search.html",
        context={
            **canon_ctx,
            "query": clean_q,
            "results": results,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/bookmarks", response_class=HTMLResponse)
async def bookmarks_page(request: Request, canon: str = Query(None)):
    active_canon = resolve_canon(request, canon)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="bookmarks.html",
        context=canon_ctx,
    )


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page(request: Request, canon: str = Query(None)):
    """Serves the product Privacy Policy and Scripture Corpus Attribution Notices."""
    active_canon = resolve_canon(request, canon)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="privacy.html",
        context=canon_ctx,
    )


@app.get("/quiz", response_class=HTMLResponse)
async def quiz_page(request: Request, canon: str = Query(None)):
    """Interactive Bible Quiz / Trivia game page."""
    active_canon = resolve_canon(request, canon)
    canon_ctx = get_canon_context(active_canon)
    try:
        from ask_bible_ai.config import config as ai_config
        quiz_ai_enabled = bool(ai_config.enabled and ai_config.quiz_ai_enabled)
        quiz_ai_default_count = ai_config.quiz_ai_default_count
        quiz_ai_difficulty = ai_config.quiz_ai_difficulty
    except Exception:
        quiz_ai_enabled = True
        quiz_ai_default_count = 5
        quiz_ai_difficulty = "medium"

    return templates.TemplateResponse(
        request=request,
        name="quiz.html",
        context={
            **canon_ctx,
            "categories": QUIZ_CATEGORIES,
            "total_questions": len(QUIZ_QUESTIONS),
            "quiz_ai_enabled": quiz_ai_enabled,
            "quiz_ai_default_count": quiz_ai_default_count,
            "quiz_ai_difficulty": quiz_ai_difficulty,
        },
    )


@app.get("/api/quiz/questions")
async def get_quiz_questions(
    category: str = Query("all"),
    difficulty: str = Query("all"),
    limit: int = Query(10, ge=1, le=50),
    randomize: bool = Query(True),
):
    """Returns filtered and optionally shuffled quiz questions."""
    filtered = QUIZ_QUESTIONS
    if category != "all":
        filtered = [q for q in filtered if q.get("category") == category]
    if difficulty != "all":
        filtered = [q for q in filtered if q.get("difficulty") == difficulty]

    results = list(filtered)
    if randomize:
        random.shuffle(results)

    return JSONResponse(
        content={
            "category": category,
            "difficulty": difficulty,
            "total_available": len(filtered),
            "questions": results[:limit],
        }
    )


@app.post("/api/quiz/generate-ai")
async def api_generate_quiz_ai(request: Request):
    """Generates dynamic topic-driven bilingual Bible quiz questions via Ask Bible AI."""
    from ask_bible_ai.config import config as ai_config
    if not (ai_config.enabled and ai_config.quiz_ai_enabled):
        raise HTTPException(status_code=503, detail="AI in Scripture Quiz is currently disabled in Settings.")

    try:
        body = await request.json()
    except Exception:
        body = {}

    topic = str(body.get("topic") or "Parables of Jesus").strip()
    count = int(body.get("count") or ai_config.quiz_ai_default_count)
    difficulty = str(body.get("difficulty") or ai_config.quiz_ai_difficulty).strip().lower()
    language = str(body.get("language") or "bilingual").strip().lower()

    from app.quiz_ai import generate_quiz_questions_ai
    questions = await generate_quiz_questions_ai(
        topic=topic,
        count=count,
        difficulty=difficulty,
        language=language,
    )

    return JSONResponse(
        content={
            "status": "ok",
            "topic": topic,
            "count": len(questions),
            "difficulty": difficulty,
            "questions": questions,
        }
    )


@app.post("/api/quiz/explain-ai")
async def api_explain_quiz_ai(request: Request):
    """Provides deep theological and spiritual tutor reflections on answered quiz questions."""
    from ask_bible_ai.config import config as ai_config
    if not ai_config.enabled:
        raise HTTPException(status_code=503, detail="Ask Bible AI service is currently disabled.")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request body")

    question_en = str(body.get("question_en") or "").strip()
    question_ta = str(body.get("question_ta") or "").strip()
    options_en = body.get("options_en") or []
    options_ta = body.get("options_ta") or []
    chosen_index = int(body.get("chosen_index", -1))
    correct_index = int(body.get("correct_index", 0))
    reference = str(body.get("reference") or "").strip()
    base_explanation_en = str(body.get("explanation_en") or "").strip()
    base_explanation_ta = str(body.get("explanation_ta") or "").strip()

    from app.quiz_ai import explain_quiz_question_ai
    result = await explain_quiz_question_ai(
        question_en=question_en,
        question_ta=question_ta,
        options_en=options_en,
        options_ta=options_ta,
        chosen_index=chosen_index,
        correct_index=correct_index,
        reference=reference,
        base_explanation_en=base_explanation_en,
        base_explanation_ta=base_explanation_ta,
    )

    return JSONResponse(content=result)


# =====================================================================
# AI Scripture Study: Chapter Overviews & Verse Exegesis APIs
# =====================================================================

@app.get("/api/study/chapter-overview")
async def api_chapter_overview(
    request: Request,
    book_id: int = Query(..., ge=1, le=100),
    chapter: int = Query(..., ge=1, le=150),
    canon: Optional[str] = Query(None),
):
    """Retrieves AI-grounded chapter overview, historical context, and thematic outline."""
    from ask_bible_ai.config import config as ai_config
    if not (ai_config.enabled and ai_config.study_ai_enabled):
        raise HTTPException(status_code=503, detail="AI Scripture Study is currently disabled in Settings.")

    active_canon = resolve_canon(request, canon, book_id)
    book_info = get_book_info(book_id, canon=active_canon)
    try:
        verses = (await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon)) or []
    except Exception:
        verses = []

    from app.study_ai import get_chapter_overview_ai
    overview = await get_chapter_overview_ai(
        book_id=book_id,
        book_name_en=book_info["name_en"],
        book_name_ta=book_info["name_ta"],
        chapter=chapter,
        verses=verses,
    )
    return JSONResponse(content=overview)


@app.post("/api/study/verse-exegesis")
async def api_verse_exegesis(request: Request):
    """Generates theological verse-by-verse exegesis, linguistic root analysis, and cross-references."""
    from ask_bible_ai.config import config as ai_config
    if not (ai_config.enabled and ai_config.study_ai_enabled):
        raise HTTPException(status_code=503, detail="AI Scripture Study is currently disabled in Settings.")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request body")

    book_id = int(body.get("book_id", 1))
    chapter = int(body.get("chapter", 1))
    verse = int(body.get("verse", 1))
    canon = body.get("canon")

    active_canon = resolve_canon(request, canon, book_id)
    book_info = get_book_info(book_id, canon=active_canon)

    text_en = str(body.get("text_en") or body.get("verse_text_en") or "")
    text_ta = str(body.get("text_ta") or body.get("verse_text_ta") or "")

    if not text_en or not text_ta:
        try:
            verses = (await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon)) or []
            for v in verses:
                if v.get("verse") == verse:
                    text_en = text_en or v.get("text_en", "")
                    text_ta = text_ta or v.get("text_ta", "")
                    break
        except Exception:
            pass

    from app.study_ai import get_verse_exegesis_ai
    exegesis = await get_verse_exegesis_ai(
        book_id=book_id,
        book_name_en=book_info["name_en"],
        book_name_ta=book_info["name_ta"],
        chapter=chapter,
        verse=verse,
        text_en=text_en,
        text_ta=text_ta,
    )
    return JSONResponse(content=exegesis)


# ==========================================
# Catholic Tamil Translation Configuration APIs
# ==========================================

@app.get("/api/settings/catholic-status")
async def get_catholic_status(request: Request):
    """Returns availability and active status of Catholic Tamil translations."""
    return {
        "thiruviviliam_installed": is_thiruviviliam_installed(),
        "active_version": resolve_catholic_version(request),
    }


@app.post("/api/settings/enable-thiruviviliam")
async def enable_thiruviviliam_endpoint(request: Request):
    """Triggers on-demand local download and ingestion of Thiruviviliam (73-book Catholic POC)."""
    try:
        from scripts.ingest_thiruviviliam import ingest_thiruviviliam
        result = await asyncio.to_thread(ingest_thiruviviliam)
        # Clear in-memory caches and refresh connections
        try:
            from app.db import _fetch_chapter_verses_cached, _search_verses_cached, close_thread_connections
            _fetch_chapter_verses_cached.cache_clear()
            _search_verses_cached.cache_clear()
            close_thread_connections()
        except Exception:
            pass
        HTML_PAGE_CACHE.clear()
        resp = JSONResponse(content={"status": "success", "result": result, "message": "Thiruviviliam successfully enabled!"})
        resp.set_cookie(key="bible_catholic_version", value="thiruviviliam", max_age=31536000, samesite="lax")
        return resp
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.post("/api/settings/catholic-version")
async def set_catholic_version_endpoint(request: Request):
    """Sets active Catholic Tamil translation ('thiruviviliam' or 'irv')."""
    try:
        data = await request.json()
        version = (data.get("version") or "thiruviviliam").lower()
    except Exception:
        version = "thiruviviliam"
    if version not in ("thiruviviliam", "irv"):
        version = "thiruviviliam"
    # Clear in-memory caches
    try:
        from app.db import _fetch_chapter_verses_cached, _search_verses_cached
        _fetch_chapter_verses_cached.cache_clear()
        _search_verses_cached.cache_clear()
    except Exception:
        pass
    HTML_PAGE_CACHE.clear()
    resp = JSONResponse(content={"status": "success", "active_version": version})
    resp.set_cookie(key="bible_catholic_version", value=version, max_age=31536000, samesite="lax")
    return resp


# ==========================================
# Christian Song Lyrics & Jebathota Jeyageethangal
# ==========================================

@app.get("/songs", response_class=HTMLResponse)
async def songs_directory_page(
    request: Request,
    book: str = Query("jebathota"),
    vol: int = Query(None),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    canon: str = Query(None)
):
    """Song lyrics directory with volume tabs and search."""
    active_canon = resolve_canon(request, canon)
    clean_q = q.strip() if q else ""
    cache_key = f"songs:{book}:{vol}:{clean_q}:{page}:{active_canon}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"Cache-Control": "public, max-age=3600, stale-while-revalidate=86400"}
    )
    if cached_resp is not None:
        return cached_resp

    canon_ctx = get_canon_context(active_canon)
    
    songbooks = await asyncio.to_thread(get_song_books)
    volumes = await asyncio.to_thread(get_song_volumes, book)
    page_size = 40
    offset = (page - 1) * page_size
    
    songs_data = await asyncio.to_thread(
        get_songs_list,
        book,
        vol,
        clean_q,
        page_size,
        offset
    )
    total_count = songs_data["total_count"]
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    
    resp = templates.TemplateResponse(
        request=request,
        name="songs.html",
        context={
            **canon_ctx,
            "songbooks": songbooks,
            "volumes": volumes,
            "active_book": book,
            "active_vol": vol,
            "query": clean_q,
            "songs": songs_data["songs"],
            "total_count": total_count,
            "page": page,
            "total_pages": total_pages,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/songs/{song_id}", response_class=HTMLResponse)
async def song_detail_page(
    request: Request,
    song_id: int,
    mode: str = Query("bilingual"),
    canon: str = Query(None)
):
    """Dedicated song reader view with bilingual stanzas and YouTube player."""
    active_canon = resolve_canon(request, canon)
    canon_ctx = get_canon_context(active_canon)

    # Deterministic ETag for hymnody
    etag = f'"song-{song_id}-v1"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
        )

    cache_key = f"song_detail:{song_id}:{mode}:{active_canon}"
    cached_resp = HTML_PAGE_CACHE.get_response(
        cache_key,
        request,
        headers={"ETag": etag, "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"}
    )
    if cached_resp is not None:
        return cached_resp

    song = await asyncio.to_thread(get_song_by_id, song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
        
    volume_songs = []
    if song.get("volume") and song["volume"] > 0:
        vol_data = await asyncio.to_thread(
            get_songs_list,
            song.get("songbook_code") or "jebathota",
            song["volume"],
            "",
            100,
            0
        )
        volume_songs = vol_data.get("songs", [])

    resp = templates.TemplateResponse(
        request=request,
        name="song_detail.html",
        context={
            **canon_ctx,
            "song": song,
            "volume_songs": volume_songs,
            "mode": mode,
        },
    )
    if resp.body:
        HTML_PAGE_CACHE.set(cache_key, resp.body)
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    resp.headers["X-Page-Cache"] = "MISS"
    return resp


@app.get("/api/songs")
async def api_songs_search(
    q: str = Query(""),
    book: str = Query("jebathota"),
    vol: int = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    """Returns filtered songs for client-side search autocomplete."""
    clean_q = q.strip() if q else ""
    book_code = None if (not book or book == "all") else book
    res = await asyncio.to_thread(
        get_songs_list,
        book_code,
        vol,
        clean_q,
        limit,
        0
    )
    return JSONResponse(content=res)


@app.get("/book/{book_id}/chapter/{chapter}")
async def legacy_redirect(book_id: int, chapter: int):
    target = f"{URL_PREFIX}/read/{book_id}/{chapter}?mode=bilingual" if URL_PREFIX else f"/read/{book_id}/{chapter}?mode=bilingual"
    return RedirectResponse(url=target)

# ==========================================
# 6. 100-Day Read-Along Plan Routes
# ==========================================


def _lookup_book_id(book_str: str):
    """Maps book name, ID, or slug to integer book_id in BOOK_MAP or CATHOLIC_BOOK_MAP."""
    if not book_str:
        return None
    try:
        val = int(book_str)
        if val in BOOK_MAP or val in CATHOLIC_BOOK_MAP:
            return val
    except (ValueError, TypeError):
        pass

    clean = str(book_str).strip().lower()
    for bid, binfo in CATHOLIC_BOOK_MAP.items():
        if (
            binfo.get("name_en", "").lower() == clean
            or binfo.get("name_ta", "").strip() == str(book_str).strip()
            or binfo.get("name_ta", "").strip().lower() == clean
        ):
            return bid

    for bid, binfo in BOOK_MAP.items():
        if (
            binfo.get("name_en", "").lower() == clean
            or binfo.get("name_ta", "").strip() == str(book_str).strip()
            or binfo.get("name_ta", "").strip().lower() == clean
            or binfo.get("abbrev", "").lower() == clean
            or binfo.get("slug", "").lower() == clean
        ):
            return bid
    return None


@app.get("/read-along/plan/{plan_type}")
async def redirect_plan_to_day(plan_type: str, day: int = 1):
    target = f"{URL_PREFIX}/read-along/plan/{plan_type}/day/{day}" if URL_PREFIX else f"/read-along/plan/{plan_type}/day/{day}"
    return RedirectResponse(url=target)


@app.get("/read-along/plan/{plan_type}/day/{day}", response_class=HTMLResponse)
async def read_along_plan_day(request: Request, plan_type: str, day: int):
    plan_files = {
        "whole-bible-100": ("plan_100_whole_bible.json", "Whole Bible in 100 Days"),
        "new-testament-100": ("plan_100_new_testament.json", "New Testament in 100 Days"),
        "deuterocanon-30": ("plan_30_deuterocanon.json", "Deuterocanon in 30 Days"),
        "deuterocanonical-30": ("plan_30_deuterocanon.json", "Deuterocanon in 30 Days"),
        "catholic-100": ("plan_100_catholic_bible.json", "Catholic Bible in 100 Days"),
        "catholic-bible-100": ("plan_100_catholic_bible.json", "Catholic Bible in 100 Days"),
    }

    if plan_type not in plan_files:
        raise HTTPException(status_code=404, detail="Plan not found")

    filename, default_title = plan_files[plan_type]
    file_path = PLANS_DIR / filename
    if not file_path.exists():
        file_path = STATIC_DIR / "plans" / filename

    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"File {filename} not found")

    with open(file_path, "r", encoding="utf-8") as f:
        plan_json = json.load(f)

    # 1. Extract days list from JSON
    raw_days = []
    if isinstance(plan_json, list):
        raw_days = plan_json
    elif isinstance(plan_json, dict):
        if isinstance(plan_json.get("days"), list):
            raw_days = plan_json["days"]
        elif isinstance(plan_json.get("days"), dict):
            raw_days = list(plan_json["days"].values())
        else:
            raw_days = [v for k, v in plan_json.items() if isinstance(v, dict)]

    # 2. Locate target day
    target_entry = None
    for entry in raw_days:
        if isinstance(entry, dict) and entry.get("day") == day:
            target_entry = dict(entry)
            break

    if not target_entry and raw_days and (1 <= day <= len(raw_days)):
        target_entry = dict(raw_days[day - 1])

    if not target_entry:
        raise HTTPException(status_code=404, detail=f"Day {day} not found in {plan_type}")

    # 3. Read chapter portions (e.g. ["Matthew 1", "Matthew 2", ...])
    portions = (
        target_entry.get("portions")
        or target_entry.get("chapters")
        or target_entry.get("readings")
        or target_entry.get("passages")
        or []
    )

    active_canon = "catholic" if any(k in plan_type for k in ("catholic", "deuterocanon")) else resolve_canon(request)

    chapters_data = []
    for item in portions:
        book_id = None
        chapter = None

        if isinstance(item, str):
            # Parse strings like "Matthew 1", "1 John 2", "மத்தேயு 1"
            match = re.match(r"^(.*?)\s*(\d+)$", item.strip())
            if match:
                book_str, ch_str = match.groups()
                book_id = _lookup_book_id(book_str)
                chapter = int(ch_str)
        elif isinstance(item, dict):
            raw_book = item.get("book_id") or item.get("book") or item.get("b")
            raw_ch = item.get("chapter") or item.get("ch") or item.get("c")
            book_id = _lookup_book_id(raw_book)
            if raw_ch is not None:
                chapter = int(raw_ch)

        if book_id and chapter:
            # Query the database with active_canon
            raw_verses = (await asyncio.to_thread(get_chapter_verses, book_id, chapter, active_canon)) or []
            book_info = get_book_info(book_id, canon=active_canon)

            # Normalize verse fields to support whatever keys your template/audio uses
            verses = []
            for v in raw_verses:
                if isinstance(v, dict):
                    verses.append({
                        "verse": v.get("verse") or v.get("verse_num") or v.get("v"),
                        "verse_num": v.get("verse_num") or v.get("verse") or v.get("v"),
                        "verse_display": v.get("verse_display") or str(v.get("verse") or v.get("verse_num") or ""),
                        "text_ta": v.get("text_ta") or v.get("text", ""),
                        "text_en": v.get("text_en") or v.get("text", ""),
                        "text": v.get("text_ta") or v.get("text_en") or v.get("text", ""),
                    })

            chapter_dict = {
                "book_id": book_id,
                "book": book_info,
                "book_name": book_info.get("name_ta", "") or book_info.get("name_en", ""),
                "book_name_en": book_info.get("name_en", ""),
                "book_name_ta": book_info.get("name_ta", ""),
                "chapter": chapter,
                "verses": verses,
            }
            chapters_data.append(chapter_dict)

    # 4. Prepare data matching your original template's exact keys
    day_obj = dict(target_entry)
    day_obj["day"] = day
    day_obj["chapters"] = chapters_data
    day_obj["readings"] = chapters_data
    day_obj["portions"] = chapters_data

    # Ensure intro fields exist safely
    if "intro" not in day_obj or not isinstance(day_obj["intro"], dict):
        day_obj["intro"] = {}
    day_obj["intro"].setdefault("display_ta", f"{default_title} - நாள் {day}")
    day_obj["intro"].setdefault("display_en", f"{default_title} - Day {day}")

    plan_obj = {
        "id": plan_type,
        "title": default_title,
        "name": default_title,
        "total_days": len(raw_days) or 100,
    }

    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)

    return templates.TemplateResponse(
        request=request,
        name="read_along.html",
        context={
            **canon_ctx,
            "is_plan_mode": True,
            "plan": plan_obj,
            "plan_type": plan_type,
            "plan_title": default_title,
            "day": day_obj,
            "chapters": chapters_data,
            "readings": chapters_data,
            "total_days": plan_obj["total_days"],
            "prev_day": day - 1 if day > 1 else None,
            "next_day": day + 1 if day < plan_obj["total_days"] else None,
        },
    )


# ---------------------------------------------------------
# Decoupled WhatsApp Gateway & Bot Integration (WA-AKG)
# ---------------------------------------------------------
from whatsapp_gateway.routes.webhook import router as whatsapp_router
app.include_router(whatsapp_router, prefix="/api/whatsapp", tags=["whatsapp"])


# ---------------------------------------------------------
# Reusable Decoupled Ask Bible AI Plugin
# ---------------------------------------------------------
from ask_bible_ai.routes import router as ask_ai_router
app.include_router(ask_ai_router, prefix="/api/ask-ai", tags=["ask-bible-ai"])


@app.get("/ask-ai", response_class=HTMLResponse)
@app.get("/ask", response_class=HTMLResponse)
async def ask_bible_ai_page(request: Request):
    """Interactive Ask Bible AI Chat Portal with Scripture Grounding."""
    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="ask_ai.html",
        context={
            **canon_ctx,
            "page_title": "Ask Bible AI | வேதாகம உதவியாளர்",
        },
    )



@app.get("/whatsapp", response_class=HTMLResponse)
async def whatsapp_hub_page(request: Request):
    """Interactive WhatsApp Assistant Hub, Chat Simulator, and Devotional Broadcast Dashboard."""
    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)
    from whatsapp_gateway.subscribers import get_subscriber_count
    sub_count = await get_subscriber_count()
    books_data = [
        {"id": b[0], "en": b[1], "ta": b[2], "chapters": b[3]}
        for b in canon_ctx.get("books", [])
    ]
    all_books_data = [
        {"id": b[0], "en": b[1], "ta": b[2], "chapters": b[3]}
        for b in canon_ctx.get("all_books", [])
    ]
    return templates.TemplateResponse(
        request=request,
        name="whatsapp.html",
        context={
            **canon_ctx,
            "page_title": "WhatsApp Bible Assistant",
            "subscriber_count": sub_count,
            "books_json": json.dumps(books_data),
            "all_books_json": json.dumps(all_books_data),
        },
    )


@app.get("/sync", response_class=HTMLResponse)
async def whatsapp_sync_page(request: Request):
    """Web Bible & WhatsApp Habit Streak and Reading Plan Sync Portal."""
    active_canon = resolve_canon(request)
    canon_ctx = get_canon_context(active_canon)
    return templates.TemplateResponse(
        request=request,
        name="sync.html",
        context={
            **canon_ctx,
            "page_title": "WhatsApp & Web Bible Sync",
        },
    )


# ---------------------------------------------------------
# Admin Control Center & Protected Settings Routes
# ---------------------------------------------------------
from app.admin import admin_router
app.include_router(admin_router, prefix="/admin", tags=["admin"])


@app.get("/settings", response_class=HTMLResponse)
async def settings_redirect(request: Request):
    """
    Redirects /settings directly to /admin/settings,
    strictly enforcing administrator authentication.
    """
    target = f"{URL_PREFIX}/admin/settings" if URL_PREFIX else "/admin/settings"
    return RedirectResponse(url=target, status_code=303)


# ---------------------------------------------------------
# Subpath Mounting Wrapper (URL_PREFIX / ROOT_PATH)
# ---------------------------------------------------------
if URL_PREFIX:
    core_app = app
    wrapper_app = FastAPI(title="Holy Bible - வேதம்", lifespan=lifespan)

    @wrapper_app.get(URL_PREFIX)
    async def redirect_prefix_root():
        return RedirectResponse(url=f"{URL_PREFIX}/", status_code=307)

    wrapper_app.mount(URL_PREFIX, core_app)
    app = wrapper_app


