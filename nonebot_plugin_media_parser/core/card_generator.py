"""
预览卡片生成器

使用 nonebot-plugin-htmlrender 生成预览卡片
"""

from datetime import datetime
from pathlib import Path

from nonebot import require

# 确保 htmlrender 已加载
require("nonebot_plugin_htmlrender")
from nonebot_plugin_htmlrender import template_to_pic

from ..models.media import MediaInfo


class CardGenerator:
    """预览卡片生成器（使用 htmlrender）"""

    # 平台主题色
    PLATFORM_COLORS = {
        "twitter": "#1DA1F2",
        "pixiv": "#0096FA",
        "ehentai": "#660611",
        "nga": "#6b8e23",
    }

    # 平台显示名称
    PLATFORM_NAMES = {
        "twitter": "TWITTER",
        "pixiv": "PIXIV",
        "ehentai": "E-HENTAI",
        "nga": "NGA",
    }

    def __init__(self):
        # 模板目录
        self.template_path = Path(__file__).parent.parent / "templates"

    async def generate(
        self, media_info: MediaInfo, preview_image_url: str | None = None
    ) -> bytes:
        """
        生成预览卡片图片

        参数:
            media_info: 媒体信息
            preview_image_url: 预览图片 URL（可选）

        返回:
            卡片图片的 bytes (PNG)
        """
        # 推特平台使用专用模板
        if media_info.platform == "twitter":
            return await self._generate_twitter(media_info, preview_image_url)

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
            "platform": self.PLATFORM_NAMES.get(
                media_info.platform, media_info.platform.upper()
            ),
            "platform_color": self.PLATFORM_COLORS.get(
                media_info.platform, "#666666"
            ),
            "title": media_info.title_jpn or media_info.title,
            "author": media_info.author,
            "description": media_info.description,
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
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},
                "base_url": f"file://{self.template_path}",
            },
            wait=2,
        )
        return pic

    async def _generate_twitter(
        self, media_info: MediaInfo, preview_image_url: str | None = None
    ) -> bytes:
        """生成推特专用卡片"""
        # 格式化引用推文的日期
        qt_data = media_info.quote_tweet
        if qt_data and qt_data.get("date"):
            qt_data["date_formatted"] = self._format_date(qt_data["date"])

        template_data = {
            "author": media_info.author,
            "handle": media_info.author_id,
            "user_avatar": media_info.user_avatar,
            "text": media_info.description,
            "date_formatted": self._format_date(media_info.date),
            "likes": self._format_number(media_info.likes),
            "retweets": self._format_number(media_info.retweets),
            "replies_count": self._format_number(media_info.replies_count),
            "url": media_info.url,
            "preview_image": preview_image_url,
            "media_urls": media_info.media_urls,
            # 引用推文
            "quote_tweet": qt_data,
            # 回复信息
            "reply_to_user": media_info.reply_to_user,
            "reply_to_tweet": media_info.reply_to_tweet,
            # 翻译字段
            "translated_text": media_info.translated_description,
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="twitter_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 500, "height": 10},
                "base_url": f"file://{self.template_path}",
            },
            wait=2,
        )
        return pic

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
        }

        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="nga_card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},
                "base_url": f"file://{self.template_path}",
            },
            wait=2,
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
            from datetime import timezone, timedelta
            dt_cst = dt.astimezone(timezone(timedelta(hours=8)))
            return dt_cst.strftime("%H:%M · %Y年%m月%d日")
        except (ValueError, TypeError):
            return date_str

    @staticmethod
    def _truncate(text: str, max_length: int = 0) -> str:
        """处理文本（保留换行）"""
        if not text:
            return ""
        return text

