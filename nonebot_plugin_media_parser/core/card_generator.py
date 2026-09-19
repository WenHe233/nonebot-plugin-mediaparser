"""
预览卡片生成器

使用 nonebot-plugin-htmlrender 生成预览卡片
"""

import asyncio
import base64
import re
import uuid
from datetime import datetime
from pathlib import Path

import httpx
from nonebot import logger, require

from ..models.media import MediaInfo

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

# 补充字体：覆盖系统字体缺失的 Unicode 区块，从 jsDelivr 按需下载
_SUPPLEMENT_FONTS: dict[str, str] = {
    "SourceHanSansSC-Regular.woff2": (
        "https://cdn.jsdelivr.net/gh/adobe-fonts/source-han-sans@2.004R"
        "/Variable/WOFF2/OTF/Subset/SourceHanSansCN-VF.otf.woff2"
    ),
    "NotoSansBengali-Regular.woff2": (
        "https://cdn.jsdelivr.net/npm/@fontsource/noto-sans-bengali@5"
        "/files/noto-sans-bengali-bengali-400-normal.woff2"
    ),
    "NotoSansLao-Regular.woff2": (
        "https://cdn.jsdelivr.net/npm/@fontsource/noto-sans-lao@5"
        "/files/noto-sans-lao-lao-400-normal.woff2"
    ),
}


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

    _fonts_ready: bool = False  # 类级标志，只需成功下载一次
    _fonts_lock: asyncio.Lock | None = None

    def __init__(self):
        # 模板目录
        self.template_path = Path(__file__).parent.parent / "templates"

    # CSS font-family 名称 → 字体文件名的映射
    _FONT_CSS_FAMILIES: dict[str, str] = {
        "Source Han Sans SC": "SourceHanSansSC-Regular.woff2",
        "Noto Sans Bengali": "NotoSansBengali-Regular.woff2",
        "Noto Sans Lao": "NotoSansLao-Regular.woff2",
    }

    @staticmethod
    def _get_font_dir() -> Path:
        """返回字体目录（data/fonts/，适合 Docker 持久化挂载）"""
        return Path.cwd() / "data" / "fonts"

    @staticmethod
    def _is_valid_woff2(path: Path) -> bool:
        try:
            if not path.is_file() or path.stat().st_size <= 4:
                return False
            with path.open("rb") as font_file:
                return font_file.read(4) == b"wOF2"
        except OSError:
            return False

    async def _ensure_fonts(self) -> None:
        """确保补充字体文件存在，下载成功后原子替换。"""
        if CardGenerator._fonts_ready:
            return
        if CardGenerator._fonts_lock is None:
            CardGenerator._fonts_lock = asyncio.Lock()

        async with CardGenerator._fonts_lock:
            if CardGenerator._fonts_ready:
                return

            font_dir = self._get_font_dir()
            font_dir.mkdir(parents=True, exist_ok=True)
            missing = {
                name: url
                for name, url in _SUPPLEMENT_FONTS.items()
                if not self._is_valid_woff2(font_dir / name)
            }
            if missing:
                logger.info(f"[CardGenerator] 下载缺失或损坏字体: {list(missing)}")
                async with httpx.AsyncClient(timeout=60) as client:
                    for name, url in missing.items():
                        target = font_dir / name
                        temporary = font_dir / f".{name}.{uuid.uuid4().hex}.tmp"
                        try:
                            response = await client.get(url, follow_redirects=True)
                            response.raise_for_status()
                            temporary.write_bytes(response.content)
                            if not self._is_valid_woff2(temporary):
                                raise ValueError("下载内容不是有效的 WOFF2 字体")
                            temporary.replace(target)
                            logger.info(f"[CardGenerator] 字体下载完成: {name}")
                        except Exception as exc:
                            logger.warning(
                                f"[CardGenerator] 字体下载失败: name={name}, "
                                f"error={type(exc).__name__}"
                            )
                        finally:
                            temporary.unlink(missing_ok=True)

            CardGenerator._fonts_ready = all(
                self._is_valid_woff2(font_dir / name) for name in _SUPPLEMENT_FONTS
            )

    def _build_fonts_css(self) -> str:
        """生成 @font-face CSS，使用 data/fonts/ 下文件的绝对路径"""
        font_dir = self._get_font_dir()
        parts = []
        for family, filename in self._FONT_CSS_FAMILIES.items():
            font_file = font_dir / filename
            if not self._is_valid_woff2(font_file):
                continue
            weight = "100 900" if "SourceHan" in filename else "normal"
            parts.append(
                f'@font-face{{font-family:"{family}";'
                f"src:url('{font_file.as_uri()}') format('woff2');"
                f"font-weight:{weight};font-style:normal;font-display:swap;}}"
            )
        return "\n".join(parts)

    async def generate(
        self, media_info: MediaInfo, preview_image_url: str | None = None,
        *, twitter_stitched_image: bytes | None = None,
    ) -> bytes:
        """
        生成预览卡片图片

        参数:
            media_info: 媒体信息
            preview_image_url: 预览图片 URL（可选）

        返回:
            卡片图片的 bytes (PNG)
        """
        await self._ensure_fonts()
        # 推特平台使用专用模板
        if media_info.platform == "twitter":
            return await self._generate_twitter(media_info, preview_image_url, twitter_stitched_image)

        # NGA 平台使用专用模板
        if media_info.platform == "nga":
            return await self._generate_nga(media_info)

        # 其他平台使用通用模板
        return await self._generate_generic(media_info, preview_image_url)

    async def _generate_generic(
        self, media_info: MediaInfo, preview_image_url: str | None = None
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
            "fonts_css": self._build_fonts_css(),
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
        self, media_info: MediaInfo, preview_image_url: str | None = None,
        stitched_image: bytes | None = None,
    ) -> bytes:
        """生成推特专用卡片"""
        qt_data = self._prepare_tweet(media_info.quote_tweet)
        reply_chain = [self._prepare_tweet(tweet) for tweet in media_info.reply_chain]

        template_data = {
            "author": media_info.author,
            "horizontal_preview": (
                "data:image/png;base64," + base64.b64encode(stitched_image).decode("ascii")
                if stitched_image else None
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
            "reply_chain": reply_chain,
            "reply_to_user": media_info.reply_to_user,
            "translated_text": media_info.translated_description,
            "fonts_css": self._build_fonts_css(),
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="twitter_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 500, "height": 10},
                "base_url": (
                    self.template_path / "twitter_card.html.jinja2"
                ).resolve().as_uri(),
            },
            wait=3,
        )
        return pic

    def _prepare_tweet(self, tweet_data: dict | None) -> dict | None:
        """为 Twitter 模板预处理单条推文数据"""
        if not tweet_data:
            return None

        prepared = dict(tweet_data)
        if prepared.get("date"):
            prepared["date_formatted"] = self._format_date(prepared["date"])
        if prepared.get("text"):
            prepared["text"] = self._highlight_text(prepared["text"])
        if prepared.get("quote_tweet"):
            prepared["quote_tweet"] = self._prepare_tweet(prepared["quote_tweet"])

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

    async def _generate_nga(self, media_info: MediaInfo) -> bytes:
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
            "fonts_css": self._build_fonts_css(),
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
    def _format_number(num: int | None) -> str:
        """格式化数字（1000 -> 1K）"""
        if num is None:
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

        # 先转义 HTML 特殊字符（防止 XSS），保留已有的换行
        import html

        text = html.escape(text)

        # URL → 蓝色 span
        text = re.sub(
            r"(https?://\S+)",
            r'<span class="hl-link">\1</span>',
            text,
        )
        # #标签 → 蓝色 span
        text = re.sub(
            r"(#\S+)",
            r'<span class="hl-tag">\1</span>',
            text,
        )
        # @提及 → 蓝色 span
        text = re.sub(
            r"(@\S+)",
            r'<span class="hl-mention">\1</span>',
            text,
        )

        return text
