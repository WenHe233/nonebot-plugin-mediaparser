"""
Twitter 解析器

使用 VxTwitter API 获取推文数据
"""

import httpx

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class TwitterParser(BaseParser):
    """Twitter 解析器（使用 VxTwitter API）"""

    platform = "twitter"
    API_BASE = "https://api.vxtwitter.com"

    async def parse(self, resource_id: str) -> MediaInfo:
        """
        解析推文

        VxTwitter API: https://api.vxtwitter.com/Twitter/status/{tweet_id}

        参数:
            resource_id: 推文 ID

        返回:
            MediaInfo 对象
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy

        async with httpx.AsyncClient(
            timeout=timeout, proxy=proxy if proxy else None
        ) as client:
            # VxTwitter API URL 格式
            url = f"{self.API_BASE}/Twitter/status/{resource_id}"
            response = await client.get(url)
            response.raise_for_status()
            data = response.json()

        # 提取媒体信息
        media_urls = []
        for media in data.get("media_extended", []):
            media_urls.append(
                {
                    "url": media.get("url"),
                    "type": media.get("type"),  # image, video, gif
                    "thumbnail": media.get("thumbnail_url"),
                }
            )

        # 获取缩略图
        thumbnail = None
        if media_urls:
            # 优先使用第一个媒体的缩略图
            thumbnail = media_urls[0].get("thumbnail")
            # 如果是图片，直接使用图片 URL 作为缩略图
            if not thumbnail and media_urls[0].get("type") == "image":
                thumbnail = media_urls[0].get("url")

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://twitter.com/i/status/{resource_id}",
            title=data.get("text", "")[:100],
            description=data.get("text", ""),
            author=data.get("user_name", "Unknown"),
            author_id=data.get("user_screen_name", ""),
            likes=data.get("likes", 0),
            retweets=data.get("retweets", 0),
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=thumbnail,
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """
        下载所有媒体文件

        参数:
            media_info: 媒体信息

        返回:
            MediaFile 列表
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy

        files = []
        async with httpx.AsyncClient(
            timeout=timeout, proxy=proxy if proxy else None
        ) as client:
            for idx, media in enumerate(media_info.media_urls):
                try:
                    url = media.get("url")
                    if not url:
                        continue

                    response = await client.get(url)
                    if response.status_code == 200:
                        # 根据类型确定扩展名
                        # 注意：Twitter 的 gif 实际是 MP4 视频，需要转换
                        media_type = media.get("type", "image")
                        if media_type == "gif":
                            # Twitter GIF 实际上是 MP4 视频，标记为特殊类型
                            media_type = "twitter_gif"
                            ext = "mp4"
                        else:
                            ext_map = {"image": "jpg", "video": "mp4"}
                            ext = ext_map.get(media_type, "bin")

                        files.append(
                            MediaFile(
                                filename=f"{media_info.resource_id}_{idx}.{ext}",
                                data=response.content,
                                media_type=media_type,
                            )
                        )
                except Exception:
                    # 单个文件下载失败不影响其他文件
                    continue

        return files
