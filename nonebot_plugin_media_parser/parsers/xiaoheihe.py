"""小黑盒主贴解析器（免登录 Playwright 捕获优先，支持可选 Cookie 兜底）。"""

from __future__ import annotations

import asyncio
import math
import re
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from ..utils.images import make_card_preview_data_uri
from ..utils.remote_media import (
    DEFAULT_USER_AGENT,
    FetchedImage,
    ImageFetchBudget,
    fetch_binary_bytes,
    fetch_image_bytes,
    normalize_image_for_chat,
    parse_cookie_header,
)
from ..utils.xiaoheihe_content import (
    render_xiaoheihe_content,
    replace_cube_emojis,
    to_original_image_url,
)
from .base import BaseParser, ParserUpstreamError

_CST = timezone(timedelta(hours=8))
# 仅拦截重媒体、字体与长连接；不要拦截 stylesheet，否则 Vite SPA 动态 CSS 模块加载失败会导致接口不触发
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font", "websocket", "eventsource"})
_LINK_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


def _to_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _format_timestamp(ts: object) -> str:
    num = _to_int(ts)
    if not num or num <= 0:
        return ""
    if num > 10_000_000_000:
        num = num // 1000
    try:
        dt = datetime.fromtimestamp(num, tz=_CST)
    except (OSError, OverflowError, ValueError):
        return ""
    return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour:02d}:{dt.minute:02d}"


def _build_playwright_proxy(proxy_url: str) -> dict[str, str]:
    """将代理 URL 拆分为 Playwright 规范格式（支持带认证信息与 IPv6 主机）。"""
    parsed = urlparse(proxy_url)
    if parsed.scheme and parsed.hostname:
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port_part = f":{parsed.port}" if parsed.port else ""
        config: dict[str, str] = {"server": f"{parsed.scheme}://{host}{port_part}"}
        if parsed.username is not None:
            config["username"] = unquote(parsed.username)
        if parsed.password is not None:
            config["password"] = unquote(parsed.password)
        return config
    return {"server": proxy_url}


@asynccontextmanager
async def _open_htmlrender_page(
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
):
    """通过 nonebot-plugin-htmlrender 打开隔离页面（将进入上下文与 yield 彻底分离，避免异常二次 yield）。"""
    from nonebot import require

    require("nonebot_plugin_htmlrender")
    import nonebot_plugin_htmlrender as htmlrender

    page_ctx = getattr(htmlrender, "get_render_context", None) or htmlrender.get_new_page
    page_kwargs: dict[str, Any] = {
        "viewport": {"width": 1280, "height": 800},
        "user_agent": user_agent,
        "locale": "zh-CN",
    }

    async with AsyncExitStack() as stack:
        page = None
        if proxy:
            try:
                page = await stack.enter_async_context(
                    page_ctx(proxy=_build_playwright_proxy(proxy), **page_kwargs)
                )
            except Exception as exc:
                logger.warning(
                    f"[XiaoheiheParser] Playwright 代理上下文初始化失败，回退直连上下文: {type(exc).__name__}"
                )
        if page is None:
            page = await stack.enter_async_context(page_ctx(**page_kwargs))
        yield page


def _is_matching_tree_response(url: str, link_id: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not (host == "xiaoheihe.cn" or host.endswith(".xiaoheihe.cn")):
        return False
    if not parsed.path.rstrip("/").endswith("/bbs/app/link/tree"):
        return False
    qs_link_id = parse_qs(parsed.query).get("link_id")
    if qs_link_id and link_id not in qs_link_id:
        return False
    return True


class XiaoheiheParser(BaseParser):
    """小黑盒社区主贴解析器。"""

    platform = "xiaoheihe"

    AVATAR_MAX_BYTES = 2 * 1024 * 1024
    IMAGE_MAX_BYTES = 20 * 1024 * 1024
    IMAGE_TOTAL_MAX_BYTES = 150 * 1024 * 1024
    VIDEO_MAX_BYTES = 100 * 1024 * 1024
    MAX_INLINE_IMAGES = 25
    MAX_MEDIA_IMAGES = 30
    IMAGE_CONCURRENCY = 4

    IMAGE_HEADERS = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": "https://www.xiaoheihe.cn/",
    }

    def __init__(self) -> None:
        self._image_cache: dict[str, FetchedImage | None] = {}

    async def _fetch_tree_payload(self, link_id: str) -> dict:
        """打开小黑盒公开帖子页并捕获页面自身发出的 /bbs/app/link/tree 响应。"""
        config = get_config()
        timeout_sec = max(10, int(config.media_parser_timeout))
        proxy = config.media_parser_proxy or None
        cookie_str = (config.media_parser_xiaoheihe_cookies or "").strip()

        target_url = f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}"
        captured: list[dict] = []
        received = asyncio.Event()
        pending_tasks: set[asyncio.Task[None]] = set()

        async with _open_htmlrender_page(proxy=proxy) as page:
            cookies = parse_cookie_header(
                cookie_str,
                domain=".xiaoheihe.cn",
                default_key="x_xhh_tokenid",
            )
            if cookies:
                await page.context.add_cookies(cookies)

            async def _handle_route(route: Any) -> None:
                try:
                    if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                        await route.abort()
                    else:
                        await route.continue_()
                except Exception:
                    pass

            await page.route("**/*", _handle_route)

            async def _read_response(response: Any) -> None:
                try:
                    data = await response.json()
                except Exception:
                    return
                if isinstance(data, dict) and not captured:
                    captured.append(data)
                    received.set()

            def _on_response(response: Any) -> None:
                if received.is_set():
                    return
                url = getattr(response, "url", "") or ""
                if not _is_matching_tree_response(url, link_id):
                    return
                request = getattr(response, "request", None)
                method = (getattr(request, "method", "GET") or "GET").upper()
                if method != "GET":
                    return
                if getattr(response, "status", 0) != 200:
                    return
                task = asyncio.create_task(_read_response(response))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

            page.on("response", _on_response)
            try:
                await page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=timeout_sec * 1000,
                )
                try:
                    await asyncio.wait_for(received.wait(), timeout=min(timeout_sec, 15))
                except asyncio.TimeoutError:
                    pass
                if not received.is_set() and pending_tasks:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*list(pending_tasks), return_exceptions=True),
                            timeout=3,
                        )
                    except asyncio.TimeoutError:
                        pass
            finally:
                if hasattr(page, "remove_listener"):
                    try:
                        page.remove_listener("response", _on_response)
                    except Exception:
                        pass
                if hasattr(page, "unroute"):
                    try:
                        await page.unroute("**/*", _handle_route)
                    except Exception:
                        pass
                for task in list(pending_tasks):
                    if not task.done():
                        task.cancel()
                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)

        if not captured:
            raise ParserUpstreamError("未能获取到小黑盒帖子数据，请稍后重试")

        payload = captured[0]
        status = str(payload.get("status") or "").lower()
        if status == "show_captcha":
            raise ParserUpstreamError("小黑盒触发频控，请稍后再试或配置 Cookie")
        if status and status != "ok":
            raw_msg = payload.get("msg")
            msg = raw_msg.strip()[:80] if isinstance(raw_msg, str) else ""
            raise ParserUpstreamError(msg or "小黑盒帖子无法访问或已删除")

        result = payload.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("link"), dict):
            raise ParserUpstreamError("小黑盒帖子不存在或响应缺少主贴内容")
        return result["link"]

    @staticmethod
    def _extract_extra_imgs(link_data: dict) -> list[str]:
        urls: list[str] = []
        raw_imgs = link_data.get("imgs")
        if isinstance(raw_imgs, list):
            for item in raw_imgs:
                if isinstance(item, str) and item.strip():
                    urls.append(item.strip())
                elif isinstance(item, dict):
                    candidate = item.get("url") or item.get("src") or item.get("thumb")
                    if isinstance(candidate, str) and candidate.strip():
                        urls.append(candidate.strip())
        return urls

    @staticmethod
    def _extract_extra_videos(link_data: dict) -> list[str]:
        urls: list[str] = []
        for key in ("video_url", "video_src"):
            val = link_data.get(key)
            if isinstance(val, str) and val.strip():
                urls.append(val.strip())
        video_obj = link_data.get("video")
        if isinstance(video_obj, dict):
            for key in ("url", "video_url", "play_url"):
                val = video_obj.get(key)
                if isinstance(val, str) and val.strip():
                    urls.append(val.strip())
        return urls

    async def parse(self, resource_id: str) -> MediaInfo:
        link_id = resource_id.strip()
        if not _LINK_ID_RE.fullmatch(link_id):
            raise ParserUpstreamError("无效的小黑盒帖子 ID")

        link_data = await self._fetch_tree_payload(link_id)
        return await self._build_media_info(link_id, link_data)

    async def _build_media_info(self, link_id: str, link_data: dict) -> MediaInfo:
        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout

        extra_imgs = self._extract_extra_imgs(link_data)
        extra_videos = self._extract_extra_videos(link_data)

        raw_text = link_data.get("text")
        if not raw_text and isinstance(link_data.get("description"), str):
            raw_text = link_data.get("description")

        # 第一遍解析：提取所有原图 URL
        first_pass = render_xiaoheihe_content(
            raw_text,
            extra_imgs=extra_imgs,
            extra_video_urls=extra_videos,
            max_inline_images=self.MAX_INLINE_IMAGES,
        )

        # 并发预取头像与最多 MAX_INLINE_IMAGES 张正文内联原图，并缓存字节供 download_media 复用
        user = link_data.get("user") if isinstance(link_data.get("user"), dict) else {}
        author = str(user.get("username") or "小黑盒用户").strip()
        author_id = str(user.get("userid") or "").strip()
        raw_avatar = user.get("avatar") or user.get("avartar") or ""
        avatar_url = to_original_image_url(str(raw_avatar)) if raw_avatar else ""

        avatar_data_uri: str | None = None
        if avatar_url:
            fetched_avatar = await fetch_image_bytes(
                avatar_url,
                headers=self.IMAGE_HEADERS,
                timeout=min(timeout, 15),
                proxy=proxy,
                max_bytes=self.AVATAR_MAX_BYTES,
            )
            if fetched_avatar:
                avatar_data_uri = fetched_avatar.data_uri

        budget = ImageFetchBudget(self.IMAGE_TOTAL_MAX_BYTES)
        semaphore = asyncio.Semaphore(self.IMAGE_CONCURRENCY)
        image_data_uris: dict[str, str | None] = {}
        inline_targets = first_pass.image_urls[: self.MAX_INLINE_IMAGES]

        async def prefetch_image(url: str) -> None:
            async with semaphore:
                fetched = await fetch_image_bytes(
                    url,
                    headers=self.IMAGE_HEADERS,
                    timeout=timeout,
                    proxy=proxy,
                    max_bytes=self.IMAGE_MAX_BYTES,
                    budget=budget,
                )
                self._image_cache[url] = fetched
                if fetched is None:
                    image_data_uris[url] = None
                else:
                    preview_uri = await asyncio.to_thread(
                        make_card_preview_data_uri,
                        fetched.data,
                        max_side=1440,
                        max_raw_bytes=256 * 1024,
                    )
                    image_data_uris[url] = preview_uri or fetched.data_uri

        if inline_targets:
            await asyncio.gather(*(prefetch_image(u) for u in inline_targets))

        # 第二遍渲染：将预取成功的 data URI 写回图文混排 HTML
        final_rendered = render_xiaoheihe_content(
            raw_text,
            image_data_uris=image_data_uris,
            extra_imgs=extra_imgs,
            extra_video_urls=extra_videos,
            max_inline_images=self.MAX_INLINE_IMAGES,
        )

        raw_title = link_data.get("title") if isinstance(link_data.get("title"), str) else ""
        title = replace_cube_emojis(raw_title.strip())
        if not title and final_rendered.plain_summary:
            first_line = next(
                (line.strip() for line in final_rendered.plain_summary.splitlines() if line.strip()),
                "",
            )
            title = first_line[:50]
        if not title:
            title = f"小黑盒帖子 {link_id}"

        tags: list[str] = []
        raw_topics = link_data.get("topics")
        if isinstance(raw_topics, list):
            for topic in raw_topics:
                if isinstance(topic, dict):
                    name = str(topic.get("name") or "").strip()
                    if name and name not in tags:
                        tags.append(name)

        forum_name = tags[0] if tags else ""
        date_str = _format_timestamp(link_data.get("create_at") or link_data.get("modify_at"))
        ip_location = str(
            link_data.get("ip_location") or user.get("ip_location") or ""
        ).strip()

        likes = _to_int(link_data.get("link_award_num"))
        if likes is None:
            likes = _to_int(link_data.get("up"))
        favours = _to_int(link_data.get("favour_count"))
        replies_count = _to_int(link_data.get("comment_num"))
        views = _to_int(link_data.get("click"))

        media_urls: list[dict] = [
            {"url": u, "type": "image", "thumbnail": u}
            for u in final_rendered.image_urls[: self.MAX_MEDIA_IMAGES]
        ]
        for v_url in final_rendered.video_urls:
            media_urls.append({"url": v_url, "type": "video"})

        # 严格按正文出现顺序选择首张缩略图，避免并发完成顺序抖动
        first_preview = next(
            (image_data_uris[u] for u in inline_targets if image_data_uris.get(u)),
            None,
        )

        return MediaInfo(
            platform=self.platform,
            resource_id=link_id,
            url=f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}",
            title=title,
            description=final_rendered.html,
            author=author,
            author_id=author_id,
            user_avatar=avatar_data_uri,
            date=date_str,
            likes=likes,
            views=views,
            replies_count=replies_count,
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=first_preview,
            tags=tags,
            extra={
                "forum_name": forum_name,
                "favour_count": favours,
                "ip_location": ip_location,
            },
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout
        link_id = media_info.resource_id or "post"

        image_urls = [
            m["url"] for m in media_info.media_urls if m.get("type") == "image" and m.get("url")
        ][: self.MAX_MEDIA_IMAGES]
        video_urls = [
            m["url"] for m in media_info.media_urls if m.get("type") == "video" and m.get("url")
        ]

        files: list[MediaFile] = []
        if image_urls:
            budget = ImageFetchBudget(self.IMAGE_TOTAL_MAX_BYTES)
            semaphore = asyncio.Semaphore(self.IMAGE_CONCURRENCY)

            async def fetch_one(url: str) -> FetchedImage | None:
                if url in self._image_cache:
                    return self._image_cache[url]
                async with semaphore:
                    fetched = await fetch_image_bytes(
                        url,
                        headers=self.IMAGE_HEADERS,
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
                            filename=f"xhh_{link_id}_{idx}.{normalized.extension}",
                            data=normalized.data,
                            media_type="gif" if normalized.extension == "gif" else "image",
                        )
                    )

        for idx, v_url in enumerate(video_urls[:2], start=1):
            data = await fetch_binary_bytes(
                v_url,
                headers=self.IMAGE_HEADERS,
                timeout=max(timeout, 60),
                proxy=proxy,
                max_bytes=self.VIDEO_MAX_BYTES,
                expected_media="video",
            )
            if data:
                files.append(
                    MediaFile(
                        filename=f"xhh_{link_id}_v{idx}.mp4",
                        data=data,
                        media_type="video",
                    )
                )

        return files
