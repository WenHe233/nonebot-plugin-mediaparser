"""OneBot V11 反向 WebSocket 单帧负载估算、单段保护与合并转发自动分批。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import warnings
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from nonebot import logger
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.utils import DataclassEncoder
from PIL import Image, UnidentifiedImageError

from ..utils.images import compress_image_to_budget
from .media_processor import MediaProcessor

T = TypeVar("T")

DEFAULT_MAX_WS_PAYLOAD_MB = 32
DEFAULT_MAX_NODES_PER_BATCH = 100
API_ENVELOPE_OVERHEAD = 256
SINGLE_SEGMENT_WRAPPER_OVERHEAD = 512
UNIQUE_IMAGE_JSON_OVERHEAD_BYTES = 48
_IMAGE_SEGMENT_JSON_OVERHEAD = 256
_HASH_MODIFY_RESERVE_BYTES = 64
_JSON_CHUNK_SIZE = 65536


def max_ws_payload_bytes(config: object) -> int:
    """
    返回 OneBot 单帧 JSON 的有效字节预算。

    配置值为 0 时返回 0（表示不限制）；非零时扣除约 5%（且不少于 64 KiB）的
    JSON 封装与转义安全余量，确保实际发出的帧严格不超过设定上限。
    """
    raw_mb = getattr(config, "media_parser_onebot_max_ws_payload_mb", DEFAULT_MAX_WS_PAYLOAD_MB)
    if raw_mb is None or isinstance(raw_mb, bool):
        return 0
    try:
        mb = int(raw_mb)
    except (TypeError, ValueError):
        return 0
    if mb <= 0:
        return 0
    configured_bytes = mb * 1024 * 1024
    reserve = max(64 * 1024, configured_bytes // 20)
    return max(1, configured_bytes - reserve)


def _estimate_json_string_bytes(value: str) -> int:
    """
    零拷贝估算 Python `json.dumps(value)`（默认 ensure_ascii=True）后的字节长度。
    对纯可打印 ASCII（如几十 MB 的 base64 字符串）免拷贝、零内存分配且逐字节精确。
    """
    if len(value) <= 8192:
        return len(json.dumps(value))
    if value.isascii() and value.isprintable() and ('"' not in value) and ("\\" not in value):
        return len(value) + 2
    total = 2
    for offset in range(0, len(value), _JSON_CHUNK_SIZE):
        chunk = value[offset : offset + _JSON_CHUNK_SIZE]
        total += len(json.dumps(chunk)) - 2
    return total


def _estimate_json_value_bytes(value: Any) -> int:
    if value is None:
        return 4  # null
    if isinstance(value, bool):
        return 4 if value else 5  # true / false
    if isinstance(value, int):
        return len(str(value))
    if isinstance(value, float):
        return len(json.dumps(value))
    if isinstance(value, str):
        return _estimate_json_string_bytes(value)
    if isinstance(value, (bytes, bytearray)):
        b64_len = 4 * ((len(value) + 2) // 3)
        return b64_len + 11  # "base64://<b64>"
    if isinstance(value, MessageSegment):
        return estimate_segment_json_bytes(value)
    if isinstance(value, (list, tuple)):
        if not value:
            return 2  # []
        return 2 + sum(_estimate_json_value_bytes(item) for item in value) + 2 * (len(value) - 1)
    if isinstance(value, dict):
        if not value:
            return 2  # {}
        total = 2 + 2 * (len(value) - 1)
        for k, v in value.items():
            total += _estimate_json_string_bytes(str(k)) + 2 + _estimate_json_value_bytes(v)
        return total
    return len(json.dumps(value, cls=DataclassEncoder).encode("utf-8"))


def estimate_segment_json_bytes(segment: MessageSegment) -> int:
    """估算单个 OneBot MessageSegment 经 DataclassEncoder 序列化后的 JSON 字节数。"""
    # {"type": <type>, "data": <data>} -> 固定结构字符 20 字节
    return (
        20
        + _estimate_json_string_bytes(str(segment.type))
        + _estimate_json_value_bytes(segment.data)
    )


def estimate_message_json_bytes(message: Message) -> int:
    """估算整条 OneBot Message 序列化为 JSON 数组后的字节数。"""
    if not message:
        return 2  # []
    return 2 + sum(estimate_segment_json_bytes(seg) for seg in message) + 2 * (len(message) - 1)


def estimate_forward_node_json_bytes(
    message: Message,
    nickname: str,
    *,
    uin: str = "10000000000",
) -> int:
    """估算单个合并转发 node 序列化为 JSON 后的字节数。"""
    return _estimate_json_value_bytes(
        {
            "type": "node",
            "data": {
                "name": nickname,
                "uin": str(uin),
                "content": message,
            },
        }
    )


def forward_node_wrapper_overhead(
    nickname: str,
    *,
    uin: str = "10000000000",
) -> int:
    """计算单个合并转发节点（含外层 API 封装、自定义昵称与 uin）的 JSON 包装开销。"""
    node_shell = estimate_forward_node_json_bytes(Message(), nickname, uin=uin)
    return max(SINGLE_SEGMENT_WRAPPER_OVERHEAD, API_ENVELOPE_OVERHEAD + node_shell)


def _effective_segment_budget(
    max_payload_bytes: int,
    *,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
) -> int:
    overhead = max(0, int(wrapper_overhead))
    if max_payload_bytes <= overhead:
        return 1
    return max_payload_bytes - overhead


def _effective_batch_budget(max_payload_bytes: int) -> int:
    overhead = min(API_ENVELOPE_OVERHEAD, max_payload_bytes // 4)
    return max(1, max_payload_bytes - overhead)


def segment_exceeds_budget(
    segment: MessageSegment,
    max_payload_bytes: int,
    *,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> bool:
    """判断单个消息段是否超出单帧负载预算。"""
    if max_payload_bytes <= 0:
        return False
    per_seg_extra = max(0, int(extra_image_overhead)) if segment.type == "image" else 0
    effective_budget = max(
        1,
        _effective_segment_budget(max_payload_bytes, wrapper_overhead=wrapper_overhead)
        - per_seg_extra,
    )
    return estimate_segment_json_bytes(segment) > effective_budget


def _extract_inline_base64_str(segment: MessageSegment) -> str | None:
    file_val = segment.data.get("file")
    if not isinstance(file_val, str):
        return None
    text = file_val.strip()
    if text.startswith("base64://"):
        return text[9:]
    if text.startswith("data:") and ";base64," in text:
        return text.split(";base64,", 1)[1]
    return None


def _estimate_inline_raw_bytes(segment: MessageSegment) -> int | None:
    """不完整解码超大 base64 字符串即可精确计算原始字节数。"""
    file_val = segment.data.get("file")
    if isinstance(file_val, (bytes, bytearray)):
        return len(file_val)
    b64_str = _extract_inline_base64_str(segment)
    if b64_str is None:
        return None
    length = len(b64_str)
    if length == 0:
        return 0
    padding = 2 if b64_str.endswith("==") else (1 if b64_str.endswith("=") else 0)
    return max(0, (length // 4) * 3 - padding)


def _decode_inline_bytes(segment: MessageSegment) -> bytes | None:
    file_val = segment.data.get("file")
    if isinstance(file_val, (bytes, bytearray)):
        return bytes(file_val) if file_val else None
    b64_str = _extract_inline_base64_str(segment)
    if not b64_str:
        return None
    try:
        decoded = base64.b64decode(b64_str)
        return decoded if decoded else None
    except Exception:
        return None


def _is_animated_image(data: bytes) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                return bool(getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1)
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        ValueError,
    ):
        return False


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _format_limit(max_payload_bytes: int, limit_mb: int | None) -> str:
    if limit_mb is not None and limit_mb > 0:
        return f"{limit_mb} MB"
    if max_payload_bytes >= 1024 * 1024:
        mb_val = max_payload_bytes / (1024 * 1024)
        if abs(mb_val - round(mb_val)) < 0.05:
            return f"{int(round(mb_val))} MB"
        return f"{mb_val:.1f} MB"
    if max_payload_bytes >= 1024:
        return f"{max_payload_bytes / 1024:.1f} KB"
    return f"{max_payload_bytes} B"


def _build_oversized_notice(
    label: str,
    raw_bytes: int | None,
    encoded_bytes: int,
    max_payload_bytes: int,
    limit_mb: int | None,
) -> MessageSegment:
    limit_compare_bytes = (
        limit_mb * 1024 * 1024 if (limit_mb is not None and limit_mb > 0) else max_payload_bytes
    )
    if limit_mb is not None and limit_mb > 0 and encoded_bytes <= limit_compare_bytes:
        limit_text = f"安全预算 {_format_size(max_payload_bytes)} / 上限 {limit_mb} MB"
    else:
        limit_text = _format_limit(max_payload_bytes, limit_mb)
    if raw_bytes is not None and raw_bytes > 0:
        if raw_bytes <= limit_compare_bytes:
            size_desc = f"{_format_size(raw_bytes)}，编码后约 {_format_size(encoded_bytes)}"
        else:
            size_desc = _format_size(raw_bytes)
    else:
        size_desc = _format_size(encoded_bytes)
    return MessageSegment.text(
        f"{label}过大（{size_desc}），超出 OneBot WebSocket 单帧限制（{limit_text}），已跳过发送"
    )


def _truncate_text_segment(segment: MessageSegment, effective_budget: int) -> MessageSegment:
    text = str(segment.data.get("text") or "")
    suffix = "…（内容过长已截断）"
    if estimate_segment_json_bytes(MessageSegment.text(suffix)) > effective_budget:
        return MessageSegment.text("")
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = MessageSegment.text(text[:mid] + suffix)
        if estimate_segment_json_bytes(candidate) <= effective_budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return MessageSegment.text(text[:best] + suffix)


def guard_onebot_segment(
    segment: MessageSegment,
    max_payload_bytes: int,
    *,
    modify_hash: bool = True,
    limit_mb: int | None = None,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> MessageSegment:
    """
    保护单个 OneBot 消息段不超出 WebSocket 单帧预算：
    - 静态大图：自动压缩为高画质 JPEG 并按需重新改哈希；
    - 不可压缩媒体（视频 / 语音 / 多帧动图）：替换为简明文本提示，防止击穿 WS 连接。
    """
    if max_payload_bytes <= 0:
        return segment

    per_seg_extra = max(0, int(extra_image_overhead)) if segment.type == "image" else 0
    effective_budget = max(
        1,
        _effective_segment_budget(max_payload_bytes, wrapper_overhead=wrapper_overhead)
        - per_seg_extra,
    )
    seg_bytes = estimate_segment_json_bytes(segment)
    if seg_bytes <= effective_budget:
        return segment

    if segment.type == "image":
        raw = _decode_inline_bytes(segment)
        if raw is not None:
            max_b64_chars = effective_budget - _IMAGE_SEGMENT_JSON_OVERHEAD
            max_raw_bytes = (max_b64_chars // 4) * 3 - _HASH_MODIFY_RESERVE_BYTES
            if max_raw_bytes > 0:
                compressed = compress_image_to_budget(raw, max_bytes=max_raw_bytes)
                if compressed is not None:
                    final_bytes = (
                        MediaProcessor.modify_hash_for_image(compressed)
                        if modify_hash
                        else compressed
                    )
                    b64_payload = f"base64://{base64.b64encode(final_bytes).decode('ascii')}"
                    candidate = MessageSegment(
                        type="image",
                        data={**segment.data, "file": b64_payload},
                    )
                    if estimate_segment_json_bytes(candidate) <= effective_budget:
                        logger.info(
                            f"[OneBotPayload] 单张静态图超限已自动压缩: "
                            f"{_format_size(len(raw))} -> {_format_size(len(final_bytes))}"
                        )
                        return candidate
                    fallback_seg = MessageSegment.image(final_bytes)
                    if estimate_segment_json_bytes(fallback_seg) <= effective_budget:
                        logger.info(
                            f"[OneBotPayload] 单张静态图超限已自动压缩: "
                            f"{_format_size(len(raw))} -> {_format_size(len(final_bytes))}"
                        )
                        return fallback_seg

            label = "动图" if _is_animated_image(raw) else "图片"
            logger.warning(
                f"[OneBotPayload] {label}超出单帧负载预算且无法压缩，已跳过发送: "
                f"raw={_format_size(len(raw))}, json={_format_size(seg_bytes)}, "
                f"budget={_format_size(max_payload_bytes)}"
            )
            return _build_oversized_notice(label, len(raw), seg_bytes, max_payload_bytes, limit_mb)

        logger.warning(
            f"[OneBotPayload] 图片段超出单帧负载预算，已跳过发送: "
            f"json={_format_size(seg_bytes)}, budget={_format_size(max_payload_bytes)}"
        )
        return _build_oversized_notice("图片", None, seg_bytes, max_payload_bytes, limit_mb)

    if segment.type == "video":
        raw_size = _estimate_inline_raw_bytes(segment)
        logger.warning(
            f"[OneBotPayload] 视频超出单帧负载预算，已跳过发送: "
            f"raw={_format_size(raw_size) if raw_size is not None else 'unknown'}, "
            f"json={_format_size(seg_bytes)}, budget={_format_size(max_payload_bytes)}"
        )
        return _build_oversized_notice("视频", raw_size, seg_bytes, max_payload_bytes, limit_mb)

    if segment.type == "record":
        raw_size = _estimate_inline_raw_bytes(segment)
        logger.warning(
            f"[OneBotPayload] 语音超出单帧负载预算，已跳过发送: "
            f"raw={_format_size(raw_size) if raw_size is not None else 'unknown'}, "
            f"json={_format_size(seg_bytes)}, budget={_format_size(max_payload_bytes)}"
        )
        return _build_oversized_notice("语音", raw_size, seg_bytes, max_payload_bytes, limit_mb)

    if segment.type == "text":
        logger.warning(
            f"[OneBotPayload] 文本段超出单帧负载预算，已截断: "
            f"json={_format_size(seg_bytes)}, budget={_format_size(max_payload_bytes)}"
        )
        return _truncate_text_segment(segment, effective_budget)

    logger.warning(
        f"[OneBotPayload] 消息段超出单帧负载预算，已跳过发送: "
        f"type={segment.type}, json={_format_size(seg_bytes)}, "
        f"budget={_format_size(max_payload_bytes)}"
    )
    return _build_oversized_notice("媒体消息", None, seg_bytes, max_payload_bytes, limit_mb)


async def aguard_onebot_segment(
    segment: MessageSegment,
    max_payload_bytes: int,
    *,
    modify_hash: bool = True,
    limit_mb: int | None = None,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> MessageSegment:
    """异步包装：仅当单段确实超限时才卸载到线程池执行重压缩，避免阻塞事件循环。"""
    if max_payload_bytes <= 0 or not segment_exceeds_budget(
        segment,
        max_payload_bytes,
        wrapper_overhead=wrapper_overhead,
        extra_image_overhead=extra_image_overhead,
    ):
        return segment
    return await asyncio.to_thread(
        guard_onebot_segment,
        segment,
        max_payload_bytes,
        modify_hash=modify_hash,
        limit_mb=limit_mb,
        wrapper_overhead=wrapper_overhead,
        extra_image_overhead=extra_image_overhead,
    )


def _segment_effective_bytes(segment: MessageSegment, extra_image_overhead: int) -> int:
    extra = max(0, int(extra_image_overhead)) if segment.type == "image" else 0
    return estimate_segment_json_bytes(segment) + extra


def _split_guarded_message(
    guarded: Message,
    max_payload_bytes: int,
    *,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> list[Message]:
    if not guarded:
        return []
    body_budget = _effective_segment_budget(
        max_payload_bytes, wrapper_overhead=wrapper_overhead
    )
    extra_img = max(0, int(extra_image_overhead))
    total_extra = (
        extra_img * sum(1 for seg in guarded if seg.type == "image") if extra_img else 0
    )
    if estimate_message_json_bytes(guarded) + total_extra <= body_budget:
        return [guarded]

    chunks: list[Message] = []
    current = Message()
    current_bytes = 2  # "[]"
    for seg in guarded:
        seg_bytes = _segment_effective_bytes(seg, extra_img)
        added = seg_bytes if not current else seg_bytes + 2
        if current and current_bytes + added > body_budget:
            chunks.append(current)
            current = Message([seg])
            current_bytes = 2 + seg_bytes
        else:
            current.append(seg)
            current_bytes += added
    if current:
        chunks.append(current)
    return chunks


def split_onebot_message(
    message: Message,
    max_payload_bytes: int,
    *,
    modify_hash: bool = True,
    limit_mb: int | None = None,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> list[Message]:
    """对单条可能包含多个大媒体段的 Message 执行逐段保护，并在总负载超限时按顺序拆分。"""
    if not message:
        return []
    if max_payload_bytes <= 0:
        return [message]
    guarded = Message(
        [
            guard_onebot_segment(
                seg,
                max_payload_bytes,
                modify_hash=modify_hash,
                limit_mb=limit_mb,
                wrapper_overhead=wrapper_overhead,
                extra_image_overhead=extra_image_overhead,
            )
            for seg in message
        ]
    )
    return _split_guarded_message(
        guarded,
        max_payload_bytes,
        wrapper_overhead=wrapper_overhead,
        extra_image_overhead=extra_image_overhead,
    )


async def asplit_onebot_message(
    message: Message,
    max_payload_bytes: int,
    *,
    modify_hash: bool = True,
    limit_mb: int | None = None,
    wrapper_overhead: int = SINGLE_SEGMENT_WRAPPER_OVERHEAD,
    extra_image_overhead: int = 0,
) -> list[Message]:
    """`split_onebot_message` 的异步版本，避免超大静态图压缩阻塞事件循环。"""
    if not message:
        return []
    if max_payload_bytes <= 0:
        return [message]
    guarded = Message()
    for seg in message:
        guarded.append(
            await aguard_onebot_segment(
                seg,
                max_payload_bytes,
                modify_hash=modify_hash,
                limit_mb=limit_mb,
                wrapper_overhead=wrapper_overhead,
                extra_image_overhead=extra_image_overhead,
            )
        )
    return _split_guarded_message(
        guarded,
        max_payload_bytes,
        wrapper_overhead=wrapper_overhead,
        extra_image_overhead=extra_image_overhead,
    )


def pack_forward_batches(
    items: Sequence[T],
    size_fn: Callable[[T], int],
    max_payload_bytes: int,
    *,
    max_nodes_per_batch: int = DEFAULT_MAX_NODES_PER_BATCH,
) -> list[list[T]]:
    """
    严格保持原有顺序，将合并转发节点按单帧字节预算与单批最大节点数贪心分批。

    - `max_payload_bytes <= 0` 时不按字节大小拆分；
    - `max_nodes_per_batch <= 0` 时不按节点数拆分。
    """
    if not items:
        return []

    batch_budget = (
        _effective_batch_budget(max_payload_bytes) if max_payload_bytes > 0 else None
    )
    batches: list[list[T]] = []
    current_batch: list[T] = []
    current_bytes = 2  # "[]"

    for item in items:
        item_bytes = max(0, int(size_fn(item))) if batch_budget is not None else 0
        added = item_bytes if not current_batch else item_bytes + 2
        exceeds_bytes = (
            batch_budget is not None
            and bool(current_batch)
            and current_bytes + added > batch_budget
        )
        exceeds_nodes = (
            max_nodes_per_batch > 0 and len(current_batch) >= max_nodes_per_batch
        )
        if current_batch and (exceeds_bytes or exceeds_nodes):
            batches.append(current_batch)
            current_batch = [item]
            current_bytes = 2 + item_bytes
        else:
            current_batch.append(item)
            current_bytes += added

    if current_batch:
        batches.append(current_batch)
    return batches
