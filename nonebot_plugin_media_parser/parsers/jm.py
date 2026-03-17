import asyncio

import httpx
import jmcomic

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class JmParser(BaseParser):
    platform = "jm"

    @staticmethod
    def _to_int(value, default: int = 0) -> int:
        try:
            return int(value)
        except Exception:
            return default

    @staticmethod
    def _build_tags(album) -> list[str]:
        merged: list[str] = []
        for items in (getattr(album, "tags", []), getattr(album, "works", []), getattr(album, "actors", [])):
            for item in items or []:
                text = str(item).strip()
                if text and text not in merged:
                    merged.append(text)
        return merged[:10]

    async def parse(self, resource_id: str) -> MediaInfo:
        album = await asyncio.to_thread(self._fetch_album, resource_id)
        title = getattr(album, "name", None) or getattr(album, "title", None) or f"JM {resource_id}"
        description = getattr(album, "description", "") or ""
        author = getattr(album, "author", "") or "Unknown"
        likes = self._to_int(getattr(album, "likes", 0))
        views = self._to_int(getattr(album, "views", 0))
        media_count = self._to_int(getattr(album, "page_count", 0))
        thumbnail = jmcomic.JmcomicText.get_album_cover_url(resource_id, size="_3x4")

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://18comic.vip/album/{resource_id}",
            title=title,
            description=description,
            author=author,
            likes=likes,
            views=views,
            media_count=media_count,
            thumbnail=thumbnail,
            tags=self._build_tags(album),
        )

    @staticmethod
    def _fetch_album(resource_id: str):
        option = jmcomic.JmOption.default()
        client = option.new_jm_client()
        return client.get_album_detail(resource_id)

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy
        cover_urls = [
            jmcomic.JmcomicText.get_album_cover_url(media_info.resource_id, size="_3x4"),
            jmcomic.JmcomicText.get_album_cover_url(media_info.resource_id),
        ]

        async with httpx.AsyncClient(timeout=timeout, proxy=proxy if proxy else None) as client:
            for idx, cover_url in enumerate(cover_urls):
                try:
                    response = await client.get(cover_url)
                    if response.status_code == 200 and response.content:
                        if idx == 0:
                            media_info.thumbnail = cover_url
                        return [
                            MediaFile(
                                filename=f"jm_{media_info.resource_id}_cover.jpg",
                                data=response.content,
                                media_type="image",
                            )
                        ]
                except Exception:
                    continue

        return []
