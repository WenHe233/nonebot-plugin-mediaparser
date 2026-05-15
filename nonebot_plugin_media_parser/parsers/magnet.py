"""
Magnet 链接解析器（whatslink.info）

API 文档：https://whatslink.info/api/v1/link?url=<urlencoded_magnet>
返回字段：type, file_type, name, size, count, screenshots[{time, screenshot}]

注意：whatslink.info 是公益项目，文档要求调用方在展示数据时标注归属。
本解析器在 description 中加入「数据来源：whatslink.info」并在卡片底部显示链接。
"""

import asyncio
import io
import math
import re

import httpx
from nonebot import logger
from PIL import Image

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class MagnetParser(BaseParser):
    """Magnet 链接解析器，调用 whatslink.info"""

    platform = "magnet"

    _UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    _FILE_TYPE_CN = {
        "video": "视频",
        "audio": "音频",
        "image": "图片",
        "text": "文本",
        "archive": "压缩包",
        "document": "文档",
        "font": "字体",
        "folder": "目录",
        "unknown": "未知",
    }

    async def parse(self, resource_id: str) -> MediaInfo:
        """resource_id 为完整 magnet URI 文本"""
        config = get_config()
        magnet_uri = resource_id

        params = {"url": magnet_uri}
        headers = {"User-Agent": self._UA}

        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                config.media_parser_magnet_api_base, params=params, headers=headers
            )
            if resp.status_code in (401, 403):
                headers["Referer"] = "https://whatslink.info/"
                resp = await client.get(
                    config.media_parser_magnet_api_base, params=params, headers=headers
                )
            resp.raise_for_status()
            data = resp.json()

        if not isinstance(data, dict):
            raise RuntimeError(f"whatslink 返回非 JSON 对象: {type(data).__name__}")
        if data.get("error"):
            raise RuntimeError(f"whatslink 返回错误: {data.get('error')}")

        name = (data.get("name") or "(未知名称)").strip() or "(未知名称)"
        file_type = data.get("file_type") or "unknown"
        size = int(data.get("size") or 0)
        count = int(data.get("count") or 0)

        max_ss = max(0, config.media_parser_magnet_max_screenshots)
        screenshots_data = data.get("screenshots") or []
        if not isinstance(screenshots_data, list):
            screenshots_data = []
        screenshot_urls = [
            s["screenshot"]
            for s in screenshots_data
            if isinstance(s, dict) and isinstance(s.get("screenshot"), str)
        ]
        if max_ss > 0:
            screenshot_urls = screenshot_urls[:max_ss]

        media_urls = [{"url": u, "type": "image"} for u in screenshot_urls]

        info_parts = [f"📁 {self._FILE_TYPE_CN.get(file_type, file_type)}"]
        if size > 0:
            info_parts.append(f"📦 {self._human_size(size)}")
        if count > 0:
            info_parts.append(f"📄 {count} 个文件")
        description = " · ".join(info_parts) + "\n\n数据来源：whatslink.info"

        infohash = self._extract_infohash(magnet_uri) or "magnet"

        logger.debug(
            f"[MagnetParser] {infohash[:16]} name='{name}' type={file_type} "
            f"size={size} count={count} screenshots={len(screenshot_urls)}"
        )

        return MediaInfo(
            platform=self.platform,
            resource_id=infohash,
            url=magnet_uri,
            title=name,
            description=description,
            author="whatslink.info",
            author_id="",
            media_count=count,
            media_urls=media_urls,
            thumbnail=screenshot_urls[0] if screenshot_urls else None,
            tags=[file_type] if file_type and file_type != "unknown" else [],
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """下载所有 screenshots，合并成一张自适应网格图返回"""
        config = get_config()
        urls = [m["url"] for m in media_info.media_urls if m.get("url")]
        if not urls:
            return []

        headers = {"User-Agent": self._UA, "Referer": "https://whatslink.info/"}
        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            follow_redirects=True,
            headers=headers,
        ) as client:
            results = await asyncio.gather(
                *(self._fetch_image(client, url) for url in urls),
                return_exceptions=True,
            )

        images: list[Image.Image] = [r for r in results if isinstance(r, Image.Image)]
        if not images:
            logger.warning("[MagnetParser] 所有 screenshots 下载失败，跳过拼图")
            return []

        grid = self._compose_grid(images, config.media_parser_magnet_grid_max_width)
        buf = io.BytesIO()
        grid.save(buf, format="JPEG", quality=85, optimize=True)

        infohash = media_info.resource_id or "magnet"
        return [
            MediaFile(
                filename=f"magnet_{infohash[:16]}.jpg",
                data=buf.getvalue(),
                media_type="image",
            )
        ]

    @staticmethod
    async def _fetch_image(client: httpx.AsyncClient, url: str) -> Image.Image | None:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            img = Image.open(io.BytesIO(resp.content))
            img.load()
            return img.convert("RGB")
        except Exception as e:
            logger.warning(f"[MagnetParser] 下载截图失败 {url}: {e}")
            return None

    @staticmethod
    def _compose_grid(images: list[Image.Image], max_width: int) -> Image.Image:
        """
        自适应网格：
          1 张 → 1×1
          2-6 张 → 2 列
          ≥7 张 → 3 列
        每个单元等比缩放 + 中心裁剪到统一 16:9 尺寸。
        """
        n = len(images)
        if n == 1:
            cols = 1
        elif n <= 6:
            cols = 2
        else:
            cols = 3
        rows = math.ceil(n / cols)

        cell_w = max(240, max_width // cols)
        cell_h = round(cell_w * 9 / 16)

        canvas = Image.new("RGB", (cell_w * cols, cell_h * rows), color=(0, 0, 0))
        for i, img in enumerate(images):
            r, c = divmod(i, cols)
            fitted = MagnetParser._fit_cover(img, cell_w, cell_h)
            canvas.paste(fitted, (c * cell_w, r * cell_h))
        return canvas

    @staticmethod
    def _fit_cover(img: Image.Image, w: int, h: int) -> Image.Image:
        """等比缩放后中心裁剪到 w×h"""
        src_w, src_h = img.size
        if src_w <= 0 or src_h <= 0:
            return Image.new("RGB", (w, h), color=(0, 0, 0))
        scale = max(w / src_w, h / src_h)
        new_w = max(1, int(round(src_w * scale)))
        new_h = max(1, int(round(src_h * scale)))
        resized = img.resize((new_w, new_h), Image.LANCZOS)
        left = (new_w - w) // 2
        top = (new_h - h) // 2
        return resized.crop((left, top, left + w, top + h))

    @staticmethod
    def _human_size(size: int) -> str:
        value = float(size)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024:
                if unit == "B":
                    return f"{int(value)} {unit}"
                return f"{value:.2f} {unit}"
            value /= 1024
        return f"{value:.2f} PB"

    @staticmethod
    def _extract_infohash(magnet_uri: str) -> str | None:
        m = re.search(r"xt=urn:btih:([0-9a-zA-Z]+)", magnet_uri, re.IGNORECASE)
        return m.group(1) if m else None
