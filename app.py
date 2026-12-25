import os
import uuid
import shutil
import subprocess
import tempfile
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="VELO Clipper Worker", version="2.0")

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


def download_section(url: str, start: float, end: float, out_path: str):
    section = f"*{sec_to_hms(start)}-{sec_to_hms(end)}"
    cmd = [
        "yt-dlp",
        "-f", "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/b[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "--download-sections", section,
        "--force-keyframes-at-cuts",
        "-o", out_path,
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.exists(out_path):
        raise HTTPException(
            status_code=500,
            detail=f"Gagal menarik potongan YouTube: {res.stderr[-300:]}"
        )


@app.get("/")
@app.get("/health")
def health():
    return {"status": "online", "engine": "VELO Clipper Worker v2"}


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
        download_section(url, start, end, raw_mp4)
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
        download_section(req.url, req.startTime, req.endTime, raw_mp4)

        is_720 = "720" in req.quality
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
            "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            final_mp4,
        ]
        res = subprocess.run(ff_cmd, capture_output=True, text=True)
        if res.returncode != 0 or not os.path.exists(final_mp4):
            raise HTTPException(
                status_code=500,
                detail=f"Gagal render FFmpeg: {res.stderr[-300:]}"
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
