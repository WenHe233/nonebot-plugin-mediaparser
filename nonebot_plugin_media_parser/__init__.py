"""
Nonebot 媒体解析插件

自动解析 Twitter/Pixiv/E-hentai 链接，生成预览卡片并发送媒体文件
"""

import asyncio
import base64

from nonebot import on_message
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
from .core.link_router import LinkRouter
from .core.media_processor import MediaProcessor
from .core.permission import PermissionChecker
from .core.translator import Translator
from .models.media import MediaFile

__plugin_meta__ = PluginMetadata(
    name="媒体解析器",
    description="自动解析 Twitter/Pixiv/E-hentai 链接，生成预览卡片并发送媒体文件",
    usage="直接发送支持的链接即可自动解析",
    type="application",
    homepage="https://github.com/your-name/nonebot-plugin-media-parser",
    config=MediaParserConfig,
    supported_adapters={"~onebot.v11"},
)


# 消息匹配器（优先级较低，不阻断其他插件）
media_parser = on_message(priority=50, block=False)


async def process_media_file(file: MediaFile, config: MediaParserConfig) -> MessageSegment | None:
    """
    处理单个媒体文件，返回 MessageSegment

    参数:
        file: 媒体文件
        config: 配置

    返回:
        MessageSegment 或 None
    """
    data = file.data

    # 修改哈希
    if config.media_parser_modify_hash:
        data = MediaProcessor.modify_hash_for_image(data)

    # 根据类型处理
    if file.media_type == "image":
        return MessageSegment.image(data)
    elif file.media_type == "gif":
        return MessageSegment.image(data)
    elif file.media_type in ("twitter_gif", "pixiv_ugoira"):
        # Twitter GIF 或 Pixiv 动图（都是 MP4 格式）
        if config.media_parser_convert_to_gif:
            try:
                from .utils.video import mp4_to_gif

                gif_data = await mp4_to_gif(file.data)
                if config.media_parser_modify_hash:
                    gif_data = MediaProcessor.modify_hash_for_image(gif_data)
                return MessageSegment.image(gif_data)
            except Exception:
                pass
        # 转换失败或不转换，发送视频
        video_b64 = base64.b64encode(file.data).decode()
        return MessageSegment.video(f"base64://{video_b64}")
    elif file.media_type == "video":
        video_b64 = base64.b64encode(data).decode()
        return MessageSegment.video(f"base64://{video_b64}")

    return None


async def send_as_forward(
    bot: Bot,
    event: GroupMessageEvent,
    messages: list[MessageSegment],
    nickname: str = "媒体解析器",
    timeout: int = 120,
) -> None:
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
        return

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

    # 发送合并转发消息（使用较长超时，避免大文件超时后重复发送）
    await asyncio.wait_for(
        bot.call_api(
            "send_group_forward_msg",
            group_id=event.group_id,
            messages=forward_nodes,
        ),
        timeout=timeout,
    )


@media_parser.handle()
async def handle_message(bot: Bot, event: GroupMessageEvent | PrivateMessageEvent):
    """处理消息，解析其中的链接"""
    from nonebot import logger
    
    # 获取配置
    config = get_config()
    
    # 调试：输出关键配置
    logger.debug(f"[MediaParser] forward_message={config.media_parser_forward_message}, convert_to_gif={config.media_parser_convert_to_gif}")
    
    permission_checker = PermissionChecker(config)
    card_generator = CardGenerator()

    # 权限检查
    if isinstance(event, GroupMessageEvent) and not permission_checker.check_group(event):
        return

    # 获取消息文本
    text = event.get_plaintext()
    if not text:
        return

    # 检测是否需要翻译（消息中包含"翻译"二字）
    need_translate = "翻译" in text

    # 匹配链接
    matches = LinkRouter.match(text)
    if not matches:
        return

    for platform, resource_id, parser in matches:
        # 检查平台是否启用
        if not permission_checker.check_platform(platform):
            continue

        try:
            # 解析媒体信息
            media_info = await parser.parse(resource_id)

            # 翻译判断
            # 方式一：消息包含"翻译"关键词（手动翻译）
            # 方式二：自动翻译（开关开启 + 文本达到字符阈值）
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
                except Exception as e:
                    logger.error(f"[MediaParser] 翻译失败 ({platform}): {e}")

            # 收集所有要发送的消息
            messages_to_send: list[MessageSegment] = []

            # 生成预览卡片
            if config.media_parser_send_card:
                try:
                    card_image = await card_generator.generate(
                        media_info, preview_image_url=media_info.thumbnail
                    )
                    messages_to_send.append(MessageSegment.image(card_image))
                except Exception as e:
                    logger.error(f"[MediaParser] 卡片生成失败 ({platform}): {e}")

            # E-hentai 额外发送标题文字（方便复制）
            if platform == "ehentai" and media_info.title:
                title_text = media_info.title_jpn or media_info.title
                messages_to_send.append(MessageSegment.text(title_text))

            # 下载并处理媒体文件
            if config.media_parser_send_media:
                try:
                    media_files = await parser.download_media(media_info)
                    for file in media_files:
                        msg_segment = await process_media_file(file, config)
                        if msg_segment:
                            messages_to_send.append(msg_segment)
                except Exception as e:
                    logger.error(f"[MediaParser] 媒体下载失败 ({platform}): {e}")

            # 发送消息
            if not messages_to_send:
                continue

            if config.media_parser_forward_message and isinstance(event, GroupMessageEvent):
                # 使用合并转发发送
                try:
                    await send_as_forward(bot, event, messages_to_send, nickname="媒体解析", timeout=120)
                except asyncio.TimeoutError:
                    # 超时不回退，避免重复发送（协议端可能已经在处理中）
                    logger.warning("[MediaParser] 合并转发消息发送超时，可能是媒体文件过大")
                except Exception as e:
                    logger.warning(f"[MediaParser] 合并转发消息发送失败: {e}")
                    # 仅在非超时的真正失败时回退到逐条发送
                    for msg in messages_to_send:
                        try:
                            await bot.send(event, msg)
                        except Exception:
                            pass
            else:
                # 逐条发送
                for msg in messages_to_send:
                    try:
                        await bot.send(event, msg)
                    except Exception:
                        pass

        except Exception as e:
            # 解析失败
            logger.error(f"[MediaParser] 解析失败 ({platform}/{resource_id}): {e}")
