"""图片校验、模型输入准备、卡片缩略图编码和无缝横向拼接。"""

import base64
import hashlib
import io
import math
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_PREVIEW_SOURCE_BYTES = 50 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_PREVIEW_PIXELS = 64_000_000
MAX_IMAGE_SIDE = 4096
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
_PREVIEW_SUPPORTED_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP", "BMP"})
_DIRECT_INLINE_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})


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


def make_card_preview_data_uri(
    data: bytes,
    *,
    max_side: int = 1080,
    max_raw_bytes: int = 512 * 1024,
    quality: int = 85,
) -> str | None:
    """将图片字节转为适合卡片内联渲染的轻量化 data: URI（大图自动缩放转 JPEG，动图取首帧）。"""
    if not data or len(data) > MAX_PREVIEW_SOURCE_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                fmt = (source.format or "").upper()
                if fmt not in _PREVIEW_SUPPORTED_FORMATS:
                    return None
                if source.width * source.height > MAX_PREVIEW_PIXELS:
                    return None

                orientation = source.getexif().get(274, 1)
                if (
                    fmt in _DIRECT_INLINE_FORMATS
                    and len(data) <= max_raw_bytes
                    and max(source.width, source.height) <= max_side
                    and orientation in (None, 1)
                ):
                    mime = Image.MIME.get(fmt)
                    if mime:
                        encoded = base64.b64encode(data).decode("ascii")
                        return f"data:{mime};base64,{encoded}"

                source.seek(0)
                source.load()
                img = ImageOps.exif_transpose(source)
                try:
                    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                    has_alpha = "A" in img.getbands() or (
                        img.mode == "P" and "transparency" in img.info
                    )
                    if has_alpha:
                        rgba = img.convert("RGBA")
                        try:
                            png_buf = io.BytesIO()
                            rgba.save(png_buf, format="PNG", optimize=True)
                            png_bytes = png_buf.getvalue()
                            if len(png_bytes) <= max(max_raw_bytes, 1024 * 1024):
                                encoded = base64.b64encode(png_bytes).decode("ascii")
                                return f"data:image/png;base64,{encoded}"
                            rgb = Image.new("RGB", rgba.size, (30, 30, 30))
                            try:
                                rgb.paste(rgba, mask=rgba.getchannel("A"))
                                jpg_buf = io.BytesIO()
                                rgb.save(jpg_buf, format="JPEG", quality=quality, optimize=True)
                                encoded = base64.b64encode(jpg_buf.getvalue()).decode("ascii")
                                return f"data:image/jpeg;base64,{encoded}"
                            finally:
                                rgb.close()
                        finally:
                            rgba.close()

                    rgb = img.convert("RGB")
                    try:
                        jpg_buf = io.BytesIO()
                        rgb.save(jpg_buf, format="JPEG", quality=quality, optimize=True)
                        encoded = base64.b64encode(jpg_buf.getvalue()).decode("ascii")
                        return f"data:image/jpeg;base64,{encoded}"
                    finally:
                        rgb.close()
                finally:
                    if img is not source:
                        img.close()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        ValueError,
    ):
        return None
