import asyncio
import copy
import pathlib
import html as _html
import logging
import urllib.parse
import urllib.request
import os
import re
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("social-dl-bot")

# rolling download stats for the monitoring endpoint
import collections, time as _time
_dl_events = collections.deque(maxlen=500)  # (ts, ok:bool, platform:str)
_send_events = collections.deque(maxlen=500)  # (ts, ok:bool, MB)


def _sent(ok: bool, path: str) -> None:
    try:
        mb = round(os.path.getsize(path) / 1048576, 1)
    except Exception:
        mb = 0
    _send_events.append((_time.time(), ok, mb))
    log.info("telegram send %s: %.1fMB", "OK" if ok else "FAILED", mb)


_SALT = os.urandom(16)  # random per process: hashes can't be reversed or linked across restarts
_users_all = set()
_users_day = {}  # "YYYY-MM-DD" (UTC) -> set of hashes, last 7 days kept
_plat_totals = collections.defaultdict(lambda: [0, 0])  # platform -> [ok, failed] since start


def _seen_user(uid) -> None:
    import hashlib
    h = hashlib.sha256(_SALT + str(uid).encode()).hexdigest()[:16]
    _users_all.add(h)
    day = _time.strftime("%Y-%m-%d", _time.gmtime())
    _users_day.setdefault(day, set()).add(h)
    for d in sorted(_users_day)[:-7]:
        _users_day.pop(d, None)


def _record(ok: bool, platform: str) -> None:
    _dl_events.append((_time.time(), ok, platform))
    _plat_totals[platform][0 if ok else 1] += 1


def _stats() -> dict:
    now = _time.time()
    def window(sec):
        ev = [e for e in _dl_events if now - e[0] <= sec]
        return {"total": len(ev), "failures": sum(1 for e in ev if not e[1]),
                "fail_platforms": sorted({e[2] for e in ev if not e[1]})}
    return {"ok": True, "uptime_min": round((now - _START_TS) / 60, 1),
            "warp_up": warp_up(), "yt_warp_ok": _warp_stats[0], "yt_warp_fail": _warp_stats[1],
            "last_30m": window(1800), "last_6h": window(21600),
            "sent_ok": sum(1 for e in _send_events if e[1]), "sent_failed": sum(1 for e in _send_events if not e[1]),
            "last_sent_mb": [e[2] for e in list(_send_events)[-5:] if e[1]],
            "last_update_age_min": (round((now - _wd["last_update"]) / 60, 1) if _wd["last_update"] else None),
            "watchdog": {"getme_fails": _wd["fails"], "pending": _wd["pending"], "stuck_checks": _wd["stuck"], "checks": _wd["checks"]},
            "distinct_users_since_start": len(_users_all),
            "distinct_users_by_day_utc": {d: len(v) for d, v in sorted(_users_day.items())},
            "platform_totals_since_start": {k: {"ok": v[0], "failed": v[1]} for k, v in sorted(_plat_totals.items())}}

_START_TS = _time.time()
_wd = {"last_update": None, "fails": 0, "pending": 0, "stuck": 0, "checks": 0}
_warp_stats = [0, 0]  # youtube downloads via WARP: [success, failed->fell back to direct]

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
USE_LOCAL_API = os.environ.get("USE_LOCAL_API") == "1"  # set by start.sh only when the local Bot API server is up
# Cloud Bot API: 50MB upload cap. Local Bot API server: up to 2000MB; we cap lower to protect the free tier's disk/RAM.
MAX_BYTES = (400 if USE_LOCAL_API else 49) * 1024 * 1024

# Free Cloudflare WARP exit (userspace WireGuard SOCKS proxy started by warp.sh).
# Used ONLY for YouTube; every other platform keeps its direct path. If the proxy
# is down or the WARP attempt fails, the old direct path runs unchanged.
WARP_PROXY = "socks5://127.0.0.1:1080"
_warp_cache = [0.0, False]

URL_RE = re.compile(r"https?://[^\s]+", re.I)
SUPPORTED = re.compile(
    r"(tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com|instagram\.com|youtu\.be|"
    r"youtube\.com|twitter\.com|x\.com|facebook\.com|fb\.watch|fb\.com|"
    r"open\.spotify\.com|anghami\.com|reddit\.com|redd\.it)",
    re.I,
)
SPOTIFY_RE = re.compile(r"open\.spotify\.com", re.I)
ANGHAMI_RE = re.compile(r"anghami\.com", re.I)

MSG_START = (
    "أهلاً! ابعتلي لينك فيديو من تيك توك أو انستجرام أو يوتيوب أو إكس أو فيسبوك، "
    "وانا هنزلهولك وابعتهولك هنا على طول. وكمان لو بعتلي لينك أغنية من سبوتيفاي أو أنغامي هجيبهالك صوت.\n\n"
    "ملحوظة: تيليجرام بيسمح للبوتات تبعت فيديو لحد ٥٠ ميجا بس، فالفيديوهات الكبيرة جداً "
    "ممكن تتضغط أو ميقدرش يتبعت."
)
MSG_WORKING = "ثانية واحدة، بنزّل الفيديو... ⏳"
YT_NOT_VIDEO_RE = re.compile(r"youtube\.com/(community|channel/|c/|user/|@[^/?\s]+/?(\?|$)|feed|results)", re.I)
YT_POST_RE = re.compile(r"youtube\.com/post/", re.I)
MSG_NOT_VIDEO = "اللينك ده مش فيديو يوتيوب (قناة أو صفحة). ابعت لينك الفيديو نفسه."
MSG_IMG_WORKING = "ثانية واحدة، بنزّل الصورة... ⏳"
MSG_POST_NO_IMAGE = "مقدرتش ألاقي صورة في المنشور ده. ممكن يكون منشور كتابة بس."
MSG_UNSUPPORTED = (
    "اللينك ده مش مدعوم. ابعت لينك من تيك توك أو انستجرام أو يوتيوب أو إكس أو فيسبوك."
)
MSG_NO_LINK = "مفيش لينك في الرسالة دي. ابعتلي لينك الفيديو وانا هتصرف."
MSG_FAIL = (
    "مقدرتش أنزّل من اللينك ده. ممكن يكون الفيديو برايفت أو المنصة حظرت التحميل دلوقتي. "
    "جرّب لينك تاني."
)
MSG_MUSIC_NOTE = (
    "🎵 ده مش من {src} نفسها: لقيت الأغنية بالاسم والمدة على يوتيوب ونزلتها منه، "
    "فالجودة ممكن تختلف وساعات يطلع إصدار تاني."
)
MSG_MUSIC_KIND = "أنا بدعم لينكات الأغاني الفردية بس (مش ألبوم أو بلاي ليست). ابعت لينك أغنية واحدة."
MSG_MUSIC_FAIL = (
    "معرفتش ألاقي الأغنية دي وأنزّلها. جرّب لينك أغنية تانية أو ابعتلي اسمها من يوتيوب."
)
MSG_LINK = (
    "الفيديو ده أكبر من ٥٠ ميجا (حد تيليجرام للبوتات) فمقدرتش أبعتهولك هنا. "
    "رفعته على رابط مؤقت تنزله منه (ممكن يتمسح بعد فترة، فنزله بسرعة):\n{url}"
)
MSG_TOO_BIG = (
    "للأسف الفيديو ده أكبر من ٥٠ ميجا حتى بعد ما ضغطته، وتيليجرام مش بيسمح للبوتات "
    "تبعت أكتر من كده. جرّب فيديو أقصر أو جودة أقل من المصدر."
)


TIKTOK_RE = re.compile(r"(tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com)", re.I)


def _save_mp4(resp_content: bytes, tmp: str) -> str | None:
    out = os.path.join(tmp, "video.mp4")
    with open(out, "wb") as f:
        f.write(resp_content)
    return out if os.path.getsize(out) > 10000 else None


def download_tiktok_tikwm(url: str, tmp: str) -> str | None:
    """Watermark-free TikTok download via the tikwm API (works on download-disabled videos)."""
    from curl_cffi import requests as creq
    try:
        api = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="") + "&hd=1"
        d = creq.get(api, impersonate="chrome", timeout=45).json()
        if d.get("code") != 0 or not d.get("data"):
            return None
        vurl = d["data"].get("hdplay") or d["data"].get("play")
        if not vurl:
            return None
        resp = creq.get(vurl, impersonate="chrome", timeout=180)
        if resp.status_code != 200 or not resp.content:
            return None
        return _save_mp4(resp.content, tmp)
    except Exception:
        log.exception("tikwm failed for %s", url)
        return None


def download_tiktok_ssstik(url: str, tmp: str) -> str | None:
    """Watermark-free TikTok download via ssstik.io (works on download-disabled videos)."""
    from curl_cffi import requests as creq
    try:
        s = creq.Session(impersonate="chrome")
        home = s.get("https://ssstik.io/", timeout=30)
        m = (re.search(r's_tt\s*=\s*["\']([^"\']+)', home.text)
             or re.search(r'tt\s*[:=]\s*["\']([^"\']+)', home.text))
        if not m:
            return None
        r = s.post(
            "https://ssstik.io/abc?url=dl",
            data={"id": url, "locale": "en", "tt": m.group(1)},
            headers={"Referer": "https://ssstik.io/", "HX-Request": "true"},
            timeout=60,
        )
        links = re.findall(r'href="(https?://[^"]+)"', r.text)
        vids = [l for l in links if "/ssstik/m/" not in l]
        if not vids:
            return None
        resp = s.get(vids[0], headers={"Referer": "https://ssstik.io/"}, timeout=180)
        if resp.status_code != 200 or not resp.content:
            return None
        out = _save_mp4(resp.content, tmp)
        if out and not _is_video_file(out):
            os.remove(out)  # a photo post: the "video" link was an image
            return None
        return out
    except Exception:
        log.exception("ssstik failed for %s", url)
        return None


def _is_video_file(path: str) -> bool:
    """True only for real video containers (mp4/mov/webm/mkv); photo posts come back as images."""
    try:
        with open(path, "rb") as f:
            h = f.read(16)
    except OSError:
        return False
    return h[4:8] == b"ftyp" or h[:4] == b"\x1a\x45\xdf\xa3"


def _px(via_warp: bool):
    return {"https": WARP_PROXY, "http": WARP_PROXY} if via_warp else None


def _slideshow_sources_tikwm(url: str, via_warp: bool = False):
    from curl_cffi import requests as creq
    tag = "warp" if via_warp else "direct"
    try:
        api = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="") + "&hd=1"
        r = creq.get(api, impersonate="chrome", timeout=45, proxies=_px(via_warp))
        try:
            d = r.json()
        except Exception:
            log.warning("tikwm %s: HTTP %s non-JSON (%d bytes): %r", tag, r.status_code, len(r.content), r.text[:80])
            return [], None
    except Exception as e:
        log.warning("tikwm %s lookup failed: %s", tag, str(e)[:120])
        return [], None
    data = d.get("data") or {}
    if d.get("code") != 0 or not data.get("images"):
        log.warning("tikwm %s: code=%s msg=%s images=%s", tag, d.get("code"), str(d.get("msg"))[:80], len(data.get("images") or []))
        return [], None
    return list(data["images"]), data.get("music") or (data.get("music_info") or {}).get("play")


def _slideshow_sources_ssstik(url: str, via_warp: bool = False):
    """ssstik returns the photo(s) as image links and the sound as a /ssstik/m/ link."""
    from curl_cffi import requests as creq
    tag = "warp" if via_warp else "direct"
    try:
        s = creq.Session(impersonate="chrome", proxies=_px(via_warp))
        home = s.get("https://ssstik.io/", timeout=30)
        m = (re.search(r's_tt\s*=\s*["\']([^"\']+)', home.text) or re.search(r'tt\s*[:=]\s*["\']([^"\']+)', home.text))
        if not m:
            log.warning("ssstik %s: no token (HTTP %s, %d bytes)", tag, home.status_code, len(home.text))
            return [], None
        r = s.post("https://ssstik.io/abc?url=dl", data={"id": url, "locale": "en", "tt": m.group(1)},
                   headers={"Referer": "https://ssstik.io/", "HX-Request": "true"}, timeout=60)
        links = re.findall(r'href="(https?://[^"]+)"', r.text)
        imgs = [l for l in links if "/ssstik/m/" not in l]
        music = next((l for l in links if "/ssstik/m/" in l), None)
        if not imgs:
            log.warning("ssstik %s: HTTP %s, no links (%d bytes) %r", tag, r.status_code, len(r.text), re.sub(r"\s+", " ", r.text)[:120])
        return imgs, music
    except Exception as e:
        log.warning("ssstik %s lookup failed: %s", tag, str(e)[:120])
        return [], None


def download_tiktok_slideshow(url: str, tmp: str) -> str | None:
    """TikTok photo posts: get the images + the sound, build an mp4 slideshow with the music."""
    from curl_cffi import requests as creq
    try:
        images, murl, via = [], None, False
        order = [(_slideshow_sources_tikwm, False), (_slideshow_sources_ssstik, False)]
        if warp_up():
            order += [(_slideshow_sources_tikwm, True), (_slideshow_sources_ssstik, True)]
        order += [(_slideshow_sources_ssstik, False)]
        for fn, w in order:
            images, murl = fn(url, w)
            if images:
                via = w
                break
            _time.sleep(2)
        log.info("slideshow sources: %d images, music=%s", len(images), bool(murl))
        if not images:
            return None
        files = []
        for i, u in enumerate(images[:35]):
            r = creq.get(u, impersonate="chrome", timeout=60, headers={"Referer": "https://ssstik.io/"}, proxies=_px(via))
            if r.status_code != 200 or len(r.content) < 2000:
                continue
            head = r.content[:12]
            if not (head[:3] == b"\xff\xd8\xff" or head[:4] == b"RIFF" or head[:4] == b"\x89PNG"):
                continue  # not an image (e.g. an actual video link)
            ext = "jpg" if head[:3] == b"\xff\xd8\xff" else ("png" if head[:4] == b"\x89PNG" else "webp")
            fp = os.path.join(tmp, f"img{i:02d}.{ext}")
            with open(fp, "wb") as f:
                f.write(r.content)
            files.append(fp)
        if not files:
            return None
        audio = None
        if murl:
            r = creq.get(murl, impersonate="chrome", timeout=60, headers={"Referer": "https://ssstik.io/"}, proxies=_px(via))
            if r.status_code == 200 and len(r.content) > 2000:
                audio = os.path.join(tmp, "music.audio")
                with open(audio, "wb") as f:
                    f.write(r.content)
        adur = 0.0
        if audio:
            try:
                adur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                             "default=nw=1:nk=1", audio], capture_output=True, text=True, timeout=30).stdout.strip() or 0)
            except Exception:
                adur = 0.0
        per = (min(adur, 30.0) if adur else 8.0) if len(files) == 1 else (max(2.5, min(5.0, adur / len(files))) if adur else 3.0)
        total = per * len(files)
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w") as f:
            for fp in files:
                f.write(f"file '{fp}'\nduration {per}\n")
            f.write(f"file '{files[-1]}'\n")
        out = os.path.join(tmp, "video.mp4")
        cmd = ["ffmpeg", "-y", "-threads", "1", "-filter_threads", "1", "-f", "concat", "-safe", "0", "-i", lst]
        if audio:
            cmd += ["-stream_loop", "-1", "-i", audio]
        cmd += ["-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2:black,fps=10,format=yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-threads", "1",
                "-x264-params", "rc-lookahead=0:ref=1:bframes=0:threads=1"]
        if audio:
            cmd += ["-c:a", "aac", "-b:a", "128k", "-map", "0:v", "-map", "1:a"]
        cmd += ["-t", f"{total:.2f}", "-movflags", "+faststart", out]
        r = subprocess.run(cmd, capture_output=True, timeout=240)
        if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 10000:
            log.warning("slideshow ffmpeg failed: %s", r.stderr[-300:])
            return None
        log.info("tiktok slideshow: %d images, audio=%s, %.1fs", len(files), bool(audio), total)
        return out
    except Exception:
        log.exception("tiktok slideshow failed for %s", url)
        return None


TIKTOK_API_PATHS = (download_tiktok_ssstik,)

COBALT_HOSTS = ("https://rue-cobalt.xenon.zone", "https://cobaltapi.cjs.nz")
IG_RE = re.compile(r"instagram\.com", re.I)
YT_RE = re.compile(r"(youtu\.be|youtube\.com)", re.I)
RD_RE = re.compile(r"(reddit\.com|redd\.it)", re.I)


def download_cobalt(url: str, tmp: str) -> str | None:
    """Download via no-auth cobalt API instances (handles Instagram from datacenter IPs)."""
    from curl_cffi import requests as creq
    for host in COBALT_HOSTS:
        try:
            r = creq.post(
                host + "/",
                json={"url": url, "downloadMode": "auto", "videoQuality": "1080"},
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                impersonate="chrome",
                timeout=30,
            )
            if r.status_code != 200:
                continue
            vurl = r.json().get("url")
            if not vurl:
                continue
            resp = creq.get(vurl, impersonate="chrome", timeout=180)
            ct = (resp.headers.get("content-type") or "").lower()
            if (resp.status_code == 200 and resp.content and len(resp.content) > 10000
                    and ("video" in ct or "octet-stream" in ct)):
                return _save_mp4(resp.content, tmp)
        except Exception:
            log.exception("cobalt %s failed for %s", host, url)
    return None




def _ff_hls(video_m3u8: str, audio_m3u8: str | None, out: str) -> bool:
    """Copy (no re-encode) Reddit's HLS video(+audio) into an mp4."""
    import subprocess
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", video_m3u8]
    if audio_m3u8:
        cmd += ["-i", audio_m3u8, "-map", "0:v", "-map", "1:a"]
    cmd += ["-c", "copy", "-movflags", "+faststart", out]
    try:
        subprocess.run(cmd, check=True, timeout=240, capture_output=True)
        return os.path.exists(out) and os.path.getsize(out) > 10000
    except Exception:
        log.warning("reddit ffmpeg hls failed for %s", video_m3u8)
        return False


def download_reddit(url: str, tmp: str) -> str | None:
    """Reddit blocks datacenter IPs (403 on reddit.com, also through WARP), but v.redd.it's HLS CDN and the
    vxreddit.com embed service answer. Resolve the post to its v.redd.it id via vxreddit, then copy the HLS streams."""
    from curl_cffi import requests as creq
    import urllib.parse as up
    vid = None
    m = re.search(r"v\.redd\.it/([a-z0-9]+)", url, re.I)
    if m:
        vid = m.group(1)
    else:
        try:
            p = up.urlparse(url)
            host = "vxreddit.com"
            r = creq.get(f"https://{host}{p.path}", headers={"User-Agent": "Twitterbot/1.0"}, timeout=25, allow_redirects=True)
            mm = re.search(r'og:video"\s+content="([^"]+)"', r.text)
            if mm:
                q = up.parse_qs(up.urlparse(mm.group(1).replace("&amp;", "&")).query)
                vm = re.search(r"v\.redd\.it/([a-z0-9]+)", (q.get("video_url") or [""])[0])
                vid = vm.group(1) if vm else None
        except Exception:
            log.exception("vxreddit lookup failed for %s", url)
    if not vid:
        return None
    base = f"https://v.redd.it/{vid}"
    audio = None
    for a in ("CMAF_AUDIO_128", "CMAF_AUDIO_64"):
        try:
            if creq.get(f"{base}/{a}.m3u8", timeout=15).status_code == 200:
                audio = f"{base}/{a}.m3u8"
                break
        except Exception:
            pass
    best = None
    for q in ("1080", "720", "480", "360", "240"):  # highest first; keep going down only while the file is too big
        out = os.path.join(tmp, f"video.mp4")
        if os.path.exists(out):
            os.remove(out)
        try:
            if creq.get(f"{base}/CMAF_{q}.m3u8", timeout=15).status_code != 200:
                continue
        except Exception:
            continue
        if _ff_hls(f"{base}/CMAF_{q}.m3u8", audio, out):
            best = out
            if os.path.getsize(out) <= MAX_BYTES:
                return out
    return best


def wait_warp(timeout: int = 100) -> bool:
    """Right after a deploy WARP needs up to ~1 min to come up; YouTube never works without it from a
    datacenter IP, so wait for it instead of falling through to a direct attempt that is sure to fail."""
    end = _time.time() + timeout
    while _time.time() < end:
        _warp_cache[0] = 0  # bypass the 15s cache
        if warp_up():
            return True
        _time.sleep(3)
    return warp_up()


def rotate_warp() -> None:
    """YouTube sometimes 403s the video data for the WARP exit this instance got. Ask warp.sh for a new
    WARP account (new exit IP) and wait for the tunnel to verify again."""
    try:
        os.makedirs("/tmp/warp", exist_ok=True)
        open("/tmp/warp/rotate", "w").close()
        try:
            os.remove("/tmp/warp/ok")
        except OSError:
            pass
        _warp_cache[0] = 0
        log.info("WARP rotate requested")
        _time.sleep(6)
        log.info("WARP after rotate: %s", "up" if wait_warp(150) else "NOT up")
    except Exception:
        log.exception("rotate_warp failed")


def warp_up() -> bool:
    """True if the local WARP SOCKS port is open (cached 15s)."""
    import socket
    now = _time.time()
    if now - _warp_cache[0] < 15:
        return _warp_cache[1]
    if not os.path.exists("/tmp/warp/ok"):  # warp.sh creates it only after the tunnel passes real traffic
        _warp_cache[0], _warp_cache[1] = now, False
        return False
    try:
        with socket.create_connection(("127.0.0.1", 1080), timeout=1):
            ok = True
    except OSError:
        ok = False
    _warp_cache[0], _warp_cache[1] = now, ok
    return ok


def warp_probe(tag: str = "probe") -> None:
    """Log how fast the WARP tunnel really is (Cloudflare trace + YouTube homepage)."""
    from curl_cffi import requests as creq
    px = {"https": WARP_PROXY, "http": WARP_PROXY}
    for name, u in (("trace", "https://www.cloudflare.com/cdn-cgi/trace"), ("youtube", "https://www.youtube.com/generate_204")):
        t = _time.time()
        try:
            r = creq.get(u, proxies=px, timeout=20)
            log.info("WARP %s %s: HTTP %s in %.1fs", tag, name, r.status_code, _time.time() - t)
        except Exception as e:
            log.warning("WARP %s %s: FAILED after %.1fs: %s", tag, name, _time.time() - t, str(e)[:120])


YT_BUDGET = (390 if USE_LOCAL_API else 46) * 1024 * 1024  # video+audio must fit under Telegram's cap without re-encoding


_yt_info: dict = {}


def pick_youtube_format(url: str, budget: int = None) -> tuple[str | None, bool]:
    """Via WARP: choose the best (<=1080p) video+audio pair whose estimated size fits the 50MB cap.
    Returns (format_string|None, known). format None with known=True means nothing fits (too long)."""
    o = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "socket_timeout": 15,
         "retries": 1, "extractor_retries": 1, "proxy": WARP_PROXY}
    with yt_dlp.YoutubeDL(o) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
    _yt_info[url] = (_time.time(), info)  # reused by the download so YouTube is only queried once
    dur = info.get("duration") or 0
    budget = budget or YT_BUDGET

    def size(f):
        sz = f.get("filesize") or f.get("filesize_approx")
        if not sz and f.get("tbr") and dur:
            sz = f["tbr"] * 125 * dur
        return sz or 0

    fm = info.get("formats") or []
    vids = [f for f in fm if f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none")
            and (f.get("height") or 0) <= 1080 and size(f)]
    auds = [f for f in fm if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none") and size(f)]
    if not vids or not auds:
        return None, False
    # smallest decent audio (m4a preferred, >= 48kbps)
    auds.sort(key=lambda f: (f.get("ext") != "m4a", size(f)))
    aud = auds[0]
    # best video that fits: higher resolution first, avc1 (plays everywhere) before others, then bitrate
    vids.sort(key=lambda f: (-(f.get("height") or 0), not str(f.get("vcodec", "")).startswith("avc1"), -size(f)))
    for v in vids:
        if size(v) + size(aud) <= budget:
            log.info("youtube pick: %sp %s ~%.1fMB (dur %ss)", v.get("height"), v.get("vcodec"),
                     (size(v) + size(aud)) / 1048576, dur)
            return f"{v['format_id']}+{aud['format_id']}", True
    return None, True


def _aria2_http_proxy() -> str | None:
    """HTTP proxy (over the WARP tunnel) aria2c can use for multi-connection YouTube downloads, or None."""
    import socket
    if not shutil.which("aria2c"):
        return None
    if not os.path.exists("/tmp/warp/ok"):
        return None
    try:
        with socket.create_connection(("127.0.0.1", 1081), timeout=1):
            return "http://127.0.0.1:1081"
    except OSError:
        return None


def ydl_opts_warp(outtmpl: str, aria2: bool = False) -> dict:
    """YouTube via the WARP exit: default clients, no impersonation (as tested).
    aria2=True routes the file download through aria2c (multi-connection) over the WARP HTTP proxy."""
    o = {
        "outtmpl": outtmpl,
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/"
                  "b[height<=1080][ext=mp4]/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True, "noprogress": True,
        "no_warnings": True,
        "socket_timeout": 15,
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "proxy": WARP_PROXY,
    }
    if aria2:
        px = _aria2_http_proxy()
        if px:
            o["external_downloader"] = "aria2c"
            o["external_downloader_args"] = [
                "-x", "8", "-s", "8", "-k", "1M", "--file-allocation=none",
                "--all-proxy=" + px,
                "--max-tries=3", "--retry-wait=1", "--timeout=20", "--connect-timeout=10",
                "--console-log-level=warn", "--summary-interval=0", "--download-result=hide",
                "--allow-overwrite=true", "--auto-file-renaming=false",
            ]
    return o


def ydl_opts(outtmpl: str) -> dict:
    return {
        "outtmpl": outtmpl,
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/"
                  "b[height<=1080][ext=mp4]/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True, "noprogress": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "concurrent_fragment_downloads": 4,
        "impersonate": ImpersonateTarget.from_str("chrome"),
        "extractor_args": {"youtube": {"player_client": ["mweb", "android", "web_embedded", "ios", "tv", "web"],
                                  "fetch_pot": ["always"]}},
    }


def compress(src: str, dst: str, scale: int, crf: int) -> bool:
    cmd = [
        "ffmpeg", "-y", "-i", src,
        "-vf", f"scale=-2:{scale}",
        "-c:v", "libx264", "-preset", "fast", "-crf", str(crf),
        "-c:a", "aac", "-b:a", "64k",
        "-movflags", "+faststart",
        dst,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=150)
    except subprocess.TimeoutExpired:
        log.warning("ffmpeg compress timed out (scale %s)", scale)
        return False
    return r.returncode == 0 and os.path.exists(dst)


def _av_probe(path: str) -> dict:
    """Codecs and audio loudness of a media file, so every delivery can be checked after the fact."""
    out = {"video": None, "audio": None, "aprofile": None, "mean_db": None}
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,profile",
                            "-of", "default=nw=1", path], capture_output=True, text=True, timeout=30)
        cur = {}
        for line in r.stdout.splitlines() + ["codec_type="]:
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "codec_type":
                if v == "video" and not out["video"]:
                    out["video"] = cur.get("codec_name")
                elif v == "audio" and not out["audio"]:
                    out["audio"], out["aprofile"] = cur.get("codec_name"), cur.get("profile")
                cur = {}
            else:
                cur[k] = v
    except Exception:
        pass
    if out["audio"]:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0",
                                "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, timeout=90)
            for line in (r.stderr or "").splitlines():
                if "mean_volume:" in line:
                    out["mean_db"] = float(line.split("mean_volume:")[1].split("dB")[0].strip())
        except Exception:
            pass
    return out


TG_TRANSCODE_MAX = 80 * 1024 * 1024


def _tg_compat(path: str, tmp: str) -> str:
    """Facebook serves its renditions as HE-AAC audio (mp4a.40.5), often with VP9 video. A file in that
    shape reaches the user through Telegram with the video playing and no sound (reported 2026-12-25),
    while X/YouTube deliveries (AAC-LC) are fine. Re-encode the audio to AAC-LC and the video to H.264
    (only when it is not already H.264 and the file is small enough for the free CPU) so the file matches
    what Telegram plays back reliably. Returns the path to send."""
    info = _av_probe(path)
    if not info["audio"]:
        return path
    video_ok = (info["video"] or "").startswith("h264")
    audio_ok = info["audio"] == "aac" and (info["aprofile"] or "").upper() in ("LC", "")
    if video_ok and audio_ok:
        return path
    try:
        size = os.path.getsize(path)
    except OSError:
        return path
    copy_video = video_ok or size > TG_TRANSCODE_MAX
    dst = os.path.join(tmp, "tg_fix.mp4")
    cmd = ["ffmpeg", "-y", "-i", path]
    cmd += ["-c:v", "copy"] if copy_video else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", dst]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except subprocess.TimeoutExpired:
        log.warning("telegram compat transcode timed out")
        return path
    if r.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 1024:
        log.warning("telegram compat transcode failed: %s", (r.stderr or b"")[-300:])
        return path
    after = _av_probe(dst)
    if not after["audio"]:
        log.warning("telegram compat produced no audio stream, keeping the original")
        return path
    log.info("telegram compat: %s/%s %sdB -> %s/%s %sdB",
             info["video"], info["audio"], info["mean_db"], after["video"], after["audio"], after["mean_db"])
    try:
        os.remove(path)
    except OSError:
        pass
    return dst


GOFILE_URL = "https://upload.gofile.io/uploadfile"
LINK_MAX_BYTES = 1250 * 1024 * 1024  # hard ceiling for the link fallback; the real limit also depends on free disk


def _sweep_tmp(max_age: int = 1800) -> None:
    """Delete leftover dl_/mu_ temp dirs (e.g. from timed-out jobs) so the free disk never fills."""
    base = tempfile.gettempdir()
    try:
        for n in os.listdir(base):
            p = os.path.join(base, n)
            if n[:3] in ("dl_", "mu_") and os.path.isdir(p) and _time.time() - os.path.getmtime(p) > max_age:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def yt_link_budget() -> int:
    """Largest YouTube video+audio (bytes) we try: parts plus merged file need ~2.2x on disk."""
    try:
        free = shutil.disk_usage(tempfile.gettempdir()).free
    except OSError:
        free = 0
    return int(max(0, min(1200 * 1024 * 1024, (free - 300 * 1024 * 1024) / 2.2)))


def upload_gofile(path: str) -> str | None:
    """Upload to Gofile as an anonymous guest (free, no account). Returns the download page or None."""
    from curl_cffi import requests as creq, CurlMime
    try:
        mp = CurlMime()
        mp.addpart(name="file", filename=os.path.basename(path), local_path=path, content_type="video/mp4")
        r = creq.post(GOFILE_URL, multipart=mp, timeout=600)
        d = r.json()
        if r.status_code == 200 and d.get("status") == "ok":
            return d["data"]["downloadPage"]
        log.warning("gofile upload failed: HTTP %s %s", r.status_code, str(d)[:150])
    except Exception:
        log.exception("gofile upload failed")
    return None


def link_fallback(path: str) -> tuple[None, str]:
    """File is over Telegram's cap: send a temporary download link instead."""
    if os.path.getsize(path) > LINK_MAX_BYTES:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        return None, "too_big"
    url = upload_gofile(path)
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    return (None, "link:" + url) if url else (None, "too_big")


def fit_or_link(path: str, tmp: str) -> tuple[str | None, str | None]:
    """Return (path, None) if it fits Telegram; try the compress ladder for modest overshoot, else a link."""
    if os.path.getsize(path) <= MAX_BYTES:
        return path, None
    if os.path.getsize(path) <= 150 * 1024 * 1024:
        for scale, crf in ((480, 28), (360, 32), (240, 35)):
            dst = os.path.join(tmp, f"compressed_{scale}.mp4")
            if compress(path, dst, scale, crf) and os.path.getsize(dst) <= MAX_BYTES:
                return dst, None
    return link_fallback(path)


def download_youtube_post(url: str, tmp: str) -> tuple[list, str | None, str | None]:
    """YouTube community-post image(s) via WARP. Returns (image_paths, caption, err).
    err == 'no_image' when the post has no image; 'fail' on fetch/download errors."""
    from curl_cffi import requests as creq
    if not (warp_up() or wait_warp()):
        return [], None, "fail"
    px = {"https": WARP_PROXY, "http": WARP_PROXY}
    try:
        r = creq.get(url, impersonate="chrome", timeout=45, proxies=px)
        if r.status_code != 200:
            log.warning("yt post fetch HTTP %s: %s", r.status_code, url)
            return [], None, "fail"
        page = r.text
    except Exception as e:
        log.warning("yt post fetch failed: %s", str(e)[:120])
        return [], None, "fail"

    bases = []
    for m in re.finditer(r'"backstageImageRenderer"\s*:\s*\{\s*"image"\s*:\s*\{\s*"thumbnails"\s*:\s*\[(.*?)\]', page):
        urls = re.findall(r'"url"\s*:\s*"(https://yt3\.ggpht\.com/[^"]+)"', m.group(1))
        if urls:
            base = re.sub(r"=s\d.*$", "", urls[-1])
            if base not in bases:
                bases.append(base)
    if not bases:
        mo = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        if mo:
            bases = [re.sub(r"=s\d.*$", "", mo.group(1))]
    if not bases:
        return [], None, "no_image"

    cap = None
    mt = re.search(r'<meta property="og:title" content="([^"]+)"', page)
    if mt:
        cap = (_html.unescape(mt.group(1)).strip()[:1000]) or None

    paths = []
    for i, base in enumerate(bases[:10]):
        for cand in (base + "=s0", base + "=s2048", base + "=s1080"):
            try:
                ir = creq.get(cand, impersonate="chrome", timeout=45, proxies=px)
                if ir.status_code != 200:
                    continue
                c = ir.content
                is_jpg = c[:3] == b"\xff\xd8\xff"
                is_png = c[:8].startswith(b"\x89PNG")
                if not (is_jpg or is_png):
                    continue
                p = os.path.join(tmp, f"img{i}" + (".png" if is_png else ".jpg"))
                with open(p, "wb") as f:
                    f.write(c)
                paths.append(p)
                break
            except Exception as e:
                log.warning("yt post image fetch failed (%s): %s", cand[:60], str(e)[:100])
        else:
            log.warning("yt post image %d could not be fetched", i)
    if not paths:
        return [], cap, "fail"
    return paths, cap, None


def _audio_only_formats(url: str):
    """Best audio-only stream for a link, or ([], None).

    The extractor's answer depends on how the page is requested: with browser impersonation Facebook
    hands back only its progressive 'hd' rendition (video-only for reels), while a plain request still
    exposes the DASH manifest with a separate audio track. So try the variants in turn and use the
    first one that actually offers audio."""
    def _variant_name(o):
        if o.get("proxy"):
            return "warp"
        if o.get("impersonate"):
            return "impersonated"
        return "mobile-UA" if o.get("http_headers") else "plain"

    base = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
            "socket_timeout": 30, "retries": 2, "extractor_retries": 1}
    mobile = "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    variants = [dict(base, impersonate=ImpersonateTarget.from_str("chrome")), dict(base),
                dict(base, http_headers={"User-Agent": mobile})]
    try:
        if warp_up():
            variants.append(dict(base, proxy=WARP_PROXY, http_headers={"User-Agent": mobile}))
    except Exception:
        pass
    for opts in variants:
        cur, info = url, None
        for _hop in range(3):  # share links (facebook.com/share/r/...) resolve to the real post first
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(cur, download=False, process=False)
            except Exception as e:
                log.info("audio fallback: extract failed (%s): %s", _variant_name(opts), str(e)[:100])
                info = None
                break
            if (info.get("formats") or []) or not info.get("url") or info["url"] == cur:
                break
            cur = info["url"]
        fm = (info or {}).get("formats") or []
        auds = [f for f in fm if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
        log.info("audio fallback: %s extraction, %d formats, %d audio-only", _variant_name(opts), len(fm), len(auds))
        if auds:
            auds.sort(key=lambda f: (f.get("ext") != "m4a", -(f.get("abr") or f.get("tbr") or 0)))
            return auds, opts, cur
    return [], None, url


def _fb_manifest_audio(url: str, tmp: str) -> str | None:
    """Facebook's own DASH manifest lists the audio track even when the extractor's format list leaves
    it out. Read the manifest out of the page and pull the audio representation's BaseURL (the whole
    m4a). The page is requested over several routes because Facebook answers differently depending on
    the exit IP: directly, over the WARP tunnel, and via the mbasic surface."""
    import json as _json
    import xml.etree.ElementTree as _ET
    from curl_cffi import requests as _creq

    pages = [url]
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
                               "socket_timeout": 20, "retries": 1, "extractor_retries": 1}) as ydl:
            _info = ydl.extract_info(url, download=False, process=False)
        _resolved = _info.get("url")
        if _resolved and _resolved not in pages:
            pages.append(_resolved)
    except Exception:
        pass
    if "facebook.com" in url:
        pages.append(re.sub(r"https?://(www|m)\.facebook\.com", "https://mbasic.facebook.com", url))

    routes = [None]
    try:
        if warp_up():
            routes.append(WARP_PROXY)
    except Exception:
        pass

    for page_url in pages:
        for proxy in routes:
            tag = ("warp " if proxy else "direct ") + page_url[:60]
            try:
                r = _creq.get(page_url, impersonate="chrome", timeout=45,
                              headers={"Accept-Language": "en-US,en;q=0.9"},
                              proxies={"http": proxy, "https": proxy} if proxy else None)
                page = r.text or ""
            except Exception as e:
                log.info("manifest audio: %s fetch failed: %s", tag, str(e)[:100])
                continue
            m = re.search(r'"dash_manifest_xml_string":"(.*?)","', page, re.S)
            if not m:
                log.info("manifest audio: %s HTTP %s, no manifest (%d bytes)", tag, r.status_code, len(page))
                continue
            try:
                root = _ET.fromstring(_json.loads('"' + m.group(1) + '"'))
            except Exception as e:
                log.warning("manifest audio: %s parse failed: %s", tag, str(e)[:100])
                continue
            ns = "{urn:mpeg:dash:schema:mpd:2011}"
            best = None
            for aset in root.iter(ns + "AdaptationSet"):
                if aset.get("contentType") != "audio":
                    continue
                for rep in aset.iter(ns + "Representation"):
                    for b in rep.iter(ns + "BaseURL"):
                        if b.text:
                            bw = int(rep.get("bandwidth") or 0)
                            if not best or bw > best[0]:
                                best = (bw, b.text)
            if not best:
                log.info("manifest audio: %s manifest has no audio representation", tag)
                continue
            try:
                a = _creq.get(best[1], impersonate="chrome", timeout=120,
                              proxies={"http": proxy, "https": proxy} if proxy else None)
                if a.status_code != 200 or len(a.content) < 1024:
                    log.warning("manifest audio: %s audio download HTTP %s (%d bytes)", tag, a.status_code, len(a.content))
                    continue
            except Exception as e:
                log.warning("manifest audio: %s audio download failed: %s", tag, str(e)[:100])
                continue
            out = os.path.join(tmp, "manifest_audio.m4a")
            with open(out, "wb") as f:
                f.write(a.content)
            info = _av_probe(out)
            if not info["audio"]:
                log.warning("manifest audio: %s downloaded file has no audio stream", tag)
                continue
            log.info("manifest audio: %s -> %d bytes, %s %sdB", tag, len(a.content), info["audio"], info["mean_db"])
            return out
    return None


def _mux_audio_file(video: str, audio: str, tmp: str) -> str | None:
    """Mux an audio file into a video file, copying the video stream. None on failure."""
    dst = os.path.join(tmp, "with_audio.mp4")
    try:
        r = subprocess.run(["ffmpeg", "-y", "-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
                            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                            "-movflags", "+faststart", "-shortest", dst], capture_output=True, timeout=600)
    except subprocess.TimeoutExpired:
        log.warning("mux timed out")
        return None
    if r.returncode != 0 or not os.path.exists(dst) or not _av_probe(dst)["audio"]:
        log.warning("mux failed: %s", (r.stderr or b"")[-300:])
        return None
    return dst


def _mux_missing_audio(path: str, url: str, tmp: str) -> str:
    """The downloaded file has no audio stream (Facebook reels serve a video-only rendition).
    Fetch the site's audio-only stream and mux it in, so a silent file is never delivered."""
    auds, opts, src_url = _audio_only_formats(url)
    if not auds:
        log.warning("audio fallback: no audio-only stream found, delivering as downloaded")
        return path
    aud_id = auds[0]["format_id"]
    o2 = dict(opts, format=aud_id, outtmpl=os.path.join(tmp, "audio_only.%(ext)s"))
    try:
        with yt_dlp.YoutubeDL(o2) as ydl:
            ydl.download([src_url])
    except Exception as e:
        log.warning("audio fallback: audio download failed: %s", str(e)[:120])
        return path
    parts = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("audio_only.")]
    if not parts:
        return path
    dst = _mux_audio_file(path, parts[0], tmp)
    if not dst:
        return path
    log.info("audio fallback: muxed %s into the video (%.1fMB -> %.1fMB)", aud_id,
             os.path.getsize(path) / 1048576, os.path.getsize(dst) / 1048576)
    try:
        os.remove(path)
    except OSError:
        pass
    return dst


def download_and_prepare(url: str) -> tuple[str | None, str | None]:
    """Return (path, None) on success or (None, error_code)."""
    _sweep_tmp()
    tmp = tempfile.mkdtemp(prefix="dl_")
    try:
        if TIKTOK_RE.search(url):
            got = None
            if "/photo/" in url:
                got = download_tiktok_slideshow(url, tmp)
            for api_fn in (() if got else TIKTOK_API_PATHS):
                got = api_fn(url, tmp)
                if got:
                    break
            if not got:  # short links (vm.tiktok.com) can hide a photo post: try the slideshow path too
                got = download_tiktok_slideshow(url, tmp)
            if got:
                return fit_or_link(got, tmp)
        if RD_RE.search(url):
            got = download_reddit(url, tmp)
            if got:
                return fit_or_link(got, tmp)
            shutil.rmtree(tmp, ignore_errors=True)
            return None, "fail"
        if IG_RE.search(url):
            got = download_cobalt(url, tmp)
            if got:
                return fit_or_link(got, tmp)
        outtmpl = os.path.join(tmp, "video.%(ext)s")
        done = False
        if YT_RE.search(url) and (warp_up() or wait_warp()):
            for attempt in range(3):
                _t0 = _time.time()
                try:
                    fmt, known = pick_youtube_format(url)
                    if known and not fmt:
                        log.info("youtube video over the 50MB cap, trying link fallback: %s", url)
                        fmt, known = pick_youtube_format(url, yt_link_budget() or 1)
                        if known and not fmt:
                            shutil.rmtree(tmp, ignore_errors=True)
                            return None, "too_big"
                    # aria2c disabled 2026-12-02: it exits code 28 over the WARP HTTP proxy (attempts 1-2 fail),
                    # native fallback (attempt 3) is what succeeded, and it made downloads slower (136.8s vs 106.7s).
                    wopts = ydl_opts_warp(outtmpl, aria2=False)
                    if fmt:
                        wopts["format"] = fmt
                    cached = _yt_info.pop(url, None)
                    with yt_dlp.YoutubeDL(wopts) as ydl:
                        if cached and _time.time() - cached[0] < 120 and fmt:
                            try:
                                ydl.process_ie_result(copy.deepcopy(cached[1]), download=True)
                            except Exception:
                                log.warning("reusing extracted info failed, extracting again", exc_info=True)
                                ydl.download([url])
                        else:
                            ydl.download([url])
                    done = any(f.startswith("video.") for f in os.listdir(tmp))
                except Exception as _e:
                    log.exception("youtube via WARP failed (attempt %d): %s", attempt + 1, url)
                    if re.search(r"does not have a|Unsupported URL|Video unavailable|Private video|has been removed|members-only|is not a valid URL|age-restricted|Premieres in|live event will begin", str(_e), re.I):
                        log.info("youtube error not fixable by WARP rotation, failing fast")
                        shutil.rmtree(tmp, ignore_errors=True)
                        return None, "fail"
                log.info("youtube via WARP %s in %.1fs (attempt %d)", "ok" if done else "FAILED", _time.time() - _t0, attempt + 1)
                _warp_stats[0 if done else 1] += 1
                if done:
                    break
                for f in os.listdir(tmp):
                    try:
                        os.remove(os.path.join(tmp, f))
                    except OSError:
                        pass
                if attempt < 2:
                    rotate_warp()
            if not done:
                threading.Thread(target=warp_probe, args=("after-fail",), daemon=True).start()
        if not done:
            with yt_dlp.YoutubeDL(ydl_opts(outtmpl)) as ydl:
                ydl.download([url])
        files = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("video.")]
        if not files:
            return None, "fail"
        path = max(files, key=os.path.getsize)
        if not YT_RE.search(url):
            # A silent file must never be delivered: if the download came back video-only (Facebook
            # reels serve a video-only 'hd'), mux the site's audio stream in, then make the codecs
            # Telegram plays back reliably (AAC-LC audio; H.264 video when the file is small).
            if not _av_probe(path)["audio"]:
                path = _mux_missing_audio(path, url, tmp)
            if not _av_probe(path)["audio"] and "facebook.com" in url:
                _fa = _fb_manifest_audio(url, tmp)
                if _fa:
                    path = _mux_audio_file(path, _fa, tmp) or path
            path = _tg_compat(path, tmp)
        return fit_or_link(path, tmp)
    except Exception:
        log.exception("download failed for %s", url)
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "fail"


def _meta(html: str, key: str) -> str | None:
    m = (re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(key), html)
         or re.search(r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="%s"' % re.escape(key), html))
    return _html.unescape(m.group(1)).strip() if m else None


def music_info(url: str) -> tuple[dict | None, str | None]:
    """Return ({title, artist, duration}, None) or (None, 'kind'|'fail') for a Spotify/Anghami track link."""
    from curl_cffi import requests as creq
    try:
        if SPOTIFY_RE.search(url):
            m = re.search(r"open\.spotify\.com/(?:intl-[a-z]+/)?(track|album|playlist|artist|episode|show)/([A-Za-z0-9]+)", url)
            if not m:
                return None, "fail"
            if m.group(1) != "track":
                return None, "kind"
            t = creq.get(f"https://open.spotify.com/track/{m.group(2)}", headers={"User-Agent": "Twitterbot/1.0"}, timeout=30).text
            title = _meta(t, "og:title")
            desc = _meta(t, "og:description") or ""
            artist = _meta(t, "music:musician_description") or (desc.split("\u00b7")[0].strip() if desc else "")
            dur = _meta(t, "music:duration")
            if not title:
                return None, "fail"
            return {"title": title, "artist": artist, "duration": int(dur) if dur and dur.isdigit() else None}, None
        # Anghami: the app page is behind a bot challenge, the lyrics page for the same song id is not.
        m = re.search(r"anghami\.com/(song|album|playlist|artist)/(\d+)", url)
        if not m:
            return None, "fail"
        if m.group(1) != "song":
            return None, "kind"
        t = creq.get(f"https://kalimat.anghami.com/lyrics/{m.group(2)}", impersonate="chrome", timeout=30).text
        page_title = _html.unescape((re.findall(r"<title>([^<]*)", t) or [""])[0]).replace("\u200f", "").strip()
        title, artist = None, ""
        mm = re.match(r"(.+) - (.+)$", page_title)
        if mm and "Lyrics" not in page_title and "\u0643\u0644\u0645\u0627\u062a" not in page_title:
            title, artist = mm.group(1).strip(), mm.group(2).strip()
        else:
            og = _meta(t, "og:title")
            mt = re.search(r"Lyrics to (.+) by (.+?)\s*$", _meta(t, "og:description") or "")
            if mt:
                title, artist = mt.group(1).strip(), mt.group(2).strip()
            elif og:
                title = og
        dur = _meta(t, "music:duration")
        if not title:
            return None, "fail"
        return {"title": title, "artist": artist, "duration": int(dur) if dur and dur.isdigit() else None}, None
    except Exception:
        log.exception("music_info failed for %s", url)
        return None, "fail"


def _norm_words(x: str) -> set:
    return set(re.findall(r"\w+", x.lower()))


def download_music(url: str) -> tuple[str | None, dict | None, str | None]:
    """Spotify/Anghami track -> best matching YouTube audio (m4a). Returns (path, info, err)."""
    info, err = music_info(url)
    if not info:
        return None, None, err
    tmp = tempfile.mkdtemp(prefix="mu_")
    try:
        q = f"{info['artist']} {info['title']}".strip()
        base = {"quiet": True, "noprogress": True, "noprogress": True, "no_warnings": True, "socket_timeout": 30, "retries": 3, "noplaylist": True}
        proxies = [WARP_PROXY] if (warp_up() or wait_warp()) else []
        proxies.append(None)  # direct as last resort
        want = _norm_words(info["title"]) | _norm_words(info["artist"])
        for proxy in proxies:
            try:
                o = dict(base, extract_flat=True)
                if proxy:
                    o["proxy"] = proxy
                with yt_dlp.YoutubeDL(o) as ydl:
                    res = ydl.extract_info(f"ytsearch8:{q} audio", download=False)
                best, best_score = None, -1e9
                for e in (res or {}).get("entries", []) or []:
                    if not e or not e.get("id"):
                        continue
                    words = _norm_words((e.get("title") or "") + " " + (e.get("channel") or e.get("uploader") or ""))
                    score = 3.0 * len(want & words) / max(len(want), 1)
                    d = e.get("duration")
                    if info["duration"] and d:
                        diff = abs(d - info["duration"])
                        if diff > 8:
                            continue
                        score += 2.0 - diff / 4.0
                    elif info["duration"]:
                        continue
                    low = (e.get("title") or "").lower()
                    if any(w in low for w in ("live", "cover", "remix", "karaoke", "lyrics video", "slowed", "sped")) \
                            and not any(w in info["title"].lower() for w in ("live", "cover", "remix")):
                        score -= 1.5
                    if "topic" in (e.get("channel") or e.get("uploader") or "").lower() or "official" in low:
                        score += 0.5
                    if score > best_score:
                        best, best_score = e, score
                if not best or best_score < 1.5:
                    continue
                o2 = dict(base, outtmpl=os.path.join(tmp, "audio.%(ext)s"),
                          format="bestaudio[ext=m4a]/bestaudio/best")
                if proxy:
                    o2["proxy"] = proxy
                with yt_dlp.YoutubeDL(o2) as ydl:
                    ydl.download(["https://www.youtube.com/watch?v=" + best["id"]])
                files = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("audio.")]
                if not files:
                    continue
                path = max(files, key=os.path.getsize)
                if not path.endswith(".m4a"):
                    dst = os.path.join(tmp, "audio_conv.m4a")
                    r = subprocess.run(["ffmpeg", "-y", "-i", path, "-vn", "-c:a", "aac", "-b:a", "128k", dst], capture_output=True)
                    if r.returncode == 0 and os.path.exists(dst):
                        path = dst
                if os.path.getsize(path) > MAX_BYTES:
                    dst = os.path.join(tmp, "audio_small.m4a")
                    subprocess.run(["ffmpeg", "-y", "-i", path, "-vn", "-c:a", "aac", "-b:a", "96k", dst], capture_output=True)
                    if os.path.exists(dst) and os.path.getsize(dst) <= MAX_BYTES:
                        path = dst
                    else:
                        return None, info, "too_big"
                return path, info, None
            except Exception:
                log.exception("music via %s failed for %s", proxy or "direct", url)
        shutil.rmtree(tmp, ignore_errors=True)
        return None, info, "fail"
    except Exception:
        log.exception("download_music failed for %s", url)
        shutil.rmtree(tmp, ignore_errors=True)
        return None, info, "fail"


async def handle_music(update: Update, url: str) -> None:
    src = "سبوتيفاي" if SPOTIFY_RE.search(url) else "أنغامي"
    platform = "spotify" if SPOTIFY_RE.search(url) else "anghami"
    status = await update.message.reply_text(MSG_WORKING)
    await update.message.chat.send_action(ChatAction.UPLOAD_VOICE)
    path, info, err = await asyncio.to_thread(download_music, url)
    if err == "kind":
        await status.edit_text(MSG_MUSIC_KIND)
        return
    if err == "too_big":
        _record(False, platform)
        await status.edit_text(MSG_TOO_BIG)
        return
    if err or not path:
        _record(False, platform)
        await status.edit_text(MSG_MUSIC_FAIL)
        return
    _record(True, platform)
    try:
        with open(path, "rb") as f:
            await update.message.reply_audio(audio=f, title=info["title"], performer=info["artist"] or None,
                                             duration=info.get("duration"), caption=MSG_MUSIC_NOTE.format(src=src))
        _sent(True, path)
        log.info("timing: upload %.1fs, %.1fMB (%s)", _time.time() - _t_send, os.path.getsize(path) / 1048576, platform)
        await status.delete()
    except Exception:
        _sent(False, path)
        log.exception("music send failed")
        await status.edit_text(MSG_MUSIC_FAIL)
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def handle_youtube_post(update: Update, url: str) -> None:
    platform = "youtube"
    status = await update.message.reply_text(MSG_IMG_WORKING)
    await update.message.chat.send_action(ChatAction.UPLOAD_PHOTO)
    tmp = tempfile.mkdtemp()
    try:
        try:
            paths, cap, err = await asyncio.wait_for(asyncio.to_thread(download_youtube_post, url, tmp), timeout=150)
        except asyncio.TimeoutError:
            log.warning("yt post timed out: %s", url)
            paths, cap, err = [], None, "fail"
        if err == "no_image":
            _record(False, platform)
            await status.edit_text(MSG_POST_NO_IMAGE)
            return
        if err or not paths:
            _record(False, platform)
            await status.edit_text(MSG_FAIL)
            return
        _record(True, platform)
        try:
            if len(paths) == 1:
                if USE_LOCAL_API:
                    await update.message.reply_photo(photo=pathlib.Path(paths[0]), caption=cap)
                else:
                    with open(paths[0], "rb") as f:
                        await update.message.reply_photo(photo=f, caption=cap)
            else:
                from telegram import InputMediaPhoto
                media = []
                for i, p in enumerate(paths):
                    # PTB media objects are immutable: caption must be set at construction, not assigned later.
                    caption = cap if (i == 0 and cap) else None
                    if USE_LOCAL_API:
                        media.append(InputMediaPhoto(media=pathlib.Path(p), caption=caption))
                    else:
                        media.append(InputMediaPhoto(media=open(p, "rb"), caption=caption))
                await update.message.reply_media_group(media=media)
            _sent(True, paths[0])
            await status.delete()
        except Exception:
            _sent(False, paths[0])
            log.exception("post photo send failed")
            await status.edit_text(MSG_FAIL)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    urls = URL_RE.findall(text)
    supported = next((u for u in urls if SUPPORTED.search(u)), None)
    if not urls:
        await update.message.reply_text(MSG_NO_LINK)
        return
    if not supported:
        await update.message.reply_text(MSG_UNSUPPORTED)
        return
    if YT_POST_RE.search(supported):
        try:
            _seen_user(update.effective_user.id)
        except Exception:
            pass
        await handle_youtube_post(update, supported)
        return
    if YT_NOT_VIDEO_RE.search(supported):
        await update.message.reply_text(MSG_NOT_VIDEO)
        return

    try:
        _seen_user(update.effective_user.id)
    except Exception:
        pass
    if SPOTIFY_RE.search(supported) or ANGHAMI_RE.search(supported):
        await handle_music(update, supported)
        return

    status = await update.message.reply_text(MSG_WORKING)
    await update.message.chat.send_action(ChatAction.UPLOAD_VIDEO)
    _t_dl = _time.time()
    try:
        path, err = await asyncio.wait_for(asyncio.to_thread(download_and_prepare, supported), timeout=900)
    except asyncio.TimeoutError:
        log.warning("download timed out after 900s: %s", supported)
        path, err = None, "fail"
    platform = ("tiktok" if TIKTOK_RE.search(supported) else
                "instagram" if IG_RE.search(supported) else
                "youtube" if YT_RE.search(supported) else
                "reddit" if RD_RE.search(supported) else "other")
    if err and err.startswith("link:"):
        _record(True, platform)
        await status.edit_text(MSG_LINK.format(url=err[5:]))
        return
    if err == "too_big":
        _record(False, platform)
        await status.edit_text(MSG_TOO_BIG)
        return
    if err or not path:
        _record(False, platform)
        await status.edit_text(MSG_FAIL)
        return
    _record(True, platform)
    _t_send = _time.time()
    log.info("timing: download+prepare %.1fs (%s)", _t_send - _t_dl, platform)
    _ai = _av_probe(path)
    log.info("delivery: %s | %s | %s/%s(%s) %sdB | %.1fMB",
             platform, supported, _ai["video"], _ai["audio"], _ai["aprofile"], _ai["mean_db"],
             os.path.getsize(path) / 1048576)
    try:
        if USE_LOCAL_API:
            await update.message.reply_video(video=pathlib.Path(path), supports_streaming=True)
        else:
            with open(path, "rb") as f:
                await update.message.reply_video(video=f, supports_streaming=True)
        _sent(True, path)
        await status.delete()
    except Exception:
        _sent(False, path)
        log.exception("send failed")
        await status.edit_text(MSG_FAIL)
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(MSG_START)






SELFTEST_MAX_SECS = 600          # 10 minutes
SELFTEST_MAX_BYTES = 200 * 1024 * 1024  # 200MB: a selftest must never fill /tmp again


def _selftest_guard(url: str) -> str | None:
    """Refuse a selftest download that is longer or bigger than the free disk can take.
    Returns a reason string to refuse, or None to proceed."""
    if not SUPPORTED.search(url):
        return None
    o = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
         "socket_timeout": 20, "retries": 1, "extractor_retries": 1}
    try:
        with yt_dlp.YoutubeDL(o) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
    except Exception as e:
        log.info("selftest guard: could not pre-check %s (%s), proceeding", url, str(e)[:100])
        return None
    dur = info.get("duration") or 0
    if dur and dur > SELFTEST_MAX_SECS:
        return "duration %ss > %ss" % (int(dur), SELFTEST_MAX_SECS)
    best = 0
    for f in (info.get("formats") or []):
        best = max(best, f.get("filesize") or f.get("filesize_approx") or 0)
    if best and best > SELFTEST_MAX_BYTES:
        return "size ~%dMB > %dMB" % (best // 1048576, SELFTEST_MAX_BYTES // 1048576)
    return None


def run_health_server() -> None:
    port = int(os.environ.get("PORT") or os.environ.get("HEALTH_PORT") or "0")
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/bot-stats-8bad075aeeda65e5ec15a9ea05fd47a0"):
                import json as _json
                body = _json.dumps(_stats()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/dl-selftest-8bad075aeeda65e5ec15a9ea05fd47a0"):
                import json as _json
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                u = (q.get("u") or [""])[0]
                res = {"url": u}
                _dbg = (q.get("dbg") or [""])[0]
                if _dbg == "html":
                    import re as _re
                    from curl_cffi import requests as _creq
                    _ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    try:
                        _r = _creq.get(u, impersonate="chrome", headers={"Accept-Language": "en-US,en;q=0.9"}, timeout=45)
                        _h = _r.text or ""
                        res["http"] = _r.status_code
                        res["len"] = len(_h)
                        for _k in ("dash_manifest", "playable_url", "audio_playable_url", "audio/mp4",
                                   "representation_id", "video_id", "browser_native_hd_url", "browser_native_sd_url"):
                            res[_k] = _h.count(_k)
                        _m = _re.search(r'"audio[^"]{0,40}"', _h)
                        res["audio_hint"] = _m.group(0) if _m else None
                    except Exception as _e:
                        res["dbg_err"] = str(_e)[:200]
                    body = _json.dumps(res).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if _dbg.startswith("formats"):
                    _o = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
                          "socket_timeout": 30, "retries": 2, "extractor_retries": 1}
                    if _dbg == "formats_plain":
                        pass
                    elif _dbg == "formats_warp":
                        _o["proxy"] = WARP_PROXY
                    else:
                        _o["impersonate"] = ImpersonateTarget.from_str("chrome")
                    try:
                        with yt_dlp.YoutubeDL(_o) as _ydl:
                            _info = _ydl.extract_info(u, download=False, process=False)
                        res["extractor"] = _info.get("extractor")
                        res["resolved"] = str(_info.get("url") or "")[:200]
                        res["formats"] = [{"id": f.get("format_id"), "ext": f.get("ext"), "v": f.get("vcodec"),
                                           "a": f.get("acodec"), "w": f.get("width"), "h": f.get("height")}
                                          for f in (_info.get("formats") or [])]
                    except Exception as _e:
                        res["dbg_err"] = str(_e)[:200]
                    body = _json.dumps(res).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                _refused = _selftest_guard(u)
                if _refused:
                    res.update({"err": "selftest_refused", "guard": _refused})
                elif SUPPORTED.search(u):
                    t0 = _time.time()
                    path = None
                    if YT_POST_RE.search(u):
                        tmp2 = tempfile.mkdtemp()
                        try:
                            _paths, _cap, err = download_youtube_post(u, tmp2)
                            res.update({"images": len(_paths),
                                        "mb": round(sum(os.path.getsize(p) for p in _paths) / 1048576, 2) if _paths else 0})
                        finally:
                            shutil.rmtree(tmp2, ignore_errors=True)
                    elif SPOTIFY_RE.search(u) or ANGHAMI_RE.search(u):
                        path, _info, err = download_music(u)
                    else:
                        path, err = download_and_prepare(u)
                    res.update({"err": err, "secs": round(_time.time() - t0, 1)})
                    if path:
                        res["mb"] = round(os.path.getsize(path) / 1048576, 2)
                        try:
                            res["streams"] = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
                                                            capture_output=True, text=True, timeout=30).stdout.split()
                        except Exception:
                            pass
                        _ai = _av_probe(path)
                        res["codecs"] = {"video": _ai["video"], "audio": _ai["audio"],
                                         "aprofile": _ai["aprofile"], "mean_db": _ai["mean_db"]}
                        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
                    _sweep_tmp(900)
                body = _json.dumps(res).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


async def _note_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    _wd["last_update"] = _time.time()


def watchdog_loop() -> None:
    """Self-heal: if Telegram polling silently stalls (Bot API unreachable, or updates pile up unread), exit so Render restarts us."""
    import json as _json
    _time.sleep(90)
    base = ("http://127.0.0.1:8081" if USE_LOCAL_API else "https://api.telegram.org") + "/bot" + TOKEN
    def call(m):
        with urllib.request.urlopen(base + "/" + m, timeout=20) as r:
            return _json.loads(r.read().decode())
    while True:
        try:
            call("getMe")
            _wd["fails"] = 0
            try:
                n = int(call("getWebhookInfo").get("result", {}).get("pending_update_count", 0))
            except Exception:
                n = 0
            _wd["pending"] = n
            _wd["stuck"] = _wd["stuck"] + 1 if n >= 3 else 0
        except Exception as e:
            _wd["fails"] += 1
            log.warning("watchdog getMe failed (%d): %s", _wd["fails"], str(e)[:100])
        _wd["checks"] += 1
        if _wd["fails"] >= 5 or _wd["stuck"] >= 6:
            log.error("watchdog: polling looks stuck (fails=%d stuck=%d pending=%d), exiting for restart", _wd["fails"], _wd["stuck"], _wd["pending"])
            os._exit(1)
        _time.sleep(60)


def main() -> None:
    if os.environ.get("PORT") or os.environ.get("HEALTH_PORT"):
        threading.Thread(target=run_health_server, daemon=True).start()
    builder = Application.builder().token(TOKEN).concurrent_updates(True)
    if USE_LOCAL_API:
        builder = (builder.base_url("http://127.0.0.1:8081/bot").base_file_url("http://127.0.0.1:8081/file/bot")
                   .local_mode(True).read_timeout(600).write_timeout(600).connect_timeout(30))
        log.info("using LOCAL Bot API server (uploads up to 2GB, capped at %dMB)", MAX_BYTES // 1048576)
    app = builder.build()
    app.add_handler(TypeHandler(Update, _note_update), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    threading.Thread(target=lambda: (_time.sleep(45), warp_probe("startup")), daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    log.info("bot starting")
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
