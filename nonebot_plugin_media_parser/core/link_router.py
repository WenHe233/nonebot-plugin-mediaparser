"""
链接识别与路由

负责识别消息中的链接并路由到对应的解析器
"""

import re
from typing import Type

from ..parsers.base import BaseParser

# 支持省略协议的独立链接，但不从其他域名、路径或用户名中截取域名。
_URL_PREFIX = r"(?<![A-Za-z0-9_.~:/@%+\-])(?:https?://)?"


class LinkRouter:
    """链接识别与路由"""

    # 链接匹配规则
    PATTERNS: dict[str, list[re.Pattern]] = {
        "twitter": [
            re.compile(_URL_PREFIX + r"(?:www\.)?(?:twitter|x)\.com/\w+/status/(\d+)", re.IGNORECASE),
            re.compile(_URL_PREFIX + r"(?:vx|fx)twitter\.com/\w+/status/(\d+)", re.IGNORECASE),
            re.compile(_URL_PREFIX + r"fixupx\.com/\w+/status/(\d+)", re.IGNORECASE),
        ],
        "pixiv": [
            re.compile(_URL_PREFIX + r"(?:www\.)?pixiv\.net/(?:en/)?artworks/(\d+)", re.IGNORECASE),
            re.compile(
                _URL_PREFIX + r"(?:www\.)?pixiv\.net/member_illust\.php\?"
                r"(?:[A-Za-z0-9_.~%+\-]+=[^&\s#，。；！？、：）】》]*&)*?illust_id=(\d+)",
                re.IGNORECASE,
            ),
            re.compile(_URL_PREFIX + r"(?:www\.)?phixiv\.net/(?:en/)?artworks/(\d+)", re.IGNORECASE),
        ],
        "ehentai": [
            re.compile(_URL_PREFIX + r"e[x-]?hentai\.org/g/(\d+)/([a-f0-9]+)", re.IGNORECASE),
        ],
        "nga": [
            re.compile(
                _URL_PREFIX + r"(?:bbs\.nga\.cn|ngabbs\.com|nga\.178\.com)"
                r"/read\.php\?(?:[^&\s#]+=[^&\s#]*&)*tid=(\d+)(?:[&#][^\s]*)?",
                re.IGNORECASE,
            ),
        ],
        "jm": [
            re.compile(r"\bjm(\d+)\b", re.IGNORECASE),
            re.compile(_URL_PREFIX + r"(?:18comic|jmcomic)\.[A-Za-z0-9.-]+/album/(\d+)", re.IGNORECASE),
        ],
        "magnet": [
            # 中文标点直接结束 URI；ASCII 标点在匹配后仅从尾部剥离
            re.compile(
                r"(magnet:\?[^\s，。；！？、：）】》」』”’]+)",
                re.IGNORECASE,
            ),
        ],
    }

    # 解析器映射（延迟导入）
    _parser_map: dict[str, Type[BaseParser]] | None = None

    @classmethod
    def _get_parser_map(cls) -> dict[str, Type[BaseParser]]:
        """延迟获取解析器映射，避免循环导入"""
        if cls._parser_map is None:
            from ..parsers.ehentai import EhentaiParser
            from ..parsers.jm import JmParser
            from ..parsers.magnet import MagnetParser
            from ..parsers.nga import NgaParser
            from ..parsers.pixiv import PixivParser
            from ..parsers.twitter import TwitterParser

            cls._parser_map = {
                "twitter": TwitterParser,
                "pixiv": PixivParser,
                "ehentai": EhentaiParser,
                "nga": NgaParser,
                "jm": JmParser,
                "magnet": MagnetParser,
            }
        return cls._parser_map

    @classmethod
    def match(cls, text: str) -> list[tuple[str, str, BaseParser]]:
        """
        匹配文本中的所有链接

        参数:
            text: 消息文本

        返回:
            [(平台名, 资源ID, 解析器实例), ...]
        """
        results = []
        parser_map = cls._get_parser_map()

        for platform, patterns in cls.PATTERNS.items():
            for pattern in patterns:
                for match in pattern.finditer(text):
                    parser_cls = parser_map.get(platform)
                    if parser_cls:
                        # 提取资源 ID（可能是单个或多个分组）
                        groups = match.groups()
                        resource_id = "/".join(g for g in groups if g)
                        if platform == "magnet":
                            resource_id = resource_id.rstrip(
                                ",.;!?，。；！？、：)]}）】》」』\"'”’"
                            )
                        results.append((platform, resource_id, parser_cls()))

        return results

    @classmethod
    def register_platform(
        cls,
        platform: str,
        patterns: list[str | re.Pattern],
        parser_cls: Type[BaseParser],
    ) -> None:
        """
        注册新平台

        参数:
            platform: 平台标识
            patterns: 链接匹配正则表达式列表
            parser_cls: 解析器类
        """
        compiled_patterns = []
        for p in patterns:
            if isinstance(p, str):
                compiled_patterns.append(re.compile(p))
            else:
                compiled_patterns.append(p)

        cls.PATTERNS[platform] = compiled_patterns
        parser_map = cls._get_parser_map()
        parser_map[platform] = parser_cls
