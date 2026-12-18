"""Telegram Bot 适配器封装：富文本提取、媒体尺寸预检、相册合并投递、相册缓存、图片读取与私聊来源转发。"""

import asyncio
import base64
import io
import time
import warnings
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

import httpx
from nonebot import logger
from nonebot.adapters.onebot.v11 import (
    Bot as OneBotBot,
)
from nonebot.adapters.onebot.v11 import (
    Message as OneBotMessage,
)
from nonebot.adapters.onebot.v11 import (
    MessageSegment as OneBotMessageSegment,
)
from nonebot.adapters.telegram import Bot as TelegramBot
from nonebot.adapters.telegram import Message as TelegramMessage
from nonebot.adapters.telegram import MessageSegment as TelegramMessageSegment
from nonebot.adapters.telegram.event import (
    ForumTopicMessageEvent as TelegramForumTopicMessageEvent,
)
from nonebot.adapters.telegram.event import (
    GroupMessageEvent as TelegramGroupMessageEvent,
)
from nonebot.adapters.telegram.event import (
    MessageEvent as TelegramMessageEvent,
)
from nonebot.adapters.telegram.event import (
    PrivateMessageEvent as TelegramPrivateMessageEvent,
)
from nonebot.adapters.telegram.message import Entity, File, Reply, UnCombinFile
from PIL import Image

from ..config import MediaParserConfig
from ..models.media import MediaFile
from ..utils import video as video_utils
from ..utils.images import MAX_SOURCE_BYTES
from .delivery import DeliveryReports, DeliveryResult, deliver
from .image_source import ImageCandidate
from .image_translator import chunk_text
from .media_processor import MediaProcessor
from .relay import resolve_onebot_media_bytes

TelegramChatEvent = TelegramGroupMessageEvent | TelegramPrivateMessageEvent
TelegramSendUnit = TelegramMessage | TelegramMessageSegment

TELEGRAM_MAX_PHOTO_BYTES = 10 * 1024 * 1024
TELEGRAM_MAX_PHOTO_DIMENSION_SUM = 10000
TELEGRAM_MAX_PHOTO_ASPECT_RATIO = 20
TELEGRAM_ALBUM_MAX_ITEMS = 10
TELEGRAM_CAPTION_MAX_LENGTH = 1024
MEDIA_GROUP_AGGREGATE_DELAY = 0.5
_SPOILER_MEDIA_TYPES = frozenset({"photo", "video", "animation"})

_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif", "bmp"}
_NON_IMAGE_EXTENSIONS = {
    "pdf",
    "zip",
    "rar",
    "7z",
    "tar",
    "gz",
    "mp4",
    "mkv",
    "avi",
    "mov",
    "webm",
    "mp3",
    "ogg",
    "wav",
    "flac",
    "txt",
    "json",
    "apk",
    "exe",
}


def is_telegram_event(event: object) -> TypeGuard[TelegramChatEvent]:
    """判断是否为受支持的 Telegram 群聊/话题群/私聊消息事件。"""
    return isinstance(
        event,
        (TelegramGroupMessageEvent, TelegramForumTopicMessageEvent, TelegramPrivateMessageEvent),
    )


def telegram_user_id(event: TelegramChatEvent) -> int:
    """提取发送者数字 user_id。"""
    return int(event.from_.id)


def telegram_group_id(event: TelegramChatEvent) -> int | None:
    """提取群组 chat_id（私聊返回 None，群/超级群/话题群返回负整数 chat_id）。"""
    if isinstance(event, (TelegramGroupMessageEvent, TelegramForumTopicMessageEvent)):
        return int(event.chat.id)
    return None


def telegram_nickname(event: TelegramChatEvent) -> str:
    """提取发送者显示昵称（first_name + last_name -> username -> user_id）。"""
    user = getattr(event, "from_", None)
    if user is None:
        return "0"
    full_name = " ".join(
        part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part
    ).strip()
    if full_name:
        return full_name
    username = getattr(user, "username", None)
    if username:
        return str(username)
    return str(user.id)


def extract_telegram_text(message: TelegramMessage) -> str:
    """提取纯文本及 text_link 富文本实体中的隐藏 URL。"""
    plain = message.extract_plain_text()
    extra_urls: list[str] = []
    seen: set[str] = set()
    for segment in message:
        if segment.type != "text_link":
            continue
        url = segment.data.get("url")
        if not isinstance(url, str):
            continue
        cleaned = url.strip()
        if not cleaned or cleaned in seen or cleaned in plain:
            continue
        seen.add(cleaned)
        extra_urls.append(cleaned)
    if not extra_urls:
        return plain
    if plain:
        return f"{plain}\n" + "\n".join(extra_urls)
    return "\n".join(extra_urls)


def clone_telegram_segment(segment: TelegramMessageSegment) -> TelegramMessageSegment:
    """克隆 Telegram 消息段并保留其精确运行时子类（Entity / File / UnCombinFile / Reply）。"""
    data = dict(segment.data)
    if isinstance(segment, Entity):
        return Entity(segment.type, data, getattr(segment, "_length", 0))
    if isinstance(segment, UnCombinFile):
        return UnCombinFile(segment.type, data)
    if isinstance(segment, File):
        return File(segment.type, data)
    if isinstance(segment, Reply):
        return Reply(segment.type, data)
    return TelegramMessageSegment(segment.type, data)


def clone_telegram_message(message: TelegramMessage) -> TelegramMessage:
    """深拷贝 Telegram Message（保留所有消息段子类信息）。"""
    return TelegramMessage(clone_telegram_segment(seg) for seg in message)


def apply_telegram_spoiler_to_segment(
    segment: TelegramMessageSegment,
) -> TelegramMessageSegment:
    """
    对单个 Telegram 消息段应用防剧透遮罩：
    - Entity（纯文本、标题及各类富文本实体）转换为 Entity.spoiler(...)；
      若为 text_link 且隐藏 URL 未包含在显示文本中，自动保留为 `text (url)`（空文本则为 `url`）
    - File 仅在类型为 photo / video / animation（且非 UnCombinFile）时设置 has_spoiler=True；
      document / voice / audio / sticker / video_note 绝不设置 has_spoiler
    """
    cloned = clone_telegram_segment(segment)
    if isinstance(cloned, Entity):
        text = str(cloned.data.get("text", ""))
        if cloned.type == "text_link":
            raw_url = cloned.data.get("url")
            url = raw_url.strip() if isinstance(raw_url, str) else ""
            if url and url not in text:
                text = f"{text} ({url})" if text else url
        if not text:
            return Entity.text("")
        return Entity.spoiler(text)

    if isinstance(cloned, File):
        if cloned.type in _SPOILER_MEDIA_TYPES and not isinstance(cloned, UnCombinFile):
            cloned.data["has_spoiler"] = True
        else:
            cloned.data.pop("has_spoiler", None)
        return cloned

    return cloned


def apply_telegram_spoiler_to_message(message: TelegramMessage) -> TelegramMessage:
    """对整条 TelegramMessage 的媒体与文本/标题应用防剧透遮罩。"""
    return TelegramMessage(apply_telegram_spoiler_to_segment(seg) for seg in message)


def apply_telegram_spoiler_to_unit(unit: TelegramSendUnit) -> TelegramSendUnit:
    """对单个待发送单元（TelegramMessage 或 TelegramMessageSegment）应用防剧透遮罩。"""
    if isinstance(unit, TelegramMessage):
        return apply_telegram_spoiler_to_message(unit)
    return apply_telegram_spoiler_to_segment(unit)


def apply_telegram_spoiler_to_units(
    units: Sequence[TelegramSendUnit],
) -> list[TelegramSendUnit]:
    """批量对 Telegram 待发送单元列表应用防剧透遮罩。"""
    return [apply_telegram_spoiler_to_unit(unit) for unit in units]


def _single_media_send_kwargs(message: TelegramMessage) -> dict[str, bool]:
    """
    修复 nonebot-adapter-telegram Bot.send_to 单文件发送时忽略 File.data["has_spoiler"] 的缺陷：
    仅当消息恰好含 1 个可合并 File 段、类型为 photo/video/animation 且已标记 has_spoiler 时，
    透传顶层 has_spoiler=True；相册（>1 个文件）或未开启遮罩时返回空字典。
    """
    file_segs = [
        seg for seg in message if isinstance(seg, File) and not isinstance(seg, UnCombinFile)
    ]
    if (
        len(file_segs) == 1
        and file_segs[0].type in _SPOILER_MEDIA_TYPES
        and bool(file_segs[0].data.get("has_spoiler"))
    ):
        return {"has_spoiler": True}
    return {}


def _detect_image_ext(data: bytes, fallback_filename: str = "") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"BM"):
        return "bmp"
    if fallback_filename:
        ext = Path(fallback_filename).suffix.lower().lstrip(".")
        if ext and ext.isascii() and ext.isalnum():
            return ext
    return "png"


def _looks_like_image_bytes(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data.startswith(b"BM")
    )


def _safe_ascii_ext(filename: str, default: str) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext and ext.isascii() and ext.isalnum():
        return ext
    return default


def fits_telegram_photo(data: bytes) -> bool:
    """
    检查图片字节是否满足 Telegram sendPhoto 限制：
    - 大小 <= 10 MiB
    - 宽 + 高 <= 10000
    - 长宽比 max(w, h) <= 20 * max(1, min(w, h))
    """
    if not data or len(data) > TELEGRAM_MAX_PHOTO_BYTES:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
    except Exception:
        return False
    if width <= 0 or height <= 0:
        return False
    if width + height > TELEGRAM_MAX_PHOTO_DIMENSION_SUM:
        return False
    if max(width, height) > TELEGRAM_MAX_PHOTO_ASPECT_RATIO * max(1, min(width, height)):
        return False
    return True


def build_telegram_image_segment(
    data: bytes,
    *,
    index: int = 0,
    fallback_filename: str = "",
    spoiler: bool = False,
) -> TelegramMessageSegment:
    """将图片/卡片字节构建为 File.photo 或超限自动降级的 File.document。"""
    ext = _detect_image_ext(data, fallback_filename)
    payload = (f"media_{index}.{ext}", data)
    if fits_telegram_photo(data):
        return File.photo(payload, has_spoiler=True if spoiler else None)
    return File.document(payload)


async def process_telegram_media_file(
    file: MediaFile,
    config: MediaParserConfig,
    index: int = 1,
    *,
    spoiler: bool = False,
) -> TelegramMessageSegment | None:
    """将解析得到的 MediaFile 转换为带唯一 ASCII 文件名的 Telegram File 消息段。"""
    has_spoiler = True if spoiler else None
    if file.media_type == "image":
        data = file.data
        if config.media_parser_modify_hash:
            data = MediaProcessor.modify_hash_for_image(data)
        return build_telegram_image_segment(
            data, index=index, fallback_filename=file.filename, spoiler=spoiler
        )

    if file.media_type == "gif":
        data = file.data
        if config.media_parser_modify_hash:
            data = MediaProcessor.modify_hash_for_image(data)
        return File.animation((f"media_{index}.gif", data), has_spoiler=has_spoiler)

    if file.media_type in ("twitter_gif", "pixiv_ugoira"):
        if config.media_parser_convert_to_gif:
            try:
                gif_data = await video_utils.mp4_to_gif(
                    file.data,
                    timeout=config.media_parser_timeout,
                )
                if config.media_parser_modify_hash:
                    gif_data = MediaProcessor.modify_hash_for_image(gif_data)
                return File.animation((f"media_{index}.gif", gif_data), has_spoiler=has_spoiler)
            except Exception:
                logger.exception(
                    f"[Telegram] 动图转换失败，回退 MP4 动图: "
                    f"media_type={file.media_type}, filename={file.filename}"
                )
        mp4_data = file.data
        if config.media_parser_modify_hash:
            mp4_data = MediaProcessor.modify_hash(mp4_data)
        return File.animation((f"media_{index}.mp4", mp4_data), has_spoiler=has_spoiler)

    if file.media_type == "video":
        video_data = file.data
        if config.media_parser_modify_hash:
            video_data = MediaProcessor.modify_hash(video_data)
        return File.video((f"media_{index}.mp4", video_data), has_spoiler=has_spoiler)

    return None


def _ensure_unique_batch_filenames(segments: Sequence[TelegramMessageSegment]) -> list[TelegramMessageSegment]:
    """确保同一 sendMediaGroup 批次内所有 (filename, bytes) 的文件名严格唯一且为纯 ASCII。"""
    used_names: set[str] = set()
    normalized: list[TelegramMessageSegment] = []
    for pos, seg in enumerate(segments, start=1):
        cloned = clone_telegram_segment(seg)
        file_val = cloned.data.get("file")
        if isinstance(file_val, tuple) and len(file_val) == 2 and isinstance(file_val[1], bytes):
            raw_name, raw_bytes = file_val
            ext = _safe_ascii_ext(str(raw_name), "bin")
            candidate_name = str(raw_name) if (isinstance(raw_name, str) and raw_name.isascii() and raw_name) else f"media_{pos}.{ext}"
            if candidate_name in used_names:
                counter = pos
                while f"media_{counter}.{ext}" in used_names:
                    counter += 1
                candidate_name = f"media_{counter}.{ext}"
            used_names.add(candidate_name)
            cloned.data["file"] = (candidate_name, raw_bytes)
        elif isinstance(file_val, bytes):
            ext = _detect_image_ext(file_val) if cloned.type in ("photo", "document") else "bin"
            counter = pos
            while f"media_{counter}.{ext}" in used_names:
                counter += 1
            candidate_name = f"media_{counter}.{ext}"
            used_names.add(candidate_name)
            cloned.data["file"] = (candidate_name, file_val)
        normalized.append(cloned)
    return normalized


def batch_telegram_units(units: Sequence[TelegramSendUnit]) -> list[TelegramMessage]:
    """
    将待发送单元聚合为 TelegramMessage 批次列表：
    - 已封装的 TelegramMessage（如预览卡片）保持独立发送，不混入后续相册
    - 连续的 photo / video 段按 2..10 个每批合并为相册
    - 连续的 document 段按 2..10 个每批合并为文档组
    - animation / 文本等不可合并段独立成条
    """
    batches: list[TelegramMessage] = []
    buffer_kind: str | None = None
    buffer: list[TelegramMessageSegment] = []

    def flush() -> None:
        nonlocal buffer_kind, buffer
        if not buffer:
            return
        unique_segs = _ensure_unique_batch_filenames(buffer)
        batches.append(TelegramMessage(unique_segs))
        buffer = []
        buffer_kind = None

    for unit in units:
        if isinstance(unit, TelegramMessage):
            flush()
            if len(unit) > 0:
                batches.append(clone_telegram_message(unit))
            continue

        seg_kind: str | None = None
        if isinstance(unit, File) and not isinstance(unit, UnCombinFile):
            if unit.type in ("photo", "video"):
                seg_kind = "visual"
            elif unit.type == "document":
                seg_kind = "document"

        if seg_kind is None:
            flush()
            batches.append(TelegramMessage([clone_telegram_segment(unit)]))
            continue

        if buffer_kind != seg_kind or len(buffer) >= TELEGRAM_ALBUM_MAX_ITEMS:
            flush()
            buffer_kind = seg_kind
        buffer.append(unit)

    flush()
    return batches


@dataclass
class _MediaGroupEntry:
    updated_at: float
    items: list[tuple[int, int, TelegramMessageSegment]] = field(default_factory=list)


class TelegramMediaGroupCache:
    """有界 Telegram 相册缓存（最多 200 组，TTL 3600 秒），同时维护文档 MIME 元数据。"""

    def __init__(
        self,
        max_groups: int = 200,
        ttl_seconds: float = 3600.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_groups = max_groups
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._groups: OrderedDict[tuple[int, str], _MediaGroupEntry] = OrderedDict()
        self._message_to_group: OrderedDict[tuple[int, int], tuple[str, float]] = OrderedDict()
        self._doc_meta: OrderedDict[str, tuple[str | None, str | None, int | None, float]] = OrderedDict()
        self._seq = 0

    def clear(self) -> None:
        self._groups.clear()
        self._message_to_group.clear()
        self._doc_meta.clear()
        self._seq = 0

    def _prune(self, now: float) -> None:
        expired_keys = [
            key
            for key, entry in self._groups.items()
            if now - entry.updated_at > self.ttl_seconds
        ]
        for key in expired_keys:
            self._groups.pop(key, None)
        while len(self._groups) > self.max_groups:
            self._groups.popitem(last=False)

        expired_msg_keys = [
            key
            for key, (_, ts) in self._message_to_group.items()
            if now - ts > self.ttl_seconds
        ]
        for key in expired_msg_keys:
            self._message_to_group.pop(key, None)
        while len(self._message_to_group) > self.max_groups * TELEGRAM_ALBUM_MAX_ITEMS * 2:
            self._message_to_group.popitem(last=False)

        expired_docs = [
            fid
            for fid, (_, _, _, ts) in self._doc_meta.items()
            if now - ts > self.ttl_seconds
        ]
        for fid in expired_docs:
            self._doc_meta.pop(fid, None)
        while len(self._doc_meta) > 1000:
            self._doc_meta.popitem(last=False)

    def record_document_meta(
        self,
        file_id: str,
        *,
        mime_type: str | None = None,
        file_name: str | None = None,
        file_size: int | None = None,
    ) -> None:
        if not file_id:
            return
        now = self._clock()
        self._doc_meta[file_id] = (mime_type, file_name, file_size, now)
        self._doc_meta.move_to_end(file_id)
        self._prune(now)

    def get_document_meta(self, file_id: str) -> tuple[str | None, str | None, int | None]:
        now = self._clock()
        self._prune(now)
        item = self._doc_meta.get(file_id)
        if item is None:
            return None, None, None
        return item[0], item[1], item[2]

    def _record_raw_model_message_meta(self, raw_msg: object) -> None:
        if raw_msg is None:
            return
        doc = getattr(raw_msg, "document", None)
        if doc is not None:
            fid = getattr(doc, "file_id", None)
            if isinstance(fid, str) and fid:
                self.record_document_meta(
                    fid,
                    mime_type=getattr(doc, "mime_type", None),
                    file_name=getattr(doc, "file_name", None),
                    file_size=getattr(doc, "file_size", None),
                )
        reply_raw = getattr(raw_msg, "reply_to_message", None)
        if reply_raw is not None:
            self._record_raw_model_message_meta(reply_raw)

    def record_segments(
        self,
        chat_id: int,
        media_group_id: str,
        segments: Iterable[TelegramMessageSegment],
        *,
        message_id: int | None = None,
    ) -> None:
        media_segs = [
            clone_telegram_segment(seg)
            for seg in segments
            if isinstance(seg, File)
        ]
        if not media_group_id or not media_segs:
            return
        now = self._clock()
        key = (int(chat_id), str(media_group_id))
        entry = self._groups.get(key)
        if entry is None:
            entry = _MediaGroupEntry(updated_at=now)
            self._groups[key] = entry
        else:
            entry.updated_at = now
            self._groups.move_to_end(key)

        existing_files = {
            (seg.type, seg.data.get("file"))
            for _, _, seg in entry.items
            if isinstance(seg.data.get("file"), str)
        }
        msg_order = int(message_id) if message_id is not None else (10**12 + self._seq)
        for seg in media_segs:
            file_id = seg.data.get("file")
            if isinstance(file_id, str) and (seg.type, file_id) in existing_files:
                continue
            self._seq += 1
            entry.items.append((msg_order, self._seq, seg))
            if isinstance(file_id, str):
                existing_files.add((seg.type, file_id))

        entry.items.sort(key=lambda item: (item[0], item[1]))
        if message_id is not None:
            msg_key = (int(chat_id), int(message_id))
            self._message_to_group[msg_key] = (str(media_group_id), now)
            self._message_to_group.move_to_end(msg_key)
        self._prune(now)

    def record_event(self, event: TelegramMessageEvent) -> None:
        """记录入站消息事件（含其 reply_to_message）的文档元数据与相册分片。"""
        tg_model = getattr(event, "telegram_model", None)
        if tg_model is not None:
            for field_name in ("message", "edited_message", "channel_post", "edited_channel_post"):
                raw_msg = getattr(tg_model, field_name, None)
                if raw_msg is not None:
                    self._record_raw_model_message_meta(raw_msg)

        chat = getattr(event, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is not None:
            media_group_id = getattr(event, "media_group_id", None)
            if media_group_id:
                self.record_segments(
                    int(chat_id),
                    str(media_group_id),
                    event.message,
                    message_id=getattr(event, "message_id", None),
                )

        reply = getattr(event, "reply_to_message", None)
        if isinstance(reply, TelegramMessageEvent):
            reply_chat = getattr(reply, "chat", None)
            reply_chat_id = getattr(reply_chat, "id", None)
            reply_group_id = getattr(reply, "media_group_id", None)
            if reply_chat_id is not None and reply_group_id:
                self.record_segments(
                    int(reply_chat_id),
                    str(reply_group_id),
                    reply.message,
                    message_id=getattr(reply, "message_id", None),
                )

    def record_outgoing(self, response: object) -> None:
        """记录出站 API 返回值（如 send_media_group 返回的 list[Message]）中的相册媒体。"""
        items = response if isinstance(response, (list, tuple)) else [response]
        for item in items:
            if item is None:
                continue
            if isinstance(item, dict):
                chat = item.get("chat") or {}
                chat_id = chat.get("id") if isinstance(chat, dict) else None
                media_group_id = item.get("media_group_id")
                message_id = item.get("message_id")
                photos = item.get("photo")
                doc = item.get("document")
                segs: list[TelegramMessageSegment] = []
                if isinstance(photos, list) and photos:
                    last_photo = photos[-1]
                    fid = last_photo.get("file_id") if isinstance(last_photo, dict) else None
                    if isinstance(fid, str) and fid:
                        segs.append(File("photo", {"file": fid}))
                if isinstance(doc, dict):
                    fid = doc.get("file_id")
                    if isinstance(fid, str) and fid:
                        self.record_document_meta(
                            fid,
                            mime_type=doc.get("mime_type"),
                            file_name=doc.get("file_name"),
                            file_size=doc.get("file_size"),
                        )
                        segs.append(File("document", {"file": fid}))
                if chat_id is not None and media_group_id and segs:
                    self.record_segments(
                        int(chat_id),
                        str(media_group_id),
                        segs,
                        message_id=int(message_id) if isinstance(message_id, int) else None,
                    )
                continue

            self._record_raw_model_message_meta(item)
            chat_obj = getattr(item, "chat", None)
            chat_id = getattr(chat_obj, "id", None)
            media_group_id = getattr(item, "media_group_id", None)
            message_id = getattr(item, "message_id", None)
            segs = []
            photos = getattr(item, "photo", None)
            if isinstance(photos, list) and photos:
                fid = getattr(photos[-1], "file_id", None)
                if isinstance(fid, str) and fid:
                    segs.append(File("photo", {"file": fid}))
            doc_obj = getattr(item, "document", None)
            if doc_obj is not None:
                fid = getattr(doc_obj, "file_id", None)
                if isinstance(fid, str) and fid:
                    segs.append(File("document", {"file": fid}))
            if chat_id is not None and media_group_id and segs:
                self.record_segments(
                    int(chat_id),
                    str(media_group_id),
                    segs,
                    message_id=int(message_id) if isinstance(message_id, int) else None,
                )

    def find_group_id(self, chat_id: int, message_id: int) -> str | None:
        now = self._clock()
        self._prune(now)
        found = self._message_to_group.get((int(chat_id), int(message_id)))
        return found[0] if found is not None else None

    def get_segments(self, chat_id: int, media_group_id: str) -> list[TelegramMessageSegment]:
        now = self._clock()
        self._prune(now)
        entry = self._groups.get((int(chat_id), str(media_group_id)))
        if entry is None:
            return []
        return [clone_telegram_segment(seg) for _, _, seg in entry.items]


TELEGRAM_MEDIA_GROUP_CACHE = TelegramMediaGroupCache()


def _resolve_telegram_proxy(bot: TelegramBot, config: MediaParserConfig) -> str | None:
    adapter = getattr(bot, "adapter", None)
    adapter_config = getattr(adapter, "adapter_config", None)
    tg_proxy = getattr(adapter_config, "proxy", None)
    if isinstance(tg_proxy, str) and tg_proxy.strip():
        return tg_proxy.strip()
    if isinstance(config.media_parser_proxy, str) and config.media_parser_proxy.strip():
        return config.media_parser_proxy.strip()
    return None


async def download_telegram_file(
    bot: TelegramBot,
    file_id: str,
    config: MediaParserConfig,
    *,
    max_bytes: int | None = MAX_SOURCE_BYTES,
    remaining_budget: int | None = None,
    tg_file: object | None = None,
) -> tuple[bytes, str]:
    """
    通过 bot.get_file 获取文件路径并流式下载字节。
    严格脱敏：任何日志与异常信息均绝不包含 Bot Token 或完整下载 URL。
    """
    if tg_file is None:
        tg_file = await asyncio.wait_for(
            bot.get_file(file_id=file_id),
            timeout=config.media_parser_timeout,
        )
    file_size = (
        tg_file.get("file_size")
        if isinstance(tg_file, dict)
        else getattr(tg_file, "file_size", None)
    )
    file_path = (
        tg_file.get("file_path")
        if isinstance(tg_file, dict)
        else getattr(tg_file, "file_path", None)
    )
    if isinstance(file_size, int):
        if max_bytes is not None and file_size > max_bytes:
            raise ValueError("图片超过 32 MiB")
        if remaining_budget is not None and file_size > remaining_budget:
            raise ValueError("图片下载超过大小限制")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("Telegram 未返回有效文件路径")

    bot_config = getattr(bot, "bot_config", None)
    token = getattr(bot_config, "token", None)
    if not isinstance(token, str) or not token.strip():
        raise ValueError("缺少 Telegram Bot Token 配置")
    api_server = (getattr(bot_config, "api_server", None) or "https://api.telegram.org").rstrip("/")
    clean_path = file_path.lstrip("/")
    download_url = f"{api_server}/file/bot{token}/{clean_path}"
    proxy = _resolve_telegram_proxy(bot, config)

    try:
        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=proxy,
        ) as client:
            async with client.stream("GET", download_url) as response:
                if response.status_code >= 400:
                    logger.warning(
                        f"[Telegram] 文件下载响应异常: status={response.status_code}"
                    )
                    raise RuntimeError(f"Telegram 文件下载失败 ({response.status_code})")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise ValueError("图片下载超过大小限制")
                    if remaining_budget is not None and size > remaining_budget:
                        raise ValueError("图片下载超过大小限制")
                    chunks.append(chunk)
                return b"".join(chunks), clean_path
    except httpx.TimeoutException:
        logger.warning("[Telegram] 文件下载超时")
        raise TimeoutError("Telegram 文件下载超时") from None
    except httpx.HTTPError as exc:
        logger.warning(f"[Telegram] 文件下载网络异常: error={type(exc).__name__}")
        raise RuntimeError("Telegram 文件下载失败") from None


class TelegramImageReader:
    """从 Telegram 消息、回复或缓存相册中按序读取图片（单图 <= 32 MiB，总计 <= 128 MiB）。"""

    MAX_TOTAL_BYTES = 128 * 1024 * 1024

    def __init__(
        self,
        bot: TelegramBot,
        config: MediaParserConfig,
        *,
        media_group_cache: TelegramMediaGroupCache | None = None,
    ):
        self.bot = bot
        self.config = config
        self.cache = media_group_cache or TELEGRAM_MEDIA_GROUP_CACHE
        self.notices: list[str] = []
        self._total_bytes = 0
        self._resolved_files: dict[str, object] = {}

    def _classify_image_segment(self, segment: TelegramMessageSegment) -> bool | None:
        """返回 True（图片）、False（明确非图片）或 None（未知文档类型，需通过 get_file 路径后缀判定）。"""
        if segment.type == "photo":
            return True
        if segment.type != "document":
            return False

        mime_type = segment.data.get("mime_type")
        file_name = segment.data.get("file_name")
        file_val = segment.data.get("file")
        if isinstance(file_val, str) and (mime_type is None and file_name is None):
            cached_mime, cached_name, _ = self.cache.get_document_meta(file_val)
            mime_type = cached_mime
            file_name = cached_name
        elif isinstance(file_val, tuple) and len(file_val) == 2 and file_name is None:
            file_name = str(file_val[0])
        elif isinstance(file_val, bytes):
            return _looks_like_image_bytes(file_val)

        if isinstance(mime_type, str) and mime_type.strip():
            return mime_type.strip().lower().startswith("image/")
        if isinstance(file_name, str) and file_name.strip():
            ext = Path(file_name.strip()).suffix.lower().lstrip(".")
            if ext in _IMAGE_EXTENSIONS:
                return True
            if ext in _NON_IMAGE_EXTENSIONS:
                return False
        return None

    def _is_image_segment(self, segment: TelegramMessageSegment) -> bool:
        verdict = self._classify_image_segment(segment)
        return verdict is not False

    async def _resolve_unknown_document(self, segment: TelegramMessageSegment) -> bool:
        file_val = segment.data.get("file")
        if not isinstance(file_val, str) or not file_val.strip():
            return True
        fid = file_val.strip()
        try:
            tg_file = await asyncio.wait_for(
                self.bot.get_file(file_id=fid),
                timeout=self.config.media_parser_timeout,
            )
        except Exception:
            # 交由后续 read 统一报告读取失败，避免静默吞掉真实图片读取异常
            return True
        file_path = (
            tg_file.get("file_path")
            if isinstance(tg_file, dict)
            else getattr(tg_file, "file_path", None)
        )
        file_size = (
            tg_file.get("file_size")
            if isinstance(tg_file, dict)
            else getattr(tg_file, "file_size", None)
        )
        if isinstance(file_path, str) and file_path.strip():
            self.cache.record_document_meta(
                fid,
                file_name=file_path.strip(),
                file_size=file_size if isinstance(file_size, int) else None,
            )
            ext = Path(file_path.strip()).suffix.lower().lstrip(".")
            if ext in _NON_IMAGE_EXTENSIONS:
                return False
        self._resolved_files[fid] = tg_file
        return True

    def _extract_image_segments(
        self, segments: Iterable[TelegramMessageSegment]
    ) -> list[TelegramMessageSegment]:
        return [
            clone_telegram_segment(seg)
            for seg in segments
            if self._is_image_segment(seg)
        ]

    async def _filter_resolved_segments(
        self, segments: Iterable[TelegramMessageSegment]
    ) -> list[TelegramMessageSegment]:
        selected: list[TelegramMessageSegment] = []
        for seg in segments:
            verdict = self._classify_image_segment(seg)
            if verdict is False:
                continue
            if verdict is None and not await self._resolve_unknown_document(seg):
                continue
            selected.append(clone_telegram_segment(seg))
        return selected

    async def candidates(self, event: TelegramChatEvent) -> AsyncIterator[ImageCandidate]:
        """按优先级提取图片候选：当前消息相册/附图 -> 被回复消息所属相册/附图。"""
        self.cache.record_event(event)
        chat_id = int(event.chat.id)

        if event.media_group_id:
            cached = self.cache.get_segments(chat_id, event.media_group_id)
            own_images = await self._filter_resolved_segments(cached or event.message)
        else:
            own_images = await self._filter_resolved_segments(event.message)

        if own_images:
            for seg in own_images:
                yield ImageCandidate(segment=seg)
            return

        reply = event.reply_to_message
        if reply is None:
            return

        reply_chat_id = int(reply.chat.id) if getattr(reply, "chat", None) else chat_id
        reply_group_id = reply.media_group_id or self.cache.find_group_id(
            reply_chat_id, reply.message_id
        )
        if reply_group_id:
            album_segs = self.cache.get_segments(reply_chat_id, reply_group_id)
            reply_images = await self._filter_resolved_segments(album_segs or reply.message)
        else:
            reply_images = await self._filter_resolved_segments(reply.message)

        for seg in reply_images:
            yield ImageCandidate(segment=seg)

    async def read(self, candidate: ImageCandidate) -> bytes:
        if candidate.data is not None:
            return candidate.data
        if candidate.segment is None:
            raise ValueError("缺少图片资源")

        file_val = candidate.segment.data.get("file")
        if isinstance(file_val, bytes):
            if len(file_val) > MAX_SOURCE_BYTES or self._total_bytes + len(file_val) > self.MAX_TOTAL_BYTES:
                raise ValueError("图片下载超过大小限制")
            self._total_bytes += len(file_val)
            return file_val
        if isinstance(file_val, tuple) and len(file_val) == 2 and isinstance(file_val[1], bytes):
            raw = file_val[1]
            if len(raw) > MAX_SOURCE_BYTES or self._total_bytes + len(raw) > self.MAX_TOTAL_BYTES:
                raise ValueError("图片下载超过大小限制")
            self._total_bytes += len(raw)
            return raw
        if not isinstance(file_val, str) or not file_val.strip():
            raise ValueError("图片文件标识无效")

        remaining = self.MAX_TOTAL_BYTES - self._total_bytes
        if remaining <= 0:
            raise ValueError("图片下载超过大小限制")

        fid = file_val.strip()
        data, _ = await download_telegram_file(
            self.bot,
            fid,
            self.config,
            max_bytes=MAX_SOURCE_BYTES,
            remaining_budget=remaining,
            tg_file=self._resolved_files.pop(fid, None),
        )
        self._total_bytes += len(data)
        return data


async def _deliver_telegram_batches(
    batches: Sequence[TelegramMessage],
    send_fn: Callable[..., object],
    *,
    first_reply: Reply | None = None,
    media_group_cache: TelegramMediaGroupCache | None = None,
) -> DeliveryResult:
    """
    发送聚合后的 TelegramMessage 批次列表：
    - 首条批次可附加 Reply 引用参数
    - 单文件 photo/video/animation 若带有 has_spoiler=True，自动透传顶层 has_spoiler=True
    - 相册批次（多文件）在发生明确失败（ActionFailed 等，status == 'failure'）时自动回退为逐条发送
    - 网络超时/未知状态（status == 'unknown'）绝不盲目重发，避免重复刷屏
    """
    cache = media_group_cache or TELEGRAM_MEDIA_GROUP_CACHE
    total = DeliveryResult()
    reply_pending = first_reply

    for batch in batches:
        file_segs = [
            seg for seg in batch if isinstance(seg, File) and not isinstance(seg, UnCombinFile)
        ]
        is_album = len(file_segs) > 1
        item_count = len(file_segs) if is_album else 1

        outgoing = clone_telegram_message(batch)
        batch_reply = reply_pending
        reply_pending = None
        if batch_reply is not None:
            outgoing = TelegramMessage([clone_telegram_segment(batch_reply), *outgoing])

        batch_kwargs = _single_media_send_kwargs(outgoing)
        response_holder: list[object] = []

        async def _send_batch(
            msg: TelegramMessage = outgoing,
            kw: dict[str, bool] = batch_kwargs,
        ):
            resp = await send_fn(msg, **kw)
            response_holder.append(resp)
            return resp

        batch_result = await deliver(_send_batch, count=item_count)
        if batch_result.status == "success":
            if response_holder:
                cache.record_outgoing(response_holder[-1])
            total += batch_result
            continue

        if not is_album or batch_result.status != "failure":
            total += batch_result
            continue

        logger.warning(
            f"[Telegram] 相册整组发送失败，回退逐条发送: count={len(file_segs)}"
        )
        entities = [clone_telegram_segment(seg) for seg in batch if isinstance(seg, Entity)]
        for idx, file_seg in enumerate(file_segs):
            single_parts: list[TelegramMessageSegment] = []
            if idx == 0 and batch_reply is not None:
                single_parts.append(clone_telegram_segment(batch_reply))
            single_parts.append(clone_telegram_segment(file_seg))
            if idx == 0 and entities:
                single_parts.extend(entities)
            single_msg = TelegramMessage(single_parts)
            single_kwargs = _single_media_send_kwargs(single_msg)
            single_resp: list[object] = []

            async def _send_single(
                msg: TelegramMessage = single_msg,
                kw: dict[str, bool] = single_kwargs,
            ):
                resp = await send_fn(msg, **kw)
                single_resp.append(resp)
                return resp

            item_res = await deliver(_send_single, count=1)
            if item_res.status == "success" and single_resp:
                cache.record_outgoing(single_resp[-1])
            total += item_res

    return total


async def report_telegram_delivery(
    bot: TelegramBot,
    event: TelegramChatEvent,
    reports: DeliveryReports,
    *,
    confirm_success: bool = False,
) -> None:
    """在 Telegram 会话中回报投递异常或合并转发完成提示。"""
    notices = [result.notice(target) for target, result in reports.items()]
    notices = [notice for notice in notices if notice]
    if not notices and confirm_success:
        notices.append("已合并转发" if reports else "没有可转发的消息。")
    for notice in notices:
        await deliver(lambda notice=notice: bot.send(event, TelegramMessage([Entity.text(notice)])))


async def dispatch_telegram_units(
    bot: TelegramBot,
    event: TelegramChatEvent,
    units: Sequence[TelegramSendUnit],
    *,
    platform: str,
    resource_id: str = "",
    quote_reply: bool = True,
    report_result: bool = True,
    spoiler: bool = False,
    media_group_cache: TelegramMediaGroupCache | None = None,
) -> DeliveryResult:
    """
    将解析或翻译产物按相册规则聚合后投递至触发的 Telegram 会话：
    - 自动附带 Reply.reply(event.message_id, allow_sending_without_reply=True)
    - 通过 bot.send 自动保留 ForumTopicMessageEvent 的 message_thread_id
    """
    effective_units = apply_telegram_spoiler_to_units(units) if spoiler else units
    batches = batch_telegram_units(effective_units)
    if not batches:
        return DeliveryResult()

    first_reply = (
        Reply.reply(event.message_id, allow_sending_without_reply=True)
        if quote_reply
        else None
    )
    result = await _deliver_telegram_batches(
        batches,
        lambda msg, **kw: bot.send(event, msg, **kw),
        first_reply=first_reply,
        media_group_cache=media_group_cache,
    )
    if result.status != "success":
        safe_resource = resource_id.split("?", 1)[0][:64]
        logger.warning(
            f"[Telegram] 发送未完成: platform={platform}, resource={safe_resource}, "
            f"status={result.status}, sent={result.sent}, "
            f"failed={result.failed}, unknown={result.unknown}"
        )
    if report_result:
        await report_telegram_delivery(bot, event, {platform: result})
    return result


class TelegramRelayService:
    """Telegram 私聊来源转发服务（实时转发 + 合并转发...end 录制 + 媒体改哈希 + 多群唯一图片哈希）。"""

    _recording_messages: dict[tuple[str, int], list[TelegramMessage]] = {}

    def __init__(
        self,
        config: MediaParserConfig,
        *,
        media_group_cache: TelegramMediaGroupCache | None = None,
    ):
        self.config = config
        self.cache = media_group_cache or TELEGRAM_MEDIA_GROUP_CACHE
        self._file_seq = 0

    def _next_index(self) -> int:
        self._file_seq += 1
        return self._file_seq

    def should_relay(self, event: object) -> bool:
        if not self.config.media_parser_relay_enabled:
            return False
        if not isinstance(event, TelegramPrivateMessageEvent):
            return False
        source_user_ids = self.config.media_parser_telegram_relay_source_user_id
        if not source_user_ids:
            return False
        return int(event.from_.id) in {int(uid) for uid in source_user_ids}

    def _target_group_ids(self) -> list[int]:
        return sorted(
            int(gid)
            for gid in self.config.media_parser_telegram_relay_target_group_ids
            if int(gid) < 0
        )

    def _target_private_ids(self) -> list[int]:
        return sorted(
            int(uid)
            for uid in self.config.media_parser_telegram_relay_target_private_ids
            if int(uid) > 0
        )

    def has_targets(self) -> bool:
        return bool(self._target_group_ids() or self._target_private_ids())

    @staticmethod
    def _record_key(user_id: int) -> tuple[str, int]:
        return ("telegram", int(user_id))

    def start_recording(self, user_id: int) -> bool:
        key = self._record_key(user_id)
        if key in self._recording_messages:
            return False
        self._recording_messages[key] = []
        return True

    def is_recording(self, user_id: int) -> bool:
        return self._record_key(user_id) in self._recording_messages

    def append_recording_message(self, user_id: int, message: TelegramMessage) -> None:
        key = self._record_key(user_id)
        if key not in self._recording_messages:
            return
        self._recording_messages[key].append(clone_telegram_message(message))

    def finish_recording(self, user_id: int) -> list[TelegramMessage]:
        return self._recording_messages.pop(self._record_key(user_id), [])

    async def build_relay_message(
        self,
        bot: TelegramBot,
        message: TelegramMessage,
        *,
        apply_spoiler: bool | None = None,
    ) -> TelegramMessage:
        """构建待转发消息；开启 MEDIA_PARSER_MODIFY_HASH 时自动下载并修改媒体哈希。"""
        out = TelegramMessage()
        for segment in message:
            if segment.type == "reply":
                continue
            out.append(await self._rewrite_segment(bot, segment))
        use_spoiler = (
            self.config.media_parser_telegram_relay_spoiler
            if apply_spoiler is None
            else apply_spoiler
        )
        if use_spoiler:
            return apply_telegram_spoiler_to_message(out)
        return out

    async def _rewrite_segment(
        self, bot: TelegramBot, segment: TelegramMessageSegment
    ) -> TelegramMessageSegment:
        cloned = clone_telegram_segment(segment)
        preserve_spoiler = (
            isinstance(cloned, File)
            and not isinstance(cloned, UnCombinFile)
            and cloned.type in _SPOILER_MEDIA_TYPES
            and bool(cloned.data.get("has_spoiler"))
        )
        if isinstance(cloned, File) and (
            cloned.type not in _SPOILER_MEDIA_TYPES or isinstance(cloned, UnCombinFile)
        ):
            cloned.data.pop("has_spoiler", None)

        if not self.config.media_parser_modify_hash:
            return cloned

        if not isinstance(cloned, File) or cloned.type not in {
            "photo",
            "video",
            "animation",
            "voice",
            "audio",
            "document",
        }:
            return cloned

        raw_bytes: bytes | None = None
        remote_path = ""
        file_val = cloned.data.get("file")
        if isinstance(file_val, bytes):
            raw_bytes = file_val
        elif isinstance(file_val, tuple) and len(file_val) == 2 and isinstance(file_val[1], bytes):
            remote_path = str(file_val[0])
            raw_bytes = file_val[1]
        elif isinstance(file_val, str) and file_val.strip():
            try:
                raw_bytes, remote_path = await download_telegram_file(
                    bot,
                    file_val.strip(),
                    self.config,
                    max_bytes=None,
                )
            except Exception as exc:
                logger.warning(
                    f"[TelegramRelay] 获取媒体字节失败，保留原文件引用: "
                    f"type={cloned.type}, error={type(exc).__name__}"
                )
                return cloned

        if not raw_bytes:
            return cloned

        idx = self._next_index()
        has_spoiler = True if preserve_spoiler else None
        if cloned.type == "photo":
            modified = MediaProcessor.modify_hash_for_image(raw_bytes)
            ext = _detect_image_ext(modified, remote_path)
            payload = (f"relay_{idx}.{ext}", modified)
            if fits_telegram_photo(modified):
                return File.photo(payload, has_spoiler=has_spoiler)
            return File.document(payload)

        if cloned.type == "animation":
            if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
                modified = MediaProcessor.modify_hash_for_image(raw_bytes)
                ext = "gif"
            else:
                modified = MediaProcessor.modify_hash(raw_bytes)
                ext = _safe_ascii_ext(remote_path, "mp4")
            return File.animation((f"relay_{idx}.{ext}", modified), has_spoiler=has_spoiler)

        if cloned.type == "document":
            if _looks_like_image_bytes(raw_bytes):
                modified = MediaProcessor.modify_hash_for_image(raw_bytes)
                ext = _detect_image_ext(modified, remote_path)
            else:
                modified = MediaProcessor.modify_hash(raw_bytes)
                ext = _safe_ascii_ext(remote_path, "bin")
            return File.document((f"relay_{idx}.{ext}", modified))

        if cloned.type == "video":
            modified = MediaProcessor.modify_hash(raw_bytes)
            ext = _safe_ascii_ext(remote_path, "mp4")
            return File.video((f"relay_{idx}.{ext}", modified), has_spoiler=has_spoiler)

        default_exts = {"voice": "ogg", "audio": "mp3"}
        modified = MediaProcessor.modify_hash(raw_bytes)
        ext = _safe_ascii_ext(remote_path, default_exts.get(cloned.type, "bin"))
        return File(cloned.type, {"file": (f"relay_{idx}.{ext}", modified)})

    def _uniquify_message(self, message: TelegramMessage) -> TelegramMessage:
        """为每个目标群组生成独立随机哈希的图片副本（MEDIA_PARSER_RELAY_UNIQUE_IMAGE=true）。"""
        out = TelegramMessage()
        for segment in message:
            cloned = clone_telegram_segment(segment)
            if isinstance(cloned, File) and (
                cloned.type not in _SPOILER_MEDIA_TYPES or isinstance(cloned, UnCombinFile)
            ):
                cloned.data.pop("has_spoiler", None)
            if isinstance(cloned, File) and cloned.type in {"photo", "document"}:
                file_val = cloned.data.get("file")
                raw_name = ""
                raw_bytes: bytes | None = None
                if isinstance(file_val, tuple) and len(file_val) == 2 and isinstance(file_val[1], bytes):
                    raw_name, raw_bytes = str(file_val[0]), file_val[1]
                elif isinstance(file_val, bytes):
                    raw_bytes = file_val

                if raw_bytes and (cloned.type == "photo" or _looks_like_image_bytes(raw_bytes)):
                    modified = MediaProcessor.modify_hash_for_image(raw_bytes)
                    idx = self._next_index()
                    ext = _detect_image_ext(modified, raw_name)
                    name = raw_name if (raw_name and raw_name.isascii()) else f"relay_{idx}.{ext}"
                    if cloned.type == "photo" and not fits_telegram_photo(modified):
                        out.append(File.document((name, modified)))
                    else:
                        cloned.data["file"] = (name, modified)
                        out.append(cloned)
                    continue
            out.append(cloned)
        return out

    async def _send_batches_to_chat(
        self,
        bot: TelegramBot,
        chat_id: int,
        batches: Sequence[TelegramMessage],
        *,
        uniquify_images: bool,
    ) -> DeliveryResult:
        prepared = [
            self._uniquify_message(batch) if uniquify_images else clone_telegram_message(batch)
            for batch in batches
        ]
        return await _deliver_telegram_batches(
            prepared,
            lambda msg, **kw: bot.send_to(chat_id, msg, **kw),
            first_reply=None,
            media_group_cache=self.cache,
        )

    @staticmethod
    def _log_result(target: str, result: DeliveryResult) -> None:
        if result.status != "success":
            logger.warning(
                f"[TelegramRelay] 转发未完成: {target}, status={result.status}, "
                f"sent={result.sent}, failed={result.failed}, unknown={result.unknown}"
            )

    async def _broadcast_batches(
        self,
        bot: TelegramBot,
        batches: Sequence[TelegramMessage],
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        if not batches:
            return {}
        reports: DeliveryReports = {}
        uniquify_for_group = bool(
            self.config.media_parser_modify_hash and self.config.media_parser_relay_unique_image
        )
        for group_id in self._target_group_ids():
            result = await self._send_batches_to_chat(
                bot,
                group_id,
                batches,
                uniquify_images=uniquify_for_group,
            )
            reports[f"{report_prefix}群 {group_id}"] = result
            self._log_result(f"group_id={group_id}", result)
            await asyncio.sleep(1)

        for user_id in self._target_private_ids():
            result = await self._send_batches_to_chat(
                bot,
                user_id,
                batches,
                uniquify_images=False,
            )
            reports[f"{report_prefix}私聊 {user_id}"] = result
            self._log_result(f"user_id={user_id}", result)
        return reports

    async def forward_batches(
        self,
        bot: TelegramBot,
        batches: Sequence[TelegramMessage],
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        if not batches:
            return {}
        effective_batches = [
            apply_telegram_spoiler_to_message(batch)
            if self.config.media_parser_telegram_relay_spoiler
            else clone_telegram_message(batch)
            for batch in batches
        ]
        return await self._broadcast_batches(
            bot, effective_batches, report_prefix=report_prefix
        )

    async def forward_message(
        self,
        bot: TelegramBot,
        message: TelegramMessage,
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        if not message:
            return {}
        outgoing = (
            apply_telegram_spoiler_to_message(message)
            if self.config.media_parser_telegram_relay_spoiler
            else message
        )
        return await self._broadcast_batches(bot, [outgoing], report_prefix=report_prefix)

    async def forward_recording(
        self,
        bot: TelegramBot,
        messages: Sequence[TelegramMessage],
        *,
        already_built: bool = False,
        report_prefix: str = "",
    ) -> DeliveryReports:
        if already_built:
            relay_messages = [
                apply_telegram_spoiler_to_message(msg)
                if self.config.media_parser_telegram_relay_spoiler
                else clone_telegram_message(msg)
                for msg in messages
            ]
        else:
            relay_messages = [await self.build_relay_message(bot, msg) for msg in messages]
        relay_messages = [msg for msg in relay_messages if len(msg) > 0]
        if not relay_messages:
            return {}
        return await self._broadcast_batches(
            bot, relay_messages, report_prefix=report_prefix
        )

    async def forward_units(
        self,
        bot: TelegramBot,
        units: Sequence[TelegramSendUnit],
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        effective_units = (
            apply_telegram_spoiler_to_units(units)
            if self.config.media_parser_telegram_relay_spoiler
            else units
        )
        batches = batch_telegram_units(effective_units)
        if not batches:
            return {}
        return await self._broadcast_batches(bot, batches, report_prefix=report_prefix)

    async def forward_segments(
        self,
        bot: TelegramBot,
        segments: Sequence[TelegramSendUnit],
        *,
        report_prefix: str = "",
    ) -> DeliveryReports:
        return await self.forward_units(bot, segments, report_prefix=report_prefix)


async def _extract_onebot_segment_bytes(
    bot: OneBotBot | object,
    segment: OneBotMessageSegment,
    config: MediaParserConfig,
) -> tuple[bytes | None, bool]:
    """从 OneBot 媒体消息段提取原始字节，返回 (bytes | None, was_inline_bytes)。"""

    async def _download_url(url: str) -> bytes | None:
        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
        ) as client:
            resp = await client.get(url)
            if resp.status_code == 200 and resp.content:
                return resp.content
        return None

    return await resolve_onebot_media_bytes(bot, segment, download_fn=_download_url)


async def convert_onebot_message_for_telegram_relay(
    onebot_bot: OneBotBot | object,
    message: OneBotMessage,
    config: MediaParserConfig,
    *,
    already_rewritten: bool = False,
    start_index: int = 0,
) -> list[TelegramMessage]:
    """
    将 OneBot 消息转换为待投递的 TelegramMessage 批次列表：
    - 提取 text 与 at（@qq / @全体成员）拼合为纯文本
    - 提取 image / video / record 字节（若已被 build_relay_message 改写为 base64:// 则直接解码复用）
    - 单媒体 + <=1024 字文本合并为带 caption 的单条消息；2..10 图/视频合并为相册并将 caption 挂在首项
    """
    text_parts: list[str] = []
    media_units: list[TelegramMessageSegment] = []
    idx = start_index

    for segment in message:
        if segment.type == "text":
            txt = segment.data.get("text", "")
            if txt:
                text_parts.append(str(txt))
        elif segment.type == "at":
            qq = segment.data.get("qq", "")
            if qq:
                text_parts.append("@全体成员" if str(qq) == "all" else f"@{qq}")
        elif segment.type in {"image", "video", "record"}:
            raw_bytes, was_inline = await _extract_onebot_segment_bytes(
                onebot_bot, segment, config
            )
            if not raw_bytes:
                continue
            need_modify_hash = config.media_parser_modify_hash and not (
                already_rewritten and was_inline
            )
            idx += 1
            if segment.type == "image":
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash_for_image(raw_bytes)
                if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
                    media_units.append(File.animation((f"relay_ob_{idx}.gif", raw_bytes)))
                else:
                    media_units.append(build_telegram_image_segment(raw_bytes, index=idx))
            elif segment.type == "video":
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash(raw_bytes)
                media_units.append(File.video((f"relay_ob_{idx}.mp4", raw_bytes)))
            elif segment.type == "record":
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash(raw_bytes)
                media_units.append(File.voice((f"relay_ob_{idx}.ogg", raw_bytes)))

    full_text = "".join(text_parts).strip()
    if not media_units:
        if not full_text:
            return []
        return [TelegramMessage([Entity.text(chunk)]) for chunk in chunk_text(full_text)]

    media_batches = batch_telegram_units(media_units)
    if not full_text:
        return media_batches

    if len(full_text) <= TELEGRAM_CAPTION_MAX_LENGTH and media_batches:
        first = media_batches[0]
        media_batches[0] = TelegramMessage([*first, Entity.text(full_text)])
        return media_batches

    text_batches = [TelegramMessage([Entity.text(chunk)]) for chunk in chunk_text(full_text)]
    return [*text_batches, *media_batches]


async def convert_telegram_message_for_onebot_relay(
    tg_bot: TelegramBot,
    message: TelegramMessage,
    config: MediaParserConfig,
    *,
    already_rewritten: bool = False,
) -> list[OneBotMessage]:
    """
    将 Telegram 消息转换为待投递的 OneBot Message 列表：
    - 提取 Entity 文本（若含隐藏 URL 的 text_link 则保留 `text (url)`）
    - 提取 photo / animation / video / voice / audio / document 字节（若已被改写为内联字节则直接复用）
    - 文本与图片合并进同一条 OneBot Message；视频与语音独立成条发送
    """
    text_parts: list[str] = []
    image_segments: list[OneBotMessageSegment] = []
    standalone_media: list[OneBotMessage] = []

    for segment in message:
        if segment.type == "reply":
            continue
        if isinstance(segment, Entity):
            txt = str(segment.data.get("text", ""))
            if segment.type == "text_link":
                raw_url = segment.data.get("url")
                url = raw_url.strip() if isinstance(raw_url, str) else ""
                if url and url not in txt:
                    txt = f"{txt} ({url})" if txt else url
            if txt:
                text_parts.append(txt)
            continue

        if not isinstance(segment, File) or segment.type not in {
            "photo",
            "animation",
            "video",
            "voice",
            "audio",
            "document",
        }:
            continue

        raw_bytes: bytes | None = None
        was_inline = False
        file_val = segment.data.get("file")
        if isinstance(file_val, bytes):
            raw_bytes = file_val
            was_inline = True
        elif isinstance(file_val, tuple) and len(file_val) == 2 and isinstance(file_val[1], bytes):
            raw_bytes = file_val[1]
            was_inline = True
        elif isinstance(file_val, str) and file_val.strip():
            try:
                raw_bytes, _ = await download_telegram_file(
                    tg_bot,
                    file_val.strip(),
                    config,
                    max_bytes=None,
                )
            except Exception as exc:
                logger.warning(
                    f"[CrossRelay] 下载 Telegram 媒体转 OneBot 失败: "
                    f"type={segment.type}, error={type(exc).__name__}"
                )
                continue

        if not raw_bytes:
            continue

        need_modify_hash = config.media_parser_modify_hash and not (
            already_rewritten and was_inline
        )

        if segment.type == "photo":
            if need_modify_hash:
                raw_bytes = MediaProcessor.modify_hash_for_image(raw_bytes)
            image_segments.append(OneBotMessageSegment.image(raw_bytes))
        elif segment.type == "animation":
            if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash_for_image(raw_bytes)
                image_segments.append(OneBotMessageSegment.image(raw_bytes))
            else:
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash(raw_bytes)
                b64 = base64.b64encode(raw_bytes).decode()
                standalone_media.append(
                    OneBotMessage(OneBotMessageSegment.video(f"base64://{b64}"))
                )
        elif segment.type == "document":
            if _looks_like_image_bytes(raw_bytes):
                if need_modify_hash:
                    raw_bytes = MediaProcessor.modify_hash_for_image(raw_bytes)
                image_segments.append(OneBotMessageSegment.image(raw_bytes))
        elif segment.type == "video":
            if need_modify_hash:
                raw_bytes = MediaProcessor.modify_hash(raw_bytes)
            b64 = base64.b64encode(raw_bytes).decode()
            standalone_media.append(OneBotMessage(OneBotMessageSegment.video(f"base64://{b64}")))
        elif segment.type in {"voice", "audio"}:
            if need_modify_hash:
                raw_bytes = MediaProcessor.modify_hash(raw_bytes)
            b64 = base64.b64encode(raw_bytes).decode()
            standalone_media.append(OneBotMessage(OneBotMessageSegment.record(f"base64://{b64}")))

    out: list[OneBotMessage] = []
    full_text = "".join(text_parts).strip()
    if full_text or image_segments:
        combined = OneBotMessage()
        if full_text:
            combined.append(OneBotMessageSegment.text(full_text))
        for img_seg in image_segments:
            combined.append(img_seg)
        out.append(combined)
    out.extend(standalone_media)
    return out
