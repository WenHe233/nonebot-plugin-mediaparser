"""解析器模块"""

from .base import BaseParser
from .ehentai import EhentaiParser
from .jm import JmParser
from .magnet import MagnetParser
from .pixiv import PixivParser
from .twitter import TwitterParser

__all__ = [
    "BaseParser",
    "TwitterParser",
    "PixivParser",
    "EhentaiParser",
    "JmParser",
    "MagnetParser",
]
