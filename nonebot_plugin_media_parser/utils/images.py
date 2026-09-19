"""图片校验、模型输入准备和无缝横向拼接。"""

import hashlib
import io
import math
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_IMAGE_SIDE = 4096
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    mime_type: str
    fingerprint: str


def _load_image(data: bytes, *, static_only: bool = False) -> Image.Image:
    if not data or len(data) > MAX_SOURCE_BYTES:
        raise ValueError("图片为空或超过 32 MiB")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in {"JPEG", "PNG", "GIF", "WEBP", "BMP"}:
                raise ValueError("不支持的图片格式")
            if source.width * source.height > MAX_PIXELS:
                raise ValueError("图片像素过多")
            if static_only and getattr(source, "n_frames", 1) > 1:
                raise ValueError("横向拼图仅支持静态图片")
            source.seek(0)
            return ImageOps.exif_transpose(source).convert("RGBA")


def prepare_image(data: bytes) -> PreparedImage:
    """按真实像素去重；上传副本缩小到接口可接受的大小。"""
    image = _load_image(data)
    try:
        digest = hashlib.sha256(str(image.size).encode("ascii"))
        digest.update(image.tobytes())
        image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="PNG")
        encoded = output.getvalue()
        mime = "image/png"
        if len(encoded) > MAX_UPLOAD_BYTES:
            # JPEG 没有透明通道，先将透明区域合成到白底。
            rgb = Image.new("RGB", image.size, "white")
            rgb.paste(image, mask=image.getchannel("A"))
            try:
                while True:
                    output = io.BytesIO()
                    rgb.save(output, format="JPEG", quality=90)
                    encoded = output.getvalue()
                    if len(encoded) <= MAX_UPLOAD_BYTES:
                        break
                    rgb.thumbnail(
                        (max(1, rgb.width * 3 // 4), max(1, rgb.height * 3 // 4)),
                        Image.Resampling.LANCZOS,
                    )
            finally:
                rgb.close()
            mime = "image/jpeg"
        return PreparedImage(encoded, mime, digest.hexdigest())
    finally:
        image.close()


def compose_horizontal(images: list[bytes]) -> bytes:
    """按顺序等高拼接，最长边 4096，不裁切或放大小图。"""
    if len(images) < 2:
        raise ValueError("横向拼图至少需要两张静态图片")
    decoded: list[Image.Image] = []
    try:
        for data in images:
            decoded.append(_load_image(data, static_only=True))
        ratios = [image.width / image.height for image in decoded]
        height = min(
            min(image.height for image in decoded),
            MAX_IMAGE_SIDE,
            math.floor(MAX_IMAGE_SIDE / sum(ratios)),
        )
        if height < 1:
            raise ValueError("图片过宽，无法在尺寸限制内拼接")
        widths = [max(1, math.floor(height * ratio)) for ratio in ratios]
        if sum(widths) > MAX_IMAGE_SIDE:
            raise ValueError("拼接图片超过尺寸限制")
        canvas = Image.new("RGBA", (sum(widths), height))
        try:
            left = 0
            for image, width in zip(decoded, widths):
                resized = image.resize((width, height), Image.Resampling.LANCZOS)
                canvas.paste(resized, (left, 0))
                resized.close()
                left += width
            output = io.BytesIO()
            canvas.save(output, format="PNG")
            return output.getvalue()
        finally:
            canvas.close()
    finally:
        for image in decoded:
            image.close()
