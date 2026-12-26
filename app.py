import os
import uuid
import base64
import shutil
import subprocess
import tempfile
from typing import Optional
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="VELO Clipper Worker", version="2.1")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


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

    # Dukung format Base64 jika cookies ditempel sebagai base64 di Railway Variables
    if "# Netscape" not in raw and "\t" not in raw:
        try:
            decoded = base64.b64decode(raw).decode("utf-8", errors="ignore")
            if "\t" in decoded or "youtube.com" in decoded:
                raw = decoded
        except Exception:
            pass

    # Tangani baris baru yang tersimpan sebagai teks literal \n
    if "\\n" in raw and "\n" not in raw:
        raw = raw.replace("\\n", "\n")

    cookies_path = os.path.join(work_dir, "cookies.txt")
    with open(cookies_path, "w", encoding="utf-8") as f:
        f.write(raw.strip() + "\n")
    return cookies_path


def find_downloaded_file(directory: str, prefix: str) -> Optional[str]:
    for name in os.listdir(directory):
        if (
            name.startswith(prefix)
            and not name.endswith(".part")
            and not name.endswith(".ytdl")
        ):
            full = os.path.join(directory, name)
            if os.path.isfile(full) and os.path.getsize(full) > 0:
                return full
    return None


def download_section(
    url: str,
    start: float,
    end: float,
    out_path: str,
    max_height: int = 1080,
):
    work_dir = os.path.dirname(out_path)
    cookies_path = prepare_cookies_file(work_dir)
    section = f"*{sec_to_hms(start)}-{sec_to_hms(end)}"
    duration = max(1.0, end - start)

    fmt_primary = (
        f"bv*[ext=mp4][height<={max_height}]+ba[ext=m4a]/"
        f"best[ext=mp4][height<={max_height}]/"
        f"bv*[height<={max_height}]+ba/"
        f"best[height<={max_height}]/best"
    )
    fmt_fallback = (
        "best[ext=mp4][height<=720]/"
        "bv*[ext=mp4][height<=720]+ba[ext=m4a]/"
        "best[height<=720]/best"
    )

    # Susun urutan penyamaran klien YouTube
    strategies = []
    if cookies_path:
        strategies.append({"client": "web,tv", "use_cookies": True})
        strategies.append({"client": "mweb,web_safari", "use_cookies": True})
    strategies.append({"client": "android,tv_embedded,web", "use_cookies": False})
    strategies.append({"client": "ios,web", "use_cookies": False})

    last_error = ""

    for idx, strat in enumerate(strategies):
        attempt_dir = os.path.join(work_dir, f"try_{idx}")
        os.makedirs(attempt_dir, exist_ok=True)

        base_args = [
            "yt-dlp",
            "--no-playlist",
            "--force-ipv4",
            "--geo-bypass",
            "--no-check-certificates",
            "--retries", "3",
            "--fragment-retries", "3",
            "--extractor-args", f"youtube:player_client={strat['client']}",
        ]
        if strat["use_cookies"] and cookies_path:
            base_args += ["--cookies", cookies_path]

        # Tahap A: Tarik potongan langsung (cepat & hemat kuota)
        sec_template = os.path.join(attempt_dir, "sec.%(ext)s")
        cmd_sec = base_args + [
            "-f", fmt_primary,
            "--merge-output-format", "mp4",
            "--download-sections", section,
            "--force-keyframes-at-cuts",
            "-o", sec_template,
            url,
        ]
        res_sec = subprocess.run(cmd_sec, capture_output=True, text=True)
        sec_file = find_downloaded_file(attempt_dir, "sec.")
        if res_sec.returncode == 0 and sec_file:
            shutil.move(sec_file, out_path)
            return

        err_text = (res_sec.stderr or res_sec.stdout or "").strip()
        last_error = err_text[-400:]

        # Jika murni ditolak bot/cookies, langsung coba strategi klien berikutnya
        lower_err = err_text.lower()
        is_bot_block = (
            "sign in to confirm" in lower_err
            or "--cookies" in lower_err
            or "not a bot" in lower_err
        )
        if is_bot_block:
            continue

        # Tahap B: Cadangan jika kena ffmpeg exit 234 -> unduh dulu lalu potong lokal
        full_template = os.path.join(attempt_dir, "full.%(ext)s")
        cmd_full = base_args + [
            "-f", fmt_fallback,
            "--merge-output-format", "mp4",
            "-o", full_template,
            url,
        ]
        res_full = subprocess.run(cmd_full, capture_output=True, text=True)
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
            res_cut = subprocess.run(cut_cmd, capture_output=True, text=True)
            if res_cut.returncode == 0 and os.path.exists(out_path):
                return
            last_error = (res_cut.stderr or "")[-400:]
        else:
            last_error = (res_full.stderr or res_full.stdout or "")[-400:]

    hint = ""
    if not cookies_path and ("cookie" in last_error.lower() or "bot" in last_error.lower()):
        hint = " | Solusi: tambahkan variabel YOUTUBE_COOKIES di Railway Variables."

    raise HTTPException(
        status_code=500,
        detail=f"Gagal menarik potongan YouTube: {last_error}{hint}",
    )


@app.get("/")
@app.get("/health")
def health():
    return {
        "status": "online",
        "engine": "VELO Clipper Worker v2.1",
        "cookies_loaded": bool(os.environ.get("YOUTUBE_COOKIES", "").strip()),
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
        raise HTTPException(status_code=400, detail="endTime harus lebih besar dari startTime.")

    work_dir = tempfile.mkdtemp(prefix="velo_ren_")
    raw_mp4 = os.path.join(work_dir, "raw.mp4")
    final_mp4 = os.path.join(work_dir, f"VELO_{uuid.uuid4().hex[:8]}.mp4")

    try:
        is_720 = "720" in req.quality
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

        speed = max(1.0, min(req.speed, 1.5))
        pts_expr = f"setpts=PTS/{speed:.3f}"
        mirror_expr = ",hflip" if req.mirror else ""

        if req.layoutMode == "fit_blur" and req.ratio != "16:9":
            vf = (
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},boxblur=20:5,eq=brightness=-0.18[bgb];"
                f"[fg]scale={w}:-2:force_original_aspect_ratio=decrease{mirror_expr}[fgc];"
                f"[bgb][fgc]overlay=(W-w)/2:(H-h)/2,{pts_expr}[vout]"
            )
            map_video = "[vout]"
        else:
            pan_factor = max(-0.5, min(0.5, req.panX / 100.0))
            crop_x = f"(iw-{w})*(0.5+{pan_factor:.3f})"
            vf = (
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}:{crop_x}:(ih-{h})/2{mirror_expr},{pts_expr}[vout]"
            )
            map_video = "[vout]"

        af = f"atempo={speed:.3f}"

        ff_cmd = [
            "ffmpeg", "-y",
            "-i", raw_mp4,
            "-filter_complex", vf,
            "-map", map_video,
            "-map", "0:a?",
            "-af", af,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "21",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-threads", "2",
            "-movflags", "+faststart",
            final_mp4,
        ]
        res = subprocess.run(ff_cmd, capture_output=True, text=True)
        if res.returncode != 0 or not os.path.exists(final_mp4):
            raise HTTPException(
                status_code=500,
                detail=f"Gagal render FFmpeg: {res.stderr[-300:]}",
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
