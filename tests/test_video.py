import asyncio
import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from nonebot_plugin_media_parser.utils import video as video_module


class _Process:
    def __init__(self, *, returncode=0, block_first=False):
        self.returncode = returncode
        self.block_first = block_first
        self.calls = 0
        self.terminated = False
        self.killed = False

    async def communicate(self):
        self.calls += 1
        if self.block_first and self.calls == 1:
            await asyncio.Event().wait()
        return b"", b"ffmpeg failed"

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.mark.asyncio
async def test_mp4_to_gif_success_and_cleanup(monkeypatch, tmp_path):
    process = _Process()

    async def create_process(*command, **kwargs):
        Path(command[-1]).write_bytes(b"GIF89a-result")
        return process

    monkeypatch.setattr(video_module.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(video_module.tempfile, "tempdir", str(tmp_path))

    result = await video_module.mp4_to_gif(b"mp4", timeout=1)

    assert result == b"GIF89a-result"
    assert not list(tmp_path.glob("*.mp4"))
    assert not list(tmp_path.glob("*.gif"))


@pytest.mark.asyncio
async def test_mp4_to_gif_nonzero_exit_is_bounded(monkeypatch, tmp_path):
    process = _Process(returncode=1)

    async def create_process(*command, **kwargs):
        return process

    monkeypatch.setattr(video_module.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(video_module.tempfile, "tempdir", str(tmp_path))

    with pytest.raises(RuntimeError, match="FFmpeg 转换失败"):
        await video_module.mp4_to_gif(b"mp4", timeout=1)
    assert not list(tmp_path.glob("*.mp4"))


@pytest.mark.asyncio
async def test_mp4_to_gif_timeout_terminates_process(monkeypatch, tmp_path):
    process = _Process(block_first=True)

    async def create_process(*command, **kwargs):
        return process

    monkeypatch.setattr(video_module.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(video_module.tempfile, "tempdir", str(tmp_path))

    with pytest.raises(TimeoutError, match="超过"):
        await video_module.mp4_to_gif(b"mp4", timeout=0.01)
    assert process.terminated is True
    assert not list(tmp_path.glob("*.mp4"))


def test_ugoira_zip_to_gif_rejects_missing_frame():
    archive_data = io.BytesIO()
    with zipfile.ZipFile(archive_data, "w") as archive:
        image_data = io.BytesIO()
        Image.new("RGB", (2, 2), "red").save(image_data, format="JPEG")
        archive.writestr("000000.jpg", image_data.getvalue())

    with pytest.raises(KeyError):
        video_module.ugoira_zip_to_gif(
            archive_data.getvalue(), [{"file": "missing.jpg", "delay": 40}]
        )
