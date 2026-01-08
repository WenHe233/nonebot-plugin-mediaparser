"""
数据模型定义

定义媒体信息和媒体文件的数据结构
"""

from pydantic import BaseModel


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
