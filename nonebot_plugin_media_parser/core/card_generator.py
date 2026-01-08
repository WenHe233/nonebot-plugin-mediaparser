"""
预览卡片生成器

使用 nonebot-plugin-htmlrender 生成预览卡片
"""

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
    }

    # 平台显示名称
    PLATFORM_NAMES = {
        "twitter": "TWITTER",
        "pixiv": "PIXIV",
        "ehentai": "E-HENTAI",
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
        # 准备模板数据
        template_data = {
            "platform": self.PLATFORM_NAMES.get(
                media_info.platform, media_info.platform.upper()
            ),
            "platform_color": self.PLATFORM_COLORS.get(
                media_info.platform, "#666666"
            ),
            "title": self._truncate(media_info.title, 50),
            "author": media_info.author,
            "description": self._truncate(media_info.description, 100),
            "likes": self._format_number(media_info.likes),
            "views": self._format_number(media_info.views),
            "retweets": self._format_number(media_info.retweets),
            "media_count": media_info.media_count,
            "url": media_info.url,
            "preview_image": preview_image_url,
            "tags": media_info.tags[:5],  # 最多显示5个标签
            "rating": media_info.rating,
        }

        # 使用 template_to_pic 生成图片
        pic = await template_to_pic(
            template_path=str(self.template_path),
            template_name="card.html.jinja2",
            templates=template_data,
            pages={
                "viewport": {"width": 480, "height": 10},  # 宽度 480，高度自适应
                "base_url": f"file://{self.template_path}",
            },
            wait=2,  # 等待渲染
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
    def _truncate(text: str, max_length: int) -> str:
        """截断文本"""
        if not text:
            return ""
        # 移除换行符
        text = text.replace("\n", " ").replace("\r", "")
        if len(text) > max_length:
            return text[:max_length] + "..."
        return text
