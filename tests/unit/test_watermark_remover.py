import io
from pathlib import Path
import pytest
from fastapi import UploadFile

from agent.api import flow as flow_api
from agent.services.watermark_remover import (
    load_watermark_alpha_48,
    get_media_dimensions,
    get_delogo_filter,
    run_delogo,
    download_media_file,
)


def test_watermark_alpha_and_filter():
    alpha = load_watermark_alpha_48()
    assert alpha is not None
    assert alpha.shape == (48, 48)

    filt_vid = get_delogo_filter(1280, 720, is_video=True)
    assert "delogo=" in filt_vid
    assert filt_vid == "delogo=x=1130:y=575:w=65:h=65"

    filt_img = get_delogo_filter(1024, 1024, is_video=False)
    assert filt_img == "delogo=x=899:y=899:w=72:h=72"


def test_run_delogo_on_stickman(tmp_path):
    stickman = Path("frame_stickman.png")
    if not stickman.exists():
        pytest.skip("frame_stickman.png not found")
    out_file = tmp_path / "stickman_clean.png"
    success = run_delogo(str(stickman), str(out_file), is_video=False)
    assert success is True
    assert out_file.exists()
    assert out_file.stat().st_size > 0


class FakeFlowClientForPipeline:
    connected = True

    def __init__(self):
        self.requested_images = []
        self.requested_videos = []

    async def generate_images(self, **kwargs):
        self.requested_images.append(kwargs)
        # Return mock media with local stickman file URL
        return {
            "status": 200,
            "data": {
                "media": [
                    {
                        "name": "11111111-2222-3333-4444-555555555555",
                        "image": {
                            "generatedImage": {
                                "mediaId": "11111111-2222-3333-4444-555555555555",
                                "fifeUrl": "file://" + str(Path("frame_stickman.png").resolve()),
                            }
                        },
                    }
                ]
            },
        }

    async def get_media(self, media_id, cdp_endpoint=None):
        return {
            "status": 200,
            "data": {
                "mediaId": media_id,
                "url": "file://" + str(Path("frame_stickman.png").resolve()),
            },
        }


@pytest.mark.asyncio
async def test_generate_image_endpoint_auto_delogo(monkeypatch, tmp_path):
    if not Path("frame_stickman.png").exists():
        pytest.skip("frame_stickman.png not found")
    client = FakeFlowClientForPipeline()
    monkeypatch.setattr(flow_api, "get_flow_client", lambda: client)
    monkeypatch.setattr(flow_api, "FLOW_IMAGES_DIR", tmp_path)

    # Mock download_media_file to copy local file directly
    def mock_download(url, target):
        import shutil
        src = url.replace("file://", "")
        shutil.copyfile(src, target)

    monkeypatch.setattr(flow_api, "download_media_file", mock_download)

    req = flow_api.GenerateImageRequest(
        prompt="A beautiful sunrise over mountains",
        project_id="test-project",
        auto_delogo=True,
    )
    res = await flow_api.generate_image(req)
    assert "clean_url" in res
    assert res.get("watermark_removed") is True
    assert "clean_file_path" in res
    assert Path(res["clean_file_path"]).exists()


@pytest.mark.asyncio
async def test_remove_watermark_endpoint_file_path(monkeypatch, tmp_path):
    stickman = Path("frame_stickman.png").resolve()
    if not stickman.exists():
        pytest.skip("frame_stickman.png not found")

    req = flow_api.RemoveWatermarkRequest(file_path=str(stickman), is_video=False)
    res = await flow_api.remove_watermark(req)
    assert res["status"] == "COMPLETED"
    assert res["watermark_removed"] is True
    assert "clean_url" in res
    assert Path(res["clean_file_path"]).exists()


@pytest.mark.asyncio
async def test_remove_watermark_file_upload_endpoint(tmp_path):
    stickman = Path("frame_stickman.png")
    if not stickman.exists():
        pytest.skip("frame_stickman.png not found")

    content = stickman.read_bytes()
    upload = UploadFile(filename="stickman.png", file=io.BytesIO(content))

    response = await flow_api.remove_watermark_file(upload, is_video=False)
    assert response.headers["X-Watermark-Removed"] == "true"
    assert Path(response.path).exists()


@pytest.mark.asyncio
async def test_serve_flow_file(tmp_path):
    test_img = tmp_path / "test.jpg"
    test_img.write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 50)

    res = await flow_api.serve_flow_file(str(test_img), download=False)
    assert res.media_type == "image/jpeg"
    assert 'inline; filename="test.jpg"' in res.headers["Content-Disposition"]


@pytest.mark.asyncio
async def test_generate_video_full_endpoint(monkeypatch, tmp_path):
    client = FakeFlowClientForPipeline()
    monkeypatch.setattr(flow_api, "get_flow_client", lambda: client)
    monkeypatch.setattr(flow_api, "FLOW_VIDEOS_DIR", tmp_path)

    async def mock_submit_omni_text(**kwargs):
        return {
            "status": 200,
            "data": {
                "media": [{"name": "test-video-uuid-123"}],
            },
        }

    monkeypatch.setattr(flow_api, "generate_omni_flash_text_video", mock_submit_omni_text)

    async def mock_get_media(media_id, cdp_endpoint=None):
        return {
            "status": 200,
            "data": {
                "mediaId": media_id,
                "video": {"fifeUrl": "http://mock-flow.google/video.mp4"},
            },
        }

    monkeypatch.setattr(client, "get_media", mock_get_media)

    def mock_download(url, target):
        Path(target).write_bytes(b"fake video data")

    monkeypatch.setattr(flow_api, "download_media_file", mock_download)

    def mock_run_delogo(src, dst, is_video=True):
        Path(dst).write_bytes(b"clean fake video data")
        return True

    monkeypatch.setattr(flow_api, "run_delogo", mock_run_delogo)

    req = flow_api.GenerateVideoFullRequest(
        prompt="Cyberpunk drone flight across neon skyscrapers",
        project_id="test-pid",
        duration_s=8,
        auto_delogo=True,
        timeout_seconds=30,
    )
    res = await flow_api.generate_video_full(req)
    assert res["status"] == "COMPLETED"
    assert res["media_id"] == "test-video-uuid-123"
    assert res["watermark_removed"] is True
    assert "clean_url" in res
    assert Path(res["clean_file_path"]).exists()



def test_detect_watermark_finds_corner_anchor():
    """Auto-detection must find a resized sparkle without a fixed offset."""
    import cv2
    import numpy as np
    from agent.services.watermark_remover import detect_watermark, load_watermark_alpha_48

    h, w = 768, 1376
    # Smooth gradient keeps the test deterministic while avoiding a flat patch.
    x = np.linspace(0, 255, w, dtype=np.float32)[None, :]
    y = np.linspace(0, 180, h, dtype=np.float32)[:, None]
    img = np.dstack(
        [
            np.broadcast_to(x, (h, w)),
            np.broadcast_to(y, (h, w)),
            np.full((h, w), 120, dtype=np.float32),
        ]
    )
    img = np.clip(img, 0, 255).astype(np.uint8)
    cv2.circle(img, (300, 300), 60, (20, 20, 20), -1)

    alpha = load_watermark_alpha_48()
    assert alpha is not None
    size = 46
    px, py = w - 120, h - 120
    template = cv2.resize(alpha, (size, size), interpolation=cv2.INTER_CUBIC)
    a = (template * 0.60)[:, :, None]
    patch = img[py : py + size, px : px + size].astype(np.float32)
    img[py : py + size, px : px + size] = np.clip(
        patch * (1.0 - a) + 255.0 * a, 0, 255
    ).astype(np.uint8)

    detection = detect_watermark(img, alpha)
    assert detection is not None
    assert abs(detection.x - px) <= 3
    assert abs(detection.y - py) <= 3
    assert abs(detection.size - size) <= 2


def test_detect_watermark_rejects_clean_image():
    import numpy as np
    from agent.services.watermark_remover import detect_watermark

    img = np.full((768, 1376, 3), 240, dtype=np.uint8)
    assert detect_watermark(img) is None


def test_remove_image_watermark_inpaint(tmp_path):
    import cv2
    import numpy as np
    from agent.services.watermark_remover import remove_image_watermark_inpaint

    img = np.full((320, 320, 3), (130, 170, 120), dtype=np.uint8)
    cv2.circle(img, (160, 160), 90, (90, 140, 200), -1)
    cv2.rectangle(img, (240, 240), (284, 284), (0, 0, 255), -1)

    src = str(tmp_path / "logo.png")
    dst = str(tmp_path / "logo_clean.png")
    cv2.imwrite(src, img)

    assert remove_image_watermark_inpaint(src, dst, box=(240, 240, 45, 45)) is True
    out = cv2.imread(dst)
    assert out is not None
    assert out.shape == img.shape
    # The red rectangle must be gone; inpainting should restore the
    # surrounding green background, not the saturated red logo.
    assert int(out[262, 262, 2]) < 200
    assert int(out[262, 262, 1]) > 100
