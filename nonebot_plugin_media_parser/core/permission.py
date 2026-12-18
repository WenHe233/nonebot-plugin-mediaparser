"""
权限控制模块

负责检查群组权限和平台启用状态
"""

from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent as OneBotGroupMessageEvent,
)
from nonebot.adapters.onebot.v11 import (
    PrivateMessageEvent as OneBotPrivateMessageEvent,
)
from nonebot.adapters.telegram.event import (
    ForumTopicMessageEvent as TelegramForumTopicMessageEvent,
)
from nonebot.adapters.telegram.event import (
    GroupMessageEvent as TelegramGroupMessageEvent,
)
from nonebot.adapters.telegram.event import (
    PrivateMessageEvent as TelegramPrivateMessageEvent,
)

from ..config import MediaParserConfig


class PermissionChecker:
    """群组权限检查"""

    def __init__(self, config: MediaParserConfig):
        self.config = config

    def check_group(
        self,
        event: (
            OneBotGroupMessageEvent
            | OneBotPrivateMessageEvent
            | TelegramGroupMessageEvent
            | TelegramForumTopicMessageEvent
            | TelegramPrivateMessageEvent
        ),
    ) -> bool:
        """
        检查群组是否有权限使用插件

        参数:
            event: 消息事件

        返回:
            是否允许使用插件
        """
        # 私聊默认允许
        if isinstance(event, (OneBotPrivateMessageEvent, TelegramPrivateMessageEvent)):
            return True

        is_telegram = False
        if isinstance(event, (TelegramGroupMessageEvent, TelegramForumTopicMessageEvent)):
            group_id = int(event.chat.id)
            is_telegram = True
        elif hasattr(event, "group_id"):
            group_id = int(event.group_id)
        elif hasattr(event, "chat") and hasattr(event.chat, "id"):
            if getattr(event.chat, "type", None) == "private":
                return True
            group_id = int(event.chat.id)
            is_telegram = True
        else:
            return False

        if is_telegram:
            mode = self.config.media_parser_telegram_group_mode
            group_list = {int(g) for g in self.config.media_parser_telegram_group_list}
        else:
            mode = self.config.media_parser_group_mode
            group_list = {int(g) for g in self.config.media_parser_group_list}

        if mode == "whitelist":
            # 白名单模式：只有在列表中的群才允许
            return group_id in group_list
        else:
            # 黑名单模式：不在列表中的群才允许
            return group_id not in group_list

    def check_platform(self, platform: str) -> bool:
        """
        检查平台是否启用

        参数:
            platform: 平台标识

        返回:
            是否启用
        """
        platform_config_map = {
            "twitter": self.config.media_parser_twitter_enabled,
            "pixiv": self.config.media_parser_pixiv_enabled,
            "ehentai": self.config.media_parser_ehentai_enabled,
            "nga": self.config.media_parser_nga_enabled,
            "jm": self.config.media_parser_jm_enabled,
            "magnet": self.config.media_parser_magnet_enabled,
            "xiaohongshu": self.config.media_parser_xiaohongshu_enabled,
            "xiaoheihe": self.config.media_parser_xiaoheihe_enabled,
            "github": self.config.media_parser_github_enabled,
        }
        return platform_config_map.get(platform, False)

    def check_translate_platform(self, platform: str) -> bool:
        """
        检查平台是否启用翻译

        参数:
            platform: 平台标识

        返回:
            是否启用翻译
        """
        translate_config_map = {
            "twitter": self.config.media_parser_translate_twitter,
            "pixiv": self.config.media_parser_translate_pixiv,
            "ehentai": self.config.media_parser_translate_ehentai,
            "nga": self.config.media_parser_translate_nga,
            "jm": self.config.media_parser_translate_jm,
            "xiaohongshu": self.config.media_parser_translate_xiaohongshu,
            "xiaoheihe": self.config.media_parser_translate_xiaoheihe,
        }
        return translate_config_map.get(platform, False)

    def check_auto_translate_platform(self, platform: str) -> bool:
        """
        检查平台是否启用自动翻译

        参数:
            platform: 平台标识

        返回:
            是否启用自动翻译
        """
        auto_translate_config_map = {
            "twitter": self.config.media_parser_auto_translate_twitter,
            "pixiv": self.config.media_parser_auto_translate_pixiv,
            "ehentai": self.config.media_parser_auto_translate_ehentai,
            "nga": self.config.media_parser_auto_translate_nga,
            "jm": self.config.media_parser_auto_translate_jm,
            "xiaohongshu": self.config.media_parser_auto_translate_xiaohongshu,
            "xiaoheihe": self.config.media_parser_auto_translate_xiaoheihe,
        }
        return auto_translate_config_map.get(platform, False)
