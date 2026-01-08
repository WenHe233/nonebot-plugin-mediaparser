"""
Pixiv 解析器

使用 Phixiv API 获取元数据，镜像站下载图片
"""

import httpx

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class PixivParser(BaseParser):
    """Pixiv 解析器（使用 Phixiv API + 镜像站）"""

    platform = "pixiv"
    PHIXIV_API = "https://www.phixiv.net/api/info"

    async def parse(self, resource_id: str) -> MediaInfo:
        """
        解析 Pixiv 作品

        Phixiv API: https://www.phixiv.net/api/info?id={artwork_id}&language=zh

        参数:
            resource_id: 作品 ID

        返回:
            MediaInfo 对象
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy

        async with httpx.AsyncClient(
            timeout=timeout, proxy=proxy if proxy else None
        ) as client:
            url = f"{self.PHIXIV_API}?id={resource_id}&language=zh"
            response = await client.get(url)
            response.raise_for_status()
            data = response.json()

        # 提取图片 URL 列表
        image_urls = data.get("image_proxy_urls", [])
        is_ugoira = data.get("is_ugoira", False)

        # 处理标签（Phixiv 返回的标签可能是字符串列表）
        tags = []
        for tag in data.get("tags", []):
            if isinstance(tag, dict):
                # 优先使用翻译后的标签名
                tag_name = tag.get("translated_name") or tag.get("name", "")
            else:
                # 字符串格式，移除 # 前缀
                tag_name = str(tag).lstrip("#")
            if tag_name:
                tags.append(tag_name)

        # 选择预览图
        # 对于动图 (ugoira)，第一个是 mp4，第二个是 jpg 预览图
        thumbnail = None
        if image_urls:
            if is_ugoira and len(image_urls) > 1:
                # 动图：使用第二个 URL（jpg 预览图）
                thumbnail = image_urls[1] if image_urls[1].endswith(('.jpg', '.png', '.gif')) else image_urls[0]
            else:
                # 普通图片：使用第一个
                thumbnail = image_urls[0]

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://www.pixiv.net/artworks/{resource_id}",
            title=data.get("title", "无标题"),
            description=data.get("description", ""),
            # 修正：Phixiv API 使用 author_name 而非 user_name
            author=data.get("author_name", "Unknown"),
            author_id=str(data.get("author_id", "")),
            likes=data.get("like_count", 0),
            views=data.get("view_count", 0),
            media_count=len(image_urls),
            media_urls=[{"url": url, "type": "image"} for url in image_urls],
            thumbnail=thumbnail,
            tags=tags,
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """
        下载 Pixiv 图片（使用镜像站/代理 URL）

        参数:
            media_info: 媒体信息

        返回:
            MediaFile 列表
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = config.media_parser_proxy
        mirror_host = config.media_parser_pixiv_mirror

        files = []
        async with httpx.AsyncClient(
            timeout=timeout, proxy=proxy if proxy else None
        ) as client:
            for idx, media in enumerate(media_info.media_urls):
                try:
                    original_url = media.get("url")
                    if not original_url:
                        continue

                    # 如果 URL 包含官方域名，替换为镜像站
                    if "i.pximg.net" in original_url:
                        original_url = original_url.replace(
                            "i.pximg.net", mirror_host
                        )

                    response = await client.get(
                        original_url,
                        headers={"Referer": "https://www.pixiv.net/"},
                    )
                    if response.status_code == 200:
                        # 从 URL 提取扩展名
                        ext = "jpg"
                        if "." in original_url:
                            ext = original_url.split(".")[-1].split("?")[0]
                            if len(ext) > 4:
                                ext = "jpg"

                        # 判断媒体类型
                        if ext == "mp4":
                            # Pixiv 动图（ugoira），标记为特殊类型
                            media_type = "pixiv_ugoira"
                        elif ext == "gif":
                            media_type = "gif"
                        else:
                            media_type = "image"

                        files.append(
                            MediaFile(
                                filename=f"{media_info.resource_id}_p{idx}.{ext}",
                                data=response.content,
                                media_type=media_type,
                            )
                        )
                except Exception:
                    # 单个文件下载失败不影响其他文件
                    continue

        return files
