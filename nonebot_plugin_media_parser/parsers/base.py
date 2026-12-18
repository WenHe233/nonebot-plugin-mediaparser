"""
解析器基类

定义解析器的接口规范
"""

from abc import ABC, abstractmethod

from ..models.media import MediaFile, MediaInfo


class ContentRatingDisabledError(PermissionError):
    """作品内容分级未启用。"""

    def __init__(self, rating_label: str):
        self.rating_label = rating_label
        super().__init__(f"{rating_label} 未启用")


class ParserUpstreamError(RuntimeError):
    """上游平台返回明确业务错误（如频控、需登录、内容不存在等）。"""

    def __init__(self, user_reason: str, detail: str | None = None):
        self.user_reason = user_reason
        super().__init__(detail or user_reason)


class BaseParser(ABC):
    """解析器基类"""

    platform: str = ""  # 平台标识

    @abstractmethod
    async def parse(self, resource_id: str) -> MediaInfo:
        """
        解析资源信息

        参数:
            resource_id: 资源 ID

        返回:
            MediaInfo 对象
        """
        pass

    @abstractmethod
    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """
        下载媒体文件

        参数:
            media_info: 媒体信息

        返回:
            MediaFile 列表
        """
        pass

    async def get_thumbnail(self, media_info: MediaInfo) -> bytes | None:
        """
        获取缩略图（可选实现）

        参数:
            media_info: 媒体信息

        返回:
            缩略图数据，如果获取失败返回 None
        """
        if not media_info.thumbnail:
            return None

        try:
            import httpx

            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(media_info.thumbnail)
                if response.status_code == 200:
                    return response.content
        except Exception:
            pass
        return None
