"""
预览卡片生成器

使用 nonebot-plugin-htmlrender 生成预览卡片
"""

import asyncio
import base64
import io
import re
from datetime import datetime
from pathlib import Path

from nonebot import logger, require
from PIL import Image

from ..config import get_config
from ..models.media import MediaInfo
from ..utils.images import compress_oversized_card
from ..utils.remote_media import DEFAULT_USER_AGENT, fetch_image_bytes
from ..utils.text import html_to_plain_text
from ..utils.twitter_context import iter_twitter_contexts
from .font_manager import get_font_manager

require("nonebot_plugin_htmlrender")
from nonebot_plugin_htmlrender import template_to_pic  # noqa: E402

try:
    from nonebot_plugin_htmlrender import RenderBackend, plugin_config  # noqa: E402
except ImportError:
    # htmlrender < 0.7 会自行选择 Playwright，无需设置后端。
    pass
else:
    if plugin_config.render_backend is None:
        plugin_config.render_backend = RenderBackend.PLAYWRIGHT
        logger.info("[CardGenerator] htmlrender 未配置后端，默认使用 Playwright")


class CardGenerator:
    """预览卡片生成器（使用 htmlrender）"""

    # 平台主题色
    PLATFORM_COLORS = {
        "twitter": "#1DA1F2",
        "pixiv": "#0096FA",
        "ehentai": "#660611",
        "nga": "#6b8e23",
        "jm": "#f05b72",
        "magnet": "#8a2be2",
        "xiaohongshu": "#ff2442",
        "xiaoheihe": "#38bdf8",
        "github": "#238636",
    }

    # 平台显示名称
    PLATFORM_NAMES = {
        "twitter": "TWITTER",
        "pixiv": "PIXIV",
        "ehentai": "E-HENTAI",
        "nga": "NGA",
        "jm": "JM",
        "magnet": "MAGNET",
        "xiaohongshu": "小红书",
        "xiaoheihe": "小黑盒",
        "github": "GITHUB",
    }

    def __init__(self):
        self.template_path = Path(__file__).parent.parent / "templates"

    @staticmethod
    def _get_font_dir() -> Path:
        return Path.cwd() / "data" / "fonts"

    async def _ensure_fonts(self, text: str = "") -> str:
        manager = get_font_manager(self._get_font_dir(), get_config().media_parser_proxy)
        fonts = await manager.ensure(text)
        return manager.build_css(fonts)

    @staticmethod
    def _visible_text(media_info: MediaInfo) -> str:
        """收集模板内可见文字，NGA 富文本只提取文字节点。"""
        values = []
        fields = {
            "title",
            "title_jpn",
            "description",
            "author",
            "author_id",
            "tags",
            "date",
            "url",
            "translated_title",
            "translated_description",
            "reply_to_user",
            "text",
            "translated_text",
            "user_name",
            "user_screen_name",
        }

        def collect(data, *, nga_html=False):
            for key in fields:
                value = data.get(key)
                if isinstance(value, str):
                    values.append(
                        html_to_plain_text(value) if nga_html and key == "description" else value
                    )
                    if key.startswith("translated_") and value:
                        values.append("🌐")
                elif key == "tags" and isinstance(value, list):
                    values.extend(tag for tag in value if isinstance(tag, str))

        collect(
            {key: getattr(media_info, key, None) for key in fields},
            nga_html=media_info.platform in {"nga", "xiaoheihe", "github"},
        )
        if isinstance(media_info.extra, dict):
            for extra_key in ("forum_name", "ip_location", "branch", "repo_description", "readme_plain_text"):
                extra_val = media_info.extra.get(extra_key)
                if isinstance(extra_val, str) and extra_val:
                    values.append(extra_val)
        for context in iter_twitter_contexts(media_info):
            collect(context)
        # 模板固定文字也会使用字体，例如日期、翻译标签和预览说明。
        values.append("年月日回复翻译媒体预览图片视频阅读点赞转发来自评分未知")
        values.append("引用转推这条推文暂时无法读取还有上下文未展开请查看原推重复已停止回复")
        values.append("小红书小黑盒图文张笔记收藏评论内容较长已截断展示完整请访问原仓库")
        values.append(
            {
                "twitter": "🔗",
                "nga": "💬🔗",
                "xiaohongshu": "🎬🖼️📝❤️⭐💬🔗",
                "xiaoheihe": "👍⭐💬🔗",
                "github": "📄🔗ℹ️💡❗⚠️🛑",
            }.get(media_info.platform, "👤📎🔗⭐❤️👁️🔁")
        )
        return "\n".join(values)

    async def generate(
        self,
        media_info: MediaInfo,
        preview_image_url: str | None = None,
        *,
        twitter_stitched_image: bytes | None = None,
    ) -> bytes:
        """
        生成预览卡片图片

        参数:
            media_info: 媒体信息
            preview_image_url: 预览图片 URL（可选）

        返回:
            卡片图片的 bytes (PNG)
        """
        # GitHub 平台直接返回官方 OpenGraph 预览图（失败时降级到通用卡片）
        if media_info.platform == "github":
            pic = await self._generate_github_preview(media_info)
            return await asyncio.to_thread(compress_oversized_card, pic)

        fonts_css = await self._ensure_fonts(self._visible_text(media_info))
        # 推特平台使用专用模板
        if media_info.platform == "twitter":
            pic = await self._generate_twitter(
                media_info, preview_image_url, twitter_stitched_image, fonts_css=fonts_css
            )
        # NGA 平台使用专用模板
        elif media_info.platform == "nga":
            pic = await self._generate_nga(media_info, fonts_css=fonts_css)
        # 小红书平台使用专用模板
        elif media_info.platform == "xiaohongshu":
            pic = await self._generate_xiaohongshu(media_info, fonts_css=fonts_css)
        # 小黑盒平台使用专用模板
        elif media_info.platform == "xiaoheihe":
            pic = await self._generate_xiaoheihe(media_info, fonts_css=fonts_css)
        # 其他平台使用通用模板
        else:
            pic = await self._generate_generic(
                media_info, preview_image_url, fonts_css=fonts_css
            )
        return await asyncio.to_thread(compress_oversized_card, pic)

    async def _generate_generic(
        self, media_info: MediaInfo, preview_image_url: str | None = None, *, fonts_css: str = ""
    ) -> bytes:
        """生成通用预览卡片"""
        template_data = {
            "platform": self.PLATFORM_NAMES.get(media_info.platform, media_info.platform.upper()),
            "platform_color": self.PLATFORM_COLORS.get(media_info.platform, "#666666"),
            "content_rating": {
                "r18": "R-18",
                "r18g": "R-18G",
            }.get(media_info.content_rating),
            "title": media_info.title_jpn or media_info.title,
            "author": media_info.author,
            "description": self._highlight_text(media_info.description),
            "likes": self._format_number(media_info.likes),
            "views": self._format_number(media_info.views),
            "retweets": self._format_number(media_info.retweets),
            "media_count": media_info.media_count,
            "url": media_info.url,
            "preview_image": preview_image_url,
            "tags": media_info.tags[:5],
            "rating": media_info.rating,
            # 翻译字段
            "translated_title": media_info.translated_title,
            "translated_description": media_info.translated_description,
            "fonts_css": fonts_css,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},
                "base_url": (self.template_path / "card.html.jinja2").resolve().as_uri(),
            },
            wait=3,
        )
        return pic

    async def _generate_twitter(
        self,
        media_info: MediaInfo,
        preview_image_url: str | None = None,
        stitched_image: bytes | None = None,
        *,
        fonts_css: str = "",
    ) -> bytes:
        """生成推特专用卡片"""
        remaining = [64]
        qt_data = self._prepare_tweet(media_info.quote_tweet, _remaining=remaining)
        rt_data = self._prepare_tweet(media_info.retweet_tweet, _remaining=remaining)
        ancestors = media_info.reply_chain or (
            [media_info.reply_to_tweet] if media_info.reply_to_tweet else []
        )
        reply_chain = []
        for tweet in ancestors[:64]:
            prepared = self._prepare_tweet(tweet, _remaining=remaining)
            if prepared is not None:
                reply_chain.append(prepared)
        context_limit = (
            bool(media_info.quote_tweet and qt_data is None)
            or bool(media_info.retweet_tweet and rt_data is None)
            or len(reply_chain) < len(ancestors)
        )

        template_data = {
            "author": media_info.author,
            "horizontal_preview": (
                "data:image/png;base64," + base64.b64encode(stitched_image).decode("ascii")
                if stitched_image
                else None
            ),
            "handle": media_info.author_id,
            "user_avatar": media_info.user_avatar,
            "text": self._highlight_text(media_info.description),
            "date_formatted": self._format_date(media_info.date),
            "likes": self._format_number(media_info.likes) if media_info.likes is not None else "",
            "views": self._format_number(media_info.views) if media_info.views is not None else "",
            "retweets": self._format_number(media_info.retweets)
            if media_info.retweets is not None
            else "",
            "replies_count": self._format_number(media_info.replies_count)
            if media_info.replies_count is not None
            else "",
            "url": media_info.url,
            "preview_image": preview_image_url,
            "media_urls": media_info.media_urls,
            "quote_tweet": qt_data,
            "retweet_tweet": rt_data,
            "reply_chain": reply_chain,
            "context_limit": context_limit,
            "reply_to_user": media_info.reply_to_user,
            "translated_text": media_info.translated_description,
            "fonts_css": fonts_css,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="twitter_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 500, "height": 10},
                "base_url": (self.template_path / "twitter_card.html.jinja2").resolve().as_uri(),
            },
            wait=3,
        )
        return pic

    def _prepare_tweet(
        self,
        tweet_data: dict | None,
        *,
        _path: frozenset = frozenset(),
        _depth: int = 0,
        _remaining: list[int] | None = None,
    ) -> dict | None:
        """为 Twitter 模板预处理单条推文数据"""
        if not isinstance(tweet_data, dict) or not tweet_data:
            return None

        remaining = [64] if _remaining is None else _remaining
        if remaining[0] <= 0:
            return None
        remaining[0] -= 1
        prepared = dict(tweet_data)
        tweet_id = tweet_data.get("tweet_id")
        identity = ("tweet", str(tweet_id)) if tweet_id else ("object", id(tweet_data))
        if identity in _path or _depth >= 16:
            prepared.update(
                text="",
                translated_text=None,
                thumbnail=None,
                context_status="cycle" if identity in _path else "limit",
                quote_tweet=None,
                retweet_tweet=None,
                reply_chain=[],
            )
            return prepared
        if prepared.get("date"):
            prepared["date_formatted"] = self._format_date(prepared["date"])
        if prepared.get("text"):
            prepared["text"] = self._highlight_text(prepared["text"])
        path = _path | {identity}
        for relation in ("quote_tweet", "retweet_tweet"):
            prepared[relation] = self._prepare_tweet(
                prepared.get(relation),
                _path=path,
                _depth=_depth + 1,
                _remaining=remaining,
            )
            if tweet_data.get(relation) and prepared[relation] is None:
                prepared.setdefault("context_status", "limit")
        ancestors = prepared.get("reply_chain")
        if not isinstance(ancestors, list) or not ancestors:
            legacy = prepared.get("reply_to_tweet")
            ancestors = [legacy] if isinstance(legacy, dict) else []
        prepared["reply_chain"] = []
        for ancestor in ancestors[:64]:
            child = self._prepare_tweet(
                ancestor, _path=path, _depth=_depth + 1, _remaining=remaining
            )
            if child is not None:
                prepared["reply_chain"].append(child)
        if len(prepared["reply_chain"]) < len(ancestors):
            prepared.setdefault("context_status", "limit")

        likes = prepared.get("likes")
        views = prepared.get("views")
        retweets = prepared.get("retweets")
        replies = prepared.get("replies")
        prepared["likes_formatted"] = self._format_number(likes) if likes else ""
        prepared["views_formatted"] = self._format_number(views) if views else ""
        prepared["retweets_formatted"] = self._format_number(retweets) if retweets else ""
        prepared["replies_formatted"] = self._format_number(replies) if replies else ""
        prepared["media_urls"] = prepared.get("media_urls") or []

        return prepared

    async def _generate_nga(self, media_info: MediaInfo, *, fonts_css: str = "") -> bytes:
        """生成 NGA 专用卡片"""
        # 版块名从 tags 第一个元素获取
        forum_name = media_info.tags[0] if media_info.tags else ""

        template_data = {
            "title": media_info.title,
            "author": media_info.author,
            "user_avatar": media_info.user_avatar,
            "text": media_info.description,
            "date": media_info.date,
            "forum_name": forum_name,
            "replies_count": media_info.replies_count or 0,
            "url": media_info.url,
            # 翻译字段
            "translated_title": media_info.translated_title,
            "translated_text": media_info.translated_description,
            "fonts_css": fonts_css,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="nga_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},
                "base_url": (self.template_path / "nga_card.html.jinja2").resolve().as_uri(),
            },
            wait=3,
        )
        return pic

    async def _generate_xiaohongshu(
        self, media_info: MediaInfo, *, fonts_css: str = ""
    ) -> bytes:
        """生成小红书专用深色卡片"""
        extra = media_info.extra if isinstance(media_info.extra, dict) else {}
        preview_images = extra.get("preview_images")
        if not isinstance(preview_images, list):
            preview_images = [media_info.thumbnail] if media_info.thumbnail else []

        template_data = {
            "title": media_info.title,
            "author": media_info.author,
            "user_avatar": media_info.user_avatar,
            "description": self._highlight_text(media_info.description),
            "date": media_info.date,
            "ip_location": str(extra.get("ip_location") or ""),
            "note_type": str(extra.get("note_type") or "image"),
            "preview_images": preview_images,
            "total_images": int(extra.get("total_images") or len(preview_images)),
            "likes": self._format_number(media_info.likes),
            "collects": self._format_number(extra.get("collected_count")),
            "comments": self._format_number(media_info.replies_count),
            "tags": media_info.tags[:8],
            "url": media_info.url,
            "translated_title": media_info.translated_title,
            "translated_description": media_info.translated_description,
            "fonts_css": fonts_css,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="xiaohongshu_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 500, "height": 10},
                "base_url": (self.template_path / "xiaohongshu_card.html.jinja2")
                .resolve()
                .as_uri(),
            },
            wait=2,
        )
        return pic

    async def _generate_xiaoheihe(
        self, media_info: MediaInfo, *, fonts_css: str = ""
    ) -> bytes:
        """生成小黑盒专用深色图文混排卡片"""
        extra = media_info.extra if isinstance(media_info.extra, dict) else {}
        forum_name = str(extra.get("forum_name") or (media_info.tags[0] if media_info.tags else ""))

        template_data = {
            "title": media_info.title,
            "author": media_info.author,
            "user_avatar": media_info.user_avatar,
            "text": media_info.description,
            "date": media_info.date,
            "ip_location": str(extra.get("ip_location") or ""),
            "forum_name": forum_name,
            "likes": self._format_number(media_info.likes),
            "favours": self._format_number(extra.get("favour_count")),
            "replies_count": self._format_number(media_info.replies_count),
            "tags": media_info.tags[:6],
            "url": media_info.url,
            "translated_title": media_info.translated_title,
            "translated_text": media_info.translated_description,
            "fonts_css": fonts_css,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="xiaoheihe_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},
                "base_url": (self.template_path / "xiaoheihe_card.html.jinja2")
                .resolve()
                .as_uri(),
            },
            wait=2,
        )
        return pic

    async def _generate_github_preview(self, media_info: MediaInfo) -> bytes:
        """获取 GitHub 官方 OpenGraph 预览图；若下载失败则降级为通用卡片。"""
        config = get_config()
        extra = media_info.extra if isinstance(media_info.extra, dict) else {}
        og_url = str(extra.get("og_image_url") or media_info.thumbnail or "").strip()

        if og_url:
            fetched = await fetch_image_bytes(
                og_url,
                headers={"User-Agent": DEFAULT_USER_AGENT},
                timeout=config.media_parser_timeout,
                proxy=config.media_parser_proxy or None,
                max_bytes=15 * 1024 * 1024,
                allow_http=False,
                allowed_suffixes=("githubassets.com", "githubusercontent.com", "github.com"),
            )
            if fetched is not None:
                if fetched.mime_type in {"image/png", "image/jpeg"}:
                    return fetched.data
                try:
                    with Image.open(io.BytesIO(fetched.data)) as img:
                        buf = io.BytesIO()
                        img.convert("RGBA").save(buf, format="PNG")
                        return buf.getvalue()
                except Exception:
                    return fetched.data

        logger.warning("[CardGenerator] GitHub 官方预览图获取失败，降级使用通用卡片")
        fallback_info = media_info.model_copy(
            update={"description": str(extra.get("repo_description") or "")}
        )
        fonts_css = await self._ensure_fonts(self._visible_text(fallback_info))
        return await self._generate_generic(fallback_info, preview_image_url=None, fonts_css=fonts_css)

    async def generate_github_readme(self, media_info: MediaInfo) -> bytes:
        """渲染 GitHub 深色风格 README 图片，超出配置最大高度时渐隐截断并提示。"""
        config = get_config()
        width = int(config.media_parser_github_readme_width)
        max_height = int(config.media_parser_github_readme_max_height)
        scale = 1.5
        fonts_css = await self._ensure_fonts(self._visible_text(media_info))

        extra = media_info.extra if isinstance(media_info.extra, dict) else {}
        base_template_data = {
            "repo_title": media_info.title,
            "branch": str(extra.get("branch") or ""),
            "readme_html": media_info.description,
            "is_plain_readme": bool(extra.get("is_plain_readme")),
            "url": media_info.url,
            "fonts_css": fonts_css,
        }
        base_url = (self.template_path / "github_readme.html.jinja2").resolve().as_uri()

        # 首次渲染：施加安全 CSS 上限以防超长 README 撑爆 Chromium；有 max_height 时留出余量检测溢出
        hard_css_cap = 16000
        first_body_cap = (
            min(hard_css_cap, int((max_height + 240) / scale))
            if max_height > 0
            else hard_css_cap
        )
        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="github_readme.html.jinja2",
            templates={
                **base_template_data,
                "truncated": False,
                "body_max_height": first_body_cap,
            },
            pages={
                "viewport": {"width": width, "height": 10},
                "base_url": base_url,
            },
            wait=2,
            device_scale_factor=scale,
        )

        if max_height <= 0:
            return await asyncio.to_thread(compress_oversized_card, pic)

        try:
            with Image.open(io.BytesIO(pic)) as img:
                rendered_height = img.height
        except Exception:
            return await asyncio.to_thread(compress_oversized_card, pic)

        if rendered_height <= max_height:
            return await asyncio.to_thread(compress_oversized_card, pic)

        # 超过上限：启用底部渐隐与截断提示重新渲染（预留充足顶栏/横幅/底栏高度，保证成品 <= max_height）
        chrome_css = 190 if width >= 600 else 220
        truncated_body_cap = max(80, int(max_height / scale) - chrome_css)
        truncated_pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="github_readme.html.jinja2",
            templates={
                **base_template_data,
                "truncated": True,
                "body_max_height": truncated_body_cap,
            },
            pages={
                "viewport": {"width": width, "height": 10},
                "base_url": base_url,
            },
            wait=2,
            device_scale_factor=scale,
        )
        return await asyncio.to_thread(compress_oversized_card, truncated_pic)

    @staticmethod
    def _format_number(num: int | str | None) -> str:
        """格式化数字（1000 -> 1K）"""
        if isinstance(num, bool) or not isinstance(num, (int, str)):
            return ""
        try:
            num = int(num)
        except ValueError:
            return ""
        if num >= 1_000_000:
            return f"{num / 1_000_000:.1f}M"
        elif num >= 1_000:
            return f"{num / 1_000:.1f}K"
        return str(num)

    @staticmethod
    def _format_date(date_str: str) -> str:
        """格式化日期（Twitter 格式 -> 可读格式）"""
        if not date_str:
            return ""
        try:
            # VxTwitter 日期格式: "Thu Feb 19 17:28:52 +0000 2026"
            dt = datetime.strptime(date_str, "%a %b %d %H:%M:%S %z %Y")
            # 转为东八区
            from datetime import timedelta, timezone

            dt_cst = dt.astimezone(timezone(timedelta(hours=8)))
            return (
                f"{dt_cst.year}年{dt_cst.month}月{dt_cst.day}日 "
                f"{dt_cst.hour:02d}:{dt_cst.minute:02d}"
            )
        except (ValueError, TypeError):
            return date_str

    @staticmethod
    def _truncate(text: str, max_length: int = 0) -> str:
        """处理文本（保留换行）"""
        if not text:
            return ""
        return text

    @staticmethod
    def _highlight_text(text: str) -> str:
        """
        高亮文本中的链接、#标签、@提及
        将它们包裹在带样式的 <span> 中渲染为蓝色

        参数:
            text: 原始文本

        返回:
            处理后的 HTML 文本
        """
        if not text:
            return ""

        import html

        # 单次匹配原文，URL 的片段与邮箱不会被后续替换重复解释。
        token = re.compile(
            r"(?P<url>https?://[^\s<>]+)"
            r"|(?<![\w@#])(?P<tag>#[^\s<>@#]+)"
            r"|(?<![\w@#])(?P<mention>@[\w]+)",
            re.UNICODE,
        )
        result = []
        offset = 0
        classes = {"url": "hl-link", "tag": "hl-tag", "mention": "hl-mention"}
        for match in token.finditer(text):
            result.append(html.escape(text[offset : match.start()]))
            result.append(
                f'<span class="{classes[match.lastgroup]}">{html.escape(match.group())}</span>'
            )
            offset = match.end()
        result.append(html.escape(text[offset:]))
        return "".join(result)
