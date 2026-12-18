"""
链接识别与路由

负责识别消息中的链接并路由到对应的解析器
"""

import re
from typing import Type

from ..parsers.base import BaseParser

# 支持省略协议的独立链接，但不从其他域名、路径或用户名中截取域名。
_URL_PREFIX = r"(?<![A-Za-z0-9_.~:/@%+\-])(?:https?://)?"
_TRAILING_PUNCT = ",.;!?，。；！？、：)]}）】》」』\"'”’>"
# 合法 ASCII URL 路径/查询字符集（不包含空白、尖括号、括号、方括号、逗号、中文及常见标点，防吞并 Markdown/括号/正文）
_ASCII_URL_PATH = r"[A-Za-z0-9._~:/?#;@!$&'*+=%\-]+"
_ASCII_URL_QUERY = r"[A-Za-z0-9._~:/?;@!$&'*+=%\-]*"
_ASCII_GH_SEGMENT = r"[A-Za-z0-9._~:@!$&'*+=%\-]+"
_ASCII_GH_TREE = r"[A-Za-z0-9._~:/@!$&'*+=%\-]+"
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")

# GitHub 顶级保留路径，避免将功能页或主题页误识别为仓库 owner/repo
_GITHUB_RESERVED_OWNERS = frozenset(
    {
        "about",
        "account",
        "apps",
        "blog",
        "codespaces",
        "collections",
        "contact",
        "copilot",
        "customer-stories",
        "dashboard",
        "enterprise",
        "events",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "mobile",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "password_reset",
        "pricing",
        "pulls",
        "readme",
        "resources",
        "search",
        "security",
        "sessions",
        "settings",
        "signup",
        "site",
        "solutions",
        "sponsors",
        "stars",
        "status",
        "team",
        "topics",
        "trending",
        "users",
        "watching",
        "why-github",
    }
)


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
        "xiaohongshu": [
            re.compile(
                _URL_PREFIX + r"((?:www\.|m\.)?xhslink\.(?:com|cn)/" + _ASCII_URL_PATH + r")",
                re.IGNORECASE,
            ),
            re.compile(
                _URL_PREFIX
                + r"((?:www\.|m\.)?xiaohongshu\.com/(?:explore|discovery/item)/[0-9a-zA-Z]+/?"
                + r"(?:\?" + _ASCII_URL_QUERY + r")?)",
                re.IGNORECASE,
            ),
            re.compile(
                _URL_PREFIX
                + r"((?:www\.|m\.)?xiaohongshu\.com/user/profile/[0-9a-zA-Z]+/[0-9a-zA-Z]+/?"
                + r"(?:\?" + _ASCII_URL_QUERY + r")?)",
                re.IGNORECASE,
            ),
        ],
        "xiaoheihe": [
            re.compile(
                _URL_PREFIX
                + r"api\.xiaoheihe\.cn/v3/bbs/app/api/web/share\?"
                + r"(?:[^&\s#，。；！？、：)\]\}）】》」』\"'”’<>]*&)*link_id=([A-Za-z0-9]+)"
                + r"(?:[&#]" + _ASCII_URL_QUERY + r")?",
                re.IGNORECASE,
            ),
            re.compile(
                _URL_PREFIX
                + r"(?:www\.|m\.)?xiaoheihe\.cn/app/bbs/link/([A-Za-z0-9]+)"
                + r"(?:[/?#]" + _ASCII_URL_QUERY + r")?",
                re.IGNORECASE,
            ),
            re.compile(
                _URL_PREFIX
                + r"(?:www\.|m\.)?xiaoheihe\.cn/bbs/post_share\?"
                + r"(?:[^&\s#，。；！？、：)\]\}）】》」』\"'”’<>]*&)*link_id=([A-Za-z0-9]+)"
                + r"(?:[&#]" + _ASCII_URL_QUERY + r")?",
                re.IGNORECASE,
            ),
        ],
        "github": [
            re.compile(
                _URL_PREFIX
                + r"(?:www\.)?github\.com/"
                + r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
                + r"([A-Za-z0-9._-]+)"
                + r"(?:/(?:(tree/" + _ASCII_GH_TREE + r")"
                + r"|releases(?:/(?:latest|tag/" + _ASCII_GH_SEGMENT + r"))?))?"
                + r"/?(?:\?" + _ASCII_URL_QUERY + r")?"
                + r"(?:#" + _ASCII_URL_QUERY + r")?"
                + r"(?=$|\.(?=$|[^A-Za-z0-9._~:/?#\-])|[^A-Za-z0-9._~:/?#\-])",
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
            from ..parsers.github import GithubParser
            from ..parsers.jm import JmParser
            from ..parsers.magnet import MagnetParser
            from ..parsers.nga import NgaParser
            from ..parsers.pixiv import PixivParser
            from ..parsers.twitter import TwitterParser
            from ..parsers.xiaoheihe import XiaoheiheParser
            from ..parsers.xiaohongshu import XiaohongshuParser

            cls._parser_map = {
                "twitter": TwitterParser,
                "pixiv": PixivParser,
                "ehentai": EhentaiParser,
                "nga": NgaParser,
                "jm": JmParser,
                "magnet": MagnetParser,
                "xiaohongshu": XiaohongshuParser,
                "xiaoheihe": XiaoheiheParser,
                "github": GithubParser,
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
                        if platform == "github":
                            from urllib.parse import unquote

                            owner = (groups[0] or "").strip()
                            repo = (groups[1] or "").strip().rstrip(_TRAILING_PUNCT)
                            if repo.lower().endswith(".git"):
                                repo = repo[:-4]
                            if (
                                not _GITHUB_OWNER_RE.fullmatch(owner)
                                or not repo
                                or owner.lower() in _GITHUB_RESERVED_OWNERS
                                or repo in {".", ".."}
                            ):
                                continue
                            owner_norm = owner.lower()
                            repo_norm = repo.lower()
                            tree_part = (groups[2] or "").strip().rstrip(_TRAILING_PUNCT + "/")
                            if tree_part and tree_part.lower() != "tree":
                                tree_segs = tree_part.split("/")[1:]
                                if not tree_segs or any(
                                    unquote(s).strip() in {"", ".", ".."}
                                    or "/" in unquote(s)
                                    or "\\" in unquote(s)
                                    for s in tree_segs
                                ):
                                    continue
                                resource_id = f"{owner_norm}/{repo_norm}/tree/{'/'.join(tree_segs)}"
                            else:
                                resource_id = f"{owner_norm}/{repo_norm}"
                        elif platform == "xiaohongshu":
                            raw_url = (groups[0] or "").strip().rstrip(_TRAILING_PUNCT)
                            if not raw_url or "/" not in raw_url:
                                continue
                            host_part, rest_part = raw_url.split("/", 1)
                            if not rest_part.strip("/"):
                                continue
                            resource_id = f"https://{host_part.lower()}/{rest_part}"
                        else:
                            resource_id = "/".join(g for g in groups if g)
                            if platform == "magnet":
                                resource_id = resource_id.rstrip(_TRAILING_PUNCT)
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
