import asyncio
import base64
from pathlib import Path

import httpx
from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment, PrivateMessageEvent

from ..config import MediaParserConfig
from .delivery import DeliveryReports, DeliveryResult, deliver
from .media_processor import MediaProcessor
from .onebot_payload import (
    SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    UNIQUE_IMAGE_JSON_OVERHEAD_BYTES,
    asplit_onebot_message,
    estimate_forward_node_json_bytes,
    forward_node_wrapper_overhead,
    max_ws_payload_bytes,
    pack_forward_batches,
)


def _decode_base64_payload(value: str) -> bytes | None:
    text = value.strip()
    if not text:
        return None
    if text.startswith("base64://"):
        text = text[9:]
    elif text.startswith("data:") and ";base64," in text:
        text = text.split(";base64,", 1)[1]
    try:
        decoded = base64.b64decode(text)
        return decoded if decoded else None
    except Exception:
        return None


async def resolve_onebot_media_bytes(
    bot: Bot | object,
    segment: MessageSegment,
    *,
    download_fn,
) -> tuple[bytes | None, bool]:
    """
    跨容器安全解析 OneBot 媒体段（image / record / video）原始字节。
    返回 (bytes | None, was_inline_bytes)。
    兼容 NapCat 与 NoneBot 分属不同 Docker 容器时 API 返回不可访问容器内路径但附带 url / base64 的场景。
    """
    file_val = segment.data.get("file")
    if isinstance(file_val, bytes):
        return (file_val, True) if file_val else (None, False)

    if isinstance(file_val, str):
        if file_val.startswith("base64://") or (
            file_val.startswith("data:") and ";base64," in file_val
        ):
            decoded = _decode_base64_payload(file_val)
            return (decoded, True) if decoded else (None, False)

    seen_urls: set[str] = set()
    for candidate_url in (segment.data.get("url"), file_val):
        if (
            isinstance(candidate_url, str)
            and candidate_url.startswith(("http://", "https://"))
            and candidate_url not in seen_urls
        ):
            seen_urls.add(candidate_url)
            try:
                downloaded = await download_fn(candidate_url)
                if downloaded:
                    return downloaded, False
            except Exception as exc:
                logger.warning(f"[Relay] 下载媒体 URL 失败: error={type(exc).__name__}")

    if not (
        segment.type in {"image", "record", "video"}
        and isinstance(file_val, str)
        and file_val.strip()
        and "://" not in file_val
        and hasattr(bot, "call_api")
    ):
        return None, False

    fid = file_val.strip()
    infos: list[dict] = []
    call_api = bot.call_api  # type: ignore[attr-defined]

    if segment.type == "image":
        try:
            res = await call_api("get_image", file=fid)
            if isinstance(res, dict):
                infos.append(res)
        except Exception as exc:
            logger.warning(f"[Relay] 调用 get_image 失败: file={fid}, error={type(exc).__name__}")
    elif segment.type == "record":
        got_record = False
        for kwargs in ({"file": fid, "out_format": "ogg"}, {"file": fid}):
            try:
                res = await call_api("get_record", **kwargs)
                if isinstance(res, dict):
                    infos.append(res)
                    got_record = True
                break
            except Exception as exc:
                logger.debug(f"[Relay] 调用 get_record 失败: kwargs={kwargs}, error={type(exc).__name__}")
        if not got_record:
            try:
                res = await call_api("get_file", file_id=fid)
                if isinstance(res, dict):
                    infos.append(res)
            except Exception as exc:
                logger.warning(f"[Relay] 调用 get_file 获取语音失败: file={fid}, error={type(exc).__name__}")
    elif segment.type == "video":
        for kwargs in ({"file_id": fid}, {"file": fid}):
            try:
                res = await call_api("get_file", **kwargs)
                if isinstance(res, dict):
                    infos.append(res)
                break
            except Exception as exc:
                logger.debug(f"[Relay] 调用 get_file 获取视频失败: kwargs={kwargs}, error={type(exc).__name__}")

    for idx, info in enumerate(infos):
        resolved = await _resolve_bytes_from_api_info(info, download_fn)
        if resolved:
            return resolved, False
        # 若首个 get_record 返回字典但均不可读取（如仅含跨容器本地路径），继续尝试 get_file(file_id=...)
        if segment.type == "record" and idx == 0 and len(infos) == 1:
            try:
                extra = await call_api("get_file", file_id=fid)
                if isinstance(extra, dict):
                    infos.append(extra)
            except Exception:
                pass

    return None, False


async def _resolve_bytes_from_api_info(info: dict, download_fn) -> bytes | None:
    info_url = info.get("url")
    if isinstance(info_url, str) and info_url.startswith(("http://", "https://")):
        try:
            downloaded = await download_fn(info_url)
            if downloaded:
                return downloaded
        except Exception as exc:
            logger.warning(f"[Relay] 从 API 返回 url 下载失败: error={type(exc).__name__}")

    info_b64 = info.get("base64")
    if isinstance(info_b64, str) and info_b64.strip():
        decoded = _decode_base64_payload(info_b64)
        if decoded:
            return decoded

    info_file = info.get("file")
    if isinstance(info_file, str) and info_file.strip():
        cleaned = info_file.strip()
        if cleaned.startswith("base64://") or (
            cleaned.startswith("data:") and ";base64," in cleaned
        ):
            decoded = _decode_base64_payload(cleaned)
            if decoded:
                return decoded
        elif cleaned.startswith(("http://", "https://")):
            try:
                downloaded = await download_fn(cleaned)
                if downloaded:
                    return downloaded
            except Exception as exc:
                logger.warning(f"[Relay] 从 API 返回 file URL 下载失败: error={type(exc).__name__}")
        elif "://" not in cleaned:
            try:
                local_data = await asyncio.to_thread(Path(cleaned).read_bytes)
                if local_data:
                    return local_data
            except Exception as exc:
                logger.warning(
                    f"[Relay] 本地路径不可读（如跨容器挂载隔离）: path={cleaned}, error={type(exc).__name__}"
                )

    return None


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

    def _target_group_ids(self) -> list[int]:
        return sorted(
            int(group_id)
            for group_id in self.config.media_parser_relay_target_group_ids
            if int(group_id) > 0
        )

    def _target_private_ids(self) -> list[int]:
        return sorted(
            int(user_id)
            for user_id in self.config.media_parser_relay_target_private_ids
            if int(user_id) > 0
        )

    def has_targets(self) -> bool:
        return bool(self._target_group_ids() or self._target_private_ids())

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

    async def forward_message(
        self, bot: Bot, message: Message, *, report_prefix: str = ""
    ) -> DeliveryReports:
        return await self.forward_messages(
            bot,
            [message],
            nickname="来源私聊转发",
            use_forward=False,
            report_prefix=report_prefix,
        )

    async def forward_segments(
        self, bot: Bot, segments: list[MessageSegment], *, report_prefix: str = ""
    ) -> DeliveryReports:
        messages = [Message(segment) for segment in segments]
        return await self.forward_messages(
            bot,
            messages,
            nickname="媒体解析",
            use_forward=True,
            report_prefix=report_prefix,
        )

    async def _prepare_messages_for_onebot(
        self,
        messages: list[Message],
        *,
        wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
        unique_image: bool = False,
    ) -> list[Message]:
        ws_payload_limit = max_ws_payload_bytes(self.config)
        limit_mb = getattr(self.config, "media_parser_onebot_max_ws_payload_mb", 32)
        modify_hash = getattr(self.config, "media_parser_modify_hash", True)
        extra_image_overhead = UNIQUE_IMAGE_JSON_OVERHEAD_BYTES if unique_image else 0
        prepared: list[Message] = []
        for message in messages:
            if not message:
                continue
            if ws_payload_limit > 0:
                prepared.extend(
                    await asplit_onebot_message(
                        message,
                        ws_payload_limit,
                        modify_hash=modify_hash,
                        limit_mb=limit_mb,
                        wrapper_overhead=wrapper_overhead,
                        extra_image_overhead=extra_image_overhead,
                    )
                )
            else:
                prepared.append(message)
        return prepared

    async def forward_recording(
        self,
        bot: Bot,
        messages: list[Message],
        *,
        already_built: bool = False,
        report_prefix: str = "",
    ) -> DeliveryReports:
        relay_messages = [
            message
            for message in (
                [self._clone_message(message) for message in messages]
                if already_built
                else [await self.build_relay_message(bot, message) for message in messages]
            )
            if message
        ]
        group_ids = self._target_group_ids()
        private_ids = self._target_private_ids()
        if not relay_messages or not (group_ids or private_ids):
            return {}
        bot_id = str(int(bot.self_id))
        unique_image = bool(
            group_ids and getattr(self.config, "media_parser_relay_unique_image", False)
        )
        relay_messages = await self._prepare_messages_for_onebot(
            relay_messages,
            wrapper_overhead=forward_node_wrapper_overhead("我的消息", uin=bot_id),
            unique_image=unique_image,
        )
        if not relay_messages:
            return {}

        reports: DeliveryReports = {}
        for group_id in group_ids:
            result = await self._send_group_forward_with_retry(
                bot,
                group_id,
                relay_messages,
                nickname="我的消息",
                timeout=120,
                retry_times=self.config.media_parser_forward_retry_times,
                fallback_to_direct=True,
                _already_prepared=True,
            )
            reports[f"{report_prefix}群 {group_id}"] = result
            self._log_result(f"group_id={group_id}", result)
            await asyncio.sleep(1)

        for user_id in private_ids:
            result = await self._send_private_forward_with_retry(
                bot,
                user_id,
                relay_messages,
                nickname="我的消息",
                timeout=120,
                retry_times=self.config.media_parser_forward_retry_times,
                fallback_to_direct=True,
                _already_prepared=True,
            )
            reports[f"{report_prefix}私聊 {user_id}"] = result
            self._log_result(f"user_id={user_id}", result)
        return reports

    async def forward_messages(
        self,
        bot: Bot,
        messages: list[Message],
        nickname: str,
        use_forward: bool,
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        non_empty = [message for message in messages if message]
        group_ids = self._target_group_ids()
        private_ids = self._target_private_ids()
        if not non_empty or not (group_ids or private_ids):
            return {}
        use_group_forward = bool(
            group_ids and use_forward and self.config.media_parser_forward_message
        )
        wrapper_overhead = (
            forward_node_wrapper_overhead(nickname, uin=str(int(bot.self_id)))
            if use_group_forward
            else SINGLE_SEGMENT_WRAPPER_OVERHEAD
        )
        unique_image = bool(
            group_ids and getattr(self.config, "media_parser_relay_unique_image", False)
        )
        prepared_messages = await self._prepare_messages_for_onebot(
            non_empty,
            wrapper_overhead=wrapper_overhead,
            unique_image=unique_image,
        )
        if not prepared_messages:
            return {}

        reports: DeliveryReports = {}
        for group_id in group_ids:
            if use_forward and self.config.media_parser_forward_message:
                result = await self._send_group_forward_with_retry(
                    bot,
                    group_id,
                    prepared_messages,
                    nickname=nickname,
                    timeout=120,
                    retry_times=self.config.media_parser_forward_retry_times,
                    _already_prepared=True,
                )
            else:
                result = await self._send_direct(
                    bot,
                    prepared_messages,
                    group_id=group_id,
                    _already_prepared=True,
                )
            reports[f"{report_prefix}群 {group_id}"] = result
            self._log_result(f"group_id={group_id}", result)
            await asyncio.sleep(1)

        for user_id in private_ids:
            reports[f"{report_prefix}私聊 {user_id}"] = await self._send_direct(
                bot,
                prepared_messages,
                user_id=user_id,
                _already_prepared=True,
            )
            self._log_result(f"user_id={user_id}", reports[f"{report_prefix}私聊 {user_id}"])
        return reports

    @staticmethod
    def _log_result(target: str, result: DeliveryResult) -> None:
        if result.status != "success":
            logger.warning(
                f"[Relay] 转发未完成: {target}, status={result.status}, "
                f"sent={result.sent}, failed={result.failed}, unknown={result.unknown}"
            )

    async def _send_direct(
        self,
        bot: Bot,
        messages: list[Message],
        *,
        group_id: int | None = None,
        user_id: int | None = None,
        _already_prepared: bool = False,
    ) -> DeliveryResult:
        unique_image = bool(
            group_id is not None and getattr(self.config, "media_parser_relay_unique_image", False)
        )
        prepared = (
            messages
            if _already_prepared
            else await self._prepare_messages_for_onebot(messages, unique_image=unique_image)
        )
        result = DeliveryResult()
        for message in prepared:
            async def send(message=message):
                content = (
                    self._uniquify_message(message)
                    if unique_image
                    else self._clone_message(message)
                )
                target = {"group_id": group_id} if group_id is not None else {"user_id": user_id}
                api = "send_group_msg" if group_id is not None else "send_private_msg"
                return await bot.call_api(api, message=content, **target)

            result += await deliver(send)
        return result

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
        *,
        fallback_to_direct: bool = False,
        _already_prepared: bool = False,
    ) -> DeliveryResult:
        bot_id = str(int(bot.self_id))
        unique_image = bool(getattr(self.config, "media_parser_relay_unique_image", False))
        prepared = (
            messages
            if _already_prepared
            else await self._prepare_messages_for_onebot(
                messages,
                wrapper_overhead=forward_node_wrapper_overhead(nickname, uin=bot_id),
                unique_image=unique_image,
            )
        )
        if not prepared:
            return DeliveryResult()

        ws_payload_limit = max_ws_payload_bytes(self.config)
        batches = pack_forward_batches(
            prepared,
            lambda msg: estimate_forward_node_json_bytes(msg, nickname, uin=bot_id)
            + (
                UNIQUE_IMAGE_JSON_OVERHEAD_BYTES
                * sum(1 for seg in msg if seg.type == "image")
                if unique_image
                else 0
            ),
            ws_payload_limit,
        )
        if len(batches) > 1:
            logger.info(
                f"[Relay] 群合并转发负载超出单帧预算，已自动拆分为 {len(batches)} 批发送: "
                f"group_id={group_id}, total_nodes={len(prepared)}"
            )

        total_result = DeliveryResult()
        for batch_idx, batch in enumerate(batches):
            batch_result = await deliver(
                lambda batch=batch: self._send_group_forward(
                    bot, group_id, batch, nickname, timeout
                ),
                count=len(batch),
                timeout=timeout,
                retry_times=retry_times,
            )
            if batch_result.status == "failure" and fallback_to_direct:
                batch_result = await self._send_direct(
                    bot, batch, group_id=group_id, _already_prepared=True
                )
            total_result += batch_result
            if batch_idx < len(batches) - 1:
                await asyncio.sleep(0.5)
        return total_result

    async def _send_private_forward_with_retry(
        self,
        bot: Bot,
        user_id: int,
        messages: list[Message],
        nickname: str,
        timeout: int,
        retry_times: int,
        *,
        fallback_to_direct: bool = False,
        _already_prepared: bool = False,
    ) -> DeliveryResult:
        bot_id = str(int(bot.self_id))
        prepared = (
            messages
            if _already_prepared
            else await self._prepare_messages_for_onebot(
                messages,
                wrapper_overhead=forward_node_wrapper_overhead(nickname, uin=bot_id),
                unique_image=False,
            )
        )
        if not prepared:
            return DeliveryResult()

        ws_payload_limit = max_ws_payload_bytes(self.config)
        batches = pack_forward_batches(
            prepared,
            lambda msg: estimate_forward_node_json_bytes(msg, nickname, uin=bot_id),
            ws_payload_limit,
        )
        if len(batches) > 1:
            logger.info(
                f"[Relay] 私聊合并转发负载超出单帧预算，已自动拆分为 {len(batches)} 批发送: "
                f"user_id={user_id}, total_nodes={len(prepared)}"
            )

        total_result = DeliveryResult()
        for batch_idx, batch in enumerate(batches):
            batch_result = await deliver(
                lambda batch=batch: self._send_private_forward(
                    bot, user_id, batch, nickname, timeout
                ),
                count=len(batch),
                timeout=timeout,
                retry_times=retry_times,
            )
            if batch_result.status == "failure" and fallback_to_direct:
                batch_result = await self._send_direct(
                    bot, batch, user_id=user_id, _already_prepared=True
                )
            total_result += batch_result
            if batch_idx < len(batches) - 1:
                await asyncio.sleep(0.5)
        return total_result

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
        data, _ = await resolve_onebot_media_bytes(
            bot, segment, download_fn=self._download_bytes
        )
        return data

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
