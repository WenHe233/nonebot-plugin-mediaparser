"""小红书笔记解析器（免登录 SSR 优先，支持可选 Cookie 兜底）。"""

from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from ..utils.remote_media import (
    FetchedImage,
    ImageFetchBudget,
    fetch_binary_bytes,
    fetch_image_bytes,
    normalize_image_for_chat,
    validate_public_url,
)
from .base import BaseParser, ParserUpstreamError

_XHS_REDIRECT_SUFFIXES = ("xhslink.com", "xhslink.cn", "xiaohongshu.com")
_XHS_COOKIE_SUFFIXES = ("xiaohongshu.com",)
_XHS_SHORT_HOSTS = frozenset(
    {"xhslink.com", "www.xhslink.com", "m.xhslink.com", "xhslink.cn", "www.xhslink.cn", "m.xhslink.cn"}
)
_NOTE_ID_RE = re.compile(
    r"/(?:explore|discovery/item|user/profile/[0-9a-zA-Z]+)/([0-9a-zA-Z]+)",
    re.IGNORECASE,
)
_INITIAL_STATE_ASSIGN_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_TOPIC_SUFFIX_RE = re.compile(r"#([^#\r\n]+?)\[话题\]#")
_CST = timezone(timedelta(hours=8))


def _extract_balanced_js_object(source: str, start_idx: int) -> str | None:
    """从 start_idx（'{'）提取括号配平的 JS 对象字面量，忽略字符串内括号与后续语句。"""
    length = len(source)
    if start_idx >= length or source[start_idx] != "{":
        return None
    depth = 0
    in_string = False
    escape_next = False

    for i in range(start_idx, length):
        ch = source[i]
        if in_string:
            if escape_next:
                escape_next = False
            elif ch == "\\":
                escape_next = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start_idx : i + 1]
    return None


def _replace_js_undefined(raw: str) -> str:
    """将 JS 对象字面量中的非字符串 undefined 替换为 JSON null。"""
    out: list[str] = []
    in_string = False
    escape_next = False
    i = 0
    length = len(raw)

    while i < length:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escape_next:
                escape_next = False
            elif ch == "\\":
                escape_next = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if (
            raw.startswith("undefined", i)
            and (i == 0 or not (raw[i - 1].isalnum() or raw[i - 1] in "_$"))
            and (i + 9 == length or not (raw[i + 9].isalnum() or raw[i + 9] in "_$"))
        ):
            out.append("null")
            i += 9
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _parse_cn_count(value: object) -> int | None:
    """解析小红书计数（支持 int、数字字符串、'1.2万'、'1.2w'、'10+' 等格式）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    text = str(value).strip().rstrip("+").replace(",", "")
    if not text:
        return None
    multiplier = 1.0
    lowered = text.lower()
    if text.endswith("万") or lowered.endswith("w"):
        multiplier = 10_000.0
        text = text[:-1]
    elif text.endswith("亿"):
        multiplier = 100_000_000.0
        text = text[:-1]
    elif lowered.endswith("k"):
        multiplier = 1_000.0
        text = text[:-1]
    try:
        parsed = float(text)
    except ValueError:
        return None
    if not math.isfinite(parsed):
        return None
    try:
        return int(round(parsed * multiplier))
    except (OverflowError, ValueError):
        return None


def _format_timestamp(ts: object) -> str:
    """将 Unix 时间戳（秒或毫秒）格式化为东八区可读日期。"""
    if ts is None or isinstance(ts, bool):
        return ""
    if isinstance(ts, float) and not math.isfinite(ts):
        return ""
    try:
        num = int(ts)
    except (TypeError, ValueError, OverflowError):
        return ""
    if num <= 0:
        return ""
    if num > 10_000_000_000:
        num = num // 1000
    try:
        dt = datetime.fromtimestamp(num, tz=_CST)
    except (OSError, OverflowError, ValueError):
        return ""
    return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour:02d}:{dt.minute:02d}"


def _upgrade_https(url: str) -> str:
    value = url.strip()
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("http://"):
        return "https://" + value[7:]
    return value


def _clean_desc(desc: str) -> str:
    return _TOPIC_SUFFIX_RE.sub(r"#\1", desc or "").strip()


def _is_xhs_cookie_target(url: str) -> bool:
    """Cookie 仅允许通过 HTTPS 发往 xiaohongshu.com 及其子域，绝不发给短链域或 HTTP。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _XHS_COOKIE_SUFFIXES)


def _iter_str_candidates(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


class XiaohongshuParser(BaseParser):
    """小红书笔记解析器（图文/视频主贴）。"""

    platform = "xiaohongshu"

    IMAGE_MAX_BYTES = 20 * 1024 * 1024
    IMAGE_TOTAL_MAX_BYTES = 150 * 1024 * 1024
    VIDEO_MAX_BYTES = 100 * 1024 * 1024
    AVATAR_MAX_BYTES = 2 * 1024 * 1024
    IMAGE_CONCURRENCY = 4
    MAX_REDIRECTS = 5

    DESKTOP_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.xiaohongshu.com/",
    }

    MOBILE_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.xiaohongshu.com",
        "Referer": "https://www.xiaohongshu.com/",
    }

    def __init__(self) -> None:
        self._image_cache: dict[str, FetchedImage | None] = {}

    @staticmethod
    def _normalize_input_url(resource_id: str) -> str:
        raw = resource_id.strip()
        if not raw.lower().startswith(("http://", "https://")):
            return f"https://{raw.lstrip('/')}"
        return raw

    @staticmethod
    def _is_login_or_captcha_url(url: str) -> bool:
        try:
            path = (urlparse(url).path or "").lower()
        except ValueError:
            return False
        return any(
            marker in path
            for marker in ("/login", "/website-login", "/captcha", "/error")
        )

    @staticmethod
    def _extract_note_id_and_query(url: str) -> tuple[str | None, str]:
        try:
            parsed = urlparse(url)
        except ValueError:
            return None, ""
        match = _NOTE_ID_RE.search(parsed.path or "")
        note_id = match.group(1) if match else None
        if not note_id:
            qs = parse_qs(parsed.query)
            candidate = (qs.get("note_id") or qs.get("id") or [""])[0]
            if re.fullmatch(r"[0-9a-zA-Z]+", candidate):
                note_id = candidate
        return note_id, parsed.query or ""

    async def _resolve_short_url(
        self,
        url: str,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        *,
        via_proxy: bool = False,
    ) -> str:
        """展开短链（严格不携带 Cookie，防跨站与明文 HTTP 凭证泄漏）。"""
        safe_headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            validated = await validate_public_url(
                current,
                allow_http=True,
                allowed_suffixes=_XHS_REDIRECT_SUFFIXES,
                via_proxy=via_proxy,
            )
            if not validated:
                raise ParserUpstreamError("小红书链接地址无效")
            host = (urlparse(validated).hostname or "").lower()
            if host not in _XHS_SHORT_HOSTS:
                return validated

            response = await client.get(validated, headers=safe_headers)
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise ParserUpstreamError("小红书短链展开失败")
                current = urljoin(validated, location)
                continue
            return str(response.url)

        raise ParserUpstreamError("小红书短链重定向次数过多")

    @staticmethod
    def _extract_initial_state(html_text: str) -> dict | None:
        for match in _INITIAL_STATE_ASSIGN_RE.finditer(html_text):
            raw = _extract_balanced_js_object(html_text, match.end())
            if not raw:
                continue
            cleaned = _replace_js_undefined(raw)
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data
        return None

    @staticmethod
    def _extract_explore_note(state: dict, note_id: str) -> dict | None:
        note_section = state.get("note")
        if not isinstance(note_section, dict):
            return None
        detail_map = note_section.get("noteDetailMap")
        if not isinstance(detail_map, dict) or not detail_map:
            return None
        wrapper = detail_map.get(note_id)
        if not isinstance(wrapper, dict):
            for key, val in detail_map.items():
                if str(key).lower() == note_id.lower() and isinstance(val, dict):
                    wrapper = val
                    break
        if not isinstance(wrapper, dict) and len(detail_map) == 1:
            only_val = next(iter(detail_map.values()))
            if isinstance(only_val, dict):
                wrapper = only_val
        if not isinstance(wrapper, dict):
            return None
        note = wrapper.get("note")
        if isinstance(note, dict) and (
            note.get("title")
            or note.get("desc")
            or note.get("imageList")
            or note.get("video")
        ):
            return note
        return None

    @staticmethod
    def _extract_discovery_note(state: dict) -> tuple[dict | None, dict | None]:
        note_data_root = state.get("noteData")
        if not isinstance(note_data_root, dict):
            return None, None
        preload = note_data_root.get("normalNotePreloadData")
        preload_dict = preload if isinstance(preload, dict) else None

        data_wrapper = note_data_root.get("data")
        if not isinstance(data_wrapper, dict):
            return None, preload_dict
        note = data_wrapper.get("noteData")
        if isinstance(note, dict) and (
            note.get("title")
            or note.get("desc")
            or note.get("imageList")
            or note.get("video")
        ):
            return note, preload_dict
        return None, preload_dict

    @staticmethod
    def _extract_image_urls(note: dict, preload: dict | None = None) -> list[str]:
        urls: list[str] = []
        seen: set[str] = set()

        def add_url(raw: object) -> None:
            if not isinstance(raw, str) or not raw.strip():
                return
            upgraded = _upgrade_https(raw)
            if upgraded not in seen:
                seen.add(upgraded)
                urls.append(upgraded)

        image_list = note.get("imageList")
        if isinstance(image_list, list):
            for item in image_list:
                if not isinstance(item, dict):
                    continue
                chosen: str | None = None
                info_list = item.get("infoList")
                if isinstance(info_list, list):
                    for info in info_list:
                        if isinstance(info, dict) and info.get("imageScene") == "WB_DFT":
                            if isinstance(info.get("url"), str) and info["url"].strip():
                                chosen = info["url"]
                                break
                    if not chosen:
                        for info in info_list:
                            if isinstance(info, dict) and isinstance(info.get("url"), str):
                                if info["url"].strip():
                                    chosen = info["url"]
                                    break
                if not chosen:
                    for key in ("urlDefault", "urlSizeLarge", "url"):
                        val = item.get(key)
                        if isinstance(val, str) and val.strip():
                            chosen = val
                            break
                if chosen:
                    add_url(chosen)

        if not urls and isinstance(preload, dict):
            preload_imgs = preload.get("imagesList")
            if isinstance(preload_imgs, list):
                for item in preload_imgs:
                    if isinstance(item, dict):
                        add_url(item.get("urlSizeLarge") or item.get("url"))

        return urls

    @staticmethod
    def _extract_video_urls(note: dict) -> list[str]:
        video = note.get("video")
        if not isinstance(video, dict):
            return []
        media = video.get("media")
        if not isinstance(media, dict):
            return []
        stream = media.get("stream")
        if not isinstance(stream, dict):
            return []

        candidates: list[str] = []
        seen: set[str] = set()
        # 优先选择兼容性最高的 h264（QQ/Telegram 全端可播），其余编码依次兜底
        for codec in ("h264", "h265", "av1", "h266"):
            items = stream.get(codec)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_urls = [
                    *_iter_str_candidates(item.get("masterUrl")),
                    *_iter_str_candidates(item.get("backupUrls")),
                    *_iter_str_candidates(item.get("backupUrl")),
                ]
                for raw in raw_urls:
                    if raw.strip():
                        upgraded = _upgrade_https(raw)
                        if upgraded not in seen:
                            seen.add(upgraded)
                            candidates.append(upgraded)
        return candidates

    async def _fetch_ssr_page(
        self,
        client: httpx.AsyncClient,
        url: str,
        base_headers: dict[str, str],
        *,
        cookie: str = "",
        via_proxy: bool = False,
    ) -> tuple[str | None, bool]:
        """请求 SSR 页面（仅向 HTTPS xiaohongshu.com 域附带 Cookie），返回 (html_text, hit_risk)。"""
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            validated = await validate_public_url(
                current,
                allow_http=False,
                allowed_suffixes=_XHS_COOKIE_SUFFIXES,
                via_proxy=via_proxy,
            )
            if not validated:
                return None, False
            if self._is_login_or_captcha_url(validated):
                return None, True

            req_headers = dict(base_headers)
            if cookie and _is_xhs_cookie_target(validated):
                req_headers["Cookie"] = cookie

            response = await client.get(validated, headers=req_headers)
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    return None, False
                current = urljoin(validated, location)
                if self._is_login_or_captcha_url(current):
                    return None, True
                continue

            if response.status_code in (401, 403, 461, 471):
                return None, True
            if response.status_code >= 400:
                return None, False
            if self._is_login_or_captcha_url(str(response.url)):
                return None, True
            return response.text, False

        return None, False

    async def parse(self, resource_id: str) -> MediaInfo:
        config = get_config()
        proxy = config.media_parser_proxy or None
        cookie = (config.media_parser_xiaohongshu_cookies or "").strip()

        input_url = self._normalize_input_url(resource_id)

        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=proxy,
            follow_redirects=False,
        ) as client:
            via_proxy = bool(proxy)
            # 短链展开阶段绝不发送 Cookie
            resolved_url = await self._resolve_short_url(
                input_url, client, self.MOBILE_HEADERS, via_proxy=via_proxy
            )
            if self._is_login_or_captcha_url(resolved_url):
                raise ParserUpstreamError(
                    "需要登录或触发风控，请使用带分享参数的链接或配置 Cookie"
                )

            note_id, query = self._extract_note_id_and_query(resolved_url)
            if not note_id:
                raise ParserUpstreamError("无法从小红书链接中提取笔记 ID")

            query_suffix = f"?{query}" if query else ""
            explore_url = f"https://www.xiaohongshu.com/explore/{note_id}{query_suffix}"
            discovery_url = f"https://www.xiaohongshu.com/discovery/item/{note_id}{query_suffix}"

            note: dict | None = None
            preload: dict | None = None
            hit_risk = False

            # 1. 优先尝试桌面端 Explore SSR
            try:
                html_text, risk = await self._fetch_ssr_page(
                    client,
                    explore_url,
                    self.DESKTOP_HEADERS,
                    cookie=cookie,
                    via_proxy=via_proxy,
                )
                hit_risk = hit_risk or risk
                if html_text:
                    state = self._extract_initial_state(html_text)
                    if state:
                        note = self._extract_explore_note(state, note_id)
            except httpx.HTTPError as exc:
                logger.warning(f"[XiaohongshuParser] Explore SSR 请求失败: {type(exc).__name__}")

            # 2. 兜底尝试移动端 Discovery SSR
            if note is None:
                try:
                    html_text, risk = await self._fetch_ssr_page(
                        client,
                        discovery_url,
                        self.MOBILE_HEADERS,
                        cookie=cookie,
                        via_proxy=via_proxy,
                    )
                    hit_risk = hit_risk or risk
                    if html_text:
                        state = self._extract_initial_state(html_text)
                        if state:
                            note, preload = self._extract_discovery_note(state)
                except httpx.HTTPError as exc:
                    logger.warning(
                        f"[XiaohongshuParser] Discovery SSR 请求失败: {type(exc).__name__}"
                    )

        if note is None:
            if hit_risk:
                raise ParserUpstreamError(
                    "触发登录校验或风控，请使用带分享参数的链接或配置 Cookie"
                )
            raise ParserUpstreamError("笔记不存在、已删除或缺少访问参数")

        return await self._build_media_info(note_id, note, preload)

    async def _build_media_info(
        self,
        note_id: str,
        note: dict,
        preload: dict | None,
    ) -> MediaInfo:
        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout

        raw_desc = note.get("desc") if isinstance(note.get("desc"), str) else ""
        desc = _clean_desc(raw_desc)
        raw_title = note.get("title") if isinstance(note.get("title"), str) else ""
        title = raw_title.strip()
        if not title and desc:
            first_line = next((line.strip() for line in desc.splitlines() if line.strip()), "")
            title = first_line[:40]
        if not title:
            title = f"小红书笔记 {note_id}"

        user = note.get("user") if isinstance(note.get("user"), dict) else {}
        author = str(user.get("nickname") or user.get("nickName") or "小红书用户").strip()
        author_id = str(user.get("userId") or user.get("userid") or "").strip()
        avatar_raw = user.get("avatar") if isinstance(user.get("avatar"), str) else ""
        avatar_url = _upgrade_https(avatar_raw) if avatar_raw.strip() else None

        interact = note.get("interactInfo") if isinstance(note.get("interactInfo"), dict) else {}
        likes = _parse_cn_count(interact.get("likedCount"))
        collects = _parse_cn_count(interact.get("collectedCount"))
        comments = _parse_cn_count(interact.get("commentCount"))
        shares = _parse_cn_count(interact.get("shareCount"))

        date_str = _format_timestamp(note.get("time") or note.get("lastUpdateTime"))
        ip_location = str(note.get("ipLocation") or "").strip()

        tags: list[str] = []
        raw_tags = note.get("tagList")
        if isinstance(raw_tags, list):
            for tag_item in raw_tags:
                if isinstance(tag_item, dict):
                    name = str(tag_item.get("name") or "").strip()
                    if name and name not in tags:
                        tags.append(name)

        image_urls = self._extract_image_urls(note, preload)
        note_type_raw = str(note.get("type") or "").strip().lower()
        video_urls = self._extract_video_urls(note) if note_type_raw == "video" else []
        is_video = bool(video_urls)

        media_urls: list[dict] = []
        if is_video:
            cover = image_urls[0] if image_urls else None
            media_urls.append(
                {
                    "url": video_urls[0],
                    "backup_urls": video_urls[1:],
                    "type": "video",
                    "thumbnail": cover,
                }
            )
        else:
            for img_url in image_urls:
                media_urls.append({"url": img_url, "type": "image", "thumbnail": img_url})

        # 预取头像与最多 4 张卡片预览图（并缓存原字节供 download_media 复用）
        img_headers = {
            "User-Agent": self.DESKTOP_HEADERS["User-Agent"],
            "Referer": "https://www.xiaohongshu.com/",
        }
        budget = ImageFetchBudget(self.IMAGE_TOTAL_MAX_BYTES)
        avatar_data_uri: str | None = None
        if avatar_url:
            fetched_avatar = await fetch_image_bytes(
                avatar_url,
                headers=img_headers,
                timeout=min(timeout, 15),
                proxy=proxy,
                max_bytes=self.AVATAR_MAX_BYTES,
            )
            if fetched_avatar:
                avatar_data_uri = fetched_avatar.data_uri

        preview_candidates = image_urls[:1] if is_video else image_urls[:4]
        preview_data_uris: list[str] = []
        if preview_candidates:
            semaphore = asyncio.Semaphore(self.IMAGE_CONCURRENCY)

            async def prefetch_one(u: str) -> FetchedImage | None:
                async with semaphore:
                    fetched = await fetch_image_bytes(
                        u,
                        headers=img_headers,
                        timeout=timeout,
                        proxy=proxy,
                        max_bytes=self.IMAGE_MAX_BYTES,
                        budget=budget,
                    )
                    self._image_cache[u] = fetched
                    return fetched

            fetched_list = await asyncio.gather(*(prefetch_one(u) for u in preview_candidates))
            for item in fetched_list:
                if item is not None:
                    preview_data_uris.append(item.data_uri)

        canonical_url = f"https://www.xiaohongshu.com/explore/{note_id}"
        return MediaInfo(
            platform=self.platform,
            resource_id=note_id,
            url=canonical_url,
            title=title,
            description=desc,
            author=author,
            author_id=author_id,
            user_avatar=avatar_data_uri,
            date=date_str,
            likes=likes,
            replies_count=comments,
            retweets=shares,
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=preview_data_uris[0] if preview_data_uris else None,
            tags=tags,
            extra={
                "note_type": "video" if is_video else "image",
                "collected_count": collects,
                "ip_location": ip_location,
                "preview_images": preview_data_uris,
                "total_images": len(image_urls),
            },
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout
        headers = {
            "User-Agent": self.DESKTOP_HEADERS["User-Agent"],
            "Referer": "https://www.xiaohongshu.com/",
        }

        files: list[MediaFile] = []
        note_id = media_info.resource_id or "note"

        video_entries = [m for m in media_info.media_urls if m.get("type") == "video"]
        if video_entries:
            entry = video_entries[0]
            candidates = [entry.get("url"), *(entry.get("backup_urls") or [])]
            for url in candidates:
                if not isinstance(url, str) or not url:
                    continue
                data = await fetch_binary_bytes(
                    url,
                    headers=headers,
                    timeout=max(timeout, 60),
                    proxy=proxy,
                    max_bytes=self.VIDEO_MAX_BYTES,
                    expected_media="video",
                )
                if data:
                    files.append(
                        MediaFile(
                            filename=f"xhs_{note_id}.mp4",
                            data=data,
                            media_type="video",
                        )
                    )
                    break
            return files

        image_urls = [
            m["url"] for m in media_info.media_urls if m.get("type") == "image" and m.get("url")
        ]
        if not image_urls:
            return []

        budget = ImageFetchBudget(self.IMAGE_TOTAL_MAX_BYTES)
        semaphore = asyncio.Semaphore(self.IMAGE_CONCURRENCY)

        async def fetch_one(url: str) -> FetchedImage | None:
            if url in self._image_cache:
                return self._image_cache[url]
            async with semaphore:
                fetched = await fetch_image_bytes(
                    url,
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                    max_bytes=self.IMAGE_MAX_BYTES,
                    budget=budget,
                )
                self._image_cache[url] = fetched
                return fetched

        results = await asyncio.gather(*(fetch_one(u) for u in image_urls))
        for idx, fetched in enumerate(results, start=1):
            if fetched is not None:
                normalized = await normalize_image_for_chat(fetched)
                files.append(
                    MediaFile(
                        filename=f"xhs_{note_id}_{idx}.{normalized.extension}",
                        data=normalized.data,
                        media_type="gif" if normalized.extension == "gif" else "image",
                    )
                )

        return files
