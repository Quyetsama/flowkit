"""FastAPI routes for FlowKit Studio."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote
import uuid

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from agent.services.watermark_remover import (
    IMAGE_EXTS,
    VIDEO_EXTS,
    get_custom_delogo_filter,
    get_media_metadata,
    is_supported_media,
    is_video_path,
    run_delogo,
)
from agent.studio.batch_engine import batch_engine
from agent.studio.models import BatchJobConfig, ProfileConfig
from agent.studio.profile_manager import profile_manager

router = APIRouter(prefix="/api/studio", tags=["studio"])
WEB_DIR = Path(__file__).resolve().parent / "web"


class CreateProfileRequest(BaseModel):
    name: str = "Tài khoản mới"
    port: int | None = None
    user_data_dir: str | None = None


class OpenFolderRequest(BaseModel):
    path: str


@router.get("/profiles")
async def list_profiles(check: bool = False):
    """List all profiles with their connectivity and active project status."""
    if check:
        await profile_manager.check_all_profiles()
    profiles = profile_manager.list_profiles()
    return {"profiles": [p.model_dump() for p in profiles]}


@router.post("/profiles")
async def create_profile(body: CreateProfileRequest):
    p = profile_manager.add_profile(
        name=body.name,
        port=body.port,
        user_data_dir=body.user_data_dir,
    )
    return {"profile": p.model_dump()}


@router.delete("/profiles/{profile_id}")
async def delete_profile(profile_id: str, delete_data: bool = True):
    success = profile_manager.delete_profile(profile_id, delete_data=delete_data)
    if not success:
        raise HTTPException(404, f"Không tìm thấy profile '{profile_id}'")
    return {"success": True, "data_deleted": delete_data}


@router.post("/profiles/{profile_id}/launch")
async def launch_chrome_profile(profile_id: str, project_id: Optional[str] = None):
    """1-Click launch Chrome with the appropriate OS path and CDP flags."""
    res = profile_manager.launch_chrome(profile_id, project_id=project_id)
    if not res.get("success"):
        raise HTTPException(400, res.get("error", "Lỗi khởi động Chrome"))
    # Wait a moment then check status
    await asyncio.sleep(1.5)
    p = profile_manager.get_profile(profile_id)
    if p:
        await profile_manager.check_profile_status(p)
        return {"success": True, "profile": p.model_dump()}
    return res


@router.post("/profiles/{profile_id}/check")
async def check_profile(profile_id: str):
    p = profile_manager.get_profile(profile_id)
    if not p:
        raise HTTPException(404, "Profile not found")
    await profile_manager.check_profile_status(p)
    return {"profile": p.model_dump()}


@router.post("/profiles/{profile_id}/stop")
async def stop_chrome_profile(profile_id: str):
    """Gracefully terminate Chrome for this profile to free RAM."""
    res = await profile_manager.stop_chrome(profile_id)
    if not res.get("success"):
        raise HTTPException(400, res.get("error", "Lỗi tắt Chrome"))
    p = profile_manager.get_profile(profile_id)
    return {"success": True, "profile": p.model_dump() if p else None}


@router.post("/batch/start")
async def start_batch(config: BatchJobConfig):
    res = await batch_engine.start_batch(config)
    if not res.get("success"):
        raise HTTPException(400, res.get("error", "Không thể bắt đầu tác vụ"))
    return res


@router.get("/batch/status")
async def get_batch_status():
    return batch_engine.get_status()


@router.post("/batch/pause")
async def pause_batch():
    return await batch_engine.pause_batch()


@router.post("/batch/resume")
async def resume_batch():
    return await batch_engine.resume_batch()


@router.post("/batch/cancel")
async def cancel_batch():
    return await batch_engine.cancel_batch()


@router.post("/open-folder")
async def open_folder(body: OpenFolderRequest):
    """Open folder in macOS Finder or Windows File Explorer."""
    folder = Path(body.path).resolve()
    if not folder.exists():
        raise HTTPException(404, f"Thư mục không tồn tại: {folder}")

    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            subprocess.run(["open", str(folder)], check=True)
        elif sys_name == "Windows":
            subprocess.run(["explorer", str(folder)], check=True)
        else:
            subprocess.run(["xdg-open", str(folder)], check=True)
        return {"success": True, "path": str(folder)}
    except Exception as exc:
        raise HTTPException(500, f"Không thể mở thư mục: {exc}")


@router.get("/events")
async def studio_events(request: Request):
    """Server-Sent Events (SSE) for real-time progress updates in the UI."""
    q = batch_engine.subscribe()

    async def event_generator():
        try:
            # Send initial snapshot
            init_data = json.dumps({"type": "init", "data": batch_engine.get_status()})
            yield f"data: {init_data}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    # Keep-alive heartbeat
                    yield ": ping\n\n"
        finally:
            batch_engine.unsubscribe(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- Video Import & Delogo Endpoints ---

class ScanFolderRequest(BaseModel):
    path: str


class ProcessPathsRequest(BaseModel):
    file_paths: list[str]
    output_dir: str = "output/studio/delogo"
    mode: str = "auto"
    custom_x: int | None = None
    custom_y: int | None = None
    custom_w: int | None = None
    custom_h: int | None = None


VALID_MODES = {
    "auto",
    "lossless",
    "inpaint",
    "delogo_br",
    "delogo_bl",
    "delogo_tr",
    "delogo_tl",
    "custom",
}


def _process_single_media_delogo(
    src_file: Path,
    output_dir: Path,
    mode: str = "auto",
    custom_x: int | None = None,
    custom_y: int | None = None,
    custom_w: int | None = None,
    custom_h: int | None = None,
) -> dict[str, Any]:
    """Remove the watermark from one image or video file."""
    output_dir.mkdir(parents=True, exist_ok=True)
    orig_name = src_file.name
    suffix = src_file.suffix.lower()
    is_video = suffix in VIDEO_EXTS

    if not is_supported_media(src_file):
        return {
            "filename": orig_name,
            "clean_filename": "",
            "original_path": str(src_file.resolve()),
            "clean_path": "",
            "original_url": f"/api/studio/video-stream?path={quote(str(src_file.resolve()))}",
            "clean_url": None,
            "success": False,
            "error": f"Định dạng không hỗ trợ: {suffix or 'không rõ'}. Hỗ trợ ảnh JPG/PNG/WebP/BMP/TIFF và video MP4/WebM/MOV/MKV.",
            "mode": mode,
            "is_video": is_video,
            "media_type": "video" if is_video else "image",
            "width": 0,
            "height": 0,
            "duration": 0.0,
            "size_bytes": src_file.stat().st_size if src_file.exists() else 0,
            "clean_size_bytes": 0,
        }

    if not suffix:
        suffix = ".mp4" if is_video else ".png"
    stem = src_file.stem
    clean_filename = f"{stem}_clean{suffix}"
    clean_file = output_dir / clean_filename

    # If destination path matches source path, append short unique token
    if clean_file.resolve() == src_file.resolve():
        clean_file = output_dir / f"{stem}_clean_{uuid.uuid4().hex[:6]}{suffix}"

    meta = get_media_metadata(str(src_file))
    w, h = meta["width"], meta["height"]

    if mode not in VALID_MODES:
        mode = "auto"

    run_mode = mode
    custom_filter = None
    force_filter = False
    box = None

    if mode in ("delogo_br", "delogo_bl", "delogo_tr", "delogo_tl", "custom"):
        # Legacy FFmpeg delogo presets (and user-supplied exact coordinates).
        custom_filter = get_custom_delogo_filter(
            w,
            h,
            mode=mode,
            custom_x=custom_x,
            custom_y=custom_y,
            custom_w=custom_w,
            custom_h=custom_h,
            is_video=is_video,
        )
        force_filter = True
    elif custom_w and custom_h:
        # auto / inpaint with a user-supplied box.
        box = (
            max(0, custom_x or 0),
            max(0, custom_y or 0),
            max(1, custom_w),
            max(1, custom_h),
        )

    success = run_delogo(
        str(src_file),
        str(clean_file),
        is_video=is_video,
        custom_filter=custom_filter,
        force_filter=force_filter,
        mode=run_mode,
        box=box,
    )

    clean_meta = get_media_metadata(str(clean_file)) if success and clean_file.exists() else meta
    media_type = "video" if is_video else "image"
    return {
        "filename": orig_name,
        "clean_filename": clean_file.name,
        "original_path": str(src_file.resolve()),
        "clean_path": str(clean_file.resolve()) if success else str(src_file.resolve()),
        "original_url": f"/api/studio/video-stream?path={quote(str(src_file.resolve()))}",
        "clean_url": f"/api/studio/video-stream?path={quote(str(clean_file.resolve()))}" if success else None,
        "success": success,
        "mode": mode,
        "is_video": is_video,
        "media_type": media_type,
        "width": w,
        "height": h,
        "duration": meta.get("duration", 0.0),
        "size_bytes": meta.get("size_bytes", 0),
        "clean_size_bytes": clean_meta.get("size_bytes", 0),
    }


# Backwards-compatible alias (older scripts/tests).
_process_single_video_delogo = _process_single_media_delogo


@router.post("/delogo/upload")
async def upload_and_delogo(
    files: list[UploadFile] = File(...),
    mode: str = Form("auto"),
    output_dir: str = Form("output/studio/delogo"),
    custom_x: int | None = Form(None),
    custom_y: int | None = Form(None),
    custom_w: int | None = Form(None),
    custom_h: int | None = Form(None),
):
    """Upload images/videos from the browser and remove their watermark."""
    if mode not in VALID_MODES:
        raise HTTPException(400, f"Thuật toán không hợp lệ: {mode}")
    out_path = Path(output_dir).resolve()
    orig_dir = out_path / "originals"
    orig_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for file in files:
        if not file.filename:
            continue
        # Keep only the basename to avoid writing outside the output folder.
        safe_name = Path(file.filename).name
        dest_orig = orig_dir / safe_name
        content = await file.read()
        if not content:
            results.append({
                "filename": safe_name,
                "clean_filename": "",
                "original_path": str(dest_orig),
                "clean_path": "",
                "original_url": "",
                "clean_url": None,
                "success": False,
                "error": "File tải lên rỗng",
                "mode": mode,
                "is_video": is_video_path(safe_name),
                "media_type": "video" if is_video_path(safe_name) else "image",
            })
            continue
        with open(dest_orig, "wb") as f:
            f.write(content)

        item_res = await asyncio.to_thread(
            _process_single_media_delogo,
            dest_orig,
            out_path,
            mode=mode,
            custom_x=custom_x,
            custom_y=custom_y,
            custom_w=custom_w,
            custom_h=custom_h,
        )
        # Preserve the original upload name for nicer UI labels.
        if Path(safe_name).name != dest_orig.name:
            item_res["filename"] = safe_name
        results.append(item_res)

    return {"success": True, "results": results}


@router.post("/delogo/scan")
async def scan_media_in_folder(body: ScanFolderRequest):
    """Scan a local file or directory for supported images and videos."""
    target = Path(body.path).resolve()
    if not target.exists():
        raise HTTPException(404, f"Đường dẫn không tồn tại: {body.path}")

    supported_exts = IMAGE_EXTS | VIDEO_EXTS
    found_files = []

    def add_file(item: Path) -> None:
        meta = get_media_metadata(str(item))
        is_video = is_video_path(item)
        found_files.append({
            "path": str(item.resolve()),
            "name": item.name,
            "size_bytes": meta["size_bytes"],
            "duration": meta["duration"],
            "width": meta["width"],
            "height": meta["height"],
            "is_video": is_video,
            "media_type": "video" if is_video else "image",
        })

    if target.is_file():
        if target.suffix.lower() in supported_exts:
            add_file(target)
    elif target.is_dir():
        for item in sorted(
            target.iterdir(),
            key=lambda x: x.stat().st_mtime if x.exists() else 0,
            reverse=True,
        ):
            if item.is_file() and item.suffix.lower() in supported_exts:
                add_file(item)

    return {"success": True, "path": str(target), "files": found_files}


@router.post("/delogo/process-paths")
async def process_paths_delogo(body: ProcessPathsRequest):
    """Process local image/video paths on the server for watermark removal."""
    out_path = Path(body.output_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    results = []
    for fp in body.file_paths:
        p = Path(fp).resolve()
        if not p.exists() or not p.is_file():
            results.append({
                "filename": p.name,
                "clean_filename": "",
                "original_path": str(p),
                "clean_path": "",
                "original_url": "",
                "clean_url": None,
                "success": False,
                "error": f"File không tồn tại: {fp}",
                "mode": body.mode,
                "is_video": is_video_path(p),
                "media_type": "video" if is_video_path(p) else "image",
            })
            continue

        item_res = await asyncio.to_thread(
            _process_single_media_delogo,
            p,
            out_path,
            mode=body.mode,
            custom_x=body.custom_x,
            custom_y=body.custom_y,
            custom_w=body.custom_w,
            custom_h=body.custom_h,
        )
        results.append(item_res)

    return {"success": True, "results": results}


# Standalone Web UI View
@router.get("/ui", response_class=HTMLResponse)
@router.get("", response_class=HTMLResponse)
async def serve_studio_ui():
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(404, "Studio Web UI chưa được cài đặt")
    return index_file.read_text(encoding="utf-8")


@router.get("/video-stream")
async def video_stream(path: str):
    file_path = Path(path).resolve()
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File media không tồn tại")
    suffix = file_path.suffix.lower()
    media_type = "video/mp4"
    if suffix in (".jpg", ".jpeg"):
        media_type = "image/jpeg"
    elif suffix == ".png":
        media_type = "image/png"
    elif suffix == ".webp":
        media_type = "image/webp"
    elif suffix == ".bmp":
        media_type = "image/bmp"
    elif suffix in (".tif", ".tiff"):
        media_type = "image/tiff"
    elif suffix == ".webm":
        media_type = "video/webm"
    elif suffix in (".mov", ".qt"):
        media_type = "video/quicktime"
    elif suffix == ".mkv":
        media_type = "video/x-matroska"
    elif suffix == ".avi":
        media_type = "video/x-msvideo"
    return FileResponse(file_path, media_type=media_type)

