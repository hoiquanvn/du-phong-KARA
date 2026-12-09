# pip install yt-dlp flask
# chay: python3 resolve_server.py

import os
import shutil
from urllib.parse import urlparse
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


def parse_proxy(proxy_url):
    # Tach "http://user:pass@host:port" thanh tung phan de app dung lam proxy khi phat video
    if not proxy_url:
        return None
    try:
        p = urlparse(proxy_url)
        return {
            "host": p.hostname,
            "port": p.port,
            "username": p.username,
            "password": p.password,
        }
    except Exception:
        return None


@app.route("/resolve")
def resolve():
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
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
    ydl_opts["extractor_args"] = {"youtube": {"player_client": ["android", "ios"]}}
    # Bo qua loi "Requested format is not available" (yt-dlp tu chon dinh dang mac dinh
    # va bao loi neu khong khop) - minh tu chon dinh dang trong pick_streams() roi
    ydl_opts["ignore_no_formats_error"] = True
    # Gioi han thoi gian cho MOI proxy: neu 1 proxy "treo"/khong phan hoi thi bo qua nhanh,
    # khong de dong dap lai nhieu giay cho tung proxy roi cong don vuot qua timeout cua app.
    ydl_opts["socket_timeout"] = 6

    # YTDLP_PROXY co the chua nhieu proxy cach nhau boi dau phay (,)
    # vd: "http://u1:p1@host1:port1,http://u2:p2@host2:port2"
    proxy_list_raw = os.environ.get("YTDLP_PROXY", "")
    proxy_list = [p.strip() for p in proxy_list_raw.split(",") if p.strip()]
    # Chi thu toi da 5 proxy dau tien: moi proxy toi da ~6s (socket_timeout), nen
    # toi da ~30s cho ca so - van nam trong thoi gian app cho (xem BackupResolver.kt)
    candidates = proxy_list[:5] if proxy_list else [None]  # None = khong dung proxy

    last_info = None   # ket qua extract gan nhat (de debug neu that bai het)
    last_error = None
    video, audio = None, None
    found = False
    used_proxy = None  # proxy nao da lay duoc link thanh cong (de app dung lai khi phat)

    for proxy_url in candidates:
        attempt_opts = dict(ydl_opts)
        if proxy_url:
            attempt_opts["proxy"] = proxy_url
        try:
            with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            last_info = info
            video, audio = pick_streams(info, max_height)
            if video:
                found = True
                used_proxy = proxy_url
                break  # thanh cong, dung lai
        except Exception as e:
            last_error = str(e)
            continue

    if not found:
        if last_info is None:
            return jsonify({"error": last_error or "all proxies failed"}), 502
        # co ket qua extract nhung khong co luong phu hop -> tra debug
        debug_formats = [
            {
                "itag": f.get("format_id"),
                "ext": f.get("ext"),
                "height": f.get("height"),
                "vcodec": f.get("vcodec"),
                "acodec": f.get("acodec"),
                "protocol": f.get("protocol"),
            }
            for f in last_info.get("formats", [])
        ]
        return jsonify({"error": "no suitable video stream", "debug_formats": debug_formats}), 404

    # Link video YouTube tra ve bi "khoa" theo dung IP da dung de lay link (tham so &ip=... trong URL).
    # Neu da dung proxy de lay link, app PHAI phat video cung qua proxy do thi moi xem duoc,
    # nen tra them thong tin proxy de app cau hinh khi phat.
    return jsonify({
        "videoUrl": video.get("url"),
        "audioUrl": audio.get("url") if audio else None,
        "height": video.get("height", max_height),
        "proxy": parse_proxy(used_proxy),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055)
