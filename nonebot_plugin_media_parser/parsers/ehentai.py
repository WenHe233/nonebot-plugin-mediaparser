"""
E-hentai 解析器

使用 E-hentai JSON API 获取画廊信息
"""

import httpx

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class EhentaiParser(BaseParser):
    """E-hentai 解析器（使用 JSON API）"""

    platform = "ehentai"
    API_URL = "https://api.e-hentai.org/api.php"

    async def parse(self, resource_id: str) -> MediaInfo:
        """
        解析 E-hentai 画廊

        resource_id 格式: "{gid}/{token}"
        API 文档: https://ehwiki.org/wiki/API

        参数:
            resource_id: 画廊 ID（格式: gid/token）

        返回:
            MediaInfo 对象
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy
        cookies_str = config.media_parser_ehentai_cookies

        # 解析 resource_id
        parts = resource_id.split("/")
        if len(parts) != 2:
            raise ValueError(f"无效的画廊 ID 格式: {resource_id}")
        gid, token = parts

        # 构建请求头
        headers = {}
        if cookies_str:
            headers["Cookie"] = cookies_str

        async with httpx.AsyncClient(
            timeout=timeout, proxy=proxy if proxy else None, headers=headers
        ) as client:
            # E-hentai API 请求
            payload = {
                "method": "gdata",
                "gidlist": [[int(gid), token]],
                "namespace": 1,
            }
            response = await client.post(self.API_URL, json=payload)
            response.raise_for_status()
            data = response.json()

        if not data.get("gmetadata"):
            raise ValueError("画廊信息获取失败")

        gallery = data["gmetadata"][0]

        # 检查是否有错误
        if gallery.get("error"):
            raise ValueError(f"画廊错误: {gallery['error']}")

        # 解析标签
        tags = []
        for tag_str in gallery.get("tags", []):
            if ":" in tag_str:
                # 移除命名空间前缀
                tags.append(tag_str.split(":")[1])
            else:
                tags.append(tag_str)

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://e-hentai.org/g/{gid}/{token}/",
            title=gallery.get("title", "无标题"),
            title_jpn=gallery.get("title_jpn", ""),
            description=f"分类: {gallery.get('category', 'Unknown')}",
            author=gallery.get("uploader", "Unknown"),
            media_count=int(gallery.get("filecount", 0)),
            thumbnail=gallery.get("thumb"),
            tags=tags[:10],  # 限制标签数量
            rating=float(gallery.get("rating", 0)),
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """
        下载 E-hentai 画廊图片

        注意: E-hentai 图片获取较复杂，需要解析画廊页面获取实际图片链接
        这里仅下载缩略图作为预览

        参数:
            media_info: 媒体信息

        返回:
            MediaFile 列表（仅包含缩略图）
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy
        cookies_str = config.media_parser_ehentai_cookies

        # 构建请求头
        headers = {}
        if cookies_str:
            headers["Cookie"] = cookies_str

        files = []
        if media_info.thumbnail:
            try:
                async with httpx.AsyncClient(
                    timeout=timeout, proxy=proxy if proxy else None, headers=headers
                ) as client:
                    response = await client.get(media_info.thumbnail)
                    if response.status_code == 200:
                        # 使用安全的文件名
                        safe_id = media_info.resource_id.replace("/", "_")
                        files.append(
                            MediaFile(
                                filename=f"{safe_id}_thumb.jpg",
                                data=response.content,
                                media_type="image",
                            )
                        )
            except Exception:
                pass

        return files
