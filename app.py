import os
import math
import uuid
import base64
import shutil
import subprocess
import tempfile
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="VELO Clipper Worker", version="3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def detect_ytdlp_capabilities() -> Dict[str, Any]:
    caps: Dict[str, Any] = {
        "yt_dlp_version": "unknown",
        "js_runtimes": [],
        "supports_js_runtimes": False,
        "supports_remote_components": False,
    }
    try:
        v = subprocess.run(
            ["yt-dlp", "--version"], capture_output=True, text=True, timeout=10
        )
        if v.returncode == 0:
            caps["yt_dlp_version"] = v.stdout.strip()
    except Exception:
        pass

    try:
        h = subprocess.run(
            ["yt-dlp", "--help"], capture_output=True, text=True, timeout=10
        )
        help_text = (h.stdout or "") + (h.stderr or "")
        caps["supports_js_runtimes"] = "--js-runtimes" in help_text
        caps["supports_remote_components"] = "--remote-components" in help_text
    except Exception:
        pass

    if shutil.which("deno"):
        caps["js_runtimes"].append("deno")
    if shutil.which("node"):
        caps["js_runtimes"].append("node")

    return caps


CAPS = detect_ytdlp_capabilities()


class RenderRequest(BaseModel):
    url: str
    startTime: float
    endTime: float
    ratio: str = "9:16"
    layoutMode: str = "single"
    panX: float = 0.0
    speed: float = 1.0
    mirror: bool = False
    quality: str = "1080p"


def sec_to_hms(sec: float) -> str:
    sec = max(0, int(sec))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def cleanup_dir(path: str):
    shutil.rmtree(path, ignore_errors=True)


def prepare_cookies_file(work_dir: str) -> Optional[str]:
    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if not raw:
        return None

    # Dukung format Base64 jika cookies ditempel sebagai base64
    if "# Netscape" not in raw and "\t" not in raw:
        try:
            decoded = base64.b64decode(raw).decode("utf-8", errors="ignore")
            if "\t" in decoded or "youtube.com" in decoded:
                raw = decoded
        except Exception:
            pass

    # Tangani escape literal \n dan \t
    if "\\n" in raw and "\n" not in raw:
        raw = raw.replace("\\n", "\n")
    if "\\t" in raw and "\t" not in raw:
        raw = raw.replace("\\t", "\t")

    raw = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return None

    if not raw.startswith("# Netscape HTTP Cookie File"):
        raw = "# Netscape HTTP Cookie File\n" + raw

    cookies_path = os.path.join(work_dir, "cookies_master.txt")
    with open(cookies_path, "w", encoding="utf-8") as f:
        f.write(raw + "\n")
    return cookies_path


def find_downloaded_file(directory: str, prefix: str) -> Optional[str]:
    for name in os.listdir(directory):
        if (
            name.startswith(prefix)
            and not name.endswith(".part")
            and not name.endswith(".ytdl")
            and not name.endswith(".tmp")
        ):
            full = os.path.join(directory, name)
            if os.path.isfile(full) and os.path.getsize(full) > 1024:
                return full
    return None


def has_audio_stream(filepath: str) -> bool:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "a",
                "-show_entries", "stream=index",
                "-of", "csv=p=0",
                filepath,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return bool(res.stdout.strip())
    except Exception:
        return True


def run_cmd(cmd: List[str], timeout_sec: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"Timeout setelah {timeout_sec} detik.",
        )


def is_client_or_access_error(err_lower: str) -> bool:
    skip_markers = (
        "sign in to confirm",
        "not a bot",
        "--cookies",
        "requested format is not available",
        "only images are available",
        "sabr",
        "http error 403",
        "forbidden",
        "po token",
        "gvs po token",
        "player response",
        "unable to extract",
        "video unavailable",
        "private video",
        "members-only",
    )
    return any(m in err_lower for m in skip_markers)


def download_section(
    url: str,
    start: float,
    end: float,
    out_path: str,
    max_height: int = 1080,
):
    clean_url = url.strip()
    work_dir = os.path.dirname(out_path)
    master_cookies = prepare_cookies_file(work_dir)

    start_sec = max(0, int(math.floor(start)))
    end_sec = max(start_sec + 1, int(math.ceil(end)))
    section = f"*{sec_to_hms(start_sec)}-{sec_to_hms(end_sec)}"
    duration = max(1.0, end - start)

    # Format longgar agar tidak gagal pada codec WebM/VP9/AV1 atau resolusi non-standar
    fmt_primary = (
        f"bv*[ext=mp4][height<={max_height}]+ba[ext=m4a]/"
        f"bv*[height<={max_height}]+ba/"
        f"b[ext=mp4][height<={max_height}]/"
        f"b[height<={max_height}]/bv*+ba/b"
    )
    fmt_fallback = (
        "b[ext=mp4][height<=720]/"
        "bv*[height<=720]+ba/"
        "b[height<=720]/bv*+ba/b"
    )

    # 10 jalur penyamaran klien: prioritas dengan cookies + jalur anti-SABR tanpa cookies
    strategies: List[Dict[str, Any]] = []
    if master_cookies:
        strategies.extend([
            {"name": "default+cookies", "client": None, "use_cookies": True},
            {"name": "tv+cookies", "client": "tv", "use_cookies": True},
            {"name": "web_safari+cookies", "client": "web_safari", "use_cookies": True},
            {"name": "mweb+cookies", "client": "mweb", "use_cookies": True},
            {"name": "web_creator+cookies", "client": "web_creator", "use_cookies": True},
        ])
    strategies.extend([
        {"name": "android_vr", "client": "android_vr", "use_cookies": False},
        {"name": "tv_embedded", "client": "tv_embedded", "use_cookies": False},
        {"name": "ios", "client": "ios", "use_cookies": False},
        {"name": "android", "client": "android", "use_cookies": False},
        {"name": "web_safari", "client": "web_safari", "use_cookies": False},
    ])

    last_error = ""
    tried_names: List[str] = []

    for idx, strat in enumerate(strategies):
        tried_names.append(strat["name"])
        attempt_dir = os.path.join(work_dir, f"try_{idx}")
        os.makedirs(attempt_dir, exist_ok=True)

        base_args = [
            "yt-dlp",
            "--no-playlist",
            "--force-ipv4",
            "--geo-bypass",
            "--no-check-certificates",
            "--retries", "2",
            "--fragment-retries", "2",
            "--socket-timeout", "20",
        ]

        if CAPS["supports_js_runtimes"]:
            if "deno" in CAPS["js_runtimes"]:
                base_args += ["--js-runtimes", "deno"]
            elif "node" in CAPS["js_runtimes"]:
                base_args += ["--js-runtimes", "node"]

        if CAPS["supports_remote_components"]:
            base_args += ["--remote-components", "ejs:github"]

        if strat["client"]:
            base_args += ["--extractor-args", f"youtube:player_client={strat['client']}"]

        if strat["use_cookies"] and master_cookies:
            local_cookie = os.path.join(attempt_dir, "cookies.txt")
            shutil.copyfile(master_cookies, local_cookie)
            base_args += ["--cookies", local_cookie]

        # Lapis 1: Potong langsung presisi (cepat & hemat kuota)
        sec_template = os.path.join(attempt_dir, "sec1.%(ext)s")
        cmd_sec1 = base_args + [
            "-f", fmt_primary,
            "--merge-output-format", "mp4",
            "--download-sections", section,
            "--force-keyframes-at-cuts",
            "-o", sec_template,
            clean_url,
        ]
        res1 = run_cmd(cmd_sec1, timeout_sec=110)
        f1 = find_downloaded_file(attempt_dir, "sec1.")
        if res1.returncode == 0 and f1:
            shutil.move(f1, out_path)
            return

        err1 = (res1.stderr or res1.stdout or "").strip()
        last_error = f"[{strat['name']}] {err1[-350:]}"

        # Jika murni ditolak klien/SABR/bot, langsung pindah ke klien berikutnya
        if is_client_or_access_error(err1.lower()):
            continue

        # Lapis 2: Potong langsung tanpa force-keyframes (tahan error ffmpeg exit 234)
        sec2_template = os.path.join(attempt_dir, "sec2.%(ext)s")
        cmd_sec2 = base_args + [
            "-f", fmt_primary,
            "--merge-output-format", "mp4",
            "--download-sections", section,
            "-o", sec2_template,
            clean_url,
        ]
        res2 = run_cmd(cmd_sec2, timeout_sec=110)
        f2 = find_downloaded_file(attempt_dir, "sec2.")
        if res2.returncode == 0 and f2:
            shutil.move(f2, out_path)
            return

        err2 = (res2.stderr or res2.stdout or "").strip()
        last_error = f"[{strat['name']}] {err2[-350:]}"
        if is_client_or_access_error(err2.lower()):
            continue

        # Lapis 3: Cadangan unduh penuh (maks 350MB) lalu potong lokal dengan FFmpeg
        full_template = os.path.join(attempt_dir, "full.%(ext)s")
        cmd_full = base_args + [
            "-f", fmt_fallback,
            "--max-filesize", "350M",
            "--merge-output-format", "mp4",
            "-o", full_template,
            clean_url,
        ]
        res_full = run_cmd(cmd_full, timeout_sec=150)
        full_file = find_downloaded_file(attempt_dir, "full.")
        if res_full.returncode == 0 and full_file:
            cut_cmd = [
                "ffmpeg", "-y",
                "-ss", f"{start:.3f}",
                "-i", full_file,
                "-t", f"{duration:.3f}",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", "128k",
                "-threads", "2",
                out_path,
            ]
            res_cut = run_cmd(cut_cmd, timeout_sec=120)
            if res_cut.returncode == 0 and os.path.exists(out_path):
                return
            last_error = f"[{strat['name']}:ffmpeg] {(res_cut.stderr or '')[-300:]}"
        else:
            err3 = (res_full.stderr or res_full.stdout or "").strip()
            last_error = f"[{strat['name']}:full] {err3[-300:]}"

    hint = ""
    low = last_error.lower()
    if "private video" in low or "members-only" in low:
        hint = " | Video bersifat privat atau khusus member."
    elif not master_cookies and ("cookie" in low or "bot" in low or "sign in" in low):
        hint = " | Solusi: tambahkan variabel YOUTUBE_COOKIES di Railway Variables."
    elif master_cookies and ("cookie" in low or "bot" in low or "sign in" in low):
        hint = " | Cookies mungkin kedaluwarsa — perbarui YOUTUBE_COOKIES dari Mode Samaran."

    raise HTTPException(
        status_code=500,
        detail=(
            f"Gagal menarik potongan YouTube setelah {len(tried_names)} jalur "
            f"({', '.join(tried_names)}): {last_error}{hint}"
        ),
    )


@app.get("/")
@app.get("/health")
def health():
    return {
        "status": "online",
        "engine": "VELO Clipper Worker v3.0",
        "cookies_loaded": bool(os.environ.get("YOUTUBE_COOKIES", "").strip()),
        "yt_dlp_version": CAPS["yt_dlp_version"],
        "js_runtimes": CAPS["js_runtimes"],
    }


@app.get("/api/clip-source")
def get_clip_source(
    background_tasks: BackgroundTasks,
    url: str = Query(...),
    start: float = Query(0),
    end: float = Query(60),
):
    if end <= start:
        raise HTTPException(status_code=400, detail="Rentang waktu tidak valid.")

    work_dir = tempfile.mkdtemp(prefix="velo_src_")
    raw_mp4 = os.path.join(work_dir, "source.mp4")

    try:
        download_section(url, start, end, raw_mp4, max_height=720)
    except Exception:
        cleanup_dir(work_dir)
        raise

    background_tasks.add_task(cleanup_dir, work_dir)
    return FileResponse(
        raw_mp4,
        media_type="video/mp4",
        filename="velo_source.mp4",
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.post("/api/render")
def render_clip(req: RenderRequest, background_tasks: BackgroundTasks):
    if req.endTime <= req.startTime:
        raise HTTPException(
            status_code=400, detail="endTime harus lebih besar dari startTime."
        )

    work_dir = tempfile.mkdtemp(prefix="velo_ren_")
    raw_mp4 = os.path.join(work_dir, "raw.mp4")
    final_mp4 = os.path.join(work_dir, f"VELO_{uuid.uuid4().hex[:8]}.mp4")

    try:
        is_720 = "720" in req.quality
        # Batasi maksimal 1080p agar aman di RAM 512MB Railway (termasuk jika user memilih 2K/4K)
        download_section(
            req.url,
            req.startTime,
            req.endTime,
            raw_mp4,
            max_height=720 if is_720 else 1080,
        )

        dims = {
            "9:16": (720, 1280) if is_720 else (1080, 1920),
            "16:9": (1280, 720) if is_720 else (1920, 1080),
            "4:5": (720, 900) if is_720 else (1080, 1350),
            "1:1": (720, 720) if is_720 else (1080, 1080),
        }
        w, h = dims.get(req.ratio, (1080, 1920))

        speed = max(0.5, min(req.speed, 2.0))
        pts_expr = f"setpts=PTS/{speed:.3f}"
        mirror_expr = ",hflip" if req.mirror else ""

        if req.layoutMode == "fit_blur" and req.ratio != "16:9":
            vf = (
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},setsar=1,boxblur=20:5,eq=brightness=-0.18[bgb];"
                f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad=ceil(iw/2)*2:ceil(ih/2)*2,setsar=1{mirror_expr}[fgc];"
                f"[bgb][fgc]overlay=(W-w)/2:(H-h)/2,{pts_expr}[vout]"
            )
            map_video = "[vout]"
        else:
            pan_factor = max(-0.5, min(0.5, req.panX / 100.0))
            crop_x = f"(iw-{w})*(0.5+{pan_factor:.3f})"
            vf = (
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}:{crop_x}:(ih-{h})/2,setsar=1{mirror_expr},{pts_expr}[vout]"
            )
            map_video = "[vout]"

        audio_present = has_audio_stream(raw_mp4)

        ff_cmd = [
            "ffmpeg", "-y",
            "-i", raw_mp4,
            "-filter_complex", vf,
            "-map", map_video,
        ]
        if audio_present:
            ff_cmd += ["-map", "0:a:0?"]
            if abs(speed - 1.0) > 0.001:
                ff_cmd += ["-af", f"atempo={speed:.3f}"]
            ff_cmd += ["-c:a", "aac", "-b:a", "192k"]
        else:
            ff_cmd += ["-an"]

        ff_cmd += [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "21",
            "-pix_fmt", "yuv420p",
            "-threads", "2",
            "-movflags", "+faststart",
            final_mp4,
        ]

        res = run_cmd(ff_cmd, timeout_sec=180)
        if res.returncode != 0 or not os.path.exists(final_mp4):
            raise HTTPException(
                status_code=500,
                detail=f"Gagal render FFmpeg: {(res.stderr or '')[-350:]}",
            )
    except Exception:
        cleanup_dir(work_dir)
        raise

    background_tasks.add_task(cleanup_dir, work_dir)
    return FileResponse(
        final_mp4,
        media_type="video/mp4",
        filename=os.path.basename(final_mp4),
        headers={"Access-Control-Allow-Origin": "*"},
    )
