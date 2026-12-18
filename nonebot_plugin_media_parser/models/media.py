"""
数据模型定义

定义媒体信息和媒体文件的数据结构
"""

from typing import Any, Literal

from pydantic import BaseModel, Field


class MediaFile(BaseModel):
    """媒体文件"""

    filename: str  # 文件名
    data: bytes  # 文件数据
    media_type: str  # 类型: image, video, gif

    class Config:
        # 允许 bytes 类型
        arbitrary_types_allowed = True


class MediaInfo(BaseModel):
    """媒体信息"""

    platform: str  # 平台标识
    content_rating: Literal["general", "r18", "r18g"] = "general"  # 内容分级
    resource_id: str  # 资源 ID
    url: str  # 原始链接
    title: str  # 标题
    title_jpn: str | None = None  # 日文标题（可选）
    description: str = ""  # 描述
    author: str = "Unknown"  # 作者
    author_id: str = ""  # 作者 ID
    likes: int | None = None  # 点赞数
    views: int | None = None  # 浏览数
    retweets: int | None = None  # 转发数（Twitter）
    rating: float | None = None  # 评分（E-hentai）
    media_count: int = 0  # 媒体数量
    media_urls: list[dict] = []  # 媒体 URL 列表
    thumbnail: str | None = None  # 缩略图
    tags: list[str] = []  # 标签
    # Twitter 增强字段
    user_avatar: str | None = None  # 用户头像 URL
    date: str = ""  # 发布日期
    replies_count: int | None = None  # 回复数
    quote_tweet: dict | None = None  # 引用推文数据 (QRT)
    retweet_tweet: dict | None = None  # 转推原文
    reply_to_user: str | None = None  # 被回复的用户名
    reply_to_tweet: dict | None = None  # 被回复的推文数据
    reply_chain: list[dict] = []  # 完整回复链（从源头到直接父推文）
    # 翻译字段（可选）
    translated_title: str | None = None  # 翻译后的标题
    translated_description: str | None = None  # 翻译后的描述/正文
    # 平台扩展字段（如收藏数、IP 属地、GitHub README HTML / OG 地址等）
    extra: dict[str, Any] = Field(default_factory=dict)
