# pip install yt-dlp flask requests
# chay: python3 resolve_server.py

import os
import shutil
import hashlib
import time
from flask import Flask, request, jsonify, Response
import yt_dlp
import requests

app = Flask(__name__)

# Tren Render: Secret File duoc dat o /etc/secrets/cookies.txt (chi doc)
# Tren may ca nhan: dat file cookies.txt cung thu muc voi file nay
COOKIE_SOURCE_PATHS = ["/etc/secrets/cookies.txt", "cookies.txt"]
_source = next((p for p in COOKIE_SOURCE_PATHS if os.path.exists(p)), None)

COOKIE_FILE = None
if _source:
    # yt-dlp can ghi lai file cookie -> copy sang noi ghi duoc (/tmp)
    writable_path = "/tmp/cookies.txt"
    try:
        shutil.copyfile(_source, writable_path)
        COOKIE_FILE = writable_path
    except Exception as e:
        print(f"Khong copy duoc cookie: {e}")
        COOKIE_FILE = None

DIRECT_PROTOCOLS = ("https", "http")  # loai bo m3u8_native, http_dash_segments...

def is_direct(f):
    # chi nhan luong tai truc tiep (videoplayback?...), khong nhan HLS/DASH manifest
    proto = f.get("protocol") or ""
    url = f.get("url") or ""
    if proto not in DIRECT_PROTOCOLS:
        return False
    if ".m3u8" in url or "/manifest/" in url:
        return False
    return True

def pick_streams(info, max_height=720):
    formats = info.get("formats", [])
    video = None
    audio = None
    muxed = None  # luong da ghep san ca hinh+tieng (vd itag 18)

    for f in formats:
        if not is_direct(f):
            continue
        has_v = f.get("vcodec") not in (None, "none")
        has_a = f.get("acodec") not in (None, "none")
        h = f.get("height") or 0

        if has_v and not has_a and f.get("ext") == "mp4":
            if h and h <= max_height:
                if video is None or h > (video.get("height") or 0):
                    video = f
        elif has_a and not has_v and f.get("ext") == "m4a":
            abr = f.get("abr") or 0
            cur = audio.get("abr") if audio else None
            if audio is None or abs(abr - 128) < abs((cur or 0) - 128):
                audio = f
        elif has_v and has_a and f.get("ext") == "mp4":
            if h and h <= max_height:
                if muxed is None or h > (muxed.get("height") or 0):
                    muxed = f

    if video:
        return video, audio

    if muxed:
        # Luong da ghep san: dung lam videoUrl, khong can audioUrl rieng
        return muxed, None

    return None, None


# ---- Cau hinh proxy DataImpulse (mobile, sticky) ----
# Dien usertname/password tu dashboard DataImpulse vao bien moi truong tren Render:
#   PROXY_HOST = gw.dataimpulse.com
#   PROXY_USER = 0bd774fe4fafe0e25808
#   PROXY_PASS = df0afa2c732591e8
# (sticky duoc chon bang SO PORT, port 10000-20000, moi port = 1 IP rieng ~30 phut)
#
# QUAN TRONG: da kiem chung thuc te la kieu "sticky theo port" cua DataImpulse CHI dam bao
# cung 1 IP cho cac ket noi tu CUNG 1 nguon (vd: chi cung may chu Render nay), KHONG dam bao
# cung IP giua 2 nguon khac nhau (vd: may chu Render va dien thoai/TV box cua nguoi dung) du
# dung chung port/tai khoan. Vi vay KHONG the de app ket noi thang toi proxy nay nua (se bi
# YouTube tra ve 403 do IP khong khop voi IP da "khoa" trong URL luc server lay link). Thay
# vao do: CHINH SERVER NAY tu tai video qua proxy (route /stream ben duoi) roi chuyen tiep
# (relay) du lieu ve cho app - app chi can ket noi toi may chu nay nhu 1 URL HTTP binh thuong,
# khong can biet gi ve proxy nua.
PROXY_HOST = os.environ.get("PROXY_HOST", "gw.dataimpulse.com")
PROXY_USER = os.environ.get("PROXY_USER", "")
PROXY_PASS = os.environ.get("PROXY_PASS", "")
STICKY_PORT_MIN = 10000
STICKY_PORT_MAX = 20000  # DataImpulse ho tro sticky tren dai port nay


def port_for_device(device_id: str) -> int:
    """
    Moi thiet bi (TV box) duoc gan 1 PORT CO DINH, suy ra tu ma thiet bi (hash),
    nen moi box luon dung lai DUNG 1 IP di dong rieng (trong 1 phien ~30 phut),
    khong bi dong chung IP voi box khac - khong can dang ky tay tung box.
    """
    if not device_id:
        return STICKY_PORT_MIN
    digest = hashlib.md5(device_id.encode("utf-8")).hexdigest()
    span = STICKY_PORT_MAX - STICKY_PORT_MIN + 1
    return STICKY_PORT_MIN + (int(digest, 16) % span)


def build_proxy_url(device_id: str):
    if not PROXY_USER or not PROXY_PASS:
        return None
    port = port_for_device(device_id)
    return f"http://{PROXY_USER}:{PROXY_PASS}@{PROXY_HOST}:{port}"


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# Cache ngan de khong phai goi yt-dlp lai cho moi lan /stream (ExoPlayer co the "mo lai" /
# seek nhieu lan cho CUNG 1 video trong vai chuc giay). URL da ky (sig/expire) cua YouTube
# song duoc hang gio, nen cache vai phut la an toan va khong lam video bi "cu".
_resolve_cache = {}
RESOLVE_CACHE_TTL = 300  # giay


def do_resolve(video_id: str, max_height: int, device_id: str):
    """Goi yt-dlp thuc su. Tra ve (video_format, audio_format, proxy_url)."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    if COOKIE_FILE:
        ydl_opts["cookiefile"] = COOKIE_FILE
    # android/ios hien bi YouTube doi "PO Token" nen chi tra ve anh storyboard (khong co video that).
    # android_vr hien chua bi doi PO Token nen van tra ve duoc link video truc tiep.
    ydl_opts["extractor_args"] = {"youtube": {"player_client": ["android_vr"]}}
    ydl_opts["ignore_no_formats_error"] = True
    ydl_opts["socket_timeout"] = 10

    proxy_url = build_proxy_url(device_id)
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    video, audio = pick_streams(info, max_height)
    return video, audio, proxy_url


def do_resolve_cached(video_id: str, max_height: int, device_id: str):
    cache_key = f"{video_id}:{max_height}:{device_id}"
    now = time.time()
    cached = _resolve_cache.get(cache_key)
    if cached and now - cached[0] < RESOLVE_CACHE_TTL:
        return cached[1], cached[2], cached[3]
    video, audio, proxy_url = do_resolve(video_id, max_height, device_id)
    if video:
        _resolve_cache[cache_key] = (now, video, audio, proxy_url)
    return video, audio, proxy_url


@app.route("/resolve")
def resolve():
    """Chi de kiem tra video co ton tai/co dinh dang phu hop khong (dung cho debug/prefetch).
    App KHONG dung videoUrl tra ve o day de phat nua - app phat qua route /stream ben duoi."""
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
    device_id = request.args.get("device", "")
    if not video_id:
        return jsonify({"error": "missing id"}), 400

    try:
        video, audio, proxy_url = do_resolve_cached(video_id, max_height, device_id)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

    if not video:
        debug_formats = []
        return jsonify({
            "error": "no suitable video stream",
            "debug_formats": debug_formats,
        }), 404

    return jsonify({
        "videoUrl": video.get("url"),
        "audioUrl": audio.get("url") if audio else None,
        "height": video.get("height", max_height),
        "hasProxy": bool(proxy_url),
    })


@app.route("/stream")
def stream():
    """App goi THANG route nay de phat. Server tu tai video qua proxy (neu co) va chuyen
    tiep du lieu ve app - IP luc 'lay link' (yt-dlp) va IP luc 'tai that' (requests.get ben
    duoi) la CUNG MOT NOI (chinh server nay), nen khong con bi YouTube tra ve 403 do lech IP
    nhu khi de app tu ket noi proxy truoc day."""
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
    device_id = request.args.get("device", "")
    if not video_id:
        return "missing id", 400

    try:
        video, audio, proxy_url = do_resolve_cached(video_id, max_height, device_id)
    except Exception as e:
        return f"resolve error: {e}", 502

    if not video:
        return "no suitable video stream", 404

    target_url = video.get("url")

    fwd_headers = {"User-Agent": USER_AGENT}
    range_header = request.headers.get("Range")
    if range_header:
        fwd_headers["Range"] = range_header

    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    try:
        upstream = requests.get(
            target_url,
            headers=fwd_headers,
            proxies=proxies,
            stream=True,
            timeout=30,
        )
    except Exception as e:
        return f"upstream error: {e}", 502

    # Link bi loi/het han (vd 403/404 tu YouTube): xoa cache de lan sau lay link moi,
    # thay vi cu phat lai link hong nay nhieu lan.
    if upstream.status_code in (403, 404):
        cache_key = f"{video_id}:{max_height}:{device_id}"
        _resolve_cache.pop(cache_key, None)

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    resp_headers = {}
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]
    resp_headers.setdefault("Accept-Ranges", "bytes")

    return Response(generate(), status=upstream.status_code, headers=resp_headers)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055)
