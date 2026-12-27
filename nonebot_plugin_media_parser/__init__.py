"""
Nonebot 媒体解析插件

自动解析 Twitter/Pixiv/E-hentai/NGA/JM/Magnet/小红书/小黑盒/GitHub 链接，生成预览卡片并发送媒体文件
"""

import asyncio
import base64
import re
from dataclasses import dataclass, field

import httpx
import nonebot
from nonebot import get_driver, logger, on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.telegram import Bot as TelegramBot
from nonebot.adapters.telegram import Message as TelegramMessage
from nonebot.adapters.telegram.event import (
    ForumTopicMessageEvent as TelegramForumTopicMessageEvent,
)
from nonebot.adapters.telegram.event import (
    GroupMessageEvent as TelegramGroupMessageEvent,
)
from nonebot.adapters.telegram.event import (
    PrivateMessageEvent as TelegramPrivateMessageEvent,
)
from nonebot.adapters.telegram.message import Entity as TelegramEntity
from nonebot.plugin import PluginMetadata

from . import core
from .config import MediaParserConfig, get_config
from .core.card_generator import CardGenerator
from .core.delivery import DeliveryReports, DeliveryResult, deliver, merge_reports
from .core.image_translator import ImageTranslationSession, chunk_text, text_segments
from .core.link_router import LinkRouter
from .core.media_processor import MediaProcessor
from .core.message_intent import MessageIntent
from .core.onebot_payload import (
    aguard_onebot_segment,
    estimate_forward_node_json_bytes,
    forward_node_wrapper_overhead,
    max_ws_payload_bytes,
    pack_forward_batches,
)
from .core.permission import PermissionChecker
from .core.rate_limit import format_template, get_limiter, humanize_seconds
from .core.relay import RelayService
from .core.telegram import (
    TELEGRAM_CAPTION_MAX_LENGTH,
    TELEGRAM_MEDIA_GROUP_CACHE,
    TelegramChatEvent,
    TelegramImageReader,
    TelegramRelayService,
    TelegramSendUnit,
    apply_telegram_spoiler_to_units,
    build_telegram_image_segment,
    convert_onebot_message_for_telegram_relay,
    convert_telegram_message_for_onebot_relay,
    dispatch_telegram_units,
    extract_telegram_text,
    is_telegram_event,
    process_telegram_media_file,
    report_telegram_delivery,
    telegram_group_id,
    telegram_nickname,
    telegram_user_id,
)
from .core.translator import Translator
from .models.media import MediaFile
from .parsers.base import ContentRatingDisabledError, ParserUpstreamError
from .utils.images import compose_horizontal, make_card_preview_data_uri

__plugin_meta__ = PluginMetadata(
    name="媒体解析器",
    description="自动解析 Twitter/Pixiv/E-hentai/NGA/JM/Magnet/小红书/小黑盒/GitHub 链接，生成预览卡片并发送媒体文件",
    usage="直接发送支持的链接即可自动解析",
    type="application",
    homepage="https://github.com/WenHe233/nonebot-plugin-mediaparser",
    config=MediaParserConfig,
    supported_adapters={"~onebot.v11", "~telegram"},
)


# 消息匹配器（优先级较低，不阻断其他插件）
media_parser = on_message(priority=50, block=False)


@get_driver().on_startup
async def _init_rate_limiter() -> None:
    """启动时初始化速率限制器（建表 + 清理旧数据）"""
    await get_limiter(get_config()).setup()


def get_bots() -> dict[str, object]:
    """安全获取当前已连接的全部 Bot 实例（兼容单元测试未挂载 Bot 场景）。"""
    try:
        return dict(nonebot.get_bots())
    except Exception:
        return {}


def _get_connected_telegram_bots() -> list[TelegramBot]:
    return [b for b in get_bots().values() if isinstance(b, TelegramBot)]


def _get_connected_onebot_bots() -> list[Bot]:
    return [b for b in get_bots().values() if isinstance(b, Bot)]


async def filter_and_count_matches(
    text: str,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    config: MediaParserConfig,
    apply_rate_limit: bool,
    *,
    adapter: str = "onebot",
) -> tuple[list[tuple[str, str, object]], list[str]]:
    """
    匹配链接 → 筛选已启用平台 → 去重 → 单条上限 → 用户配额。

    返回 (allowed_matches, notice_texts)。
    apply_rate_limit=False 时跳过上限/配额/豁免检查，但仍做去重。
    """
    matches = LinkRouter.match(text)
    if not matches:
        return [], []

    # 1. 筛选平台后去重 (platform, resource_id)
    permissions = PermissionChecker(config)
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str, object]] = []
    for platform, resource_id, parser in matches:
        if not permissions.check_platform(platform):
            continue
        key = (platform, resource_id)
        if key in seen:
            continue
        seen.add(key)
        deduped.append((platform, resource_id, parser))

    notices: list[str] = []

    if not deduped:
        return [], notices

    if not apply_rate_limit or not config.media_parser_rate_limit_enabled:
        return deduped, notices

    limiter = get_limiter(config)
    exempt = (
        limiter.is_exempt(user_id, group_id, "telegram")
        if adapter == "telegram"
        else limiter.is_exempt(user_id, group_id)
    )
    if exempt:
        return deduped, notices

    # 2. 单条消息链接数上限
    cap = config.media_parser_rate_limit_per_message
    if cap > 0 and len(deduped) > cap:
        dropped = len(deduped) - cap
        deduped = deduped[:cap]
        notices.append(
            format_template(
                config.media_parser_rate_limit_per_message_msg,
                user=user_nickname,
                user_id=user_id,
                limit=cap,
                dropped=dropped,
            )
        )

    # 3. 用户配额（滑动窗口，按链接计数）
    result = await limiter.check_and_count(user_id, len(deduped))
    if result.allowed < len(deduped):
        dropped_by_quota = len(deduped) - result.allowed
        if result.hit == "hourly":
            tpl = config.media_parser_rate_limit_hourly_msg
            limit = config.media_parser_rate_limit_hourly
            used = result.used_hourly
        else:
            tpl = config.media_parser_rate_limit_daily_msg
            limit = config.media_parser_rate_limit_daily
            used = result.used_daily
        notices.append(
            format_template(
                tpl,
                user=user_nickname,
                user_id=user_id,
                limit=limit,
                used=used,
                reset_in=humanize_seconds(result.reset_in_seconds),
                dropped=dropped_by_quota,
            )
        )
        deduped = deduped[: result.allowed]

    return deduped, notices


def _event_nickname(event: GroupMessageEvent | PrivateMessageEvent) -> str:
    sender = getattr(event, "sender", None)
    nickname = getattr(sender, "nickname", None) if sender else None
    return nickname or str(event.user_id)


def _safe_resource_id(platform: str, resource_id: str) -> str:
    if platform == "magnet":
        match = re.search(r"btih:([a-zA-Z0-9]+)", resource_id, re.IGNORECASE)
        return f"btih:{match.group(1)[:12]}" if match else "magnet"
    if platform == "ehentai":
        return resource_id.split("/", 1)[0][:32]
    if platform == "xiaohongshu":
        return resource_id.split("?", 1)[0][:64]
    return resource_id[:64]


def _failure_reason(exc: Exception | None) -> str:
    if exc is None:
        return "没有可发送内容"
    if isinstance(exc, ContentRatingDisabledError):
        return f"{exc.rating_label} 未启用"
    if isinstance(exc, ParserUpstreamError):
        return exc.user_reason
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
        return "请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            return "访问被拒绝"
        if status == 429:
            return "请求过于频繁"
        return f"上游返回 {status}"
    if isinstance(exc, (ValueError, KeyError)):
        return "响应无效"
    return "内部错误"


def _format_failure_notice(failures: list[tuple[str, str]]) -> str:
    labels = {
        "twitter": "Twitter",
        "pixiv": "Pixiv",
        "ehentai": "E-Hentai",
        "nga": "NGA",
        "jm": "JM",
        "magnet": "Magnet",
        "xiaohongshu": "小红书",
        "xiaoheihe": "小黑盒",
        "github": "GitHub",
    }
    unique: list[str] = []
    seen: set[tuple[str, str]] = set()
    for platform, reason in failures:
        key = (platform, reason)
        if key in seen:
            continue
        seen.add(key)
        unique.append(f"{labels.get(platform, platform)}（{reason}）")
    return f"解析失败：{'、'.join(unique)}"


async def process_media_file(file: MediaFile, config: MediaParserConfig) -> MessageSegment | None:
    """
    处理单个媒体文件，返回 OneBot MessageSegment

    参数:
        file: 媒体文件
        config: 配置

    返回:
        MessageSegment 或 None
    """
    if file.media_type == "image":
        data = file.data
        if config.media_parser_modify_hash:
            data = MediaProcessor.modify_hash_for_image(data)
        return MessageSegment.image(data)
    elif file.media_type == "gif":
        data = file.data
        if config.media_parser_modify_hash:
            data = MediaProcessor.modify_hash_for_image(data)
        return MessageSegment.image(data)
    elif file.media_type in ("twitter_gif", "pixiv_ugoira"):
        if config.media_parser_convert_to_gif:
            try:
                from .utils.video import mp4_to_gif

                gif_data = await mp4_to_gif(
                    file.data,
                    timeout=config.media_parser_timeout,
                )
                if config.media_parser_modify_hash:
                    gif_data = MediaProcessor.modify_hash_for_image(gif_data)
                return MessageSegment.image(gif_data)
            except Exception:
                logger.exception(
                    f"[MediaParser] 动图转换失败，回退视频: "
                    f"media_type={file.media_type}, filename={file.filename}"
                )
        video_data = file.data
        if config.media_parser_modify_hash:
            video_data = MediaProcessor.modify_hash(video_data)
        video_b64 = base64.b64encode(video_data).decode()
        return MessageSegment.video(f"base64://{video_b64}")
    elif file.media_type == "video":
        video_data = file.data
        if config.media_parser_modify_hash:
            video_data = MediaProcessor.modify_hash(video_data)
        video_b64 = base64.b64encode(video_data).decode()
        return MessageSegment.video(f"base64://{video_b64}")

    return None


async def send_as_forward(
    bot: Bot,
    event: GroupMessageEvent,
    messages: list[MessageSegment],
    nickname: str = "媒体解析器",
    timeout: int = 120,
    retry_times: int = 0,
    *,
    max_ws_payload_bytes: int = 0,
    modify_hash: bool = True,
    limit_mb: int | None = None,
) -> DeliveryResult:
    """将多条消息合并转发发送（OneBot V11），按单帧负载预算自动分批。"""
    if not messages:
        return DeliveryResult()

    bot_id = str(int(bot.self_id))
    wrapper_overhead = forward_node_wrapper_overhead(nickname, uin=bot_id)
    guarded_messages = [
        await aguard_onebot_segment(
            msg,
            max_ws_payload_bytes,
            modify_hash=modify_hash,
            limit_mb=limit_mb,
            wrapper_overhead=wrapper_overhead,
        )
        for msg in messages
    ]

    batches = pack_forward_batches(
        guarded_messages,
        lambda seg: estimate_forward_node_json_bytes(Message(seg), nickname, uin=bot_id),
        max_ws_payload_bytes,
    )
    if len(batches) > 1:
        logger.info(
            f"[MediaParser] 合并转发负载超出单帧预算，已自动拆分为 {len(batches)} 批发送: "
            f"group_id={event.group_id}, total_nodes={len(guarded_messages)}"
        )

    total_result = DeliveryResult()
    for batch_idx, batch in enumerate(batches):
        forward_nodes = [
            {
                "type": "node",
                "data": {
                    "name": nickname,
                    "uin": bot_id,
                    "content": Message(msg),
                },
            }
            for msg in batch
        ]
        batch_result = await deliver(
            lambda nodes=forward_nodes: bot.call_api(
                "send_group_forward_msg", group_id=event.group_id, messages=nodes
            ),
            count=len(batch),
            timeout=timeout,
            retry_times=retry_times,
        )
        total_result += batch_result
        if batch_idx < len(batches) - 1:
            await asyncio.sleep(0.5)

    return total_result


async def report_delivery(
    bot: Bot,
    event: GroupMessageEvent | PrivateMessageEvent,
    reports: DeliveryReports,
    *,
    confirm_success: bool = False,
) -> None:
    notices = [result.notice(target) for target, result in reports.items()]
    notices = [notice for notice in notices if notice]
    if not notices and confirm_success:
        notices.append("已合并转发" if reports else "没有可转发的消息。")
    for notice in notices:
        await deliver(lambda notice=notice: bot.send(event, MessageSegment.text(notice)))


async def _check_image_translation_rate_limit(
    config: MediaParserConfig,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    *,
    adapter: str = "onebot",
) -> str | None:
    """检查图片翻译触发配额；若被限速则返回格式化提示文本，放行返回 None。"""
    if not apply_rate_limit or not config.media_parser_rate_limit_enabled:
        return None
    limiter = get_limiter(config)
    exempt = (
        limiter.is_exempt(user_id, group_id, "telegram")
        if adapter == "telegram"
        else limiter.is_exempt(user_id, group_id)
    )
    if exempt:
        return None
    result = await limiter.check_and_count(user_id, 1)
    if result.allowed:
        return None
    hourly = result.hit == "hourly"
    template = (
        config.media_parser_rate_limit_hourly_msg
        if hourly
        else config.media_parser_rate_limit_daily_msg
    )
    return format_template(
        template,
        user=user_nickname,
        user_id=user_id,
        limit=(
            config.media_parser_rate_limit_hourly
            if hourly
            else config.media_parser_rate_limit_daily
        ),
        used=result.used_hourly if hourly else result.used_daily,
        reset_in=humanize_seconds(result.reset_in_seconds),
        dropped=1,
    )


async def build_image_translation_messages(
    bot: Bot,
    message: Message,
    config: MediaParserConfig,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    reply_message: Message | None = None,
) -> list[MessageSegment]:
    session = ImageTranslationSession(config)
    if session.unavailable_reason:
        return session.unavailable_messages()
    notice = await _check_image_translation_rate_limit(
        config=config,
        user_id=user_id,
        group_id=group_id,
        user_nickname=user_nickname,
        apply_rate_limit=apply_rate_limit,
    )
    if notice is not None:
        # 限速模板原本支持 CQ @，沿用该行为。
        return list(Message(notice))
    return await session.translate_message(bot, message, reply_message)


async def build_telegram_image_translation_units(
    bot: TelegramBot,
    event: TelegramChatEvent,
    config: MediaParserConfig,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    *,
    spoiler: bool = False,
) -> list[TelegramSendUnit]:
    """构建 Telegram 图片/回复/相册翻译的待发送文本单元（限速/未启用提示保持明文，翻译输出可加遮罩）。"""
    session = ImageTranslationSession(config)
    if session.unavailable_reason:
        return [TelegramEntity.text(t) for t in session.unavailable_texts()]

    notice = await _check_image_translation_rate_limit(
        config=config,
        user_id=user_id,
        group_id=group_id,
        user_nickname=user_nickname,
        apply_rate_limit=apply_rate_limit,
        adapter="telegram",
    )
    if notice is not None:
        return [TelegramEntity.text(chunk) for chunk in chunk_text(notice)]

    if event.media_group_id and core.telegram.MEDIA_GROUP_AGGREGATE_DELAY > 0:
        await asyncio.sleep(core.telegram.MEDIA_GROUP_AGGREGATE_DELAY)

    reader = TelegramImageReader(bot, config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE)
    candidates = reader.candidates(event)
    try:
        texts = await session.translate_candidates_as_texts(
            candidates,
            reader,
            empty_notice="未找到可翻译的图片，请附图或回复图片、相册。",
        )
    finally:
        await candidates.aclose()
    units: list[TelegramSendUnit] = [TelegramEntity.text(t) for t in texts]
    return apply_telegram_spoiler_to_units(units) if spoiler else units


@dataclass
class _ParsedBundle:
    platform: str = ""
    resource_id: str = ""
    card_image: bytes | None = None
    title_text: str | None = None
    media_files: list[MediaFile] = field(default_factory=list)
    stitched_image: bytes | None = None
    feature_notices: list[str] = field(default_factory=list)
    image_translation_texts: list[str] = field(default_factory=list)


_ParsedMatchPayload = _ParsedBundle


async def _resolve_pixiv_card_preview(
    parser: object,
    media_info,
    media_files: list[MediaFile],
) -> str | None:
    """为 Pixiv 卡片生成内联预览 data: URI，避免 Playwright 在无代理状态下直连远程图床阻塞。"""
    thumbnail = media_info.thumbnail
    if isinstance(thumbnail, str) and thumbnail.startswith("data:"):
        return thumbnail

    for file in media_files:
        if file.media_type in ("image", "gif") and file.data:
            data_uri = await asyncio.to_thread(
                make_card_preview_data_uri, file.data, max_side=640
            )
            if data_uri:
                return data_uri
            break

    fetch_thumb = getattr(parser, "fetch_thumbnail_data_uri", None)
    if callable(fetch_thumb):
        if not thumbnail:
            return None
        try:
            return await fetch_thumb(thumbnail, referer=media_info.url)
        except Exception as exc:
            logger.warning(
                f"[MediaParser] Pixiv 卡片缩略图预取失败，跳过预览图: error={type(exc).__name__}"
            )
            return None

    return thumbnail


async def _parse_match_payload(
    platform: str,
    resource_id: str,
    parser,
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    need_translate: bool,
    *,
    need_image_translation: bool = False,
    stitch_images: bool = False,
    image_session: ImageTranslationSession | None = None,
) -> _ParsedBundle | None:
    if not permission_checker.check_platform(platform):
        logger.debug(
            f"[MediaParser] 平台未启用，跳过: platform={platform}, "
            f"resource={_safe_resource_id(platform, resource_id)}"
        )
        return None

    media_info = await parser.parse(resource_id)

    should_translate = False
    if (
        need_translate
        and config.media_parser_translate_enabled
        and config.media_parser_translate_api_key
        and permission_checker.check_translate_platform(platform)
    ):
        should_translate = True
    elif (
        config.media_parser_auto_translate_enabled
        and config.media_parser_translate_api_key
        and permission_checker.check_auto_translate_platform(platform)
        and Translator.should_auto_translate(
            media_info, config.media_parser_auto_translate_min_chars
        )
    ):
        should_translate = True
        logger.debug(f"[MediaParser] 自动翻译触发 ({platform})")

    if should_translate:
        try:
            translator = Translator(config)
            media_info = await translator.translate_media_info(media_info)
        except Exception:
            logger.exception(
                f"[MediaParser] 翻译失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=translate"
            )

    feature_notices: list[str] = []
    if need_image_translation and image_session is None:
        image_session = ImageTranslationSession(config)
    translate_images = bool(
        need_image_translation and image_session and not image_session.unavailable_reason
    )
    stitch_twitter = stitch_images and platform == "twitter"
    media_files: list[MediaFile] = []
    if config.media_parser_send_media or translate_images or stitch_twitter:
        try:
            media_files = await parser.download_media(media_info)
        except Exception:
            logger.exception(
                f"[MediaParser] 媒体下载失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=media"
            )

    stitched_image: bytes | None = None
    if stitch_twitter:
        expected = media_info.media_urls
        if len(expected) < 2 or any(media.get("type") != "image" for media in expected):
            feature_notices.append("横向拼图需要本条推文包含至少两张静态图片，且没有视频或动图。")
        elif len(media_files) != len(expected):
            feature_notices.append("部分原图下载失败，本次未生成横向拼图。")
        else:
            try:
                stitched_image = await asyncio.to_thread(
                    compose_horizontal, [file.data for file in media_files]
                )
            except Exception as exc:
                logger.warning(f"[MediaParser] 拼图失败: error={type(exc).__name__}")
                feature_notices.append("横向拼图失败，已保留正常解析结果。")

    card_image: bytes | None = None
    if config.media_parser_send_card:
        try:
            preview_image_url = media_info.thumbnail
            if platform == "pixiv":
                preview_image_url = await _resolve_pixiv_card_preview(
                    parser, media_info, media_files
                )
            card_options = {"twitter_stitched_image": stitched_image} if stitched_image else {}
            card_image = await card_generator.generate(
                media_info, preview_image_url=preview_image_url, **card_options
            )
        except Exception:
            logger.exception(
                f"[MediaParser] 卡片生成失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=card"
            )

    title_text: str | None = None
    if platform in ("ehentai", "jm") and media_info.title:
        title_text = media_info.title_jpn or media_info.title

    files_to_send: list[MediaFile] = []
    if config.media_parser_send_media:
        files_to_send = list(media_files)
        if stitched_image:
            files_to_send.append(
                MediaFile(
                    filename=f"{resource_id}_horizontal.png",
                    data=stitched_image,
                    media_type="image",
                )
            )

    image_translation_texts: list[str] = []
    if need_image_translation and image_session is not None:
        image_translation_texts = await image_session.translate_files_as_texts(media_files)

    return _ParsedBundle(
        platform=platform,
        resource_id=resource_id,
        card_image=card_image,
        title_text=title_text,
        media_files=files_to_send,
        stitched_image=stitched_image,
        feature_notices=feature_notices,
        image_translation_texts=image_translation_texts,
    )


async def _materialize_telegram_units(
    bundle: _ParsedBundle,
    config: MediaParserConfig,
    *,
    start_index: int = 0,
    spoiler: bool = False,
) -> list[TelegramSendUnit]:
    units: list[TelegramSendUnit] = []
    idx = start_index
    title_consumed = False

    if bundle.card_image is not None:
        card_seg = build_telegram_image_segment(bundle.card_image, index=idx, spoiler=spoiler)
        idx += 1
        if bundle.title_text and len(bundle.title_text) <= TELEGRAM_CAPTION_MAX_LENGTH:
            units.append(TelegramMessage([card_seg, TelegramEntity.text(bundle.title_text)]))
            title_consumed = True
        else:
            units.append(TelegramMessage([card_seg]))

    if bundle.title_text and not title_consumed:
        for chunk in chunk_text(bundle.title_text):
            units.append(TelegramEntity.text(chunk))

    for file in bundle.media_files:
        idx += 1
        try:
            seg = await process_telegram_media_file(file, config, index=idx, spoiler=spoiler)
            if seg is not None:
                units.append(seg)
        except Exception:
            logger.exception(
                f"[Telegram] 媒体处理失败: platform={bundle.platform}, "
                f"resource={_safe_resource_id(bundle.platform, bundle.resource_id)}, stage=media"
            )

    for notice in bundle.feature_notices:
        for chunk in chunk_text(notice):
            units.append(TelegramEntity.text(chunk))

    for text in bundle.image_translation_texts:
        units.append(TelegramEntity.text(text))

    if not units:
        logger.warning(
            f"[Telegram] 无可发送消息: platform={bundle.platform}, "
            f"resource={_safe_resource_id(bundle.platform, bundle.resource_id)}"
        )
        return []

    return apply_telegram_spoiler_to_units(units) if spoiler else units


async def _materialize_onebot_segments(
    bundle: _ParsedBundle,
    config: MediaParserConfig,
) -> list[MessageSegment]:
    messages_to_send: list[MessageSegment] = []
    if bundle.card_image is not None:
        messages_to_send.append(MessageSegment.image(bundle.card_image))

    if bundle.title_text:
        messages_to_send.append(MessageSegment.text(bundle.title_text))

    for file in bundle.media_files:
        try:
            msg_segment = await process_media_file(file, config)
            if msg_segment:
                messages_to_send.append(msg_segment)
        except Exception:
            logger.exception(
                f"[MediaParser] 媒体处理失败: platform={bundle.platform}, "
                f"resource={_safe_resource_id(bundle.platform, bundle.resource_id)}, stage=media"
            )

    for notice in bundle.feature_notices:
        messages_to_send.extend(text_segments(notice))
    for text in bundle.image_translation_texts:
        messages_to_send.append(MessageSegment.text(text))

    if not messages_to_send:
        logger.warning(
            f"[MediaParser] 无可发送消息: platform={bundle.platform}, "
            f"resource={_safe_resource_id(bundle.platform, bundle.resource_id)}"
        )

    return messages_to_send


async def build_telegram_units_for_match(
    platform: str,
    resource_id: str,
    parser,
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    need_translate: bool,
    *,
    need_image_translation: bool = False,
    stitch_images: bool = False,
    image_session: ImageTranslationSession | None = None,
    start_index: int = 0,
    spoiler: bool = False,
) -> list[TelegramSendUnit]:
    """为单个匹配链接构建 Telegram 发送单元（卡片优先独立，后续媒体可合并相册）。"""
    payload = await _parse_match_payload(
        platform=platform,
        resource_id=resource_id,
        parser=parser,
        config=config,
        permission_checker=permission_checker,
        card_generator=card_generator,
        need_translate=need_translate,
        need_image_translation=need_image_translation,
        stitch_images=stitch_images,
        image_session=image_session,
    )
    if payload is None:
        return []
    return await _materialize_telegram_units(
        payload,
        config,
        start_index=start_index,
        spoiler=spoiler,
    )


async def collect_telegram_parsed_units_from_messages(
    messages: list[TelegramMessage],
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    bot: TelegramBot | None = None,
    source_event: TelegramChatEvent | None = None,
) -> tuple[list[TelegramSendUnit], list[str]]:
    """从一组 TelegramMessage 中收集链接解析或图片翻译结果（供 Telegram Relay 使用）。"""
    parsed_units: list[TelegramSendUnit] = []
    all_notices: list[str] = []
    failures: list[tuple[str, str]] = []
    media_index = 0

    for msg_idx, message in enumerate(messages):
        text = extract_telegram_text(message)
        if not text.strip():
            continue
        intent = MessageIntent.from_text(text)
        if intent.translate_images and not LinkRouter.match(text):
            if bot is not None:
                session = ImageTranslationSession(config)
                if session.unavailable_reason:
                    for t in session.unavailable_texts():
                        parsed_units.append(TelegramEntity.text(t))
                    continue
                notice = await _check_image_translation_rate_limit(
                    config=config,
                    user_id=user_id,
                    group_id=group_id,
                    user_nickname=user_nickname,
                    apply_rate_limit=apply_rate_limit,
                    adapter="telegram",
                )
                if notice is not None:
                    all_notices.append(notice)
                    continue
                if len(messages) == 1 and source_event is not None:
                    parsed_units.extend(
                        await build_telegram_image_translation_units(
                            bot=bot,
                            event=source_event,
                            config=config,
                            user_id=user_id,
                            group_id=group_id,
                            user_nickname=user_nickname,
                            apply_rate_limit=False,
                        )
                    )
                else:
                    reader = TelegramImageReader(
                        bot, config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE
                    )

                    async def _msg_candidates(msg: TelegramMessage = message):
                        for seg in reader._extract_image_segments(msg):
                            yield core.image_source.ImageCandidate(segment=seg)

                    cand_iter = _msg_candidates()
                    try:
                        texts = await session.translate_candidates_as_texts(
                            cand_iter,
                            reader,
                            empty_notice="未找到可翻译的图片，请附图或回复图片、相册。",
                        )
                    finally:
                        await cand_iter.aclose()
                    for t in texts:
                        parsed_units.append(TelegramEntity.text(t))
            continue

        matches, notices = await filter_and_count_matches(
            text=text,
            user_id=user_id,
            group_id=group_id,
            user_nickname=user_nickname,
            config=config,
            apply_rate_limit=apply_rate_limit,
            adapter="telegram",
        )
        all_notices.extend(notices)
        if not matches:
            continue
        image_session = ImageTranslationSession(config) if intent.translate_images else None
        for platform, resource_id, parser in matches:
            if not permission_checker.check_platform(platform):
                continue
            try:
                result = await build_telegram_units_for_match(
                    platform=platform,
                    resource_id=resource_id,
                    parser=parser,
                    config=config,
                    permission_checker=permission_checker,
                    card_generator=card_generator,
                    need_translate=intent.translate_text,
                    need_image_translation=intent.translate_images,
                    stitch_images=intent.stitch_images,
                    image_session=image_session,
                    start_index=media_index,
                )
                media_index += max(1, len(result) + 1)
                parsed_units.extend(result)
                if not result:
                    failures.append((platform, _failure_reason(None)))
            except Exception as exc:
                failures.append((platform, _failure_reason(exc)))
                logger.exception(
                    f"[TelegramRelay] 解析失败: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, "
                    f"message_index={msg_idx}, stage=parse"
                )

    if failures:
        all_notices.append(_format_failure_notice(failures))
    return parsed_units, all_notices


async def collect_cross_relay_from_onebot_messages(
    messages: list[Message],
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    *,
    bot: Bot | None = None,
    reply_message: Message | None = None,
    need_onebot: bool = True,
    need_telegram: bool = True,
) -> tuple[list[MessageSegment], list[TelegramSendUnit], list[str]]:
    """从 OneBot 消息列表执行一次解析/图片翻译，同时物化 OneBot 消息段与 Telegram 发送单元。"""
    parsed_segments: list[MessageSegment] = []
    tg_units: list[TelegramSendUnit] = []
    all_notices: list[str] = []
    failures: list[tuple[str, str]] = []
    media_index = 0

    for msg_idx, message in enumerate(messages):
        text = message.extract_plain_text()
        if not text:
            continue
        intent = MessageIntent.from_text(text)
        if intent.translate_images and not LinkRouter.match(text):
            if bot is not None:
                session = ImageTranslationSession(config)
                if session.unavailable_reason:
                    texts = session.unavailable_texts()
                else:
                    notice = await _check_image_translation_rate_limit(
                        config=config,
                        user_id=user_id,
                        group_id=group_id,
                        user_nickname=user_nickname,
                        apply_rate_limit=apply_rate_limit,
                        adapter="onebot",
                    )
                    if notice is not None:
                        all_notices.append(notice)
                        continue
                    reader = core.image_source.ImageReader(bot, config)
                    candidates = reader.candidates(
                        message,
                        reply_message if len(messages) == 1 else None,
                    )
                    try:
                        texts = await session.translate_candidates_as_texts(candidates, reader)
                    finally:
                        await candidates.aclose()
                if need_onebot:
                    parsed_segments.extend(MessageSegment.text(t) for t in texts)
                if need_telegram:
                    tg_units.extend(TelegramEntity.text(t) for t in texts)
            continue

        matches, notices = await filter_and_count_matches(
            text=text,
            user_id=user_id,
            group_id=group_id,
            user_nickname=user_nickname,
            config=config,
            apply_rate_limit=apply_rate_limit,
            adapter="onebot",
        )
        all_notices.extend(notices)
        if not matches:
            continue
        image_session = ImageTranslationSession(config) if intent.translate_images else None
        for platform, resource_id, parser in matches:
            if not permission_checker.check_platform(platform):
                continue
            try:
                bundle = await _parse_match_payload(
                    platform=platform,
                    resource_id=resource_id,
                    parser=parser,
                    config=config,
                    permission_checker=permission_checker,
                    card_generator=card_generator,
                    need_translate=intent.translate_text,
                    need_image_translation=intent.translate_images,
                    stitch_images=intent.stitch_images,
                    image_session=image_session,
                )
                if bundle is None:
                    continue
                ob_res = (
                    await _materialize_onebot_segments(bundle, config)
                    if need_onebot
                    else []
                )
                tg_res = (
                    await _materialize_telegram_units(
                        bundle, config, start_index=media_index
                    )
                    if need_telegram
                    else []
                )
                media_index += max(1, len(tg_res) + 1)
                parsed_segments.extend(ob_res)
                tg_units.extend(tg_res)
                has_any = (need_onebot and bool(ob_res)) or (need_telegram and bool(tg_res))
                if not has_any:
                    failures.append((platform, _failure_reason(None)))
            except Exception as exc:
                failures.append((platform, _failure_reason(exc)))
                logger.exception(
                    f"[CrossRelay] 解析失败: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, "
                    f"message_index={msg_idx}, stage=parse"
                )

    if failures:
        all_notices.append(_format_failure_notice(failures))
    return parsed_segments, tg_units, all_notices


async def collect_cross_relay_from_telegram_messages(
    messages: list[TelegramMessage],
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    *,
    bot: TelegramBot | None = None,
    source_event: TelegramChatEvent | None = None,
    need_telegram: bool = True,
    need_onebot: bool = True,
) -> tuple[list[TelegramSendUnit], list[MessageSegment], list[str]]:
    """从 Telegram 消息列表执行一次解析/图片翻译，同时物化 Telegram 发送单元与 OneBot 消息段。"""
    tg_units: list[TelegramSendUnit] = []
    ob_segments: list[MessageSegment] = []
    all_notices: list[str] = []
    failures: list[tuple[str, str]] = []
    media_index = 0

    for msg_idx, message in enumerate(messages):
        text = extract_telegram_text(message)
        if not text.strip():
            continue
        intent = MessageIntent.from_text(text)
        if intent.translate_images and not LinkRouter.match(text):
            if bot is not None:
                session = ImageTranslationSession(config)
                if session.unavailable_reason:
                    texts = session.unavailable_texts()
                else:
                    notice = await _check_image_translation_rate_limit(
                        config=config,
                        user_id=user_id,
                        group_id=group_id,
                        user_nickname=user_nickname,
                        apply_rate_limit=apply_rate_limit,
                        adapter="telegram",
                    )
                    if notice is not None:
                        all_notices.append(notice)
                        continue
                    if len(messages) == 1 and source_event is not None:
                        if (
                            source_event.media_group_id
                            and core.telegram.MEDIA_GROUP_AGGREGATE_DELAY > 0
                        ):
                            await asyncio.sleep(core.telegram.MEDIA_GROUP_AGGREGATE_DELAY)
                        reader = TelegramImageReader(
                            bot, config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE
                        )
                        candidates = reader.candidates(source_event)
                        try:
                            texts = await session.translate_candidates_as_texts(
                                candidates,
                                reader,
                                empty_notice="未找到可翻译的图片，请附图或回复图片、相册。",
                            )
                        finally:
                            await candidates.aclose()
                    else:
                        reader = TelegramImageReader(
                            bot, config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE
                        )

                        async def _msg_candidates(msg: TelegramMessage = message):
                            for seg in reader._extract_image_segments(msg):
                                yield core.image_source.ImageCandidate(segment=seg)

                        cand_iter = _msg_candidates()
                        try:
                            texts = await session.translate_candidates_as_texts(
                                cand_iter,
                                reader,
                                empty_notice="未找到可翻译的图片，请附图或回复图片、相册。",
                            )
                        finally:
                            await cand_iter.aclose()
                if need_telegram:
                    tg_units.extend(TelegramEntity.text(t) for t in texts)
                if need_onebot:
                    ob_segments.extend(MessageSegment.text(t) for t in texts)
            continue

        matches, notices = await filter_and_count_matches(
            text=text,
            user_id=user_id,
            group_id=group_id,
            user_nickname=user_nickname,
            config=config,
            apply_rate_limit=apply_rate_limit,
            adapter="telegram",
        )
        all_notices.extend(notices)
        if not matches:
            continue
        image_session = ImageTranslationSession(config) if intent.translate_images else None
        for platform, resource_id, parser in matches:
            if not permission_checker.check_platform(platform):
                continue
            try:
                bundle = await _parse_match_payload(
                    platform=platform,
                    resource_id=resource_id,
                    parser=parser,
                    config=config,
                    permission_checker=permission_checker,
                    card_generator=card_generator,
                    need_translate=intent.translate_text,
                    need_image_translation=intent.translate_images,
                    stitch_images=intent.stitch_images,
                    image_session=image_session,
                )
                if bundle is None:
                    continue
                tg_res = (
                    await _materialize_telegram_units(
                        bundle, config, start_index=media_index
                    )
                    if need_telegram
                    else []
                )
                ob_res = (
                    await _materialize_onebot_segments(bundle, config)
                    if need_onebot
                    else []
                )
                media_index += max(1, len(tg_res) + 1)
                tg_units.extend(tg_res)
                ob_segments.extend(ob_res)
                has_any = (need_telegram and bool(tg_res)) or (need_onebot and bool(ob_res))
                if not has_any:
                    failures.append((platform, _failure_reason(None)))
            except Exception as exc:
                failures.append((platform, _failure_reason(exc)))
                logger.exception(
                    f"[CrossRelay] 解析失败: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, "
                    f"message_index={msg_idx}, stage=parse"
                )

    if failures:
        all_notices.append(_format_failure_notice(failures))
    return tg_units, ob_segments, all_notices


async def _handle_telegram_message(bot: TelegramBot, event: TelegramChatEvent) -> None:
    sender_id = telegram_user_id(event)
    if str(sender_id) == str(getattr(bot, "self_id", "")):
        return

    config = get_config()
    permission_checker = PermissionChecker(config)

    if isinstance(
        event, (TelegramGroupMessageEvent, TelegramForumTopicMessageEvent)
    ) and not permission_checker.check_group(event):
        logger.debug(
            f"[Telegram] 群权限拒绝: chat_id={event.chat.id}, "
            f"mode={config.media_parser_telegram_group_mode}, "
            f"list={sorted(config.media_parser_telegram_group_list)}"
        )
        return

    # 必须在空文本提前返回之前缓存相册媒体段，以捕获无标题的同相册兄弟图片！
    TELEGRAM_MEDIA_GROUP_CACHE.record_event(event)

    card_generator = CardGenerator()
    relay_service = TelegramRelayService(config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE)
    user_nickname = telegram_nickname(event)

    if isinstance(event, TelegramPrivateMessageEvent) and relay_service.should_relay(event):
        onebot_bots = _get_connected_onebot_bots()
        ob_relay_service = RelayService(config)
        qq_relay_active = bool(onebot_bots and ob_relay_service.has_targets())
        tg_relay_active = relay_service.has_targets()
        if not tg_relay_active and not qq_relay_active:
            logger.warning("[TelegramRelay] 已启用但未配置目标群（负整数 chat_id）或私聊")
            return

        relay_text = extract_telegram_text(event.message).strip()
        if relay_text == "合并转发":
            if relay_service.start_recording(sender_id):
                await bot.send(event, TelegramMessage([TelegramEntity.text("开始记录合并转发消息，输入end结束")]))
            else:
                await bot.send(event, TelegramMessage([TelegramEntity.text("正在记录合并转发消息，输入end结束")]))
            return

        apply_rl_for_relay = not config.media_parser_rate_limit_relay_exempt
        if relay_service.is_recording(sender_id):
            if relay_text.lower() == "end":
                recorded_messages = relay_service.finish_recording(sender_id)
                reports: DeliveryReports = {}
                if recorded_messages:
                    if not qq_relay_active:
                        merge_reports(
                            reports,
                            await relay_service.forward_recording(bot, recorded_messages),
                        )
                        parsed_units, notices = await collect_telegram_parsed_units_from_messages(
                            messages=recorded_messages,
                            config=config,
                            permission_checker=permission_checker,
                            card_generator=card_generator,
                            user_id=sender_id,
                            group_id=None,
                            user_nickname=user_nickname,
                            apply_rate_limit=apply_rl_for_relay,
                            bot=bot,
                        )
                        if parsed_units:
                            merge_reports(reports, await relay_service.forward_units(bot, parsed_units))
                    else:
                        rewritten_no_spoiler = [
                            await relay_service.build_relay_message(bot, msg, apply_spoiler=False)
                            for msg in recorded_messages
                        ]
                        if tg_relay_active:
                            merge_reports(
                                reports,
                                await relay_service.forward_recording(
                                    bot, rewritten_no_spoiler, already_built=True
                                ),
                            )
                        ob_recorded: list[Message] = []
                        for rw_msg in rewritten_no_spoiler:
                            ob_recorded.extend(
                                await convert_telegram_message_for_onebot_relay(
                                    bot,
                                    rw_msg,
                                    config,
                                    already_rewritten=config.media_parser_modify_hash,
                                )
                            )
                        if ob_recorded:
                            for ob_bot in onebot_bots:
                                merge_reports(
                                    reports,
                                    await ob_relay_service.forward_recording(
                                        ob_bot,
                                        ob_recorded,
                                        already_built=True,
                                        report_prefix="QQ",
                                    ),
                                )
                        parsed_units, ob_segments, notices = (
                            await collect_cross_relay_from_telegram_messages(
                                messages=recorded_messages,
                                config=config,
                                permission_checker=permission_checker,
                                card_generator=card_generator,
                                user_id=sender_id,
                                group_id=None,
                                user_nickname=user_nickname,
                                apply_rate_limit=apply_rl_for_relay,
                                bot=bot,
                                need_telegram=tg_relay_active,
                                need_onebot=True,
                            )
                        )
                        if tg_relay_active and parsed_units:
                            merge_reports(reports, await relay_service.forward_units(bot, parsed_units))
                        if ob_segments:
                            for ob_bot in onebot_bots:
                                merge_reports(
                                    reports,
                                    await ob_relay_service.forward_segments(
                                        ob_bot, ob_segments, report_prefix="QQ"
                                    ),
                                )
                    for notice in notices:
                        try:
                            await bot.send(event, TelegramMessage([TelegramEntity.text(notice)]))
                        except Exception as exc:
                            logger.warning(
                                f"[TelegramRelay] 发送源会话提示失败: error={type(exc).__name__}"
                            )
                await report_telegram_delivery(bot, event, reports, confirm_success=True)
                return

            relay_service.append_recording_message(sender_id, event.message)
            return

        if not qq_relay_active:
            relay_message = await relay_service.build_relay_message(bot, event.message)
            reports = await relay_service.forward_message(bot, relay_message)
            parsed_units, notices = await collect_telegram_parsed_units_from_messages(
                messages=[event.message],
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                user_id=sender_id,
                group_id=None,
                user_nickname=user_nickname,
                apply_rate_limit=apply_rl_for_relay,
                bot=bot,
                source_event=event,
            )
            if parsed_units:
                merge_reports(reports, await relay_service.forward_units(bot, parsed_units))
        else:
            reports = {}
            rewritten_no_spoiler = await relay_service.build_relay_message(
                bot, event.message, apply_spoiler=False
            )
            if tg_relay_active:
                merge_reports(
                    reports,
                    await relay_service.forward_message(bot, rewritten_no_spoiler),
                )
            ob_messages = await convert_telegram_message_for_onebot_relay(
                bot,
                rewritten_no_spoiler,
                config,
                already_rewritten=config.media_parser_modify_hash,
            )
            if ob_messages:
                for ob_bot in onebot_bots:
                    merge_reports(
                        reports,
                        await ob_relay_service.forward_messages(
                            ob_bot,
                            ob_messages,
                            nickname="来源私聊转发",
                            use_forward=False,
                            report_prefix="QQ",
                        ),
                    )
            parsed_units, ob_segments, notices = await collect_cross_relay_from_telegram_messages(
                messages=[event.message],
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                user_id=sender_id,
                group_id=None,
                user_nickname=user_nickname,
                apply_rate_limit=apply_rl_for_relay,
                bot=bot,
                source_event=event,
                need_telegram=tg_relay_active,
                need_onebot=True,
            )
            if tg_relay_active and parsed_units:
                merge_reports(reports, await relay_service.forward_units(bot, parsed_units))
            if ob_segments:
                for ob_bot in onebot_bots:
                    merge_reports(
                        reports,
                        await ob_relay_service.forward_segments(
                            ob_bot, ob_segments, report_prefix="QQ"
                        ),
                    )
        for notice in notices:
            try:
                await bot.send(event, TelegramMessage([TelegramEntity.text(notice)]))
            except Exception as exc:
                logger.warning(
                    f"[TelegramRelay] 发送源会话提示失败: error={type(exc).__name__}"
                )
        await report_telegram_delivery(bot, event, reports)
        return

    text = extract_telegram_text(event.message)
    if not text.strip():
        logger.debug("[Telegram] 消息文本为空，跳过处理")
        return

    intent = MessageIntent.from_text(text)
    group_id = telegram_group_id(event)

    if intent.translate_images and not LinkRouter.match(text):
        units = await build_telegram_image_translation_units(
            bot=bot,
            event=event,
            config=config,
            user_id=sender_id,
            group_id=group_id,
            user_nickname=user_nickname,
            apply_rate_limit=True,
            spoiler=config.media_parser_telegram_spoiler,
        )
        await dispatch_telegram_units(
            bot=bot,
            event=event,
            units=units,
            platform="image",
            resource_id=str(event.message_id),
            quote_reply=True,
            media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE,
        )
        return

    matches, notices = await filter_and_count_matches(
        text=text,
        user_id=sender_id,
        group_id=group_id,
        user_nickname=user_nickname,
        config=config,
        apply_rate_limit=True,
        adapter="telegram",
    )

    for notice in notices:
        try:
            await dispatch_telegram_units(
                bot=bot,
                event=event,
                units=[TelegramEntity.text(notice)],
                platform="notice",
                resource_id=str(event.message_id),
                quote_reply=True,
                report_result=False,
                media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE,
            )
        except Exception as exc:
            logger.warning(f"[Telegram] 发送限速提示失败: error={type(exc).__name__}")

    if not matches:
        logger.debug(f"[Telegram] 无可处理链接（未匹配/已用尽配额）: text_length={len(text)}")
        return

    image_session = ImageTranslationSession(config) if intent.translate_images else None
    failures: list[tuple[str, str]] = []
    media_index = 0
    for platform, resource_id, parser in matches:
        if not permission_checker.check_platform(platform):
            logger.debug(
                f"[Telegram] 平台未启用，跳过: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}"
            )
            continue
        try:
            units_to_send = await build_telegram_units_for_match(
                platform=platform,
                resource_id=resource_id,
                parser=parser,
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                need_translate=intent.translate_text,
                need_image_translation=intent.translate_images,
                stitch_images=intent.stitch_images,
                image_session=image_session,
                start_index=media_index,
                spoiler=config.media_parser_telegram_spoiler,
            )
            media_index += max(1, len(units_to_send) + 1)
            if units_to_send:
                await dispatch_telegram_units(
                    bot=bot,
                    event=event,
                    units=units_to_send,
                    platform=platform,
                    resource_id=resource_id,
                    quote_reply=True,
                    spoiler=config.media_parser_telegram_spoiler,
                    media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE,
                )
            else:
                failures.append((platform, _failure_reason(None)))
        except Exception as exc:
            failures.append((platform, _failure_reason(exc)))
            logger.exception(
                f"[Telegram] 解析失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=parse"
            )

    if failures:
        try:
            await dispatch_telegram_units(
                bot=bot,
                event=event,
                units=[TelegramEntity.text(_format_failure_notice(failures))],
                platform="failure",
                resource_id=str(event.message_id),
                quote_reply=True,
                report_result=False,
                media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE,
            )
        except Exception as exc:
            logger.warning(f"[Telegram] 发送失败汇总失败: error={type(exc).__name__}")


@media_parser.handle()
async def handle_message(
    bot: Bot | TelegramBot,
    event: (
        GroupMessageEvent
        | PrivateMessageEvent
        | TelegramGroupMessageEvent
        | TelegramPrivateMessageEvent
    ),
):
    from nonebot import logger

    if is_telegram_event(event):
        await _handle_telegram_message(bot, event)  # type: ignore[arg-type]
        return

    if str(event.user_id) == str(bot.self_id):
        return

    config = get_config()
    logger.debug(
        f"[MediaParser] forward_message={config.media_parser_forward_message}, "
        f"convert_to_gif={config.media_parser_convert_to_gif}, "
        f"relay_enabled={config.media_parser_relay_enabled}"
    )
    permission_checker = PermissionChecker(config)
    card_generator = CardGenerator()
    relay_service = RelayService(config)

    if isinstance(event, PrivateMessageEvent) and relay_service.should_relay(event):
        tg_bots = _get_connected_telegram_bots()
        tg_relay_service = TelegramRelayService(
            config, media_group_cache=TELEGRAM_MEDIA_GROUP_CACHE
        )
        tg_relay_active = bool(tg_bots and tg_relay_service.has_targets())
        qq_relay_active = relay_service.has_targets()
        if not qq_relay_active and not tg_relay_active:
            logger.warning("[Relay] 已启用但未配置目标群或私聊")
            return

        relay_text = event.get_plaintext().strip()
        source_user_id = int(event.user_id)
        if relay_text == "合并转发":
            if relay_service.start_recording(source_user_id):
                await bot.send(event, "开始记录合并转发消息，输入end结束")
            else:
                await bot.send(event, "正在记录合并转发消息，输入end结束")
            return

        apply_rl_for_relay = not config.media_parser_rate_limit_relay_exempt
        user_nickname = _event_nickname(event)

        if relay_service.is_recording(source_user_id):
            if relay_text.lower() == "end":
                recorded_messages = relay_service.finish_recording(source_user_id)
                reports: DeliveryReports = {}
                if recorded_messages:
                    if not tg_relay_active:
                        merge_reports(
                            reports, await relay_service.forward_recording(bot, recorded_messages)
                        )
                        parsed_segments, notices = await collect_parsed_segments_from_messages(
                            messages=recorded_messages,
                            config=config,
                            permission_checker=permission_checker,
                            card_generator=card_generator,
                            user_id=source_user_id,
                            group_id=None,
                            user_nickname=user_nickname,
                            apply_rate_limit=apply_rl_for_relay,
                            bot=bot,
                        )
                        if parsed_segments:
                            merge_reports(
                                reports, await relay_service.forward_segments(bot, parsed_segments)
                            )
                    else:
                        rewritten_messages = [
                            await relay_service.build_relay_message(bot, msg)
                            for msg in recorded_messages
                        ]
                        if qq_relay_active:
                            merge_reports(
                                reports,
                                await relay_service.forward_recording(
                                    bot, rewritten_messages, already_built=True
                                ),
                            )
                        tg_batches: list[TelegramMessage] = []
                        for idx_offset, rw_msg in enumerate(rewritten_messages):
                            tg_batches.extend(
                                await convert_onebot_message_for_telegram_relay(
                                    bot,
                                    rw_msg,
                                    config,
                                    already_rewritten=config.media_parser_modify_hash,
                                    start_index=idx_offset * 20,
                                )
                            )
                        if tg_batches:
                            for tg_bot in tg_bots:
                                merge_reports(
                                    reports,
                                    await tg_relay_service.forward_batches(
                                        tg_bot, tg_batches, report_prefix="TG"
                                    ),
                                )
                        parsed_segments, tg_units, notices = (
                            await collect_cross_relay_from_onebot_messages(
                                messages=recorded_messages,
                                config=config,
                                permission_checker=permission_checker,
                                card_generator=card_generator,
                                user_id=source_user_id,
                                group_id=None,
                                user_nickname=user_nickname,
                                apply_rate_limit=apply_rl_for_relay,
                                bot=bot,
                                need_onebot=qq_relay_active,
                                need_telegram=True,
                            )
                        )
                        if qq_relay_active and parsed_segments:
                            merge_reports(
                                reports, await relay_service.forward_segments(bot, parsed_segments)
                            )
                        if tg_units:
                            for tg_bot in tg_bots:
                                merge_reports(
                                    reports,
                                    await tg_relay_service.forward_units(
                                        tg_bot, tg_units, report_prefix="TG"
                                    ),
                                )
                    for notice in notices:
                        try:
                            await bot.send(event, notice)
                        except Exception as exc:
                            logger.warning(
                                f"[Relay] 发送源会话提示失败: error={type(exc).__name__}"
                            )
                await report_delivery(bot, event, reports, confirm_success=True)
                return
            # OneBot 会从 event.message 移除 reply 段；记录时保留回复 ID。
            relay_service.append_recording_message(source_user_id, event.original_message)
            return

        if not tg_relay_active:
            relay_message = await relay_service.build_relay_message(bot, event.message)
            reports = await relay_service.forward_message(bot, relay_message)

            parsed_segments, notices = await collect_parsed_segments_from_messages(
                messages=[event.message],
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                user_id=source_user_id,
                group_id=None,
                user_nickname=user_nickname,
                apply_rate_limit=apply_rl_for_relay,
                bot=bot,
                reply_message=event.reply.message if event.reply else None,
            )
            if parsed_segments:
                merge_reports(reports, await relay_service.forward_segments(bot, parsed_segments))
        else:
            reports = {}
            relay_message = await relay_service.build_relay_message(bot, event.message)
            if qq_relay_active:
                merge_reports(reports, await relay_service.forward_message(bot, relay_message))

            tg_batches = await convert_onebot_message_for_telegram_relay(
                bot,
                relay_message,
                config,
                already_rewritten=config.media_parser_modify_hash,
            )
            if tg_batches:
                for tg_bot in tg_bots:
                    merge_reports(
                        reports,
                        await tg_relay_service.forward_batches(
                            tg_bot, tg_batches, report_prefix="TG"
                        ),
                    )

            parsed_segments, tg_units, notices = await collect_cross_relay_from_onebot_messages(
                messages=[event.message],
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                user_id=source_user_id,
                group_id=None,
                user_nickname=user_nickname,
                apply_rate_limit=apply_rl_for_relay,
                bot=bot,
                reply_message=event.reply.message if event.reply else None,
                need_onebot=qq_relay_active,
                need_telegram=True,
            )
            if qq_relay_active and parsed_segments:
                merge_reports(reports, await relay_service.forward_segments(bot, parsed_segments))
            if tg_units:
                for tg_bot in tg_bots:
                    merge_reports(
                        reports,
                        await tg_relay_service.forward_units(
                            tg_bot, tg_units, report_prefix="TG"
                        ),
                    )
        for notice in notices:
            try:
                await bot.send(event, notice)
            except Exception as exc:
                logger.warning(f"[Relay] 发送源会话提示失败: error={type(exc).__name__}")
        await report_delivery(bot, event, reports)
        return

    if isinstance(event, GroupMessageEvent) and not permission_checker.check_group(event):
        logger.debug(
            f"[MediaParser] 群权限拒绝: group_id={event.group_id}, "
            f"mode={config.media_parser_group_mode}, list={sorted(config.media_parser_group_list)}"
        )
        return

    text = event.get_plaintext()
    if not text:
        logger.debug("[MediaParser] 消息为空，跳过处理")
        return

    intent = MessageIntent.from_text(text)

    group_id = event.group_id if isinstance(event, GroupMessageEvent) else None
    if intent.translate_images and not LinkRouter.match(text):
        messages = await build_image_translation_messages(
            bot=bot,
            message=event.message,
            config=config,
            user_id=int(event.user_id),
            group_id=group_id,
            user_nickname=_event_nickname(event),
            apply_rate_limit=True,
            reply_message=event.reply.message if event.reply else None,
        )
        await dispatch_messages(bot, event, messages, config, "image", str(event.message_id))
        return

    matches, notices = await filter_and_count_matches(
        text=text,
        user_id=int(event.user_id),
        group_id=group_id,
        user_nickname=_event_nickname(event),
        config=config,
        apply_rate_limit=True,
    )

    for notice in notices:
        try:
            await bot.send(event, notice)
        except Exception as e:
            logger.warning(f"[MediaParser] 发送限速提示失败: {e}")

    if not matches:
        logger.debug(f"[MediaParser] 无可处理链接（未匹配/已用尽配额）: text_length={len(text)}")
        return

    image_session = ImageTranslationSession(config) if intent.translate_images else None
    failures: list[tuple[str, str]] = []
    for platform, resource_id, parser in matches:
        if not permission_checker.check_platform(platform):
            logger.debug(
                f"[MediaParser] 平台未启用，跳过: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}"
            )
            continue
        try:
            messages_to_send = await build_messages_for_match(
                platform=platform,
                resource_id=resource_id,
                parser=parser,
                config=config,
                permission_checker=permission_checker,
                card_generator=card_generator,
                need_translate=intent.translate_text,
                need_image_translation=intent.translate_images,
                stitch_images=intent.stitch_images,
                image_session=image_session,
            )
            if messages_to_send:
                await dispatch_messages(
                    bot=bot,
                    event=event,
                    messages_to_send=messages_to_send,
                    config=config,
                    platform=platform,
                    resource_id=resource_id,
                )
            else:
                failures.append((platform, _failure_reason(None)))
        except Exception as exc:
            failures.append((platform, _failure_reason(exc)))
            logger.exception(
                f"[MediaParser] 解析失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=parse"
            )

    if failures:
        try:
            await bot.send(event, _format_failure_notice(failures))
        except Exception as exc:
            logger.warning(f"[MediaParser] 发送失败汇总失败: error={type(exc).__name__}")


async def collect_parsed_segments_from_messages(
    messages: list[Message],
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    apply_rate_limit: bool,
    bot: Bot | None = None,
    reply_message: Message | None = None,
) -> tuple[list[MessageSegment], list[str]]:
    from nonebot import logger

    parsed_segments: list[MessageSegment] = []
    all_notices: list[str] = []
    failures: list[tuple[str, str]] = []
    for message in messages:
        text = message.extract_plain_text()
        if not text:
            continue
        intent = MessageIntent.from_text(text)
        if intent.translate_images and not LinkRouter.match(text):
            if bot is not None:
                parsed_segments.extend(await build_image_translation_messages(
                    bot=bot,
                    message=message,
                    config=config,
                    user_id=user_id,
                    group_id=group_id,
                    user_nickname=user_nickname,
                    apply_rate_limit=apply_rate_limit,
                    reply_message=reply_message if len(messages) == 1 else None,
                ))
            continue
        matches, notices = await filter_and_count_matches(
            text=text,
            user_id=user_id,
            group_id=group_id,
            user_nickname=user_nickname,
            config=config,
            apply_rate_limit=apply_rate_limit,
        )
        all_notices.extend(notices)
        if not matches:
            continue
        image_session = ImageTranslationSession(config) if intent.translate_images else None
        for platform, resource_id, parser in matches:
            if not permission_checker.check_platform(platform):
                continue
            try:
                result = await build_messages_for_match(
                    platform=platform,
                    resource_id=resource_id,
                    parser=parser,
                    config=config,
                    permission_checker=permission_checker,
                    card_generator=card_generator,
                    need_translate=intent.translate_text,
                    need_image_translation=intent.translate_images,
                    stitch_images=intent.stitch_images,
                    image_session=image_session,
                )
                parsed_segments.extend(result)
                if not result:
                    failures.append((platform, _failure_reason(None)))
            except Exception as exc:
                failures.append((platform, _failure_reason(exc)))
                logger.exception(
                    f"[Relay] 解析失败: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, stage=parse"
                )
    if failures:
        all_notices.append(_format_failure_notice(failures))
    return parsed_segments, all_notices


async def build_messages_for_match(
    platform: str,
    resource_id: str,
    parser,
    config: MediaParserConfig,
    permission_checker: PermissionChecker,
    card_generator: CardGenerator,
    need_translate: bool,
    *,
    need_image_translation: bool = False,
    stitch_images: bool = False,
    image_session: ImageTranslationSession | None = None,
) -> list[MessageSegment]:
    payload = await _parse_match_payload(
        platform=platform,
        resource_id=resource_id,
        parser=parser,
        config=config,
        permission_checker=permission_checker,
        card_generator=card_generator,
        need_translate=need_translate,
        need_image_translation=need_image_translation,
        stitch_images=stitch_images,
        image_session=image_session,
    )
    if payload is None:
        return []
    return await _materialize_onebot_segments(payload, config)


async def dispatch_messages(
    bot: Bot,
    event: GroupMessageEvent | PrivateMessageEvent,
    messages_to_send: list[MessageSegment],
    config: MediaParserConfig,
    platform: str,
    resource_id: str,
) -> DeliveryResult:
    ws_payload_limit = max_ws_payload_bytes(config)
    limit_mb = getattr(config, "media_parser_onebot_max_ws_payload_mb", 32)
    modify_hash = getattr(config, "media_parser_modify_hash", True)
    if config.media_parser_forward_message and isinstance(event, GroupMessageEvent):
        result = await send_as_forward(
            bot,
            event,
            messages_to_send,
            nickname="媒体解析",
            timeout=120,
            retry_times=config.media_parser_forward_retry_times,
            max_ws_payload_bytes=ws_payload_limit,
            modify_hash=modify_hash,
            limit_mb=limit_mb,
        )
    else:
        result = DeliveryResult()
        for index, msg in enumerate(messages_to_send, start=1):
            guarded_msg = await aguard_onebot_segment(
                msg,
                ws_payload_limit,
                modify_hash=modify_hash,
                limit_mb=limit_mb,
            )
            item_result = await deliver(lambda msg=guarded_msg: bot.send(event, msg))
            if item_result.status != "success":
                logger.warning(
                    f"[MediaParser] 逐条发送未完成: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, "
                    f"index={index}, status={item_result.status}"
                )
            result += item_result
    if result.status != "success":
        logger.warning(
            f"[MediaParser] 发送未完成: platform={platform}, "
            f"resource={_safe_resource_id(platform, resource_id)}, status={result.status}, "
            f"sent={result.sent}, failed={result.failed}, unknown={result.unknown}"
        )
    await report_delivery(bot, event, {platform: result})
    return result
