import asyncio
import base64
from pathlib import Path

import httpx
from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment, PrivateMessageEvent

from ..config import MediaParserConfig
from .media_processor import MediaProcessor


class RelayService:
    _recording_messages: dict[int, list[Message]] = {}

    def __init__(self, config: MediaParserConfig):
        self.config = config

    def should_relay(self, event: PrivateMessageEvent) -> bool:
        if not self.config.media_parser_relay_enabled:
            return False
        if not isinstance(event, PrivateMessageEvent):
            return False
        source_user_ids = self.config.media_parser_relay_source_user_id
        if not source_user_ids:
            return False
        return int(event.user_id) in {int(user_id) for user_id in source_user_ids}

    def has_targets(self) -> bool:
        return bool(
            self.config.media_parser_relay_target_group_ids
            or self.config.media_parser_relay_target_private_ids
        )

    def start_recording(self, user_id: int) -> bool:
        key = int(user_id)
        if key in self._recording_messages:
            return False
        self._recording_messages[key] = []
        return True

    def is_recording(self, user_id: int) -> bool:
        return int(user_id) in self._recording_messages

    def append_recording_message(self, user_id: int, message: Message) -> None:
        key = int(user_id)
        if key not in self._recording_messages:
            return
        self._recording_messages[key].append(message)

    def finish_recording(self, user_id: int) -> list[Message]:
        return self._recording_messages.pop(int(user_id), [])

    async def build_relay_message(self, bot: Bot, message: Message) -> Message:
        out = Message()
        for segment in message:
            out.append(await self._rewrite_segment(bot, segment))
        return out

    async def forward_message(self, bot: Bot, message: Message) -> None:
        await self.forward_messages(bot, [message], nickname="来源私聊转发", use_forward=False)

    async def forward_segments(self, bot: Bot, segments: list[MessageSegment]) -> None:
        messages = [Message(segment) for segment in segments]
        await self.forward_messages(bot, messages, nickname="媒体解析", use_forward=True)

    async def forward_recording(self, bot: Bot, messages: list[Message]) -> None:
        relay_messages = [await self.build_relay_message(bot, message) for message in messages]
        relay_messages = [message for message in relay_messages if message]
        if not relay_messages:
            return

        for group_id in sorted(self.config.media_parser_relay_target_group_ids):
            try:
                await self._send_group_forward_with_retry(
                    bot,
                    group_id,
                    relay_messages,
                    nickname="我的消息",
                    timeout=120,
                    retry_times=self.config.media_parser_forward_retry_times,
                )
            except asyncio.TimeoutError:
                logger.warning(f"[Relay] 来源记录群合并转发超时: group_id={group_id}")
                for message in relay_messages:
                    try:
                        await bot.call_api(
                            "send_group_msg",
                            group_id=group_id,
                            message=self._clone_message(message),
                        )
                    except Exception as e:
                        logger.error(f"[Relay] 转发到群失败: group_id={group_id}, err={e}")
            except Exception as e:
                logger.warning(
                    f"[Relay] 来源记录群合并转发失败: group_id={group_id}, "
                    f"err={type(e).__name__}: {e}"
                )
                for message in relay_messages:
                    try:
                        await bot.call_api(
                            "send_group_msg",
                            group_id=group_id,
                            message=self._clone_message(message),
                        )
                    except Exception as send_error:
                        logger.error(
                            f"[Relay] 转发到群失败: group_id={group_id}, "
                            f"err={type(send_error).__name__}: {send_error}"
                        )
            await asyncio.sleep(1)

        for user_id in sorted(self.config.media_parser_relay_target_private_ids):
            try:
                await self._send_private_forward_with_retry(
                    bot,
                    user_id,
                    relay_messages,
                    nickname="我的消息",
                    timeout=120,
                    retry_times=self.config.media_parser_forward_retry_times,
                )
            except asyncio.TimeoutError:
                logger.warning(f"[Relay] 来源记录私聊合并转发超时: user_id={user_id}")
                for message in relay_messages:
                    try:
                        await bot.call_api(
                            "send_private_msg",
                            user_id=user_id,
                            message=self._clone_message(message),
                        )
                    except Exception as e:
                        logger.error(f"[Relay] 转发到私聊失败: user_id={user_id}, err={e}")
            except Exception as e:
                logger.warning(f"[Relay] 来源记录私聊合并转发失败: user_id={user_id}, err={e}")
                for message in relay_messages:
                    try:
                        await bot.call_api(
                            "send_private_msg",
                            user_id=user_id,
                            message=self._clone_message(message),
                        )
                    except Exception as send_error:
                        logger.error(f"[Relay] 转发到私聊失败: user_id={user_id}, err={send_error}")

    async def forward_messages(
        self, bot: Bot, messages: list[Message], nickname: str, use_forward: bool
    ) -> None:
        if not messages:
            return

        for group_id in sorted(self.config.media_parser_relay_target_group_ids):
            if use_forward and self.config.media_parser_forward_message:
                try:
                    await self._send_group_forward_with_retry(
                        bot,
                        group_id,
                        messages,
                        nickname=nickname,
                        timeout=120,
                        retry_times=self.config.media_parser_forward_retry_times,
                    )
                except asyncio.TimeoutError:
                    logger.warning(f"[Relay] 群合并转发超时: group_id={group_id}")
                except Exception as e:
                    logger.warning(
                        f"[Relay] 群合并转发失败: group_id={group_id}, "
                        f"err={type(e).__name__}: {e}"
                    )
                await asyncio.sleep(1)
                continue

            for message in messages:
                to_send = (
                    self._uniquify_message(message)
                    if self.config.media_parser_relay_unique_image
                    else self._clone_message(message)
                )
                try:
                    await bot.call_api(
                        "send_group_msg",
                        group_id=group_id,
                        message=to_send,
                    )
                except Exception as e:
                    logger.error(
                        f"[Relay] 转发到群失败: group_id={group_id}, "
                        f"err={type(e).__name__}: {e}"
                    )
            await asyncio.sleep(1)

        for user_id in sorted(self.config.media_parser_relay_target_private_ids):
            for message in messages:
                try:
                    await bot.call_api(
                        "send_private_msg",
                        user_id=user_id,
                        message=self._clone_message(message),
                    )
                except Exception as e:
                    logger.error(f"[Relay] 转发到私聊失败: user_id={user_id}, err={e}")

    def _uniquify_message(self, message: Message) -> Message:
        """为每个群创建唯一哈希的消息副本：对 base64 图片注入新随机字节"""
        out = Message()
        for segment in message:
            if segment.type == "image":
                file_val = segment.data.get("file", "")
                if isinstance(file_val, str) and file_val.startswith("base64://"):
                    img_bytes = base64.b64decode(file_val[9:])
                    modified = MediaProcessor.modify_hash_for_image(img_bytes)
                    out.append(MessageSegment(
                        type="image",
                        data={**segment.data, "file": f"base64://{base64.b64encode(modified).decode()}"},
                    ))
                    continue
            out.append(MessageSegment(type=segment.type, data=dict(segment.data)))
        return out

    async def _send_group_forward(
        self, bot: Bot, group_id: int, messages: list[Message], nickname: str, timeout: int
    ) -> None:
        forward_nodes = []
        bot_id = int(bot.self_id)
        for message in messages:
            content = (
                self._uniquify_message(message)
                if self.config.media_parser_relay_unique_image
                else self._clone_message(message)
            )
            forward_nodes.append(
                {
                    "type": "node",
                    "data": {
                        "name": nickname,
                        "uin": str(bot_id),
                        "content": content,
                    },
                }
            )
        await asyncio.wait_for(
            bot.call_api("send_group_forward_msg", group_id=group_id, messages=forward_nodes),
            timeout=timeout,
        )

    async def _send_private_forward(
        self, bot: Bot, user_id: int, messages: list[Message], nickname: str, timeout: int
    ) -> None:
        forward_nodes = []
        bot_id = int(bot.self_id)
        for message in messages:
            forward_nodes.append(
                {
                    "type": "node",
                    "data": {
                        "name": nickname,
                        "uin": str(bot_id),
                        "content": self._clone_message(message),
                    },
                }
            )
        await asyncio.wait_for(
            bot.call_api("send_private_forward_msg", user_id=user_id, messages=forward_nodes),
            timeout=timeout,
        )

    async def _send_group_forward_with_retry(
        self,
        bot: Bot,
        group_id: int,
        messages: list[Message],
        nickname: str,
        timeout: int,
        retry_times: int,
    ) -> None:
        attempts = max(1, int(retry_times) + 1)
        for attempt in range(attempts):
            try:
                await self._send_group_forward(bot, group_id, messages, nickname, timeout)
                return
            except Exception:
                if attempt == attempts - 1:
                    raise
                await asyncio.sleep(1)

    async def _send_private_forward_with_retry(
        self,
        bot: Bot,
        user_id: int,
        messages: list[Message],
        nickname: str,
        timeout: int,
        retry_times: int,
    ) -> None:
        attempts = max(1, int(retry_times) + 1)
        for attempt in range(attempts):
            try:
                await self._send_private_forward(bot, user_id, messages, nickname, timeout)
                return
            except Exception:
                if attempt == attempts - 1:
                    raise
                await asyncio.sleep(1)

    def _clone_message(self, message: Message) -> Message:
        cloned = Message()
        for segment in message:
            cloned.append(MessageSegment(type=segment.type, data=dict(segment.data)))
        return cloned

    async def _rewrite_segment(self, bot: Bot, segment: MessageSegment) -> MessageSegment:
        if not self.config.media_parser_modify_hash:
            return segment

        if segment.type not in {"image", "video", "record"}:
            return segment

        data = await self._get_segment_bytes(bot, segment)
        if not data:
            return segment

        if segment.type == "image":
            return MessageSegment.image(MediaProcessor.modify_hash_for_image(data))

        modified = MediaProcessor.modify_hash(data)
        payload = f"base64://{base64.b64encode(modified).decode()}"
        if segment.type == "video":
            return MessageSegment.video(payload)
        return MessageSegment.record(payload)

    async def _get_segment_bytes(self, bot: Bot, segment: MessageSegment) -> bytes | None:
        url = segment.data.get("url")
        if isinstance(url, str) and url:
            data = await self._download_bytes(url)
            if data:
                return data

        if segment.type == "image":
            file_id = segment.data.get("file")
            if isinstance(file_id, str) and file_id:
                try:
                    data = await bot.call_api("get_image", file=file_id)
                    file_path = data.get("file")
                    if isinstance(file_path, str) and file_path:
                        return await asyncio.to_thread(Path(file_path).read_bytes)
                except Exception as e:
                    logger.warning(f"[Relay] 获取图片原始数据失败: file={file_id}, err={e}")

        return None

    async def _download_bytes(self, url: str) -> bytes | None:
        try:
            async with httpx.AsyncClient(
                timeout=self.config.media_parser_timeout,
                proxy=self.config.media_parser_proxy if self.config.media_parser_proxy else None,
            ) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    return response.content
        except Exception as e:
            logger.warning(f"[Relay] 下载媒体失败: url={url}, err={e}")
        return None
