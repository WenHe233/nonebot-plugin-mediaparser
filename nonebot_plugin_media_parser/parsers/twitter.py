"""
Twitter 解析器

使用 VxTwitter API 获取推文数据
支持引用推文（Quote Tweet）和回复（Reply）
"""

import asyncio
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


@dataclass
class _ContextState:
    client: httpx.AsyncClient
    deadline: float
    cache: dict[str, dict | None] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    requests: int = 0
    nodes: int = 0


class TwitterParser(BaseParser):
    """Twitter 解析器（使用 VxTwitter API）"""

    platform = "twitter"
    API_BASE = "https://api.vxtwitter.com"
    MAX_REPLY_CHAIN_DEPTH = 10
    MAX_CONTEXT_DEPTH = 5
    MAX_CONTEXT_NODES = 30
    MAX_CONTEXT_REQUESTS = 20
    CONTEXT_TIMEOUT = 30.0
    _TWEET_HOSTS = frozenset(
        {
            "twitter.com",
            "www.twitter.com",
            "mobile.twitter.com",
            "x.com",
            "www.x.com",
            "mobile.x.com",
        }
    )

    @staticmethod
    def _tweet_id(value: object) -> str | None:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return None
        text = str(value).strip()
        if not re.fullmatch(r"[0-9]{1,20}", text):
            return None
        return str(int(text)) if int(text) > 0 else None

    @classmethod
    def _tweet_id_from_url(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.hostname not in cls._TWEET_HOSTS
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port not in (None, 80, 443)
            ):
                return None
        except ValueError:
            return None
        match = re.fullmatch(r"/(?:[A-Za-z0-9_]+/)?status/([0-9]{1,20})/?", parsed.path)
        return cls._tweet_id(match.group(1)) if match else None

    @classmethod
    def _data_id(cls, data: dict) -> str | None:
        return cls._tweet_id(data.get("tweetID")) or cls._tweet_id_from_url(data.get("tweetURL"))

    @staticmethod
    def _usable_tweet(data: object) -> bool:
        return isinstance(data, dict) and (
            isinstance(data.get("text"), str)
            or isinstance(data.get("media_extended"), list)
            and bool(data["media_extended"])
        )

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
    def _metric_value(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,30}", value):
            return int(value)
        return None

    @classmethod
    def _extract_views(cls, data: dict) -> int | None:
        """提取浏览量，兼容不同字段命名"""
        for key in ("views", "view_count", "views_count"):
            value = cls._metric_value(data.get(key))
            if value is not None:
                return value
        return None

    def _extract_media(self, data: dict) -> list[dict]:
        """从推文数据中提取媒体信息"""
        media_urls = []
        media_list = data.get("media_extended")
        if not isinstance(media_list, list):
            return media_urls
        for media in media_list:
            if not isinstance(media, dict):
                continue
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

    def _extract_tweet_info(self, data: dict, tweet_id: str | None = None) -> dict:
        """提取单个上下文节点；关系由有预算的异步展开处理。"""
        media_urls = self._extract_media(data)
        identifier = self._data_id(data) or tweet_id or ""
        return {
            "text": data.get("text") if isinstance(data.get("text"), str) else "",
            "user_name": data.get("user_name") or "Unknown",
            "user_screen_name": data.get("user_screen_name") or "",
            "user_avatar": data.get("user_profile_image_url"),
            "reply_to_user": data.get("replyingTo"),
            "date": data.get("date") or "",
            "likes": self._metric_value(data.get("likes")) or 0,
            "retweets": self._metric_value(data.get("retweets")) or 0,
            "replies": self._metric_value(data.get("replies")) or 0,
            "views": self._extract_views(data),
            "media_urls": media_urls,
            "thumbnail": self._extract_thumbnail(media_urls),
            "tweet_id": identifier,
            "url": f"https://twitter.com/i/status/{identifier}" if identifier else "",
            "quote_tweet": None,
            "retweet_tweet": None,
            "reply_chain": [],
        }

    def _placeholder(self, tweet_id: str | None, status: str, data: dict | None = None) -> dict:
        node = self._extract_tweet_info(data or {}, tweet_id)
        node["context_status"] = status
        return node

    async def _fetch_tweet(self, tweet_id: str, client: httpx.AsyncClient) -> dict | None:
        """通过固定 VxTwitter 端点查询 ID，不直接请求上游提供的关系 URL。"""
        try:
            response = await client.get(f"{self.API_BASE}/Twitter/status/{tweet_id}")
            response.raise_for_status()
            data = response.json()
            return data if self._usable_tweet(data) else None
        except Exception as exc:
            logger.debug(f"[TwitterParser] Failed to fetch tweet {tweet_id}: {exc}")
            return None

    async def _load_context(
        self, tweet_id: str, state: _ContextState
    ) -> tuple[dict | None, str | None]:
        if tweet_id in state.cache:
            return state.cache[tweet_id], state.failures.get(tweet_id)
        remaining = state.deadline - asyncio.get_running_loop().time()
        if state.requests >= self.MAX_CONTEXT_REQUESTS or remaining <= 0:
            return None, "limit"
        state.requests += 1
        try:
            data = await asyncio.wait_for(self._fetch_tweet(tweet_id, state.client), remaining)
        except asyncio.TimeoutError:
            data = None
            status = "limit"
        else:
            status = "unavailable" if data is None else None
        state.cache[tweet_id] = data
        if status:
            state.failures[tweet_id] = status
        return data, status

    async def _resolve_context(
        self,
        tweet_id: str | None,
        embedded: dict | None,
        state: _ContextState,
        *,
        path: frozenset[str],
        depth: int,
        include_replies: bool = True,
    ) -> dict:
        if tweet_id and tweet_id in path:
            return self._placeholder(tweet_id, "cycle")
        cached = state.cache.get(tweet_id or "")
        if cached is not None:
            embedded = {**(embedded or {}), **cached}
        if (
            depth > self.MAX_CONTEXT_DEPTH
            or state.nodes >= self.MAX_CONTEXT_NODES
            or asyncio.get_running_loop().time() >= state.deadline
        ):
            return self._placeholder(tweet_id, "limit", embedded)
        state.nodes += 1
        if not self._usable_tweet(embedded):
            if not tweet_id:
                return self._placeholder(None, "unavailable", embedded)
            fetched, status = await self._load_context(tweet_id, state)
            if fetched is None:
                return self._placeholder(tweet_id, status or "unavailable", embedded)
            embedded = {**(embedded or {}), **fetched}
        elif tweet_id:
            state.cache[tweet_id] = embedded
            state.failures.pop(tweet_id, None)
        assert embedded is not None
        identifier = self._data_id(embedded) or tweet_id
        if identifier and identifier in path:
            return self._placeholder(identifier, "cycle")
        new_path = path | {item for item in (tweet_id, identifier) if item}
        node = self._extract_tweet_info(embedded, tweet_id)
        node["quote_tweet"] = await self._resolve_relation(
            embedded, "qrt", "qrtURL", state, new_path, depth + 1
        )
        node["retweet_tweet"] = await self._resolve_relation(
            embedded, "retweet", "retweetURL", state, new_path, depth + 1
        )
        parent_id = self._tweet_id(embedded.get("replyingToID"))
        if include_replies and parent_id:
            node["reply_chain"] = await self._fetch_reply_chain(
                parent_id, state.client, state=state, path=new_path, depth=depth, main=False
            )
        return node

    async def _resolve_relation(
        self,
        data: dict,
        embedded_key: str,
        url_key: str,
        state: _ContextState,
        path: frozenset[str],
        depth: int,
    ) -> dict | None:
        raw_embedded = data.get(embedded_key)
        relation_url = data.get(url_key)
        if raw_embedded is None and not relation_url:
            return None
        embedded = raw_embedded if isinstance(raw_embedded, dict) else None
        identifier = self._data_id(embedded) if embedded is not None else None
        identifier = identifier or self._tweet_id_from_url(relation_url)
        return await self._resolve_context(identifier, embedded, state, path=path, depth=depth)

    async def _fetch_reply_chain(
        self,
        reply_to_id: str,
        client: httpx.AsyncClient,
        *,
        state: _ContextState | None = None,
        path: frozenset[str] = frozenset(),
        depth: int = 0,
        main: bool = True,
    ) -> list[dict]:
        """从源头到直接父推排列；主回复链沿用十层上限，内部关系共用预算。"""
        if state is None:
            state = _ContextState(client, asyncio.get_running_loop().time() + self.CONTEXT_TIMEOUT)
        chain: list[dict] = []
        current_id = self._tweet_id(reply_to_id)
        visited = path
        while current_id:
            if len(chain) >= self.MAX_REPLY_CHAIN_DEPTH:
                chain.append(self._placeholder(current_id, "limit", state.cache.get(current_id)))
                break
            node = await self._resolve_context(
                current_id,
                None,
                state,
                path=visited,
                depth=0 if main else depth + len(chain) + 1,
                include_replies=False,
            )
            chain.append(node)
            if node.get("context_status"):
                break
            visited = visited | {current_id, node["tweet_id"]}
            raw = state.cache.get(current_id)
            current_id = self._tweet_id(raw.get("replyingToID")) if raw else None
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

        async with httpx.AsyncClient(timeout=timeout, proxy=proxy if proxy else None) as client:
            # VxTwitter API URL 格式
            url = f"{self.API_BASE}/Twitter/status/{resource_id}"
            response = await client.get(url)
            response.raise_for_status()
            data = response.json()

            if not self._usable_tweet(data):
                raise ValueError("Twitter API 返回了无效推文")
            root_id = self._data_id(data) or self._tweet_id(resource_id)
            path = frozenset(item for item in (root_id, self._tweet_id(resource_id)) if item)
            state = _ContextState(
                client,
                asyncio.get_running_loop().time() + self.CONTEXT_TIMEOUT,
                cache={identifier: data for identifier in path},
            )
            media_urls = self._extract_media(data)
            thumbnail = self._extract_thumbnail(media_urls)
            reply_to_user = data.get("replyingTo")
            replying_to_id = self._tweet_id(data.get("replyingToID"))
            reply_chain = (
                await self._fetch_reply_chain(replying_to_id, client, state=state, path=path)
                if replying_to_id
                else []
            )
            reply_to_tweet = reply_chain[-1] if reply_chain else None
            quote_tweet = await self._resolve_relation(data, "qrt", "qrtURL", state, path, 1)
            retweet_tweet = await self._resolve_relation(
                data, "retweet", "retweetURL", state, path, 1
            )

        text = data.get("text") if isinstance(data.get("text"), str) else ""
        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://twitter.com/i/status/{resource_id}",
            title=text[:100],
            description=text,
            author=data.get("user_name", "Unknown"),
            author_id=data.get("user_screen_name", ""),
            likes=self._metric_value(data.get("likes")) or 0,
            views=self._extract_views(data),
            retweets=self._metric_value(data.get("retweets")) or 0,
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=thumbnail,
            # 新增字段
            user_avatar=data.get("user_profile_image_url"),
            date=data.get("date", ""),
            replies_count=self._metric_value(data.get("replies")) or 0,
            quote_tweet=quote_tweet,
            retweet_tweet=retweet_tweet,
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
        async with httpx.AsyncClient(timeout=timeout, proxy=proxy if proxy else None) as client:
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
