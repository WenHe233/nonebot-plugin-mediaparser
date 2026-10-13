"""
Nonebot 媒体解析插件

自动解析 Twitter/Pixiv/E-hentai/NGA/JM/Magnet 链接，生成预览卡片并发送媒体文件
"""

import asyncio
import base64
import re

import httpx
from nonebot import get_driver, logger, on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.plugin import PluginMetadata

from .config import MediaParserConfig, get_config
from .core.card_generator import CardGenerator
from .core.delivery import DeliveryReports, DeliveryResult, deliver, merge_reports
from .core.image_translator import ImageTranslationSession, text_segments
from .core.link_router import LinkRouter
from .core.media_processor import MediaProcessor
from .core.message_intent import MessageIntent
from .core.permission import PermissionChecker
from .core.rate_limit import format_template, get_limiter, humanize_seconds
from .core.relay import RelayService
from .core.translator import Translator
from .models.media import MediaFile
from .parsers.base import ContentRatingDisabledError
from .utils.images import compose_horizontal

__plugin_meta__ = PluginMetadata(
    name="媒体解析器",
    description="自动解析 Twitter/Pixiv/E-hentai/NGA/JM/Magnet 链接，生成预览卡片并发送媒体文件",
    usage="直接发送支持的链接即可自动解析",
    type="application",
    homepage="https://github.com/your-name/nonebot-plugin-media-parser",
    config=MediaParserConfig,
    supported_adapters={"~onebot.v11"},
)


# 消息匹配器（优先级较低，不阻断其他插件）
media_parser = on_message(priority=50, block=False)


@get_driver().on_startup
async def _init_rate_limiter() -> None:
    """启动时初始化速率限制器（建表 + 清理旧数据）"""
    await get_limiter(get_config()).setup()


async def filter_and_count_matches(
    text: str,
    user_id: int,
    group_id: int | None,
    user_nickname: str,
    config: MediaParserConfig,
    apply_rate_limit: bool,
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
    if limiter.is_exempt(user_id, group_id):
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
    return resource_id[:64]


def _failure_reason(exc: Exception | None) -> str:
    if exc is None:
        return "没有可发送内容"
    if isinstance(exc, ContentRatingDisabledError):
        return f"{exc.rating_label} 未启用"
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
    处理单个媒体文件，返回 MessageSegment

    参数:
        file: 媒体文件
        config: 配置

    返回:
        MessageSegment 或 None
    """
    # 根据类型处理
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
        # Twitter GIF 或 Pixiv 动图（都是 MP4 格式）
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
        # 转换失败或不转换，发送视频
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
) -> DeliveryResult:
    """
    将多条消息合并转发发送

    参数:
        bot: Bot 对象
        event: 群消息事件
        messages: 消息列表
        nickname: 显示的昵称
        timeout: 超时时间（秒），大文件需要更长时间
    """
    if not messages:
        return DeliveryResult()

    # 构建转发消息节点
    forward_nodes = []
    bot_id = int(bot.self_id)

    for msg in messages:
        node = {
            "type": "node",
            "data": {
                "name": nickname,
                "uin": str(bot_id),
                "content": Message(msg),
            },
        }
        forward_nodes.append(node)

    return await deliver(
        lambda: bot.call_api(
            "send_group_forward_msg", group_id=event.group_id, messages=forward_nodes
        ),
        count=len(messages), timeout=timeout, retry_times=retry_times,
    )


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
        # 提示本身只尝试发送一次，失败时保留日志，避免递归报告。
        await deliver(lambda notice=notice: bot.send(event, MessageSegment.text(notice)))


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
    if apply_rate_limit and config.media_parser_rate_limit_enabled:
        limiter = get_limiter(config)
        if not limiter.is_exempt(user_id, group_id):
            result = await limiter.check_and_count(user_id, 1)
            if not result.allowed:
                hourly = result.hit == "hourly"
                template = (
                    config.media_parser_rate_limit_hourly_msg
                    if hourly else config.media_parser_rate_limit_daily_msg
                )
                notice = format_template(
                    template,
                    user=user_nickname,
                    user_id=user_id,
                    limit=(config.media_parser_rate_limit_hourly if hourly
                           else config.media_parser_rate_limit_daily),
                    used=result.used_hourly if hourly else result.used_daily,
                    reset_in=humanize_seconds(result.reset_in_seconds),
                    dropped=1,
                )
                # 限速模板原本支持 CQ @，沿用该行为。
                return list(Message(notice))
    return await session.translate_message(bot, message, reply_message)


@media_parser.handle()
async def handle_message(bot: Bot, event: GroupMessageEvent | PrivateMessageEvent):
    from nonebot import logger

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
        if not relay_service.has_targets():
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
                    merge_reports(reports, await relay_service.forward_recording(bot, recorded_messages))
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
                        merge_reports(reports, await relay_service.forward_segments(bot, parsed_segments))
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
    from nonebot import logger

    if not permission_checker.check_platform(platform):
        logger.debug(
            f"[MediaParser] 平台未启用，跳过: platform={platform}, "
            f"resource={_safe_resource_id(platform, resource_id)}"
        )
        return []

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

    messages_to_send: list[MessageSegment] = []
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

    if config.media_parser_send_card:
        try:
            card_options = {"twitter_stitched_image": stitched_image} if stitched_image else {}
            card_image = await card_generator.generate(
                media_info, preview_image_url=media_info.thumbnail, **card_options
            )
            messages_to_send.append(MessageSegment.image(card_image))
        except Exception:
            logger.exception(
                f"[MediaParser] 卡片生成失败: platform={platform}, "
                f"resource={_safe_resource_id(platform, resource_id)}, stage=card"
            )

    if platform in ("ehentai", "jm") and media_info.title:
        title_text = media_info.title_jpn or media_info.title
        messages_to_send.append(MessageSegment.text(title_text))

    if config.media_parser_send_media:
        files_to_send = list(media_files)
        if stitched_image:
            files_to_send.append(MediaFile(
                filename=f"{resource_id}_horizontal.png",
                data=stitched_image,
                media_type="image",
            ))
        for file in files_to_send:
            try:
                msg_segment = await process_media_file(file, config)
                if msg_segment:
                    messages_to_send.append(msg_segment)
            except Exception:
                logger.exception(
                    f"[MediaParser] 媒体处理失败: platform={platform}, "
                    f"resource={_safe_resource_id(platform, resource_id)}, stage=media"
                )

    for notice in feature_notices:
        messages_to_send.extend(text_segments(notice))
    if need_image_translation and image_session is not None:
        messages_to_send.extend(await image_session.translate_files(media_files))

    if not messages_to_send:
        logger.warning(
            f"[MediaParser] 无可发送消息: platform={platform}, "
            f"resource={_safe_resource_id(platform, resource_id)}"
        )

    return messages_to_send


async def dispatch_messages(
    bot: Bot,
    event: GroupMessageEvent | PrivateMessageEvent,
    messages_to_send: list[MessageSegment],
    config: MediaParserConfig,
    platform: str,
    resource_id: str,
) -> DeliveryResult:
    if config.media_parser_forward_message and isinstance(event, GroupMessageEvent):
        result = await send_as_forward(
            bot, event, messages_to_send, nickname="媒体解析", timeout=120,
            retry_times=config.media_parser_forward_retry_times,
        )
    else:
        result = DeliveryResult()
        for index, msg in enumerate(messages_to_send, start=1):
            item_result = await deliver(lambda msg=msg: bot.send(event, msg))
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
