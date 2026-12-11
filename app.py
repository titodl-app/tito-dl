"""
Tito DL — backend
yt-dlp based extractor + download proxy with Arabic error messages.
"""
import os
import re
import time
import uuid
import shutil
import tempfile
import threading
from pathlib import Path

import subprocess
import urllib.request
import urllib.parse
import urllib.error
import json as _json

import yt_dlp
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

PLATFORM_NAMES = {"Youtube": "يوتيوب", "Twitter": "X (تويتر)", "Facebook": "فيسبوك",
                  "Tiktok": "تيك توك", "Instagram": "إنستجرام", "Soundcloud": "ساوند كلاود",
                  "Reddit": "ريديت", "Vimeo": "فيميو", "Dailymotion": "ديلي موشن",
                  "Twitch": "تويتش", "Pinterest": "بينترست", "Bilibili": "بيليبيلي"}

BASE = Path(__file__).parent
TMP = Path(tempfile.gettempdir()) / "titodl"
TMP.mkdir(exist_ok=True)

MAX_DURATION = int(os.environ.get("MAX_DURATION", "7200"))      # seconds
MAX_FILESIZE = int(os.environ.get("MAX_FILESIZE", "1500")) * 1024 * 1024
COOKIEFILE = os.environ.get("COOKIEFILE", "").strip()

app = FastAPI(title="Tito DL")

# ---------------------------------------------------------------- rate limit
_buckets = {}
_lock = threading.Lock()


def rate_ok(ip: str, limit: int = 20, window: int = 60) -> bool:
    now = time.time()
    with _lock:
        hits = [t for t in _buckets.get(ip, []) if now - t < window]
        if len(hits) >= limit:
            _buckets[ip] = hits
            return False
        hits.append(now)
        _buckets[ip] = hits
        return True


# ---------------------------------------------------------------- errors
ERR = {
    "bot": "يوتيوب رافض التحميل من سيرفر الاستضافة (بيطلب تسجيل دخول). المشكلة من ناحية يوتيوب مش من الموقع.",
    "login": "المحتوى ده محتاج تسجيل دخول أو خاص، فمش ممكن تحميله من غير حساب.",
    "private": "الفيديو خاص أو اتحذف.",
    "unsupported": "اللينك ده مش مدعوم. جرب لينك فيديو مباشر من المنصات اللي فوق.",
    "geo": "المحتوى ده مقفول جغرافياً على سيرفر الموقع.",
    "live": "البث المباشر مش بيتحمّل.",
    "toolong": "الفيديو أطول من الحد المسموح.",
    "big": "حجم الملف أكبر من الحد المسموح.",
    "net": "المنصة مش بترد على السيرفر دلوقتي. جرب تاني بعد شوية.",
    "yt_blocked": "يوتيوب مش مدعوم على الموقع دلوقتي — بيتنقل لتطبيق الموبايل. جرّب تيك توك أو فيسبوك أو X أو ساوند كلاود، دول شغالين عادي.",
    "fb_share": "لينك المشاركة ده مش بيفتح من غير حساب. افتح الفيديو نفسه في فيسبوك وانسخ اللينك المباشر (اللي فيه watch/?v= أو /videos/) وجربه.",
    "unknown": "حصلت مشكلة وأنا بجيب الفيديو. جرب لينك تاني أو بعد شوية.",
}


def classify(msg: str) -> str:
    m = (msg or "").lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return "bot"
    if "login" in m or "logged" in m or "cookies" in m or "authentication" in m or "empty media" in m:
        return "login"
    if "private" in m or "removed" in m or "does not exist" in m or "unavailable" in m and "country" not in m:
        return "private"
    if "not available in your country" in m or "geo" in m or "blocked it in your country" in m:
        return "geo"
    if "unsupported url" in m:
        return "unsupported"
    if "is live" in m or "live event" in m:
        return "live"
    if "timed out" in m or "temporary failure" in m or "connection" in m or "http error 5" in m:
        return "net"
    return "unknown"


def err(code: str, detail: str = "", status: int = 200):
    return JSONResponse(
        {"ok": False, "code": code, "message": ERR.get(code, ERR["unknown"]), "detail": detail[:300]},
        status_code=status,
    )


# ---------------------------------------------------------------- yt-dlp
def base_opts() -> dict:
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 25,
        "retries": 2,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "cachedir": False,
        "source_address": "0.0.0.0",
        "extractor_args": {
            "youtube": {"player_client": ["default", "web_safari", "tv", "ios"]},
            "generic": {"impersonate": ["chrome"]},
        },
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "ar,en;q=0.8",
        },
    }
    if COOKIEFILE and Path(COOKIEFILE).exists():
        o["cookiefile"] = COOKIEFILE
    return o


def human_size(n):
    """Return a ready-to-show Arabic size string, e.g. '3.2 ميجا'."""
    if not n:
        return None
    n = float(n)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} جيجا"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} ميجا"
    return f"{max(1, round(n / 1024))} كيلو"


def pick_formats(info: dict) -> dict:
    fmts = info.get("formats") or []
    best_audio = None
    for f in fmts:
        if f.get("vcodec") == "none" and (f.get("acodec") or "none") != "none":
            score = f.get("abr") or f.get("tbr") or 0
            if best_audio is None or score > (best_audio.get("abr") or best_audio.get("tbr") or 0):
                best_audio = f
    audio_size = (best_audio or {}).get("filesize") or (best_audio or {}).get("filesize_approx")

    def norm_h(f):
        h = f.get("height") or 0
        w = f.get("width") or 0
        if not h:
            note = (f.get("format_note") or "").lower()
            m = re.search(r"(\d{3,4})p", note)
            if m:
                h = int(m.group(1))
            elif f.get("format_id") in ("hd", "sd"):
                h = 720 if f["format_id"] == "hd" else 480
        return h, w

    groups = {}
    for f in fmts:
        if f.get("vcodec") == "none":
            continue
        if f.get("ext") not in ("mp4", "webm", "mkv"):
            continue
        h, w = norm_h(f)
        has_audio = (f.get("acodec") or "none") != "none"
        short = min(w, h) if (w and h) else h
        gkey = short or 0
        score = (1 if f.get("ext") == "mp4" else 0, 1 if has_audio else 0,
                 f.get("fps") or 0, f.get("tbr") or 0)
        if gkey not in groups or score > groups[gkey]["_score"]:
            groups[gkey] = {"_score": score, "f": f, "has_audio": has_audio, "h": h, "w": w}

    videos = []
    for gkey in sorted(groups, reverse=True):
        it = groups[gkey]
        f, h, w = it["f"], it["h"], it["w"]
        size = f.get("filesize") or f.get("filesize_approx")
        if size and not it["has_audio"] and audio_size:
            size += audio_size
        short = min(w, h) if (w and h) else (h or 0)
        tag = "4K" if short >= 2160 else "2K" if short >= 1440 else "FHD" if short >= 1080 else "HD" if short >= 720 else "SD"
        if w and h and w < h:
            label = f"{w}×{h}"
        elif h:
            label = f"{h}p"
        else:
            label = "أفضل جودة"
        videos.append({
            "key": f"v{short}" if short else "vbest",
            "height": short,
            "label": label,
            "tag": tag,
            "ext": "mp4",
            "fps": f.get("fps"),
            "size": human_size(size),
            "hdr": bool(f.get("dynamic_range") and f["dynamic_range"] != "SDR"),
            "note": "فيديو + صوت" if it["has_audio"] else "فيديو + صوت (بيدمج)",
        })

    duration = info.get("duration") or 0
    abr = (best_audio or {}).get("abr") or 128
    audio = []
    if best_audio or info.get("duration"):
        audio = [
            {"key": "mp3", "label": "MP3", "tag": "صوت", "ext": "mp3",
             "size": human_size(int(duration * 192000 / 8)) if duration else None,
             "note": "بتحويل عالي الجودة"},
            {"key": "m4a", "label": "M4A", "tag": "أصلي", "ext": "m4a",
             "size": human_size(audio_size),
             "note": "الصوت الأصلي بدون تحويل"},
        ]
    return {"videos": videos, "audio": audio, "best_audio_abr": abr}


# ---------------------------------------------------------------- piped fallback (YouTube)
PIPED_INSTANCES = [
    "https://pipedapi.ducks.party",
    "https://pipedapi.reallyaweso.me",
    "https://pipedapi.owo.si",
    "https://pipedapi.adminforge.de",
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.leptons.xyz",
    "https://api.piped.private.coffee",
    "https://pipedapi.orangenet.cc",
    "https://piped-api.privacy.com.de",
    "https://pipedapi.drgns.space",
    "https://pipedapi.nosebs.ru",
    "https://pipedapi.phoenixthrush.com",
    "https://pipedapi.darkness.services",
    "https://piped-api.codespace.cz",
]
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
_piped_ok = {}
_piped_lock = threading.Lock()


def youtube_id(url: str):
    """Only real YouTube URLs. Facebook/X also use ?v=, so the host must match."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return None
    if not (host == "youtu.be" or host.endswith("youtube.com") or host.endswith("youtube-nocookie.com")):
        return None
    m = re.search(r"(?:v=|/shorts/|/live/|youtu\.be/|/embed/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", url)
    return m.group(1) if m else None


def _get_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return _json.loads(r.read().decode("utf-8", "replace"))


def _get_json_any(url: str, timeout: int = 20):
    """Direct first; if this host's IP is blocked, retry through a public reader proxy."""
    try:
        return _get_json(url, timeout)
    except Exception:
        pass
    req = urllib.request.Request("https://r.jina.ai/" + url, headers=_UA)
    with urllib.request.urlopen(req, timeout=max(timeout, 12)) as r:
        txt = r.read().decode("utf-8", "replace")
    i = txt.find("{")
    if i < 0:
        raise ValueError("no json from proxy")
    return _json.loads(txt[i:])


def _jina_json(url: str, timeout: int = 9):
    req = urllib.request.Request("https://r.jina.ai/" + url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "replace")
    i = txt.find("{")
    if i < 0:
        raise ValueError("no json")
    return _json.loads(txt[i:])


def piped_streams(vid: str):
    """First healthy Piped instance, or None. Bounded: 2 direct tries + 1 reader-proxy try."""
    for idx, base in enumerate(PIPED_INSTANCES[:2]):
        d = None
        try:
            d = _get_json(f"{base}/streams/{vid}", timeout=4)
        except Exception:
            if idx == 0:
                try:
                    d = _jina_json(f"{base}/streams/{vid}", timeout=9)
                except Exception:
                    d = None
        if d and (d.get("videoStreams") or d.get("audioStreams")):
            return base, d
    return None


def piped_payload(url: str, vid: str):
    got = piped_streams(vid)
    if not got:
        return None
    base, d = got
    videos, audio = [], []
    seen = set()
    for v in d.get("videoStreams") or []:
        q = v.get("quality") or ""
        if not q or q == "LBRY":
            continue
        h = int(re.sub(r"\D", "", q) or 0)
        if not h or h in seen:
            continue
        seen.add(h)
        tag = "4K" if h >= 2160 else "2K" if h >= 1440 else "FHD" if h >= 1080 else "HD" if h >= 720 else "SD"
        videos.append({
            "key": f"piped:v:{v.get('itag') or h}:{base}",
            "height": h, "label": f"{h}p", "tag": tag, "ext": "mp4",
            "fps": v.get("fps"), "size": human_size(v.get("contentLength") if v.get("contentLength", 0) > 0 else None),
            "hdr": False,
            "note": "من سيرفر بديل" if not v.get("videoOnly") else "فيديو + صوت (بيدمج)",
            "videoOnly": bool(v.get("videoOnly")),
            "url": v.get("url"),
        })
    for a in d.get("audioStreams") or []:
        br = a.get("bitrate") or 0
        audio.append({
            "key": f"piped:a:{a.get('itag') or br}:{base}",
            "label": "M4A", "tag": "أصلي", "ext": "m4a",
            "size": human_size(a.get("contentLength") if a.get("contentLength", 0) > 0 else None),
            "note": "الصوت الأصلي بدون تحويل", "url": a.get("url"), "bitrate": br,
        })
        break
    if not videos and not audio:
        return None
    videos.sort(key=lambda x: -x["height"])
    duration = d.get("duration") or 0
    audio.insert(0, {"key": "piped:mp3", "label": "MP3", "tag": "صوت", "ext": "mp3",
                     "size": human_size(int(duration * 192000 / 8)) if duration else None,
                     "note": "بتحويل عالي الجودة"})
    return {
        "ok": True,
        "id": uuid.uuid4().hex[:10],
        "url": url,
        "platform": "YouTube (سيرفر بديل)",
        "title": d.get("title") or "فيديو",
        "uploader": d.get("uploader") or "",
        "thumb": d.get("thumbnailUrl") or "",
        "duration": duration,
        "duration_text": time.strftime("%H:%M:%S", time.gmtime(duration)) if duration else "",
        "webpage": url,
        "videos": videos,
        "audio": audio,
        "fallback": True,
    }



# ---------------------------------------------------------------- free proxy pool (YouTube)
# Verified at deploy time by /api/_probe?  Free proxies come and go; the pool is
# tried in order and a failure just moves to the next one.
PROXY_POOL = [
    "1.10.185.111:443", "1.10.248.248:80", "1.20.101.33:80", "102.0.22.52:8080",
    "102.209.0.138:8080", "102.213.179.194:8081", "102.244.78.61:8081", "102.244.78.61:8082",
    "102.244.78.61:8083", "102.244.78.61:8084", "102.244.78.61:8086", "102.244.78.61:8089",
    "103.103.145.13:8080", "103.109.96.57:2610", "103.115.20.34:3127", "103.122.0.52:8181",
    "103.122.1.188:8181", "103.122.142.174:8080",
]


_px_cache = {"proxy": "", "at": 0.0}
_px_lock2 = threading.Lock()


def _remember_proxy(p: str):
    with _px_lock2:
        _px_cache["proxy"] = p
        _px_cache["at"] = time.time()


def _cached_proxy():
    with _px_lock2:
        if _px_cache["proxy"] and time.time() - _px_cache["at"] < 600:
            return _px_cache["proxy"]
    return ""


def warm_proxy_cache():
    """Background: find one proxy that can talk to YouTube, so user requests stay fast."""
    while True:
        if not _cached_proxy():
            for p in PROXY_POOL[:6]:
                opts = base_opts()
                opts.update({"proxy": "http://" + p, "socket_timeout": 20, "retries": 0})
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info("https://www.youtube.com/watch?v=aqz-KE-bpKQ", download=False)
                    if info and info.get("formats"):
                        _remember_proxy(p)
                        break
                except Exception:
                    continue
        time.sleep(300)


# NOTE: no background scanning thread on purpose. On a 0.1 CPU free instance it
# starves the event loop and makes the service look down. Proxies are tried lazily
# inside a request, with a hard bound.


def proxied_extract(url: str, tries: int = 3):
    """Extract YouTube info through a free proxy so the request comes from a residential-ish IP."""
    c = _cached_proxy()
    if not c:
        return None, None          # no warm proxy: answer fast from the mirror instead
    for p in [c]:
        opts = base_opts()
        opts.update({"proxy": "http://" + p, "socket_timeout": 8, "retries": 0})
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("formats"):
                _remember_proxy(p)
                return info, p
        except Exception:
            continue
    return None, None


def proxied_download(url: str, key: str, title: str):
    """Download a YouTube format through a proxy (streams are bound to the proxy's IP)."""
    parts = key.split(":")
    want_proxy = parts[1] if len(parts) > 1 else ""
    fmt_key = parts[2] if len(parts) > 2 else "best"
    order = [want_proxy] + [p for p in PROXY_POOL if p != want_proxy][:6]
    safe = re.sub(r"[^\w\u0600-\u06FF\- .()]+", "_", title)[:60].strip() or "video"

    for p in order:
        workdir = TMP / uuid.uuid4().hex[:12]
        workdir.mkdir(parents=True, exist_ok=True)
        opts = base_opts()
        opts.update({
            "proxy": "http://" + p,
            "skip_download": False,
            "outtmpl": str(workdir / "%(title).60B.%(ext)s"),
            "paths": {"temp": str(workdir)},
            "format": _fmt_for(fmt_key),
            "merge_output_format": "mp4",
            "socket_timeout": 25,
            "retries": 2,
            "max_filesize": MAX_FILESIZE,
        })
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except Exception:
            shutil.rmtree(workdir, ignore_errors=True)
            continue
        files = [f for f in workdir.iterdir() if f.is_file() and not f.name.endswith(".part")]
        if not files:
            shutil.rmtree(workdir, ignore_errors=True)
            continue
        f = max(files, key=lambda x: x.stat().st_size)
        return FileResponse(f, media_type="application/octet-stream",
                            filename=f"{safe}{f.suffix}",
                            background=BackgroundTask(lambda: shutil.rmtree(workdir, ignore_errors=True)))
    # last resort: the 360p mirror
    return piped_download(url, "piped:mp3" if fmt_key in ("mp3", "m4a") else "piped:v:18:x", title)



def fb_candidates(url: str):
    """Facebook share links: follow the redirect and offer plain video URLs."""
    low = url.lower()
    if "facebook.com" not in low and "fb.watch" not in low:
        return []
    out = []
    final = url
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl() or url
    except Exception:
        pass
    for u in (final, url):
        if u and u not in out:
            out.append(u)
    ids = []
    for src in (final, url):
        for pat in (r"[?&]v=(\d{6,})", r"/videos/(\d{6,})", r"/reel/(\d{6,})"):
            m = re.search(pat, src or "")
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
    for vid in ids:
        for base in ("https://www.facebook.com/watch/?v=", "https://m.facebook.com/watch/?v=",
                     "https://mbasic.facebook.com/watch/?v="):
            cu = base + vid
            if cu not in out:
                out.append(cu)
    return out[:6]


# ---------------------------------------------------------------- result cache
_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL = 1800


def cache_get(key):
    with _cache_lock:
        v = _cache.get(key)
        if v and time.time() - v[0] < CACHE_TTL:
            return v[1]
        if v:
            _cache.pop(key, None)
    return None


def cache_set(key, value):
    with _cache_lock:
        if len(_cache) > 80:
            _cache.clear()
        _cache[key] = (time.time(), value)


# ---------------------------------------------------------------- routes
@app.get("/api/health")
def health():
    return {"ok": True, "service": "tito-dl", "ytdlp": yt_dlp.version.__version__,
            "cookies": bool(COOKIEFILE and Path(COOKIEFILE).exists())}


@app.post("/api/resolve")
async def resolve(request: Request):
    ip = request.client.host if request.client else "?"
    if not rate_ok(ip):
        return err("unknown", "too many requests", 429)
    try:
        body = await request.json()
    except Exception:
        return err("unsupported", "bad body", 400)
    url = (body.get("url") or "").strip()
    if not re.match(r"^https?://", url):
        return err("unsupported", "not a url", 400)

    # YouTube: normalise the link, then proxy -> mirror. yt-dlp direct is useless here
    # (datacenter IP is always bot-checked), so it is skipped entirely.
    vid = youtube_id(url)
    if vid:
        url = f"https://www.youtube.com/watch?v={vid}"
        hit = cache_get(url)
        if hit:
            return hit
        info_px, used = proxied_extract(url)
        if info_px:
            info = info_px
            duration_px = info.get("duration") or 0
            if duration_px and duration_px > MAX_DURATION:
                return err("toolong")
            formats = pick_formats(info)
            if formats["videos"] or formats["audio"]:
                for f in formats["videos"]:
                    f["key"] = f"px:{used}:{f['key']}"
                    f["note"] = "أعلى جودة (سيرفر بديل)"
                for a in formats["audio"]:
                    a["key"] = f"px:{used}:{a['key']}"
                payload = {
                    "ok": True,
                    "id": uuid.uuid4().hex[:10],
                    "url": url,
                    "platform": "يوتيوب",
                    "title": info.get("title") or "فيديو",
                    "uploader": info.get("uploader") or "",
                    "thumb": info.get("thumbnail") or "",
                    "duration": duration_px,
                    "duration_text": time.strftime("%H:%M:%S", time.gmtime(duration_px)) if duration_px else "",
                    "webpage": url,
                    "videos": formats["videos"],
                    "audio": formats["audio"],
                    "fallback": False,
                }
                cache_set(url, payload)
                return payload
        payload = piped_payload(url, vid)
        if payload:
            cache_set(url, payload)
            return payload
        return err("yt_blocked")

    if "facebook.com" in url or "fb.watch" in url:
        for cand in fb_candidates(url):
            try:
                with yt_dlp.YoutubeDL(base_opts()) as ydl:
                    probe = ydl.extract_info(cand, download=False)
                if probe and (probe.get("formats") or probe.get("url")):
                    url = cand
                    break
            except Exception:
                continue

    opts = base_opts()
    info = None
    failure = None
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        failure = e

    if info is None:
        if "facebook.com" in url or "fb.watch" in url:
            return err("fb_share", str(failure))
        return err(classify(str(failure)), str(failure))

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return err("private")
        info = entries[0]

    duration = info.get("duration") or 0
    if duration and duration > MAX_DURATION:
        return err("toolong", f"{duration}s")
    if info.get("is_live"):
        return err("live")

    formats = pick_formats(info)
    if not formats["videos"] and not formats["audio"]:
        return err("unknown", "no formats")

    return {
        "ok": True,
        "id": uuid.uuid4().hex[:10],
        "url": url,
        "platform": PLATFORM_NAMES.get(info.get("extractor_key") or "", info.get("extractor_key") or info.get("extractor") or ""),
        "title": info.get("title") or "فيديو",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "thumb": info.get("thumbnail") or "",
        "duration": duration,
        "duration_text": time.strftime("%H:%M:%S", time.gmtime(duration)) if duration else "",
        "webpage": info.get("webpage_url") or url,
        "videos": formats["videos"],
        "audio": formats["audio"],
    }


def _fmt_for(key: str) -> str:
    if key == "best":
        return "bv*+ba/b"
    if key in ("mp3", "m4a"):
        return "ba/b"
    m = re.match(r"v(\d+)$", key)
    if m:
        h = m.group(1)
        return (f"bv*[height={h}][ext=mp4]+ba[ext=m4a]/bv*[height={h}]+ba/"
                f"b[height={h}]/bv*[height<={h}]+ba/b")
    return "bv*+ba/b"


@app.get("/api/download")
def download(url: str = Query(...), key: str = Query("best"), title: str = Query("video")):
    if key.startswith("piped:"):
        return piped_download(url, key, title)
    if key.startswith("px:"):
        return proxied_download(url, key, title)

    workdir = TMP / uuid.uuid4().hex[:12]
    workdir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w\u0600-\u06FF\- .()]+", "_", title)[:60].strip() or "video"

    opts = base_opts()
    opts.update({
        "skip_download": False,
        "outtmpl": str(workdir / "%(title).60B.%(ext)s"),
        "paths": {"temp": str(workdir)},
        "max_filesize": MAX_FILESIZE,
        "format": _fmt_for(key),
        "merge_output_format": "mp4",
        "concurrent_fragment_downloads": 4,
    })
    if key in ("mp3", "m4a"):
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3" if key == "mp3" else "m4a",
            "preferredquality": "192",
        }]
        opts["format"] = "ba/b"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except yt_dlp.utils.DownloadError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        return err(classify(str(e)), str(e))
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(workdir, ignore_errors=True)
        return err(classify(str(e)), str(e))

    files = [p for p in workdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        shutil.rmtree(workdir, ignore_errors=True)
        return err("unknown", "no output file")
    f = max(files, key=lambda p: p.stat().st_size)
    ext = f.suffix.lstrip(".")
    filename = f"{safe}.{ext}"
    return FileResponse(
        f,
        media_type="application/octet-stream",
        filename=filename,
        background=BackgroundTask(lambda: shutil.rmtree(workdir, ignore_errors=True)),
    )


def piped_download(url: str, key: str, title: str):
    """Stream a Piped-provided media url (or merge video+audio) to the client."""
    vid = youtube_id(url)
    if not vid:
        return err("unsupported")
    got = piped_streams(vid)
    if not got:
        return err("net")
    base, d = got
    safe = re.sub(r"[^\w\u0600-\u06FF\- .()]+", "_", title)[:60].strip() or "video"
    parts = key.split(":")
    kind = parts[1] if len(parts) > 1 else "a"

    if kind == "mp3":
        audio = (d.get("audioStreams") or [])
        src = audio[0].get("url") if audio else None
        if not src:
            prog = [v for v in (d.get("videoStreams") or []) if not v.get("videoOnly")]
            if not prog:
                return err("unknown", "no audio stream")
            src = prog[0].get("url")
        workdir = TMP / uuid.uuid4().hex[:12]
        workdir.mkdir(parents=True, exist_ok=True)
        raw = workdir / "in.webm"
        _fetch_to(src, raw)
        out = workdir / "out.mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw),
                        "-vn", "-b:a", "192k", str(out)], check=False, timeout=900)
        if not out.exists() or out.stat().st_size == 0:
            shutil.rmtree(workdir, ignore_errors=True)
            return err("unknown", "ffmpeg failed")
        return FileResponse(out, media_type="audio/mpeg", filename=f"{safe}.mp3",
                            background=BackgroundTask(lambda: shutil.rmtree(workdir, ignore_errors=True)))

    if kind == "v":
        itag = parts[2] if len(parts) > 2 else ""
        target = None
        for v in d.get("videoStreams") or []:
            if str(v.get("itag")) == itag:
                target = v
                break
        if target is None:
            return err("unknown", "format gone")
        if not target.get("videoOnly"):
            return _proxy_stream(target.get("url"), f"{safe}.mp4")
        # video-only: needs audio merge
        audio = (d.get("audioStreams") or [])
        if not audio:
            return _proxy_stream(target.get("url"), f"{safe}.mp4")
        workdir = TMP / uuid.uuid4().hex[:12]
        workdir.mkdir(parents=True, exist_ok=True)
        vfile = workdir / "v.mp4"
        afile = workdir / "a.webm"
        _fetch_to(target.get("url"), vfile)
        _fetch_to(audio[0].get("url"), afile)
        out = workdir / "out.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(vfile), "-i", str(afile),
                        "-c", "copy", "-movflags", "+faststart", str(out)], check=False, timeout=1800)
        if not out.exists() or out.stat().st_size == 0:
            shutil.rmtree(workdir, ignore_errors=True)
            return err("unknown", "merge failed")
        return FileResponse(out, media_type="video/mp4", filename=f"{safe}.mp4",
                            background=BackgroundTask(lambda: shutil.rmtree(workdir, ignore_errors=True)))

    # default: best audio stream
    audio = (d.get("audioStreams") or [])
    if not audio:
        vs = [v for v in (d.get("videoStreams") or []) if not v.get("videoOnly")]
        if not vs:
            return err("unknown", "no stream")
        return _proxy_stream(vs[0].get("url"), f"{safe}.mp4")
    return _proxy_stream(audio[0].get("url"), f"{safe}.m4a")


def _fetch_to(url: str, path: Path, timeout: int = 60):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r, open(path, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)


def _proxy_stream(url: str, filename: str):
    if not url:
        return err("unknown", "no url")

    def gen():
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=60) as r:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                yield chunk

    from fastapi.responses import StreamingResponse
    return StreamingResponse(gen(), media_type="application/octet-stream",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})



@app.get("/api/_probe")
def probe():
    """Diagnostic: which Piped mirrors answer from this host, and what they return."""
    out = {}
    for base in PIPED_INSTANCES:
        t0 = time.time()
        try:
            d = _get_json(f"{base}/streams/aqz-KE-bpKQ", timeout=15)
            vs = d.get("videoStreams") or []
            out[base] = {"ok": True, "videos": len(vs), "audio": len(d.get("audioStreams") or []),
                         "quality": [v.get("quality") for v in vs][:6],
                         "ms": int((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            out[base] = {"ok": False, "err": type(e).__name__ + ": " + str(e)[:80]}
    return out



ALLOWED_PROBE_HOSTS = ("ducks.party", "googlevideo.com")


@app.get("/api/_fetch")
def fetch_probe(url: str):
    """Diagnostic: can this host reach a given media/api URL? Whitelisted hosts only."""
    host = urllib.parse.urlparse(url).hostname or ""
    if not any(host.endswith(h) for h in ALLOWED_PROBE_HOSTS):
        return {"ok": False, "err": "host not allowed"}
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=25) as r:
            head = r.read(1024)
            return {"ok": True, "status": r.status, "ctype": r.headers.get("content-type"),
                    "head": head[:60].decode("latin-1"), "ms": int((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "err": type(e).__name__ + ": " + str(e)[:120]}


@app.get("/api/warm")
def warm(tries: int = 2):
    """Find (or confirm) one working YouTube proxy. Called by the external keep-alive."""
    if _cached_proxy():
        info, p = proxied_extract("https://www.youtube.com/watch?v=aqz-KE-bpKQ")
        if info:
            return {"ok": True, "proxy": p, "cached": True}
    for p in PROXY_POOL[:max(1, tries)]:
        opts = base_opts()
        opts.update({"proxy": "http://" + p, "socket_timeout": 12, "retries": 0})
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info("https://www.youtube.com/watch?v=aqz-KE-bpKQ", download=False)
            if info and info.get("formats"):
                _remember_proxy(p)
                return {"ok": True, "proxy": p, "cached": False}
        except Exception:  # noqa: BLE001
            continue
    return {"ok": False, "err": "no proxy answered"}

app.mount("/", StaticFiles(directory=str(BASE / "web"), html=True), name="web")
