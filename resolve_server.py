# pip install yt-dlp flask requests
# chay: python3 resolve_server.py

import os
import shutil
import hashlib
import time
import uuid
import threading
from flask import Flask, request, jsonify, Response, send_file
import yt_dlp
import requests

app = Flask(__name__)


@app.route("/ping")
def ping():
    """Route rong, nhe, chi de 1 dich vu "danh thuc" ben ngoai (UptimeRobot, cron-job.org...)
    goi dinh ky moi 10-14 phut, khong cho Render (goi mien phi) tu ngu vi "khong ai goi toi"."""
    return "ok"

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


MAX_STREAM_ATTEMPTS = 3


def _extract_ip(url: str):
    m = __import__("re").search(r"[?&]ip=([^&]+)", url or "")
    return m.group(1) if m else None


@app.route("/stream")
def stream():
    """App goi THANG route nay de phat. Server tu tai video qua proxy (neu co) va chuyen
    tiep du lieu ve app.

    QUAN TRONG: da phat hien proxy DataImpulse KHONG dam bao IP giong nhau giua 2 KET NOI
    rieng biet (du cung port/tai khoan/may chu) - buoc yt-dlp lay link va buoc requests.get()
    tai video la 2 ket noi khac nhau, nen co luc IP khop (phat duoc), co luc khong (403). De
    bu lai, server TU THU LAI nhieu lan (moi lan lay link MOI, bo qua cache) o day - am tham
    phia server, app khong biet va khong phai tu "mo lai" (reopen) nhieu lan nhu truoc."""
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
    device_id = request.args.get("device", "")
    if not video_id:
        return "missing id", 400

    t0 = time.time()
    cache_key = f"{video_id}:{max_height}:{device_id}"

    fwd_headers = {"User-Agent": USER_AGENT}
    range_header = request.headers.get("Range")
    if range_header:
        fwd_headers["Range"] = range_header

    last_status = None
    last_body = ""

    for attempt in range(1, MAX_STREAM_ATTEMPTS + 1):
        # Lan dau: dung cache neu co (nhanh). Tu lan 2 tro di (lan truoc bi 403/404):
        # BO QUA cache, lay link MOI hoan toan - vi link cu chac chan se lai bi 403 (da
        # bi xoa khoi cache ben duoi), can 1 ket noi proxy MOI voi hy vong ra IP khac.
        try:
            if attempt == 1:
                video, audio, proxy_url = do_resolve_cached(video_id, max_height, device_id)
            else:
                video, audio, proxy_url = do_resolve(video_id, max_height, device_id)
                if video:
                    _resolve_cache[cache_key] = (time.time(), video, audio, proxy_url)
        except Exception as e:
            print(f"[stream] {video_id} attempt={attempt} resolve EXCEPTION after {time.time()-t0:.1f}s: {e}", flush=True)
            last_status, last_body = 502, f"resolve error: {e}"
            continue

        if not video:
            print(f"[stream] {video_id} attempt={attempt} resolve: no suitable video stream ({time.time()-t0:.1f}s)", flush=True)
            last_status, last_body = 404, "no suitable video stream"
            continue

        target_url = video.get("url")
        url_ip = _extract_ip(target_url)
        print(
            f"[stream] {video_id} attempt={attempt} resolved at {time.time()-t0:.1f}s "
            f"proxy={'yes' if proxy_url else 'no'} url_ip={url_ip}",
            flush=True,
        )

        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

        try:
            upstream = requests.get(
                target_url,
                headers=fwd_headers,
                proxies=proxies,
                stream=True,
                timeout=20,
            )
        except Exception as e:
            print(f"[stream] {video_id} attempt={attempt} upstream fetch EXCEPTION at {time.time()-t0:.1f}s: {e}", flush=True)
            last_status, last_body = 502, f"upstream error: {e}"
            continue

        print(
            f"[stream] {video_id} attempt={attempt} upstream status={upstream.status_code} "
            f"at {time.time()-t0:.1f}s (url_ip={url_ip})",
            flush=True,
        )

        if upstream.status_code in (403, 404):
            try:
                err_body = upstream.content.decode("utf-8", "ignore")
            except Exception:
                err_body = ""
            print(f"[stream] {video_id} attempt={attempt} error body preview: {err_body[:200]!r}", flush=True)
            upstream.close()
            _resolve_cache.pop(cache_key, None)
            last_status, last_body = upstream.status_code, err_body[:1000]
            continue

        # Thanh cong (hoac loi khac khong phai 403/404, vd 206 Partial Content khi tua) ->
        # chuyen tiep ngay ve app, khong thu lai nua.
        def generate(resp=upstream):
            try:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                resp.close()

        resp_headers = {}
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if h in upstream.headers:
                resp_headers[h] = upstream.headers[h]
        resp_headers.setdefault("Accept-Ranges", "bytes")

        print(f"[stream] {video_id} SUCCESS attempt={attempt} total={time.time()-t0:.1f}s", flush=True)
        return Response(generate(), status=upstream.status_code, headers=resp_headers)

    # Het so lan thu, van loi - tra ve loi cuoi cung.
    print(f"[stream] {video_id} FAILED after {MAX_STREAM_ATTEMPTS} attempts, total={time.time()-t0:.1f}s", flush=True)
    return last_body or "failed after retries", last_status or 502


# =====================================================================================
# HE THONG HANG DOI JOB (kien truc moi): KHONG dung proxy DataImpulse nua. Thay vao do,
# dung 1 DIEN THOAI ANDROID THAT lam "tho tai" - khi app chinh (TV box) goi Plan A that
# bai, no bao server "can tai video nay" (POST /job/create). Server dua job vao hang doi.
# Dien thoai trung gian (chay 1 app rieng, dung NewPipeExtractor tren chinh IP di dong
# that cua no - khong qua proxy/datacenter nen YouTube khong chan) lien tuc hoi server
# "co viec gi khong" (GET /job/next), tai video+audio ve may no, roi UPLOAD file do len
# server (POST /job/upload). App chinh chi can hoi server "xong chua" (GET /job/status)
# roi phat truc tiep file tinh server dang giu (GET /file/<id>/video.mp4 + /audio.m4a).
#
# Uu diem so voi duong proxy cu: dien thoai that co IP di dong THAT (khong phai proxy),
# nen khong bi YouTube chan/tra 403 nhu truoc; va viec tai dien ra TREN DIEN THOAI (khong
# phai tren server Render yeu), nen khong bi nghen/xep hang nhu truoc.
# =====================================================================================

# Dat bien moi truong WORKER_SECRET tren Render de dien thoai trung gian xac thuc (tranh
# nguoi la goi /job/next hay /job/upload pha hang doi). De trong thi khong kiem tra (de
# test, KHONG nen de trong luc dung that).
WORKER_SECRET = os.environ.get("WORKER_SECRET", "")

JOB_DIR = "/tmp/kara_jobs"
os.makedirs(JOB_DIR, exist_ok=True)

JOB_TTL = 3600       # giay - job/file cu hon gio nay bi don dep
ASSIGNED_TIMEOUT = 90  # giay - job "assigned" qua lau (tho bi treo/mat ket noi) thi tra ve "pending" de thu lai

_jobs_lock = threading.Lock()
_jobs = {}  # video_id -> {status, created_at, assigned_at, height, video_path, audio_path, error}


def _job_public(job, video_id):
    """Phan an toan de tra ve cho APP CHINH (khong lo WORKER_SECRET)."""
    out = {"status": job["status"]}
    if job["status"] in ("streaming", "done") and (job.get("video_total") or job.get("video_path")):
        if job.get("video_path"):
            # Duong cu (/job/upload tai xong het roi moi upload 1 lan - it dung toi).
            out["videoUrl"] = f"/file/{video_id}/video.mp4"
            if job.get("audio_path"):
                out["audioUrl"] = f"/file/{video_id}/audio.m4a"
        else:
            # Duong moi (/job/push) - dung CHUNG 1 url ca khi dang streaming (file con
            # dang duoc ghi tiep) lan khi da done - route /job/live tu xu ly ca 2 truong hop.
            out["videoUrl"] = f"/job/live/{video_id}/video.mp4"
            if job.get("has_audio", True):
                out["audioUrl"] = f"/job/live/{video_id}/audio.m4a"
    elif job["status"] == "failed":
        out["error"] = job.get("error", "unknown")
    return out


def _cleanup_old_jobs():
    now = time.time()
    with _jobs_lock:
        stale = [vid for vid, j in _jobs.items() if now - j["created_at"] > JOB_TTL]
        for vid in stale:
            folder = os.path.join(JOB_DIR, vid)
            try:
                if os.path.isdir(folder):
                    shutil.rmtree(folder, ignore_errors=True)
            except Exception:
                pass
            _jobs.pop(vid, None)
        # Job bi "assigned" qua lau (tho chet giua chung) -> tra ve pending de giao lai.
        for vid, j in _jobs.items():
            if j["status"] == "assigned" and now - j.get("assigned_at", 0) > ASSIGNED_TIMEOUT:
                print(f"[job] {vid} assigned qua lau, tra ve pending", flush=True)
                j["status"] = "pending"


@app.route("/job/create", methods=["GET", "POST"])
def job_create():
    """App chinh (TV box) goi khi Plan A that bai, can tai 1 video qua dien thoai trung gian."""
    video_id = request.args.get("id", "")
    max_height = int(request.args.get("height", 720))
    if not video_id:
        return jsonify({"error": "missing id"}), 400

    _cleanup_old_jobs()
    with _jobs_lock:
        job = _jobs.get(video_id)
        if job is None:
            job = {
                "status": "pending",
                "created_at": time.time(),
                "assigned_at": 0,
                "height": max_height,
                "video_path": None,
                "audio_path": None,
                "error": None,
            }
            _jobs[video_id] = job
            print(f"[job] {video_id} CREATED height={max_height}", flush=True)
        else:
            print(f"[job] {video_id} da ton tai, status={job['status']}", flush=True)
        return jsonify(_job_public(job, video_id))


@app.route("/job/status")
def job_status():
    """App chinh poll cho den khi status=done (hoac failed)."""
    video_id = request.args.get("id", "")
    if not video_id:
        return jsonify({"error": "missing id"}), 400
    with _jobs_lock:
        job = _jobs.get(video_id)
        if job is None:
            return jsonify({"status": "unknown"}), 404
        return jsonify(_job_public(job, video_id))


def _check_worker_secret():
    if not WORKER_SECRET:
        return True
    return request.args.get("key", "") == WORKER_SECRET


@app.route("/job/next")
def job_next():
    """Dien thoai trung gian poll lien tuc cho den khi co job 'pending'."""
    if not _check_worker_secret():
        return jsonify({"error": "bad key"}), 403

    _cleanup_old_jobs()
    with _jobs_lock:
        for video_id, job in _jobs.items():
            if job["status"] == "pending":
                job["status"] = "assigned"
                job["assigned_at"] = time.time()
                print(f"[job] {video_id} ASSIGNED to worker", flush=True)
                return jsonify({"id": video_id, "height": job["height"]})
    return jsonify({"none": True})


@app.route("/job/upload", methods=["POST"])
def job_upload():
    """Dien thoai trung gian goi sau khi da tai xong video (+audio neu co), gui file len."""
    if not _check_worker_secret():
        return jsonify({"error": "bad key"}), 403

    video_id = request.args.get("id", "")
    if not video_id:
        return jsonify({"error": "missing id"}), 400

    video_file = request.files.get("video")
    if video_file is None:
        return jsonify({"error": "missing video file"}), 400
    audio_file = request.files.get("audio")  # co the khong co (luong da ghep san)

    folder = os.path.join(JOB_DIR, video_id)
    os.makedirs(folder, exist_ok=True)
    video_path = os.path.join(folder, "video.mp4")
    video_file.save(video_path)
    audio_path = None
    if audio_file is not None and audio_file.filename:
        audio_path = os.path.join(folder, "audio.m4a")
        audio_file.save(audio_path)

    with _jobs_lock:
        job = _jobs.get(video_id)
        if job is None:
            # App chinh co the da bo cuoc/job bi don dep truoc khi tho upload xong - van
            # luu lai, phong khi app hoi lai status sau.
            job = {"status": "pending", "created_at": time.time(), "assigned_at": 0, "height": 720,
                   "video_path": None, "audio_path": None, "error": None}
            _jobs[video_id] = job
        job["status"] = "done"
        job["video_path"] = video_path
        job["audio_path"] = audio_path

    size_v = os.path.getsize(video_path)
    size_a = os.path.getsize(audio_path) if audio_path else 0
    print(f"[job] {video_id} UPLOADED video={size_v}B audio={size_a}B", flush=True)
    return jsonify({"ok": True})


@app.route("/job/push", methods=["POST"])
def job_push():
    """Dien thoai trung gian goi cai nay THAY CHO /job/upload - gui du lieu NGAY TRONG LUC
    dang tai tu YouTube (khong doi tai xong het file moi gui), de server co the chuyen tiep
    (relay) cho app chinh phat ngay khi co du du lieu dau tien, thay vi phai cho ca qua trinh
    tai+upload xong het (co the mat vai phut) roi moi phat duoc.

    type=video (bat buoc) hoac type=audio (neu video la video-only, can audio rieng).
    has_audio=false bao server biet KHONG can cho audio rieng (video la luong da ghep san).
    """
    if not _check_worker_secret():
        return jsonify({"error": "bad key"}), 403

    video_id = request.args.get("id", "")
    stream_type = request.args.get("type", "")
    has_audio = request.args.get("has_audio", "true").lower() != "false"
    if not video_id or stream_type not in ("video", "audio"):
        return jsonify({"error": "missing id/type"}), 400

    folder = os.path.join(JOB_DIR, video_id)
    os.makedirs(folder, exist_ok=True)
    fname = "video.mp4" if stream_type == "video" else "audio.m4a"
    path = os.path.join(folder, fname)
    total_field = f"{stream_type}_total"
    done_field = f"{stream_type}_done"

    with _jobs_lock:
        job = _jobs.get(video_id)
        if job is None:
            job = {
                "status": "assigned", "created_at": time.time(), "assigned_at": time.time(),
                "height": 720, "error": None, "video_path": None, "audio_path": None,
            }
            _jobs[video_id] = job
        job["video_total"] = job.get("video_total", 0)
        job["audio_total"] = job.get("audio_total", 0)
        job["video_done"] = job.get("video_done", False)
        job["audio_done"] = job.get("audio_done", False)
        job["has_audio"] = has_audio
        job[total_field] = 0
        job[done_field] = False
        if job["status"] in ("pending", "assigned"):
            job["status"] = "streaming"
        print(f"[job] {video_id} PUSH {stream_type} bat dau (status=streaming)", flush=True)

    written = 0
    try:
        with open(path, "wb") as f:
            while True:
                chunk = request.stream.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                f.flush()
                written += len(chunk)
                with _jobs_lock:
                    job[total_field] = written
    except Exception as e:
        with _jobs_lock:
            job["status"] = "failed"
            job["error"] = f"push {stream_type} loi: {e}"
        print(f"[job] {video_id} PUSH {stream_type} LOI: {e}", flush=True)
        return jsonify({"error": str(e)}), 500

    with _jobs_lock:
        job[done_field] = True
        video_ok = job.get("video_done")
        audio_ok = job.get("audio_done") or not job.get("has_audio", True)
        if video_ok and audio_ok:
            job["status"] = "done"
    print(f"[job] {video_id} PUSH {stream_type} XONG {written}B", flush=True)
    return jsonify({"ok": True, "bytes": written})


@app.route("/job/live/<video_id>/<fname>")
def job_live(video_id, fname):
    """App chinh (ExoPlayer) phat truc tiep tu day - KHONG doi file tai xong het, vua co
    du lieu moi (do /job/push dang ghi) la chuyen tiep ngay. Day la route "vua tai vua phat"."""
    if fname not in ("video.mp4", "audio.m4a"):
        return "not found", 404
    stream_type = "video" if fname == "video.mp4" else "audio"
    total_field = f"{stream_type}_total"
    done_field = f"{stream_type}_done"
    path = os.path.join(JOB_DIR, video_id, fname)
    mime = "video/mp4" if fname == "video.mp4" else "audio/mp4"

    def generate():
        pos = 0
        idle_rounds = 0
        while True:
            with _jobs_lock:
                job = _jobs.get(video_id)
                if job is None:
                    break
                total = job.get(total_field, 0)
                is_done = job.get(done_field, False)
                failed = job["status"] == "failed"
            if failed:
                break
            if pos < total:
                idle_rounds = 0
                with open(path, "rb") as f:
                    f.seek(pos)
                    chunk = f.read(total - pos)
                if chunk:
                    pos += len(chunk)
                    yield chunk
                continue
            if is_done:
                break
            idle_rounds += 1
            if idle_rounds > 600:  # ~3 phut khong co gi moi va chua "done" -> bo cuoc
                break
            time.sleep(0.3)

    return Response(generate(), mimetype=mime)


@app.route("/job/fail", methods=["POST"])
def job_fail():
    """Dien thoai trung gian goi khi khong tai duoc (vd video rieng tu, da bi xoa...)."""
    if not _check_worker_secret():
        return jsonify({"error": "bad key"}), 403
    video_id = request.args.get("id", "")
    error = request.args.get("error", "unknown")
    if not video_id:
        return jsonify({"error": "missing id"}), 400
    with _jobs_lock:
        job = _jobs.get(video_id)
        if job is not None:
            job["status"] = "failed"
            job["error"] = error
    print(f"[job] {video_id} FAILED (tu worker): {error}", flush=True)
    return jsonify({"ok": True})


@app.route("/file/<video_id>/<fname>")
def job_file(video_id, fname):
    """App chinh (ExoPlayer) phat truc tiep file nay - ho tro Range de tua duoc."""
    if fname not in ("video.mp4", "audio.m4a"):
        return "not found", 404
    path = os.path.join(JOB_DIR, video_id, fname)
    if not os.path.isfile(path):
        return "not found", 404
    mime = "video/mp4" if fname == "video.mp4" else "audio/mp4"
    # conditional=True (mac dinh) de Flask/Werkzeug tu xu ly header Range -> ExoPlayer
    # tua video duoc binh thuong.
    return send_file(path, mimetype=mime, conditional=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055)
