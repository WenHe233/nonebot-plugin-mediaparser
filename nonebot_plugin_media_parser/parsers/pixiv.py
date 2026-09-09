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
from .base import BaseParser, ContentRatingDisabledError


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
    _RATING_LABELS = {"r18": "R-18", "r18g": "R-18G"}
    _ORIGINAL_EXTENSIONS = ("jpg", "png", "gif")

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

    @classmethod
    def _content_rating(cls, body: dict) -> str:
        x_restrict = cls._to_int(body.get("xRestrict"))
        if x_restrict == 1:
            return "r18"
        if x_restrict >= 2:
            return "r18g"
        return "general"

    @classmethod
    def _ensure_rating_enabled(cls, config: object, rating: str) -> None:
        if rating == "r18" and not getattr(
            config, "media_parser_pixiv_r18_enabled", False
        ):
            raise ContentRatingDisabledError(cls._RATING_LABELS[rating])
        if rating == "r18g" and not getattr(
            config, "media_parser_pixiv_r18g_enabled", False
        ):
            raise ContentRatingDisabledError(cls._RATING_LABELS[rating])

    @staticmethod
    def _anchor_candidates(body: dict, resource_id: str) -> list[str]:
        candidates: list[str] = []
        user_illusts = body.get("userIllusts")
        if isinstance(user_illusts, dict):
            current = user_illusts.get(str(resource_id))
            if isinstance(current, dict) and isinstance(current.get("url"), str):
                candidates.append(current["url"])

        urls = body.get("urls")
        if isinstance(urls, dict):
            for key in ("regular", "small", "thumb", "original"):
                value = urls.get(key)
                if isinstance(value, str) and value:
                    candidates.append(value)
        return candidates

    @classmethod
    def _derive_from_anchor(
        cls,
        anchor_url: str,
        resource_id: str,
        page_count: int,
        mirror: str,
    ) -> tuple[list[dict[str, object]], str] | None:
        parsed = urlsplit(anchor_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != "i.pximg.net":
            return None

        path_match = re.fullmatch(
            r"/(?:c/[^/]+/)?(?:img-master|custom-thumb|img-original)/img/"
            r"(?P<timestamp>\d{4}/\d{2}/\d{2}/\d{2}/\d{2}/\d{2})/"
            r"(?P<filename>[^/]+)",
            parsed.path,
        )
        if path_match is None:
            return None

        filename_match = re.fullmatch(
            rf"(?P<stem>{re.escape(str(resource_id))}(?:-[A-Za-z0-9]+)?)_p0"
            r"(?:_(?:square1200|custom1200|master1200))?\.(?:jpe?g|png|gif)",
            path_match.group("filename"),
            flags=re.IGNORECASE,
        )
        if filename_match is None:
            return None

        timestamp = path_match.group("timestamp")
        stem = filename_match.group("stem")
        media: list[dict[str, object]] = []
        thumbnail: str | None = None
        for page in range(page_count):
            regular = cls._rewrite_pixiv_url(
                f"https://i.pximg.net/img-master/img/{timestamp}/"
                f"{stem}_p{page}_master1200.jpg",
                mirror,
            )
            originals = [
                cls._rewrite_pixiv_url(
                    f"https://i.pximg.net/img-original/img/{timestamp}/"
                    f"{stem}_p{page}.{extension}",
                    mirror,
                )
                for extension in cls._ORIGINAL_EXTENSIONS
            ]
            download_urls = [
                url for url in [*originals, regular] if isinstance(url, str) and url
            ]
            if not download_urls or regular is None:
                return None
            media.append(
                {
                    "url": download_urls[0],
                    "fallback_urls": download_urls[1:],
                    "type": "image",
                }
            )
            if thumbnail is None:
                thumbnail = regular

        if thumbnail is None:
            return None
        return media, thumbnail

    @classmethod
    def _derive_restricted_media(
        cls,
        body: dict,
        resource_id: str,
        mirror: str,
    ) -> tuple[list[dict[str, object]], str]:
        page_count = cls._to_int(body.get("pageCount"), 0)
        if page_count <= 0:
            raise ValueError("Pixiv 受限作品响应缺少有效页数")

        for anchor_url in cls._anchor_candidates(body, resource_id):
            derived = cls._derive_from_anchor(
                anchor_url, resource_id, page_count, mirror
            )
            if derived is not None:
                return derived
        raise ValueError("Pixiv 受限作品响应中没有可派生的图片地址")

    @classmethod
    def _media_download_urls(cls, media: dict, mirror: str) -> list[str]:
        values: list[object] = [media.get("url")]
        fallback_urls = media.get("fallback_urls")
        if isinstance(fallback_urls, list):
            values.extend(fallback_urls)

        urls: list[str] = []
        for value in values:
            url = cls._rewrite_pixiv_url(value, mirror)
            if url and url not in urls:
                urls.append(url)
        return urls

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
            if body.get("isLoginOnly") is True:
                raise ValueError("Pixiv 作品仅登录可见，匿名链路无法解析")

            content_rating = self._content_rating(body)
            self._ensure_rating_enabled(config, content_rating)
            mirror = config.media_parser_pixiv_mirror
            if content_rating == "general":
                pages_response = await client.get(f"{self.API_BASE}/{resource_id}/pages")
                pages_response.raise_for_status()
                pages = self._response_body(pages_response.json(), "分页图片", list)
                assert isinstance(pages, list)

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
            else:
                image_media, thumbnail = self._derive_restricted_media(
                    body, resource_id, mirror
                )

            if not image_media:
                raise ValueError("Pixiv 分页图片响应中没有可用图片地址")

            media_urls = image_media
            is_ugoira = self._to_int(body.get("illustType"), -1) == 2
            if is_ugoira and content_rating == "general":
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
            elif is_ugoira:
                media_urls = [image_media[0]]
                logger.info(
                    f"[PixivParser] 受限 Ugoira 匿名降级为静态首帧: "
                    f"id={resource_id}, rating={content_rating}"
                )

        title = body.get("title") or body.get("illustTitle") or "无标题"
        author = body.get("userName") or "Unknown"
        return MediaInfo(
            platform=self.platform,
            content_rating=content_rating,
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
                candidate_urls = self._media_download_urls(
                    media, config.media_parser_pixiv_mirror
                )
                if not candidate_urls:
                    logger.warning(
                        f"[PixivParser] 媒体地址为空: id={media_info.resource_id}, index={index}"
                    )
                    continue
                url = candidate_urls[0]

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

                last_error: Exception | None = None
                for candidate_url in candidate_urls:
                    try:
                        files.append(
                            await self._download_image(
                                client,
                                candidate_url,
                                f"{media_info.resource_id}_p{index}",
                            )
                        )
                        break
                    except Exception as exc:
                        last_error = exc
                else:
                    logger.warning(
                        f"[PixivParser] 图片下载失败: id={media_info.resource_id}, "
                        f"index={index}, candidates={len(candidate_urls)}, "
                        f"error={type(last_error).__name__}: {last_error}"
                    )

        return files
