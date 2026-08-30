"""
Pixiv 解析器

使用 Pixiv AJAX API 获取元数据，通过可配置镜像下载图片与 Ugoira。
"""

import asyncio
import html
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from ..utils.video import ugoira_zip_to_gif
from .base import BaseParser


class PixivParser(BaseParser):
    """Pixiv 解析器（使用 Pixiv AJAX API + 图片镜像站）。"""

    platform = "pixiv"
    API_BASE = "https://www.pixiv.net/ajax/illust"
    _USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    _CONTENT_TYPE_EXTENSIONS = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
    }

    @staticmethod
    def _response_body(data: object, stage: str, expected_type: type) -> object:
        if not isinstance(data, dict):
            raise ValueError(f"Pixiv {stage}响应不是 JSON 对象")
        if data.get("error") is not False:
            message = str(data.get("message") or "未知错误").strip()
            raise ValueError(f"Pixiv {stage}返回错误: {message}")
        body = data.get("body")
        if not isinstance(body, expected_type):
            raise ValueError(f"Pixiv {stage}响应缺少有效 body")
        return body

    @staticmethod
    def _clean_description(value: object) -> str:
        if not isinstance(value, str) or not value:
            return ""
        text = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = html.unescape(text).replace("\r\n", "\n").replace("\r", "\n")
        return "\n".join(line.rstrip() for line in text.splitlines()).strip()

    @staticmethod
    def _to_int(value: object, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _extract_tags(body: dict) -> list[str]:
        tags_root = body.get("tags")
        raw_tags = tags_root.get("tags", []) if isinstance(tags_root, dict) else []
        tags: list[str] = []
        for item in raw_tags:
            if not isinstance(item, dict):
                continue
            original = item.get("tag")
            translation = item.get("translation")
            translated = None
            if isinstance(translation, dict):
                translated = (
                    translation.get("zh")
                    or translation.get("zh-cn")
                    or translation.get("zh_cn")
                )
            tag = translated or original
            if isinstance(tag, str) and tag.strip():
                tags.append(tag.strip().lstrip("#"))
        return tags

    @staticmethod
    def _mirror_origin(value: str) -> tuple[str, str] | None:
        mirror = value.strip()
        if not mirror:
            return None
        if "://" not in mirror:
            mirror = f"https://{mirror}"
        parsed = urlsplit(mirror)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        return parsed.scheme, parsed.netloc

    @classmethod
    def _rewrite_pixiv_url(cls, value: object, mirror: str) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        parsed = urlsplit(value)
        if (parsed.hostname or "").lower() != "i.pximg.net":
            return value
        origin = cls._mirror_origin(mirror)
        if origin is None:
            return value
        scheme, netloc = origin
        return urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))

    @staticmethod
    def _extract_frames(value: object) -> list[dict[str, object]]:
        if not isinstance(value, list):
            return []
        frames: list[dict[str, object]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            filename = item.get("file")
            delay = item.get("delay")
            if not isinstance(filename, str) or not filename:
                continue
            try:
                delay_ms = max(1, int(delay))
            except (TypeError, ValueError):
                continue
            frames.append({"file": filename, "delay": delay_ms})
        return frames

    async def parse(self, resource_id: str) -> MediaInfo:
        """通过 Pixiv AJAX API 解析作品元数据与媒体地址。"""
        config = get_config()
        artwork_url = f"https://www.pixiv.net/artworks/{resource_id}"
        headers = {
            "Referer": artwork_url,
            "User-Agent": self._USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
        }

        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            headers=headers,
            follow_redirects=True,
        ) as client:
            info_response = await client.get(
                f"{self.API_BASE}/{resource_id}", params={"lang": "zh"}
            )
            info_response.raise_for_status()
            body = self._response_body(info_response.json(), "作品信息", dict)
            assert isinstance(body, dict)

            returned_id = str(body.get("id") or body.get("illustId") or "")
            if returned_id != str(resource_id):
                raise ValueError("Pixiv 作品信息响应的作品 ID 不匹配")

            pages_response = await client.get(f"{self.API_BASE}/{resource_id}/pages")
            pages_response.raise_for_status()
            pages = self._response_body(pages_response.json(), "分页图片", list)
            assert isinstance(pages, list)

            mirror = config.media_parser_pixiv_mirror
            image_media: list[dict[str, object]] = []
            thumbnail: str | None = None
            for page in pages:
                if not isinstance(page, dict) or not isinstance(page.get("urls"), dict):
                    continue
                urls = page["urls"]
                original = self._rewrite_pixiv_url(
                    urls.get("original") or urls.get("regular"), mirror
                )
                preview = self._rewrite_pixiv_url(
                    urls.get("regular") or urls.get("small") or urls.get("original"),
                    mirror,
                )
                if not original:
                    continue
                image_media.append({"url": original, "type": "image"})
                if thumbnail is None:
                    thumbnail = preview or original

            if not image_media:
                raise ValueError("Pixiv 分页图片响应中没有可用图片地址")

            media_urls = image_media
            if self._to_int(body.get("illustType"), -1) == 2:
                try:
                    ugoira_response = await client.get(
                        f"{self.API_BASE}/{resource_id}/ugoira_meta"
                    )
                    ugoira_response.raise_for_status()
                    ugoira = self._response_body(
                        ugoira_response.json(), "Ugoira 元数据", dict
                    )
                    assert isinstance(ugoira, dict)
                    zip_url = self._rewrite_pixiv_url(
                        ugoira.get("src") or ugoira.get("originalSrc"), mirror
                    )
                    frames = self._extract_frames(ugoira.get("frames"))
                    if not zip_url or not frames:
                        raise ValueError("Pixiv Ugoira 响应缺少 ZIP 地址或帧信息")
                    media_urls = [
                        {
                            "url": zip_url,
                            "type": "ugoira",
                            "frames": frames,
                            "fallback_url": image_media[0]["url"],
                        }
                    ]
                except Exception as exc:
                    logger.warning(
                        f"[PixivParser] Ugoira 元数据获取失败，回退首帧: "
                        f"id={resource_id}, error={type(exc).__name__}: {exc}"
                    )

        title = body.get("title") or body.get("illustTitle") or "无标题"
        author = body.get("userName") or "Unknown"
        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=artwork_url,
            title=str(title),
            description=self._clean_description(body.get("description")),
            author=str(author),
            author_id=str(body.get("userId") or ""),
            likes=self._to_int(body.get("likeCount")),
            views=self._to_int(body.get("viewCount")),
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=thumbnail,
            tags=self._extract_tags(body),
        )

    @classmethod
    def _image_extension(cls, response: httpx.Response, url: str) -> str:
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        if content_type not in cls._CONTENT_TYPE_EXTENSIONS:
            raise ValueError(f"Pixiv 图片响应类型无效: {content_type or 'missing'}")
        extension = Path(urlsplit(url).path).suffix.lower().lstrip(".")
        if extension in {"jpg", "jpeg", "png", "gif", "webp"}:
            return "jpg" if extension == "jpeg" else extension
        return cls._CONTENT_TYPE_EXTENSIONS[content_type]

    @staticmethod
    def _validate_zip(response: httpx.Response) -> None:
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        valid_types = {
            "application/zip",
            "application/x-zip-compressed",
            "application/octet-stream",
        }
        if content_type not in valid_types or not response.content.startswith(b"PK"):
            raise ValueError(f"Pixiv Ugoira ZIP 响应类型无效: {content_type or 'missing'}")

    async def _download_image(
        self,
        client: httpx.AsyncClient,
        url: str,
        filename_prefix: str,
    ) -> MediaFile:
        response = await client.get(url)
        response.raise_for_status()
        if not response.content:
            raise ValueError("Pixiv 图片响应为空")
        extension = self._image_extension(response, url)
        media_type = "gif" if extension == "gif" else "image"
        return MediaFile(
            filename=f"{filename_prefix}.{extension}",
            data=response.content,
            media_type=media_type,
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """通过镜像下载作品图片；Ugoira 转换失败时回退首帧。"""
        config = get_config()
        headers = {"Referer": media_info.url, "User-Agent": self._USER_AGENT}
        files: list[MediaFile] = []

        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            headers=headers,
            follow_redirects=True,
        ) as client:
            for index, media in enumerate(media_info.media_urls):
                media_type = media.get("type")
                url = self._rewrite_pixiv_url(
                    media.get("url"), config.media_parser_pixiv_mirror
                )
                if not url:
                    logger.warning(
                        f"[PixivParser] 媒体地址为空: id={media_info.resource_id}, index={index}"
                    )
                    continue

                if media_type == "ugoira":
                    if config.media_parser_convert_to_gif:
                        try:
                            response = await client.get(url)
                            response.raise_for_status()
                            self._validate_zip(response)
                            frames = self._extract_frames(media.get("frames"))
                            gif_data = await asyncio.to_thread(
                                ugoira_zip_to_gif, response.content, frames
                            )
                            files.append(
                                MediaFile(
                                    filename=f"{media_info.resource_id}.gif",
                                    data=gif_data,
                                    media_type="gif",
                                )
                            )
                            continue
                        except Exception as exc:
                            logger.warning(
                                f"[PixivParser] Ugoira 转换失败，回退首帧: "
                                f"id={media_info.resource_id}, "
                                f"error={type(exc).__name__}: {exc}"
                            )

                    fallback_url = self._rewrite_pixiv_url(
                        media.get("fallback_url"), config.media_parser_pixiv_mirror
                    )
                    if not fallback_url:
                        continue
                    try:
                        files.append(
                            await self._download_image(
                                client,
                                fallback_url,
                                f"{media_info.resource_id}_p0",
                            )
                        )
                    except Exception as exc:
                        logger.warning(
                            f"[PixivParser] Ugoira 首帧下载失败: "
                            f"id={media_info.resource_id}, "
                            f"error={type(exc).__name__}: {exc}"
                        )
                    continue

                try:
                    files.append(
                        await self._download_image(
                            client,
                            url,
                            f"{media_info.resource_id}_p{index}",
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        f"[PixivParser] 图片下载失败: id={media_info.resource_id}, "
                        f"index={index}, error={type(exc).__name__}: {exc}"
                    )

        return files
