"""
视频处理工具

提供视频转 GIF 等功能
"""

import asyncio
import tempfile
from pathlib import Path


async def mp4_to_gif(
    video_data: bytes,
    max_width: int = 320,
    fps: int = 15,
    timeout: int = 30,
) -> bytes:
    """
    将 MP4 视频转换为 GIF

    参数:
        video_data: MP4 视频数据
        max_width: 最大宽度（默认 320，用于控制文件大小）
        fps: 帧率（默认 15）

    返回:
        GIF 图片数据
    """
    # 创建临时文件
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as input_file:
        input_file.write(video_data)
        input_path = input_file.name

    output_path = input_path.replace(".mp4", ".gif")

    try:
        # 使用 ffmpeg 转换
        # 使用调色板优化 GIF 质量
        cmd = [
            "ffmpeg",
            "-i",
            input_path,
            "-vf",
            f"fps={fps},scale={max_width}:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop",
            "0",
            "-y",  # 覆盖输出文件
            output_path,
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.communicate(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()
            raise TimeoutError(f"FFmpeg 转换超过 {timeout} 秒") from exc

        if process.returncode != 0:
            error_text = stderr.decode(errors="replace")[-4000:]
            raise RuntimeError(f"FFmpeg 转换失败: {error_text}")

        # 读取输出文件
        with open(output_path, "rb") as f:
            gif_data = f.read()

        return gif_data

    finally:
        # 清理临时文件
        try:
            Path(input_path).unlink(missing_ok=True)
            Path(output_path).unlink(missing_ok=True)
        except Exception:
            pass
