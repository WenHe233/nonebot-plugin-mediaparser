"""
Pixiv 解析器

使用 Pixiv AJAX API 获取元数据，优先直连 i.pximg.net 并在异常/慢速时自动切换镜像下载图片与 Ugoira。
"""

import asyncio
import html
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from ..utils.images import make_card_preview_data_uri
from ..utils.video import ugoira_zip_to_gif
from .base import BaseParser, ContentRatingDisabledError


@dataclass
class _DownloadSessionState:
    """单次作品下载会话的主机健康状态与 R-18 扩展名亲和记录。"""

    hosts: list[str]
    degraded_hosts: set[str] = field(default_factory=set)
    preferred_ext: str | None = None

    def ordered_hosts(self) -> list[str]:
        healthy = [h for h in self.hosts if h not in self.degraded_hosts]
        degraded = [h for h in self.hosts if h in self.degraded_hosts]
        return healthy + degraded

    def mark_degraded(self, origin: str) -> None:
        self.degraded_hosts.add(origin)


class PixivParser(BaseParser):
    """Pixiv 解析器（使用 Pixiv AJAX API + 多主机自动故障切换）。"""

    platform = "pixiv"
    API_BASE = "https://www.pixiv.net/ajax/illust"
    _DIRECT_IMAGE_HOST = "i.pximg.net"
    _DIRECT_IMAGE_ORIGIN = "https://i.pximg.net"
    _DEFAULT_MIRROR_HOST = "i.pixiv.re"
    _DEFAULT_MIRROR_ORIGIN = "https://i.pixiv.re"
    _BACKUP_MIRROR_ORIGINS = ("https://i.pixiv.cat",)
    _KNOWN_IMAGE_HOSTS = frozenset(
        {"i.pximg.net", "i.pixiv.re", "i.pixiv.cat", "i.pixiv.nl"}
    )
    _PXIMG_REFERER = "https://www.pixiv.net/"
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
    DOWNLOAD_CONCURRENCY = 4
    IMAGE_MAX_BYTES = 50 * 1024 * 1024
    UGOIRA_MAX_BYTES = 80 * 1024 * 1024

    @staticmethod
    def _build_timeout(timeout_sec: float) -> httpx.Timeout:
        base = max(0.5, float(timeout_sec or 30))
        return httpx.Timeout(
            connect=min(base, 10.0),
            read=min(base, 15.0),
            write=min(base, 10.0),
            pool=min(base, 10.0),
        )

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
        mirror = (value or "").strip()
        if not mirror:
            return None
        if "://" not in mirror:
            mirror = f"https://{mirror}"
        parsed = urlsplit(mirror)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        return parsed.scheme, parsed.netloc

    @classmethod
    def _resolve_host_origins(cls, mirror: str) -> list[str]:
        """构造图片/Ugoira 下载主机优先链：默认优先直连 i.pximg.net，自定义镜像优先走配置值。"""
        parsed_mirror = cls._mirror_origin(mirror)
        origins: list[str] = []

        def add(origin: str) -> None:
            if origin and origin not in origins:
                origins.append(origin)

        if parsed_mirror is None:
            add(cls._DIRECT_IMAGE_ORIGIN)
            add(cls._DEFAULT_MIRROR_ORIGIN)
            for backup in cls._BACKUP_MIRROR_ORIGINS:
                add(backup)
            return origins

        scheme, netloc = parsed_mirror
        configured_origin = f"{scheme}://{netloc}"
        configured_host = (urlsplit(configured_origin).hostname or "").lower()

        if configured_host in {cls._DIRECT_IMAGE_HOST, cls._DEFAULT_MIRROR_HOST}:
            # 默认配置（i.pixiv.re）或显式指定 i.pximg.net：直连优先，镜像自动故障切换
            add(cls._DIRECT_IMAGE_ORIGIN)
            add(
                configured_origin
                if configured_host == cls._DEFAULT_MIRROR_HOST
                else cls._DEFAULT_MIRROR_ORIGIN
            )
            for backup in cls._BACKUP_MIRROR_ORIGINS:
                add(backup)
        else:
            # 用户显式配置自定义镜像：优先使用自定义镜像，失败回退直连与备用镜像
            add(configured_origin)
            add(cls._DIRECT_IMAGE_ORIGIN)
            for backup in cls._BACKUP_MIRROR_ORIGINS:
                add(backup)

        return origins

    @classmethod
    def _primary_origin(cls, mirror: str) -> str:
        return cls._resolve_host_origins(mirror)[0]

    @classmethod
    def _rewrite_pixiv_url(cls, value: object, mirror: str) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        parsed = urlsplit(value)
        if (parsed.hostname or "").lower() != cls._DIRECT_IMAGE_HOST:
            return value
        origin = cls._mirror_origin(mirror)
        if origin is None:
            return value
        scheme, netloc = origin
        return urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))

    @classmethod
    def _is_rewritable_pixiv_url(cls, url: str, mirror: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in cls._KNOWN_IMAGE_HOSTS:
            return True
        parsed_mirror = cls._mirror_origin(mirror)
        if parsed_mirror is not None:
            mirror_host = (urlsplit(f"{parsed_mirror[0]}://{parsed_mirror[1]}").hostname or "").lower()
            if host == mirror_host:
                return True
        return False

    @classmethod
    def _rewrite_to_origin(cls, url: str, origin: str, mirror: str) -> str:
        if not cls._is_rewritable_pixiv_url(url, mirror):
            return url
        parsed_url = urlsplit(url)
        parsed_origin = urlsplit(origin)
        if parsed_origin.scheme not in {"http", "https"} or not parsed_origin.netloc:
            return url
        return urlunsplit(
            (
                parsed_origin.scheme,
                parsed_origin.netloc,
                parsed_url.path,
                parsed_url.query,
                parsed_url.fragment,
            )
        )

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
        *,
        is_ugoira: bool = False,
    ) -> tuple[list[dict[str, object]], str] | None:
        parsed = urlsplit(anchor_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != cls._DIRECT_IMAGE_HOST:
            return None

        path_match = re.fullmatch(
            r"/(?:c/[^/]+/)?(?:img-master|custom-thumb|img-original)/img/"
            r"(?P<timestamp>\d{4}/\d{2}/\d{2}/\d{2}/\d{2}/\d{2})/"
            r"(?P<filename>[^/]+)",
            parsed.path,
        )
        if path_match is None:
            return None

        timestamp = path_match.group("timestamp")
        filename = path_match.group("filename")
        primary_origin = cls._primary_origin(mirror)

        if is_ugoira:
            ugoira_match = re.fullmatch(
                rf"(?P<stem>{re.escape(str(resource_id))}(?:-[A-Za-z0-9]+)?)"
                r"(?P<kind>_p0|_ugoira0)?"
                r"(?:_(?:square1200|custom1200|master1200))?\.(?:jpe?g|png|gif)",
                filename,
                flags=re.IGNORECASE,
            )
            if ugoira_match is None:
                return None
            stem = ugoira_match.group("stem")
            had_p0 = (ugoira_match.group("kind") or "").lower() == "_p0"

            ugoira_originals = [
                cls._rewrite_pixiv_url(
                    f"https://i.pximg.net/img-original/img/{timestamp}/"
                    f"{stem}_ugoira0.{extension}",
                    primary_origin,
                )
                for extension in cls._ORIGINAL_EXTENSIONS
            ]
            ugoira_regular = cls._rewrite_pixiv_url(
                f"https://i.pximg.net/img-master/img/{timestamp}/"
                f"{stem}_master1200.jpg",
                primary_origin,
            )
            p0_originals = (
                [
                    cls._rewrite_pixiv_url(
                        f"https://i.pximg.net/img-original/img/{timestamp}/"
                        f"{stem}_p0.{extension}",
                        primary_origin,
                    )
                    for extension in cls._ORIGINAL_EXTENSIONS
                ]
                if had_p0
                else []
            )
            p0_regular = (
                cls._rewrite_pixiv_url(
                    f"https://i.pximg.net/img-master/img/{timestamp}/"
                    f"{stem}_p0_master1200.jpg",
                    primary_origin,
                )
                if had_p0
                else None
            )
            raw_list = (
                [*p0_originals, p0_regular, *ugoira_originals, ugoira_regular]
                if had_p0
                else [*ugoira_originals, ugoira_regular]
            )
            download_urls: list[str] = []
            for url in raw_list:
                if isinstance(url, str) and url and url not in download_urls:
                    download_urls.append(url)
            thumbnail = p0_regular if had_p0 and p0_regular else ugoira_regular
            if not download_urls or thumbnail is None:
                return None
            return (
                [
                    {
                        "url": download_urls[0],
                        "fallback_urls": download_urls[1:],
                        "type": "image",
                    }
                ],
                thumbnail,
            )

        filename_match = re.fullmatch(
            rf"(?P<stem>{re.escape(str(resource_id))}(?:-[A-Za-z0-9]+)?)_p0"
            r"(?:_(?:square1200|custom1200|master1200))?\.(?:jpe?g|png|gif)",
            filename,
            flags=re.IGNORECASE,
        )
        if filename_match is None:
            return None

        stem = filename_match.group("stem")
        media: list[dict[str, object]] = []
        thumbnail: str | None = None
        for page in range(page_count):
            regular = cls._rewrite_pixiv_url(
                f"https://i.pximg.net/img-master/img/{timestamp}/"
                f"{stem}_p{page}_master1200.jpg",
                primary_origin,
            )
            originals = [
                cls._rewrite_pixiv_url(
                    f"https://i.pximg.net/img-original/img/{timestamp}/"
                    f"{stem}_p{page}.{extension}",
                    primary_origin,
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
        *,
        is_ugoira: bool | None = None,
    ) -> tuple[list[dict[str, object]], str]:
        page_count = cls._to_int(body.get("pageCount"), 0)
        if page_count <= 0:
            raise ValueError("Pixiv 受限作品响应缺少有效页数")

        ugoira_flag = (
            cls._to_int(body.get("illustType"), -1) == 2
            if is_ugoira is None
            else is_ugoira
        )
        for anchor_url in cls._anchor_candidates(body, resource_id):
            derived = cls._derive_from_anchor(
                anchor_url,
                resource_id,
                page_count,
                mirror,
                is_ugoira=ugoira_flag,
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

        primary_origin = cls._primary_origin(mirror)
        urls: list[str] = []
        for value in values:
            if not isinstance(value, str) or not value:
                continue
            url = cls._rewrite_to_origin(value, primary_origin, mirror)
            if url and url not in urls:
                urls.append(url)
        return urls

    @staticmethod
    def _order_paths_by_ext(urls: list[str], preferred_ext: str | None) -> list[str]:
        """若首页已探测到原图扩展名（如 png），对 img-original 候选优先尝试该扩展名。"""
        if not preferred_ext or len(urls) <= 1:
            return list(urls)
        target_suffix = f".{preferred_ext.lower()}"
        preferred: list[str] = []
        others: list[str] = []
        for url in urls:
            path_lower = urlsplit(url).path.lower()
            if "/img-original/" in path_lower and path_lower.endswith(target_suffix):
                preferred.append(url)
            else:
                others.append(url)
        return preferred + others

    async def parse(self, resource_id: str) -> MediaInfo:
        """通过 Pixiv AJAX API 解析作品元数据与媒体地址。"""
        config = get_config()
        artwork_url = f"https://www.pixiv.net/artworks/{resource_id}"
        headers = {
            "Referer": artwork_url,
            "User-Agent": self._USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
        }
        api_deadline = max(0.5, float(config.media_parser_timeout or 30))

        async with httpx.AsyncClient(
            timeout=self._build_timeout(api_deadline),
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            headers=headers,
            follow_redirects=True,
        ) as client:
            info_response = await asyncio.wait_for(
                client.get(f"{self.API_BASE}/{resource_id}", params={"lang": "zh"}),
                timeout=api_deadline,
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
            primary_origin = self._primary_origin(mirror)
            is_ugoira = self._to_int(body.get("illustType"), -1) == 2

            if content_rating == "general":
                pages_response = await asyncio.wait_for(
                    client.get(f"{self.API_BASE}/{resource_id}/pages"),
                    timeout=api_deadline,
                )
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
                        urls.get("original") or urls.get("regular"), primary_origin
                    )
                    preview = self._rewrite_pixiv_url(
                        urls.get("regular") or urls.get("small") or urls.get("original"),
                        primary_origin,
                    )
                    if not original:
                        continue
                    entry: dict[str, object] = {"url": original, "type": "image"}
                    if preview and preview != original:
                        entry["fallback_urls"] = [preview]
                    image_media.append(entry)
                    if thumbnail is None:
                        thumbnail = preview or original
            else:
                image_media, thumbnail = self._derive_restricted_media(
                    body, resource_id, mirror, is_ugoira=is_ugoira
                )

            if not image_media:
                raise ValueError("Pixiv 分页图片响应中没有可用图片地址")

            media_urls = image_media
            if is_ugoira and content_rating == "general":
                try:
                    ugoira_response = await asyncio.wait_for(
                        client.get(f"{self.API_BASE}/{resource_id}/ugoira_meta"),
                        timeout=api_deadline,
                    )
                    ugoira_response.raise_for_status()
                    ugoira = self._response_body(
                        ugoira_response.json(), "Ugoira 元数据", dict
                    )
                    assert isinstance(ugoira, dict)
                    zip_url = self._rewrite_pixiv_url(
                        ugoira.get("src") or ugoira.get("originalSrc"), primary_origin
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
    def _image_extension(cls, content_type_header: str, url: str) -> str:
        content_type = content_type_header.split(";", 1)[0].strip().lower()
        if content_type not in cls._CONTENT_TYPE_EXTENSIONS:
            raise ValueError(f"Pixiv 图片响应类型无效: {content_type or 'missing'}")
        extension = Path(urlsplit(url).path).suffix.lower().lstrip(".")
        if extension in {"jpg", "jpeg", "png", "gif", "webp"}:
            return "jpg" if extension == "jpeg" else extension
        return cls._CONTENT_TYPE_EXTENSIONS[content_type]

    @staticmethod
    def _validate_zip_bytes(data: bytes, content_type_header: str) -> None:
        content_type = content_type_header.split(";", 1)[0].strip().lower()
        valid_types = {
            "application/zip",
            "application/x-zip-compressed",
            "application/octet-stream",
        }
        if content_type not in valid_types or not data.startswith(b"PK"):
            raise ValueError(f"Pixiv Ugoira ZIP 响应类型无效: {content_type or 'missing'}")

    async def _stream_with_deadline(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        deadline_seconds: float,
        max_bytes: int,
    ) -> tuple[bytes, str]:
        """带墙钟总耗时上限与体积上限的流式抓取，避免慢镜像滴水式传输无限挂起。"""
        deadline = time.monotonic() + max(0.05, deadline_seconds)

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"下载超过总超时限制 ({deadline_seconds:.1f}s)")
            return left

        stream_cm = client.stream("GET", url)
        response = await asyncio.wait_for(stream_cm.__aenter__(), timeout=remaining())
        try:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "")
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        raise ValueError("Pixiv 媒体超过体积上限")
                except ValueError as exc:
                    if "体积上限" in str(exc):
                        raise

            chunks: list[bytes] = []
            total = 0
            iterator = response.aiter_bytes()
            while True:
                try:
                    chunk = await asyncio.wait_for(iterator.__anext__(), timeout=remaining())
                except StopAsyncIteration:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Pixiv 媒体超过体积上限")
                chunks.append(chunk)

            data = b"".join(chunks)
            if not data:
                raise ValueError("Pixiv 媒体响应为空")
            return data, content_type
        finally:
            await stream_cm.__aexit__(None, None, None)

    async def _download_image(
        self,
        client: httpx.AsyncClient,
        url: str,
        filename_prefix: str,
        *,
        deadline_seconds: float,
    ) -> MediaFile:
        data, content_type = await self._stream_with_deadline(
            client,
            url,
            deadline_seconds=deadline_seconds,
            max_bytes=self.IMAGE_MAX_BYTES,
        )
        extension = self._image_extension(content_type, url)
        media_type = "gif" if extension == "gif" else "image"
        return MediaFile(
            filename=f"{filename_prefix}.{extension}",
            data=data,
            media_type=media_type,
        )

    async def _download_image_with_failover(
        self,
        client: httpx.AsyncClient,
        candidate_urls: list[str],
        filename_prefix: str,
        *,
        mirror: str,
        state: _DownloadSessionState,
        deadline_seconds: float,
    ) -> tuple[MediaFile | None, Exception | None]:
        """按主机健康顺序 + 扩展名亲和下载单页图片；主机故障立即切换，仅 404/410 切换扩展名。"""
        ordered_paths = self._order_paths_by_ext(candidate_urls, state.preferred_ext)
        has_rewritable = any(
            self._is_rewritable_pixiv_url(url, mirror) for url in ordered_paths
        )
        hosts_to_try = state.ordered_hosts() if has_rewritable else [""]
        last_error: Exception | None = None

        for origin in hosts_to_try:
            all_not_found_on_host = True
            for path_url in ordered_paths:
                target_url = (
                    self._rewrite_to_origin(path_url, origin, mirror)
                    if origin
                    else path_url
                )
                try:
                    media_file = await self._download_image(
                        client,
                        target_url,
                        filename_prefix,
                        deadline_seconds=deadline_seconds,
                    )
                    if "/img-original/" in urlsplit(target_url).path.lower():
                        ext = Path(media_file.filename).suffix.lower().lstrip(".")
                        if ext in self._ORIGINAL_EXTENSIONS:
                            state.preferred_ext = ext
                    return media_file, None
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    status = exc.response.status_code
                    if status in (404, 410):
                        # 404 属于资源扩展名不存在，继续在同一健康主机探测下一个扩展名/降级图
                        continue
                    # 403/429/5xx 属于主机或上游网关问题，立即降级该主机并切换下一主机
                    all_not_found_on_host = False
                    if origin:
                        state.mark_degraded(origin)
                    break
                except ValueError as exc:
                    last_error = exc
                    if "体积上限" in str(exc):
                        # 单张原图超限属于资源大小问题，继续在同一健康主机尝试降级图（master1200）
                        continue
                    all_not_found_on_host = False
                    if origin:
                        state.mark_degraded(origin)
                    break
                except (
                    TimeoutError,
                    asyncio.TimeoutError,
                    httpx.HTTPError,
                    OSError,
                ) as exc:
                    last_error = exc
                    all_not_found_on_host = False
                    if origin:
                        state.mark_degraded(origin)
                    break

            if all_not_found_on_host and origin == self._DIRECT_IMAGE_ORIGIN:
                # 直连官方源全路径均 404 时，镜像回源结果一致，无需重复撞 404
                break

        return None, last_error

    async def _download_ugoira_zip_with_failover(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        mirror: str,
        state: _DownloadSessionState,
        deadline_seconds: float,
    ) -> bytes:
        has_rewritable = self._is_rewritable_pixiv_url(url, mirror)
        hosts_to_try = state.ordered_hosts() if has_rewritable else [""]
        last_error: Exception | None = None

        for origin in hosts_to_try:
            target_url = self._rewrite_to_origin(url, origin, mirror) if origin else url
            try:
                data, content_type = await self._stream_with_deadline(
                    client,
                    target_url,
                    deadline_seconds=deadline_seconds,
                    max_bytes=self.UGOIRA_MAX_BYTES,
                )
                self._validate_zip_bytes(data, content_type)
                return data
            except Exception as exc:
                last_error = exc
                if origin:
                    state.mark_degraded(origin)
        assert last_error is not None
        raise last_error

    async def fetch_thumbnail_data_uri(
        self,
        thumbnail_url: str,
        *,
        referer: str | None = None,
    ) -> str | None:
        """经代理与多主机故障切换预取卡片缩略图并编码为轻量 data: URI，避免 Playwright 阻塞。"""
        if not isinstance(thumbnail_url, str) or not thumbnail_url.strip():
            return None
        if thumbnail_url.startswith("data:"):
            return thumbnail_url

        config = get_config()
        mirror = config.media_parser_pixiv_mirror
        thumb_deadline = min(max(0.5, float(config.media_parser_timeout or 30)), 12.0)
        headers = {
            "Referer": (
                referer
                if isinstance(referer, str) and referer.startswith("https://www.pixiv.net/")
                else self._PXIMG_REFERER
            ),
            "User-Agent": self._USER_AGENT,
        }
        state = _DownloadSessionState(hosts=self._resolve_host_origins(mirror))

        async with httpx.AsyncClient(
            timeout=self._build_timeout(thumb_deadline),
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            headers=headers,
            follow_redirects=True,
        ) as client:
            media_file, _ = await self._download_image_with_failover(
                client,
                [thumbnail_url],
                "pixiv_thumb",
                mirror=mirror,
                state=state,
                deadline_seconds=thumb_deadline,
            )
            if media_file is None:
                return None
            return await asyncio.to_thread(
                make_card_preview_data_uri, media_file.data, max_side=640
            )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """优先直连 i.pximg.net 并在失败时自动切换镜像并发下载作品图片；Ugoira 失败时回退首帧。"""
        config = get_config()
        mirror = config.media_parser_pixiv_mirror
        base_timeout = max(0.5, float(config.media_parser_timeout or 30))
        referer = (
            media_info.url
            if isinstance(media_info.url, str)
            and media_info.url.startswith("https://www.pixiv.net/")
            else self._PXIMG_REFERER
        )
        headers = {"Referer": referer, "User-Agent": self._USER_AGENT}
        state = _DownloadSessionState(hosts=self._resolve_host_origins(mirror))
        results: list[MediaFile | None] = [None] * len(media_info.media_urls)

        async with httpx.AsyncClient(
            timeout=self._build_timeout(base_timeout),
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
            headers=headers,
            follow_redirects=True,
        ) as client:
            image_jobs: list[tuple[int, list[str]]] = []

            for index, media in enumerate(media_info.media_urls):
                media_type = media.get("type")
                candidate_urls = self._media_download_urls(media, mirror)
                if not candidate_urls:
                    logger.warning(
                        f"[PixivParser] 媒体地址为空: id={media_info.resource_id}, index={index}"
                    )
                    continue

                if media_type == "ugoira":
                    url = candidate_urls[0]
                    if config.media_parser_convert_to_gif:
                        try:
                            zip_data = await self._download_ugoira_zip_with_failover(
                                client,
                                url,
                                mirror=mirror,
                                state=state,
                                deadline_seconds=max(base_timeout, base_timeout * 1.5),
                            )
                            frames = self._extract_frames(media.get("frames"))
                            gif_data = await asyncio.to_thread(
                                ugoira_zip_to_gif, zip_data, frames
                            )
                            results[index] = MediaFile(
                                filename=f"{media_info.resource_id}.gif",
                                data=gif_data,
                                media_type="gif",
                            )
                            continue
                        except Exception as exc:
                            logger.warning(
                                f"[PixivParser] Ugoira 转换失败，回退首帧: "
                                f"id={media_info.resource_id}, "
                                f"error={type(exc).__name__}: {exc}"
                            )

                    fallback_url = media.get("fallback_url")
                    if not isinstance(fallback_url, str) or not fallback_url:
                        continue
                    fallback_file, fallback_err = await self._download_image_with_failover(
                        client,
                        [fallback_url],
                        f"{media_info.resource_id}_p0",
                        mirror=mirror,
                        state=state,
                        deadline_seconds=base_timeout,
                    )
                    if fallback_file is not None:
                        results[index] = fallback_file
                    else:
                        logger.warning(
                            f"[PixivParser] Ugoira 首帧下载失败: "
                            f"id={media_info.resource_id}, "
                            f"error={type(fallback_err).__name__}: {fallback_err}"
                        )
                    continue

                image_jobs.append((index, candidate_urls))

            async def run_image_job(idx: int, cands: list[str]) -> None:
                media_file, last_error = await self._download_image_with_failover(
                    client,
                    cands,
                    f"{media_info.resource_id}_p{idx}",
                    mirror=mirror,
                    state=state,
                    deadline_seconds=base_timeout,
                )
                if media_file is not None:
                    results[idx] = media_file
                else:
                    logger.warning(
                        f"[PixivParser] 图片下载失败: id={media_info.resource_id}, "
                        f"index={idx}, candidates={len(cands)}, "
                        f"error={type(last_error).__name__}: {last_error}"
                    )

            if image_jobs:
                # 先探测第一张，预热健康主机与 R-18 原图扩展名亲和，剩余页并发下载
                first_idx, first_cands = image_jobs[0]
                await run_image_job(first_idx, first_cands)

                if len(image_jobs) > 1:
                    semaphore = asyncio.Semaphore(self.DOWNLOAD_CONCURRENCY)

                    async def bounded_job(idx: int, cands: list[str]) -> None:
                        async with semaphore:
                            await run_image_job(idx, cands)

                    await asyncio.gather(
                        *(bounded_job(idx, cands) for idx, cands in image_jobs[1:])
                    )

        return [item for item in results if item is not None]
