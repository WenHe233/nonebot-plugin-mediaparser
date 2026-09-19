"""从 OneBot 图片和合并转发中按顺序读取图片。"""

import asyncio
import base64
import binascii
import ipaddress
import json
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment

from ..config import MediaParserConfig
from ..utils.images import MAX_SOURCE_BYTES


@dataclass(frozen=True)
class ImageCandidate:
    data: bytes | None = None
    segment: MessageSegment | None = None


class ImageReader:
    MAX_DEPTH = 3
    MAX_NODES = 100
    MAX_TOTAL_BYTES = 128 * 1024 * 1024

    def __init__(self, bot: Bot, config: MediaParserConfig):
        self.bot = bot
        self.config = config
        self.notices: list[str] = []
        self._visited: set[tuple[str, str]] = set()
        self._nodes = 0
        self._segments = 0
        self._total_bytes = 0

    def _notice(self, text: str) -> None:
        if text not in self.notices:
            self.notices.append(text)

    def _take_node(self) -> bool:
        if self._nodes >= self.MAX_NODES:
            self._notice("聊天记录超过 100 个节点，后续内容已跳过。")
            return False
        self._nodes += 1
        return True

    async def _api(self, name: str, **kwargs):
        return await asyncio.wait_for(
            self.bot.call_api(name, **kwargs), timeout=self.config.media_parser_timeout
        )

    @staticmethod
    def _message(raw: object) -> Message:
        if isinstance(raw, Message):
            return raw
        if isinstance(raw, str):
            return Message(raw)
        if isinstance(raw, MessageSegment):
            return Message(raw)
        if isinstance(raw, list):
            message = Message()
            for item in raw:
                message.extend(ImageReader._message(item))
            return message
        if isinstance(raw, dict):
            if "type" in raw:
                if not isinstance(raw["type"], str) or not isinstance(raw.get("data", {}), dict):
                    raise ValueError("消息段格式无效")
                return Message(MessageSegment(raw["type"], raw.get("data", {})))
            return ImageReader._message(raw.get("content", raw.get("message", [])))
        return Message()

    async def candidates(
        self, message: Message, reply_message: Message | None = None
    ) -> AsyncIterator[ImageCandidate]:
        has_attachment = any(
            segment.type in {"image", "forward", "node", "json"} for segment in message
        )
        source = message if has_attachment or reply_message is None else reply_message
        async for candidate in self._walk(source):
            yield candidate

    async def _walk(self, raw: object, depth: int = 0) -> AsyncIterator[ImageCandidate]:
        try:
            message = self._message(raw)
        except (KeyError, TypeError, ValueError):
            self._notice("部分聊天记录格式无效，已跳过。")
            return
        for segment in message:
            self._segments += 1
            if self._segments > 1000:
                self._notice("消息内容过多，后续内容已跳过。")
                return
            if segment.type == "image":
                yield ImageCandidate(segment=segment)
                continue
            if segment.type == "reply":
                message_id = str(segment.data.get("id", ""))
                key = ("reply", message_id)
                if not message_id or key in self._visited:
                    continue
                if not self._take_node():
                    return
                self._visited.add(key)
                try:
                    result = await self._api("get_msg", message_id=int(message_id))
                except Exception:
                    self._notice("回复消息读取失败或已失效。")
                    continue
                async for candidate in self._walk(result, depth):
                    yield candidate
                continue

            forward_id = ""
            if segment.type == "forward":
                forward_id = str(segment.data.get("id") or "")
            elif segment.type == "json":
                # 部分 OneBot 实现把聊天记录返回为 QQ JSON 卡片。
                try:
                    card = json.loads(segment.data.get("data", ""))
                    if card.get("app") == "com.tencent.multimsg":
                        meta = card.get("meta", {})
                        detail = meta.get("detail") or meta.get("detail_1") or {}
                        forward_id = str(detail.get("resid") or "")
                except (AttributeError, TypeError, ValueError):
                    pass

            if segment.type == "node" or forward_id:
                if forward_id and ("forward", forward_id) in self._visited:
                    continue
                if depth >= self.MAX_DEPTH:
                    self._notice("聊天记录超过三层，深层内容已跳过。")
                    continue
                if segment.type == "node":
                    if not self._take_node():
                        return
                    if "content" in segment.data:
                        async for candidate in self._walk(segment.data["content"], depth + 1):
                            yield candidate
                    elif segment.data.get("id") is not None:
                        reply = MessageSegment.reply(segment.data["id"])
                        async for candidate in self._walk(Message(reply), depth):
                            yield candidate
                    continue

                key = ("forward", forward_id)
                if key in self._visited:
                    continue
                self._visited.add(key)
                try:
                    result = await self._api("get_forward_msg", id=forward_id)
                    nodes = result.get("messages", result.get("message", []))
                    if not isinstance(nodes, list):
                        raise ValueError("转发节点格式无效")
                except Exception:
                    self._notice("部分聊天记录读取失败或已失效。")
                    continue
                for node in nodes:
                    if not self._take_node():
                        return
                    content = node
                    if isinstance(node, dict):
                        body = node.get("data", node)
                        if isinstance(body, dict):
                            content = body.get("content", body.get("message", []))
                    async for candidate in self._walk(content, depth + 1):
                        yield candidate

    @staticmethod
    def _inline(value: str) -> bytes | None:
        if value.startswith("base64://"):
            encoded = value[9:]
        elif value.startswith("data:image/") and ";base64," in value:
            encoded = value.split(";base64,", 1)[1]
        else:
            return None
        if len(encoded) > (MAX_SOURCE_BYTES + 2) // 3 * 4:
            raise ValueError("图片超过 32 MiB")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("图片编码无效") from exc
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError("图片超过 32 MiB")
        return data

    @staticmethod
    async def _validate_url(url: str) -> None:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("图片地址无效") from exc
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 80, 443}
        ):
            raise ValueError("图片地址无效")
        try:
            addresses = [ipaddress.ip_address(parsed.hostname)]
        except ValueError:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, parsed.hostname, port or 443, type=socket.SOCK_STREAM
            )
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        if not addresses or any(not address.is_global for address in addresses):
            raise ValueError("不支持此图片地址")

    async def _download(self, url: str) -> bytes:
        async with httpx.AsyncClient(
            timeout=self.config.media_parser_timeout,
            proxy=self.config.media_parser_proxy or None,
            follow_redirects=False,
        ) as client:
            for _ in range(6):
                await self._validate_url(url)
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("图片重定向无效")
                        url = urljoin(url, location)
                        continue
                    response.raise_for_status()
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        self._total_bytes += len(chunk)
                        if size > MAX_SOURCE_BYTES or self._total_bytes > self.MAX_TOTAL_BYTES:
                            raise ValueError("图片下载超过大小限制")
                        chunks.append(chunk)
                    return b"".join(chunks)
        raise ValueError("图片重定向过多")

    @staticmethod
    def _local_image(path: str) -> bytes:
        # 仅用于 get_image 返回的路径，不接受消息直接提供的本地路径。
        with Path(path).open("rb") as image:
            data = image.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError("图片超过 32 MiB")
        return data

    async def read(self, candidate: ImageCandidate) -> bytes:
        if candidate.data is not None:
            return candidate.data
        if candidate.segment is None:
            raise ValueError("缺少图片资源")
        segment = candidate.segment
        for value in (segment.data.get("url"), segment.data.get("file")):
            if not isinstance(value, str):
                continue
            inline = self._inline(value)
            if inline is not None:
                return inline
            if value.startswith(("https://", "http://")):
                try:
                    return await asyncio.wait_for(
                        self._download(value), timeout=self.config.media_parser_timeout
                    )
                except (httpx.HTTPError, OSError, ValueError, asyncio.TimeoutError, TimeoutError):
                    continue
        file_id = segment.data.get("file")
        if (
            not isinstance(file_id, str)
            or not file_id
            or any(char in file_id for char in ("/", "\\", ":"))
            or file_id in {".", ".."}
        ):
            raise ValueError("图片地址已失效或不可访问")
        result = await self._api("get_image", file=file_id)
        for value in (result.get("url"), result.get("file")):
            if not isinstance(value, str) or not value:
                continue
            try:
                inline = self._inline(value)
                if inline is not None:
                    return inline
                if value.startswith(("https://", "http://")):
                    return await asyncio.wait_for(
                        self._download(value), timeout=self.config.media_parser_timeout
                    )
                if "://" not in value:
                    return await asyncio.to_thread(self._local_image, value)
            except (httpx.HTTPError, OSError, ValueError, asyncio.TimeoutError, TimeoutError):
                continue
        raise ValueError("图片地址已失效或不可访问")
