"""
Twitter 解析器

使用 VxTwitter API 获取推文数据
支持引用推文（Quote Tweet）和回复（Reply）
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class TwitterParser(BaseParser):
    """Twitter 解析器（使用 VxTwitter API）"""

    platform = "twitter"
    API_BASE = "https://api.vxtwitter.com"
    MAX_REPLY_CHAIN_DEPTH = 10

    @staticmethod
    def _original_image_url(url: str) -> str:
        """Twitter CDN 不带 name 参数时可能返回缩小版，原图需显式指定。"""
        parsed = urlsplit(url)
        if parsed.hostname != "pbs.twimg.com" or not parsed.path.startswith("/media/"):
            return url
        query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "name"]
        query.append(("name", "orig"))
        return urlunsplit(parsed._replace(query=urlencode(query)))

    @staticmethod
    def _extract_views(data: dict) -> int | None:
        """提取浏览量，兼容不同字段命名"""
        for key in ("views", "view_count", "views_count"):
            value = data.get(key)
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.isdigit():
                return int(value)
        return None

    def _extract_media(self, data: dict) -> list[dict]:
        """从推文数据中提取媒体信息"""
        media_urls = []
        for media in data.get("media_extended", []):
            media_urls.append(
                {
                    "url": media.get("url"),
                    "type": media.get("type"),  # image, video, gif
                    "thumbnail": media.get("thumbnail_url"),
                }
            )
        return media_urls

    def _extract_thumbnail(self, media_urls: list[dict]) -> str | None:
        """从媒体列表中提取缩略图"""
        if not media_urls:
            return None
        thumbnail = media_urls[0].get("thumbnail")
        if not thumbnail and media_urls[0].get("type") == "image":
            thumbnail = media_urls[0].get("url")
        return thumbnail

    def _extract_tweet_info(self, data: dict) -> dict:
        """从推文数据中提取基本信息（用于 QRT 和回复原推）"""
        media_urls = self._extract_media(data)
        qrt_data = data.get("qrt")
        return {
            "text": data.get("text", ""),
            "user_name": data.get("user_name", "Unknown"),
            "user_screen_name": data.get("user_screen_name", ""),
            "user_avatar": data.get("user_profile_image_url"),
            "reply_to_user": data.get("replyingTo"),
            "date": data.get("date", ""),
            "likes": data.get("likes", 0),
            "retweets": data.get("retweets", 0),
            "replies": data.get("replies", 0),
            "views": self._extract_views(data),
            "media_urls": media_urls,
            "thumbnail": self._extract_thumbnail(media_urls),
            "tweet_id": data.get("tweetID", ""),
            "url": data.get("tweetURL")
            or f"https://twitter.com/i/status/{data.get('tweetID', '')}",
            "quote_tweet": self._extract_tweet_info(qrt_data) if qrt_data else None,
        }

    async def _fetch_tweet(self, tweet_id: str, client: httpx.AsyncClient) -> dict | None:
        """通过 VxTwitter API 获取推文数据"""
        try:
            url = f"{self.API_BASE}/Twitter/status/{tweet_id}"
            response = await client.get(url)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.debug(f"[TwitterParser] Failed to fetch tweet {tweet_id}: {e}")
            return None

    async def _fetch_reply_chain(
        self,
        reply_to_id: str,
        client: httpx.AsyncClient,
    ) -> list[dict]:
        """递归回溯完整回复链，返回从源头到直接父推文的列表"""
        chain: list[dict] = []
        visited: set[str] = set()
        current_id = reply_to_id

        while (
            current_id
            and current_id not in visited
            and len(chain) < self.MAX_REPLY_CHAIN_DEPTH
        ):
            visited.add(current_id)
            logger.debug(f"[TwitterParser] Fetching reply chain tweet {current_id}")
            reply_data = await self._fetch_tweet(current_id, client)
            if not reply_data:
                break

            chain.append(self._extract_tweet_info(reply_data))

            next_id = reply_data.get("replyingToID")
            if not next_id or next_id in visited or next_id == reply_data.get("tweetID"):
                break
            current_id = next_id

        chain.reverse()
        return chain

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
            media_urls = self._extract_media(data)
            thumbnail = self._extract_thumbnail(media_urls)

            # 解析引用推文 (Quote Tweet)
            quote_tweet = None
            qrt_data = data.get("qrt")
            if qrt_data:
                quote_tweet = self._extract_tweet_info(qrt_data)
                logger.debug(
                    f"[TwitterParser] Found quote tweet from @{quote_tweet['user_screen_name']}"
                )

            # 解析回复信息
            reply_to_user = data.get("replyingTo")
            reply_to_tweet = None
            reply_chain: list[dict] = []
            replying_to_id = data.get("replyingToID")

            if reply_to_user and replying_to_id:
                reply_chain = await self._fetch_reply_chain(replying_to_id, client)
                if reply_chain:
                    reply_to_tweet = reply_chain[-1]
                    logger.debug(
                        f"[TwitterParser] Got reply chain depth {len(reply_chain)} "
                        f"(direct parent @{reply_to_tweet['user_screen_name']})"
                    )

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://twitter.com/i/status/{resource_id}",
            title=data.get("text", "")[:100],
            description=data.get("text", ""),
            author=data.get("user_name", "Unknown"),
            author_id=data.get("user_screen_name", ""),
            likes=data.get("likes", 0),
            views=self._extract_views(data),
            retweets=data.get("retweets", 0),
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=thumbnail,
            # 新增字段
            user_avatar=data.get("user_profile_image_url"),
            date=data.get("date", ""),
            replies_count=data.get("replies", 0),
            quote_tweet=quote_tweet,
            reply_to_user=reply_to_user,
            reply_to_tweet=reply_to_tweet,
            reply_chain=reply_chain,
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

                    media_type = media.get("type", "image")
                    download_url = self._original_image_url(url) if media_type == "image" else url
                    response = await client.get(download_url)
                    if response.status_code != 200 and download_url != url:
                        response = await client.get(url)
                    if response.status_code == 200:
                        # 根据类型确定扩展名
                        # 注意：Twitter 的 gif 实际是 MP4 视频，需要转换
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
