# pip install yt-dlp flask
# chay: python3 resolve_server.py

import os
import shutil
import hashlib
from flask import Flask, request, jsonify
import yt_dlp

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


def proxy_info(device_id: str):
    if not PROXY_USER or not PROXY_PASS:
        return None
    return {
        "host": PROXY_HOST,
        "port": port_for_device(device_id),
        "username": PROXY_USER,
        "password": PROXY_PASS,
    }


@app.route("/resolve")
def resolve():
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
    device_id = request.args.get("device", "")  # ma rieng cua tung TV box, app gui len
    if not video_id:
        return jsonify({"error": "missing id"}), 400

    url = f"https://www.youtube.com/watch?v={video_id}"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        # yt-dlp tu chon client (android/ios/web...) ben trong, khong can khai bao them
    }
    if COOKIE_FILE:
        ydl_opts["cookiefile"] = COOKIE_FILE
    # android/ios hien bi YouTube doi "PO Token" nen chi tra ve anh storyboard (khong co video that).
    # android_vr hien chua bi doi PO Token nen van tra ve duoc link video truc tiep.
    ydl_opts["extractor_args"] = {"youtube": {"player_client": ["android_vr"]}}
    # Bo qua loi "Requested format is not available" (yt-dlp tu chon dinh dang mac dinh
    # va bao loi neu khong khop) - minh tu chon dinh dang trong pick_streams() roi
    ydl_opts["ignore_no_formats_error"] = True
    # Gioi han thoi gian cho proxy: neu "treo"/khong phan hoi thi bao loi nhanh
    ydl_opts["socket_timeout"] = 10

    proxy_url = build_proxy_url(device_id)
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

    video, audio = pick_streams(info, max_height)

    if not video:
        # co ket qua extract nhung khong co luong phu hop -> tra debug
        # (debug_count_raw: tong so format YouTube/yt-dlp tra ve TRUOC khi loc,
        #  de biet la do loc qua gat hay do ngay tu dau da khong co format nao)
        debug_formats = [
            {
                "itag": f.get("format_id"),
                "ext": f.get("ext"),
                "height": f.get("height"),
                "vcodec": f.get("vcodec"),
                "acodec": f.get("acodec"),
                "protocol": f.get("protocol"),
            }
            for f in info.get("formats", [])
        ]
        return jsonify({
            "error": "no suitable video stream",
            "debug_formats": debug_formats,
            "debug_count_raw": len(info.get("formats", [])),
            "debug_info_keys": list(info.keys()) if isinstance(info, dict) else None,
        }), 404
        return jsonify({"error": "no suitable video stream", "debug_formats": debug_formats}), 404

    # Link video YouTube tra ve bi "khoa" theo dung IP da dung de lay link (tham so &ip=... trong URL).
    # App PHAI phat video cung qua DUNG proxy/port nay thi moi xem duoc, nen tra lai thong tin proxy.
    return jsonify({
        "videoUrl": video.get("url"),
        "audioUrl": audio.get("url") if audio else None,
        "height": video.get("height", max_height),
        "proxy": proxy_info(device_id),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055)
