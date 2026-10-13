"""
预览卡片生成器

使用 nonebot-plugin-htmlrender 生成预览卡片
"""

import base64
import re
from datetime import datetime
from pathlib import Path

from nonebot import logger, require

from ..config import get_config
from ..models.media import MediaInfo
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
    }

    # 平台显示名称
    PLATFORM_NAMES = {
        "twitter": "TWITTER",
        "pixiv": "PIXIV",
        "ehentai": "E-HENTAI",
        "nga": "NGA",
        "jm": "JM",
        "magnet": "MAGNET",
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
            nga_html=media_info.platform == "nga",
        )
        for context in iter_twitter_contexts(media_info):
            collect(context)
        # 模板固定文字也会使用字体，例如日期、翻译标签和预览说明。
        values.append("年月日回复翻译媒体预览图片视频阅读点赞转发来自评分未知")
        values.append("引用转推这条推文暂时无法读取还有上下文未展开请查看原推重复已停止回复")
        values.append({"twitter": "🔗", "nga": "💬🔗"}.get(media_info.platform, "👤📎🔗⭐❤️👁️🔁"))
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
        fonts_css = await self._ensure_fonts(self._visible_text(media_info))
        # 推特平台使用专用模板
        if media_info.platform == "twitter":
            return await self._generate_twitter(
                media_info, preview_image_url, twitter_stitched_image, fonts_css=fonts_css
            )

        # NGA 平台使用专用模板
        if media_info.platform == "nga":
            return await self._generate_nga(media_info, fonts_css=fonts_css)

        # 其他平台使用通用模板
        return await self._generate_generic(media_info, preview_image_url, fonts_css=fonts_css)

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
