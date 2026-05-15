"""
权限控制模块

负责检查群组权限和平台启用状态
"""

from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

from ..config import MediaParserConfig


class PermissionChecker:
    """群组权限检查"""

    def __init__(self, config: MediaParserConfig):
        self.config = config

    def check_group(self, event: GroupMessageEvent | PrivateMessageEvent) -> bool:
        """
        检查群组是否有权限使用插件

        参数:
            event: 消息事件

        返回:
            是否允许使用插件
        """
        # 私聊默认允许
        if isinstance(event, PrivateMessageEvent):
            return True

        group_id = event.group_id

        if self.config.media_parser_group_mode == "whitelist":
            # 白名单模式：只有在列表中的群才允许
            return group_id in self.config.media_parser_group_list
        else:
            # 黑名单模式：不在列表中的群才允许
            return group_id not in self.config.media_parser_group_list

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
        }
        return auto_translate_config_map.get(platform, False)
