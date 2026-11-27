import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.v11 import (
    Bot as OneBotBot,
)
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent as OneBotGroupMessageEvent,
)
from nonebot.adapters.onebot.v11 import (
    Message as OneBotMessage,
)
from nonebot.adapters.onebot.v11 import (
    MessageSegment as OneBotMessageSegment,
)
from nonebot.adapters.onebot.v11 import (
    PrivateMessageEvent as OneBotPrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.exception import ActionFailed as OneBotActionFailed
from nonebot.adapters.telegram import Adapter as TelegramAdapter
from nonebot.adapters.telegram import Bot as TelegramBot
from nonebot.adapters.telegram import Message as TelegramMessage
from nonebot.adapters.telegram.config import BotConfig
from nonebot.adapters.telegram.event import (
    Event as TelegramEvent,
)
from nonebot.adapters.telegram.event import (
    ForumTopicMessageEvent,
    GroupMessageEvent,
    PrivateMessageEvent,
)
from nonebot.adapters.telegram.exception import ActionFailed, NetworkError
from nonebot.adapters.telegram.message import Entity, File, UnCombinFile
from nonebot.adapters.telegram.model import MessageEntity
from nonebot.drivers import Response
from PIL import Image

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core import telegram as tg_core
from nonebot_plugin_media_parser.core.delivery import DeliveryResult
from nonebot_plugin_media_parser.core.image_translator import (
    ImageTranslationSession,
    chunk_text,
)
from nonebot_plugin_media_parser.core.permission import PermissionChecker
from nonebot_plugin_media_parser.core.rate_limit import RateLimiter
from nonebot_plugin_media_parser.core.relay import RelayService
from nonebot_plugin_media_parser.core.telegram import (
    TELEGRAM_MEDIA_GROUP_CACHE,
    TelegramImageReader,
    TelegramMediaGroupCache,
    TelegramRelayService,
    apply_telegram_spoiler_to_message,
    apply_telegram_spoiler_to_segment,
    apply_telegram_spoiler_to_units,
    batch_telegram_units,
    extract_telegram_text,
    fits_telegram_photo,
    process_telegram_media_file,
)
from nonebot_plugin_media_parser.models.media import MediaFile, MediaInfo
from nonebot_plugin_media_parser.utils import video as video_module


def make_png(width: int = 16, height: int = 16, color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def make_gif() -> bytes:
    buf = io.BytesIO()
    img1 = Image.new("RGB", (8, 8), "red")
    img2 = Image.new("RGB", (8, 8), "blue")
    img1.save(buf, format="GIF", save_all=True, append_images=[img2], duration=50, loop=0)
    return buf.getvalue()


def make_tg_update_event(
    *,
    chat_id: int = -1001234567890,
    chat_type: str = "supergroup",
    user_id: int = 10001,
    message_id: int = 501,
    text: str | None = None,
    entities: list[dict] | None = None,
    caption: str | None = None,
    caption_entities: list[dict] | None = None,
    photo_file_id: str | None = None,
    document: dict | None = None,
    video_file_id: str | None = None,
    animation_file_id: str | None = None,
    media_group_id: str | None = None,
    is_topic_message: bool = False,
    message_thread_id: int | None = None,
    reply_to_message: dict | None = None,
    first_name: str = "Alice",
    last_name: str | None = "Smith",
    username: str | None = "alice_tg",
) -> GroupMessageEvent | ForumTopicMessageEvent | PrivateMessageEvent:
    chat: dict = {"id": chat_id, "type": chat_type}
    if chat_type == "private":
        chat["first_name"] = first_name
    else:
        chat["title"] = "Test Group"
        if is_topic_message:
            chat["is_forum"] = True

    from_user: dict = {"id": user_id, "is_bot": False, "first_name": first_name}
    if last_name is not None:
        from_user["last_name"] = last_name
    if username is not None:
        from_user["username"] = username

    msg: dict = {
        "message_id": message_id,
        "date": 1700000000,
        "chat": chat,
        "from": from_user,
    }
    if text is not None:
        msg["text"] = text
    if entities is not None:
        msg["entities"] = entities
    if caption is not None:
        msg["caption"] = caption
    if caption_entities is not None:
        msg["caption_entities"] = caption_entities
    if photo_file_id is not None:
        msg["photo"] = [
            {
                "file_id": f"{photo_file_id}_thumb",
                "file_unique_id": f"u_{photo_file_id}_thumb",
                "width": 90,
                "height": 90,
            },
            {
                "file_id": photo_file_id,
                "file_unique_id": f"u_{photo_file_id}",
                "width": 800,
                "height": 600,
            },
        ]
    if document is not None:
        msg["document"] = document
    if video_file_id is not None:
        msg["video"] = {
            "file_id": video_file_id,
            "file_unique_id": f"u_{video_file_id}",
            "width": 640,
            "height": 360,
            "duration": 5,
        }
    if animation_file_id is not None:
        msg["animation"] = {
            "file_id": animation_file_id,
            "file_unique_id": f"u_{animation_file_id}",
            "width": 320,
            "height": 240,
            "duration": 3,
        }
    if media_group_id is not None:
        msg["media_group_id"] = media_group_id
    if is_topic_message:
        msg["is_topic_message"] = True
        msg["message_thread_id"] = message_thread_id or 777
    if reply_to_message is not None:
        msg["reply_to_message"] = reply_to_message

    parsed = TelegramEvent.parse_event({"update_id": 1, "message": msg})
    assert isinstance(parsed, (GroupMessageEvent, ForumTopicMessageEvent, PrivateMessageEvent))
    return parsed


def make_real_tg_bot(
    monkeypatch,
    *,
    token: str = "999999:SECRET_BOT_TOKEN_XYZ",
    api_server: str = "https://api.telegram.org/",
    proxy: str | None = None,
    api_handler=None,
) -> tuple[TelegramBot, list[tuple[str, dict]]]:
    adapter = SimpleNamespace(
        get_name=lambda: "Telegram",
        adapter_config=SimpleNamespace(proxy=proxy),
    )
    bot = TelegramBot(
        adapter,  # type: ignore[arg-type]
        TelegramBot.get_bot_id_by_token(token),
        config=BotConfig(token=token, api_server=api_server),
    )
    calls: list[tuple[str, dict]] = []

    async def fake_base_call_api(self, api: str, **data):
        calls.append((api, data))
        if api_handler is not None:
            result = api_handler(api, data)
            if asyncio.iscoroutine(result):
                return await result
            if result is not None:
                return result
        chat_id = data.get("chat_id", -1001234567890)
        chat_type = "private" if isinstance(chat_id, int) and chat_id > 0 else "supergroup"
        base_msg = {
            "message_id": 9000 + len(calls),
            "date": 1700000001,
            "chat": {"id": int(chat_id), "type": chat_type},
        }
        if api == "send_media_group":
            medias = data.get("media") or []
            out = []
            for idx, item in enumerate(medias, start=1):
                m = {
                    **base_msg,
                    "message_id": 9000 + len(calls) * 10 + idx,
                    "media_group_id": f"out_grp_{len(calls)}",
                }
                if getattr(item, "type", None) == "photo":
                    m["photo"] = [
                        {
                            "file_id": f"out_photo_{idx}",
                            "file_unique_id": f"u_out_{idx}",
                            "width": 100,
                            "height": 100,
                        }
                    ]
                elif getattr(item, "type", None) == "document":
                    m["document"] = {
                        "file_id": f"out_doc_{idx}",
                        "file_unique_id": f"u_out_doc_{idx}",
                        "mime_type": "image/png",
                        "file_name": f"media_{idx}.png",
                    }
                out.append(m)
            return out
        if api == "get_file":
            fid = data["file_id"]
            return {
                "file_id": fid,
                "file_unique_id": f"u_{fid}",
                "file_size": 128,
                "file_path": f"photos/{fid}.png",
            }
        return {**base_msg, "text": data.get("text", "ok")}

    monkeypatch.setattr(BaseBot, "call_api", fake_base_call_api)
    return bot, calls


@pytest.fixture(autouse=True)
def reset_tg_state(monkeypatch):
    TELEGRAM_MEDIA_GROUP_CACHE.clear()
    TelegramRelayService._recording_messages.clear()
    RelayService._recording_messages.clear()
    monkeypatch.setattr(tg_core, "MEDIA_GROUP_AGGREGATE_DELAY", 0.01)


def test_plugin_metadata_and_bot_entry():
    assert plugin.__plugin_meta__.homepage == "https://github.com/WenHe233/nonebot-plugin-mediaparser"
    assert plugin.__plugin_meta__.supported_adapters == {"~onebot.v11", "~telegram"}

    import bot as bot_entry

    adapters = bot_entry.nonebot.get_adapters()
    assert "OneBot V11" in adapters
    assert "Telegram" in adapters


def test_extract_telegram_text_includes_hidden_text_links_and_deduplicates():
    msg = TelegramMessage(
        [
            Entity.text("推荐作品 "),
            Entity.text_link("点击查看", "https://www.pixiv.net/artworks/123456"),
            Entity.text(" 以及 https://x.com/user/status/999 "),
            Entity.text_link("重复链接", "https://x.com/user/status/999"),
            Entity.text_link("第二张", "https://www.pixiv.net/artworks/654321"),
        ]
    )
    extracted = extract_telegram_text(msg)
    assert "推荐作品 点击查看" in extracted
    assert "https://www.pixiv.net/artworks/123456" in extracted
    assert "https://www.pixiv.net/artworks/654321" in extracted
    assert extracted.count("https://x.com/user/status/999") == 1


def test_permission_checker_supports_onebot_and_telegram_events():
    tg_private = make_tg_update_event(chat_id=10001, chat_type="private", text="hi")
    tg_group = make_tg_update_event(chat_id=-100111, chat_type="supergroup", text="hi")
    tg_topic = make_tg_update_event(
        chat_id=-100222,
        chat_type="supergroup",
        text="hi",
        is_topic_message=True,
        message_thread_id=42,
    )
    assert isinstance(tg_topic, ForumTopicMessageEvent)

    ob_private = OneBotPrivateMessageEvent.model_validate(
        {
            "time": 1,
            "self_id": 999,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": 1,
            "user_id": 10,
            "message": OneBotMessage("hi"),
            "raw_message": "hi",
            "font": 0,
            "sender": {"user_id": 10},
        }
    )
    ob_group = OneBotGroupMessageEvent.model_validate(
        {
            "time": 1,
            "self_id": 999,
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "message_id": 2,
            "group_id": 8888,
            "user_id": 10,
            "message": OneBotMessage("hi"),
            "raw_message": "hi",
            "font": 0,
            "sender": {"user_id": 10},
        }
    )

    blacklist_checker = PermissionChecker(
        MediaParserConfig(
            media_parser_group_mode="blacklist",
            media_parser_group_list={8888},
            media_parser_telegram_group_mode="blacklist",
            media_parser_telegram_group_list={-100111},
        )
    )
    assert blacklist_checker.check_group(tg_private) is True
    assert blacklist_checker.check_group(ob_private) is True
    assert blacklist_checker.check_group(tg_group) is False
    assert blacklist_checker.check_group(tg_topic) is True
    assert blacklist_checker.check_group(ob_group) is False

    whitelist_checker = PermissionChecker(
        MediaParserConfig(
            media_parser_group_mode="whitelist",
            media_parser_group_list={8888},
            media_parser_telegram_group_mode="whitelist",
            media_parser_telegram_group_list={-100222},
        )
    )
    assert whitelist_checker.check_group(tg_private) is True
    assert whitelist_checker.check_group(tg_group) is False
    assert whitelist_checker.check_group(tg_topic) is True
    assert whitelist_checker.check_group(ob_group) is True

    # 验证 QQ 与 Telegram 群组模式及列表彼此完全独立（例如 QQ 白名单 + Telegram 黑名单）
    mixed_checker = PermissionChecker(
        MediaParserConfig(
            media_parser_group_mode="whitelist",
            media_parser_group_list=set(),  # QQ 白名单为空 -> QQ 群全部拒绝
            media_parser_telegram_group_mode="blacklist",
            media_parser_telegram_group_list={-100111},  # TG 仅拉黑 -100111 -> -100222 允许
        )
    )
    assert mixed_checker.check_group(ob_group) is False
    assert mixed_checker.check_group(tg_group) is False
    assert mixed_checker.check_group(tg_topic) is True


def test_fits_telegram_photo_checks_size_dimension_sum_and_aspect_ratio():
    normal = make_png(800, 600)
    assert fits_telegram_photo(normal) is True

    too_tall = make_png(600, 9500)  # width + height = 10100 > 10000
    assert fits_telegram_photo(too_tall) is False

    extreme_wide = make_png(2100, 100)  # 2100 > 20 * 100
    assert fits_telegram_photo(extreme_wide) is False

    oversized_bytes = normal + b"\x00" * (10 * 1024 * 1024)
    assert fits_telegram_photo(oversized_bytes) is False

    assert fits_telegram_photo(b"not-an-image") is False


@pytest.mark.asyncio
async def test_process_telegram_media_file_conversions_and_unique_names(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_modify_hash=True,
        media_parser_convert_to_gif=True,
        media_parser_timeout=5,
    )

    normal_png = make_png(20, 20)
    seg_photo = await process_telegram_media_file(
        MediaFile(filename="dup.png", data=normal_png, media_type="image"),
        cfg,
        index=1,
    )
    assert seg_photo is not None and seg_photo.type == "photo"
    assert seg_photo.data["file"][0] == "media_1.png"
    assert seg_photo.data["file"][1] != normal_png

    tall_png = make_png(600, 9600)
    seg_doc = await process_telegram_media_file(
        MediaFile(filename="dup.png", data=tall_png, media_type="image"),
        cfg,
        index=2,
    )
    assert seg_doc is not None and seg_doc.type == "document"
    assert seg_doc.data["file"][0] == "media_2.png"

    raw_gif = make_gif()
    seg_gif = await process_telegram_media_file(
        MediaFile(filename="anim.gif", data=raw_gif, media_type="gif"),
        cfg,
        index=3,
    )
    assert seg_gif is not None and seg_gif.type == "animation"
    assert seg_gif.data["file"][0] == "media_3.gif"

    async def fake_mp4_to_gif(data, **kwargs):
        return raw_gif

    monkeypatch.setattr(video_module, "mp4_to_gif", fake_mp4_to_gif)
    seg_ugoira = await process_telegram_media_file(
        MediaFile(filename="ugoira.mp4", data=b"mp4-bytes", media_type="pixiv_ugoira"),
        cfg,
        index=4,
    )
    assert seg_ugoira is not None and seg_ugoira.type == "animation"
    assert seg_ugoira.data["file"][0] == "media_4.gif"

    async def fail_mp4_to_gif(data, **kwargs):
        raise RuntimeError("ffmpeg missing")

    monkeypatch.setattr(video_module, "mp4_to_gif", fail_mp4_to_gif)
    seg_fallback = await process_telegram_media_file(
        MediaFile(filename="tw.mp4", data=b"mp4-bytes", media_type="twitter_gif"),
        cfg,
        index=5,
    )
    assert seg_fallback is not None and seg_fallback.type == "animation"
    assert seg_fallback.data["file"][0] == "media_5.mp4"
    assert seg_fallback.data["file"][1].startswith(b"mp4-bytes")

    seg_video = await process_telegram_media_file(
        MediaFile(filename="clip.mp4", data=b"video-bytes", media_type="video"),
        cfg,
        index=6,
    )
    assert seg_video is not None and seg_video.type == "video"
    assert seg_video.data["file"][0] == "media_6.mp4"


@pytest.mark.asyncio
async def test_send_media_group_adapter_multipart_keys_do_not_collide(monkeypatch):
    """验证真实 TelegramAdapter._call_api 处理多图相册时 files 字典不会因同名被覆盖。"""
    captured_requests = []

    adapter = object.__new__(TelegramAdapter)
    adapter.adapter_config = SimpleNamespace(proxy=None)

    async def fake_request(request):
        captured_requests.append(request)
        return Response(200, content=json.dumps({"ok": True, "result": []}).encode("utf-8"))

    adapter.request = fake_request  # type: ignore[method-assign]
    bot = TelegramBot(
        adapter,
        "123456",
        config=BotConfig(token="123456:TEST_TOKEN"),
    )

    cfg = MediaParserConfig(media_parser_modify_hash=False)
    segs = []
    for i in range(1, 4):
        seg = await process_telegram_media_file(
            MediaFile(filename="same_name.png", data=make_png(10 + i, 10), media_type="image"),
            cfg,
            index=i,
        )
        assert seg is not None
        segs.append(seg)

    batches = batch_telegram_units(segs)
    assert len(batches) == 1
    await bot.send_to(-10012345, batches[0])

    assert len(captured_requests) == 1
    files = captured_requests[0].files
    assert files is not None
    assert [name for name, _ in files] == ["media_1.png", "media_2.png", "media_3.png"]
    assert len({info[1] for _, info in files}) == 3


@pytest.mark.asyncio
async def test_forum_topic_link_parse_sends_card_reply_and_splits_12_photos_into_albums(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_rate_limit_enabled=False,
        media_parser_modify_hash=False,
        media_parser_ehentai_enabled=True,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    fake_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="ehentai",
                resource_id="123/abc",
                url="https://e-hentai.org/g/123/abc/",
                title="English Title",
                title_jpn="日本語タイトル",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename=f"{i}.png", data=make_png(20 + i, 20), media_type="image")
                for i in range(12)
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("ehentai", "123/abc", fake_parser)] if "e-hentai.org" in text else [],
    )
    tall_card = make_png(800, 9500)  # 超长卡片 -> 自动降级为 send_document
    monkeypatch.setattr(plugin.CardGenerator, "generate", AsyncMock(return_value=tall_card))

    bot, calls = make_real_tg_bot(monkeypatch)
    ev = make_tg_update_event(
        chat_id=-1009876543210,
        chat_type="supergroup",
        message_id=321,
        is_topic_message=True,
        message_thread_id=888,
        text="来看看",
        entities=[
            {
                "type": "text_link",
                "offset": 0,
                "length": 3,
                "url": "https://e-hentai.org/g/123/abc/",
            }
        ],
    )

    await plugin.handle_message(bot, ev)

    assert [api for api, _ in calls] == [
        "send_document",
        "send_media_group",
        "send_media_group",
    ]
    first_api, first_data = calls[0]
    assert first_api == "send_document"
    assert first_data["chat_id"] == -1009876543210
    assert first_data["message_thread_id"] == 888
    assert first_data["caption"] == "日本語タイトル"
    assert first_data["reply_parameters"].message_id == 321
    assert first_data["reply_parameters"].allow_sending_without_reply is True

    _, second_data = calls[1]
    assert second_data["message_thread_id"] == 888
    assert second_data["reply_parameters"] is None
    assert len(second_data["media"]) == 10

    _, third_data = calls[2]
    assert third_data["message_thread_id"] == 888
    assert len(third_data["media"]) == 2


@pytest.mark.asyncio
async def test_album_action_failed_falls_back_per_item_while_timeout_stays_unknown(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    ev = make_tg_update_event(chat_id=-100555, message_id=77, text="https://x.com/a/status/1")

    def reject_album_and_one_photo(api, data):
        if api == "send_media_group":
            raise ActionFailed("Bad Request: MEDIA_GROUP_INVALID")
        if api == "send_photo" and data["photo"][0] == "media_2.png":
            raise ActionFailed("Bad Request: PHOTO_INVALID_DIMENSIONS")
        return None

    bot, calls = make_real_tg_bot(monkeypatch, api_handler=reject_album_and_one_photo)
    units = [
        File.photo(("media_1.png", make_png(20, 20))),
        File.photo(("media_2.png", make_png(21, 20))),
        File.photo(("media_3.png", make_png(22, 20))),
    ]
    res = await tg_core.dispatch_telegram_units(
        bot, ev, units, platform="twitter", resource_id="1"
    )
    assert res == DeliveryResult(sent=2, failed=1)
    assert [api for api, _ in calls] == [
        "send_media_group",
        "send_photo",
        "send_photo",
        "send_photo",
        "send_message",
    ]
    assert calls[1][1]["reply_parameters"].message_id == 77
    assert "部分发送失败：2 条已发送，1 条失败" in calls[-1][1]["text"]

    def timeout_album(api, data):
        if api == "send_media_group":
            raise NetworkError("HTTP request timed out")
        return None

    bot2, calls2 = make_real_tg_bot(monkeypatch, api_handler=timeout_album)
    res2 = await tg_core.dispatch_telegram_units(
        bot2, ev, units, platform="twitter", resource_id="1"
    )
    assert res2 == DeliveryResult(unknown=3)
    assert [api for api, _ in calls2] == ["send_media_group", "send_message"]
    assert "发送结果未知" in calls2[-1][1]["text"]


@pytest.mark.asyncio
async def test_image_translation_album_sibling_aggregation_and_reply_to_cached_album(
    monkeypatch, tmp_path
):
    cfg = MediaParserConfig(
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="sk-test",
        media_parser_rate_limit_db_path=str(tmp_path / "rl.db"),
        media_parser_rate_limit_hourly=2,
        media_parser_proxy="http://127.0.0.1:7890",
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)

    images_by_id = {
        "p1": make_png(12, 12, "red"),
        "p2": make_png(14, 14, "green"),
        "p3": make_png(16, 16, "blue"),
    }
    seen_proxies: list[object] = []

    class FakeStreamResponse:
        def __init__(self, payload: bytes, status_code: int = 200):
            self._payload = payload
            self.status_code = status_code

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield self._payload[:10]
            yield self._payload[10:]

    class FakeAsyncClient:
        def __init__(self, *, timeout=None, proxy=None, **kwargs):
            seen_proxies.append(proxy)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            for fid, raw in images_by_id.items():
                if f"/{fid}.png" in url:
                    return FakeStreamResponse(raw)
            return FakeStreamResponse(b"", status_code=404)

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", FakeAsyncClient)
    translate_mock = AsyncMock(side_effect=["第一张译文", "第二张译文", "第三张译文"])
    monkeypatch.setattr(ImageTranslationSession, "_request", translate_mock)

    bot, calls = make_real_tg_bot(monkeypatch, proxy="http://127.0.0.1:10809")

    # 模拟乱序并发到达的 3 图相册：102、103 无标题（空文本），101 带 caption="翻译图片"
    ev2 = make_tg_update_event(
        chat_id=-100777,
        message_id=102,
        photo_file_id="p2",
        media_group_id="album_abc",
    )
    ev1 = make_tg_update_event(
        chat_id=-100777,
        message_id=101,
        caption="翻译图片",
        photo_file_id="p1",
        media_group_id="album_abc",
    )
    ev3 = make_tg_update_event(
        chat_id=-100777,
        message_id=103,
        photo_file_id="p3",
        media_group_id="album_abc",
    )

    try:
        await asyncio.gather(
            plugin.handle_message(bot, ev2),
            plugin.handle_message(bot, ev1),
            plugin.handle_message(bot, ev3),
        )
        assert translate_mock.await_count == 3
        assert all(p == "http://127.0.0.1:10809" for p in seen_proxies)
        sent_texts = [data["text"] for api, data in calls if api == "send_message"]
        assert sent_texts == [
            "图片 1\n第一张译文",
            "图片 2\n第二张译文",
            "图片 3\n第三张译文",
        ]

        # 回复相册中的第 2 张图片触发 `翻译图片`，应按序还原整组 3 张图片
        calls.clear()
        translate_mock.reset_mock()
        translate_mock.side_effect = ["重译1", "重译2", "重译3"]
        reply_ev = make_tg_update_event(
            chat_id=-100777,
            message_id=200,
            text="翻译图片",
            reply_to_message={
                "message_id": 102,
                "date": 1700000000,
                "chat": {"id": -100777, "type": "supergroup", "title": "Test Group"},
                "from": {"id": 10001, "is_bot": False, "first_name": "Alice"},
                "media_group_id": "album_abc",
                "photo": [
                    {
                        "file_id": "p2",
                        "file_unique_id": "u_p2",
                        "width": 100,
                        "height": 100,
                    }
                ],
            },
        )
        await plugin.handle_message(bot, reply_ev)
        assert translate_mock.await_count == 3
        assert [data["text"] for api, data in calls if api == "send_message"] == [
            "图片 1\n重译1",
            "图片 2\n重译2",
            "图片 3\n重译3",
        ]

        # 第 3 次请求命中每小时上限 2 次
        calls.clear()
        translate_mock.reset_mock()
        await plugin.handle_message(bot, reply_ev)
        translate_mock.assert_not_called()
        assert any("每小时" in data.get("text", "") for api, data in calls if api == "send_message")
    finally:
        await limiter.aclose()


@pytest.mark.asyncio
async def test_image_reader_document_mime_filtering_size_caps_and_token_redaction(
    monkeypatch, caplog
):
    secret_token = "888888:ULTRA_SECRET_TG_TOKEN_DO_NOT_LEAK"
    cfg = MediaParserConfig(
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="sk-test",
        media_parser_rate_limit_enabled=False,
        media_parser_proxy="http://127.0.0.1:7890",
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    # 1. 非图片类 document（application/pdf / .pdf 后缀）应直接跳过下载，提示未找到可翻译图片
    def pdf_or_png_api(api, data):
        if api == "get_file" and data["file_id"] == "doc_pdf_1":
            return {
                "file_id": "doc_pdf_1",
                "file_unique_id": "u_pdf",
                "file_size": 4096,
                "file_path": "documents/report.pdf",
            }
        return None

    bot, calls = make_real_tg_bot(
        monkeypatch, token=secret_token, proxy=None, api_handler=pdf_or_png_api
    )
    pdf_ev = make_tg_update_event(
        chat_id=10001,
        chat_type="private",
        caption="翻译图片",
        document={
            "file_id": "doc_pdf_1",
            "file_unique_id": "u_pdf",
            "file_name": "report.pdf",
            "mime_type": "application/pdf",
        },
    )
    await plugin.handle_message(bot, pdf_ev)
    assert any("未找到可翻译的图片" in data.get("text", "") for api, data in calls if api == "send_message")

    # 2. 单图超过 32 MiB 限制 + 下载网络错误时绝不泄露 Bot Token
    class FailingClient:
        def __init__(self, *, proxy=None, **kwargs):
            assert proxy == "http://127.0.0.1:7890"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            request = httpx.Request(method, url)
            raise httpx.ConnectError(f"failed connecting to {url}", request=request)

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", FailingClient)
    img_doc_ev = make_tg_update_event(
        chat_id=10001,
        chat_type="private",
        caption="翻译图片",
        document={
            "file_id": "doc_png_1",
            "file_unique_id": "u_png",
            "file_name": "raw.png",
            "mime_type": "image/png",
        },
    )
    with caplog.at_level("WARNING"):
        reader = TelegramImageReader(bot, cfg)
        cands = [c async for c in reader.candidates(img_doc_ev)]
        assert len(cands) == 1
        with pytest.raises(RuntimeError) as exc_info:
            await reader.read(cands[0])
        assert secret_token not in str(exc_info.value)
    assert secret_token not in caplog.text

    # 3. 32 MiB 单图上限校验
    def oversized_get_file(api, data):
        if api == "get_file":
            return {
                "file_id": data["file_id"],
                "file_unique_id": "u_big",
                "file_size": 33 * 1024 * 1024,
                "file_path": "documents/big.png",
            }
        return None

    bot_big, _ = make_real_tg_bot(monkeypatch, token=secret_token, api_handler=oversized_get_file)
    reader_big = TelegramImageReader(bot_big, cfg)
    with pytest.raises(ValueError, match="32 MiB"):
        await reader_big.read(cands[0])


def test_media_group_cache_eviction_and_ttl():
    now = [100.0]
    cache = TelegramMediaGroupCache(max_groups=2, ttl_seconds=60.0, clock=lambda: now[0])
    cache.record_segments(-1001, "g1", [File.photo("f1")], message_id=1)
    cache.record_segments(-1001, "g2", [File.photo("f2")], message_id=2)
    cache.record_segments(-1001, "g3", [File.photo("f3")], message_id=3)
    assert cache.get_segments(-1001, "g1") == []
    assert len(cache.get_segments(-1001, "g2")) == 1
    assert len(cache.get_segments(-1001, "g3")) == 1

    now[0] = 200.0
    assert cache.get_segments(-1001, "g2") == []
    assert cache.get_segments(-1001, "g3") == []


def test_chunk_text_and_onebot_relay_ignores_negative_telegram_groups():
    assert chunk_text("abcdefghij", size=4) == ["abcd", "efgh", "ij"]
    assert chunk_text("", size=4) == []

    only_tg_groups = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={1},
        media_parser_relay_target_group_ids={-1001234567890},
        media_parser_telegram_relay_target_group_ids={-1001234567890},
        media_parser_telegram_relay_target_private_ids={99901},
    )
    assert RelayService(only_tg_groups).has_targets() is False
    assert TelegramRelayService(only_tg_groups).has_targets() is True

    only_qq_targets = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={1},
        media_parser_relay_target_group_ids={888888},
        media_parser_relay_target_private_ids={99901},
    )
    assert RelayService(only_qq_targets).has_targets() is True
    assert TelegramRelayService(only_qq_targets).has_targets() is False


@pytest.mark.asyncio
async def test_telegram_relay_realtime_unique_hash_and_recording_isolation(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    raw_photo = make_png(24, 24, "purple")

    class RelayDownloadClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            class _Resp:
                status_code = 200

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return False

                async def aiter_bytes(self_inner):
                    yield raw_photo

            return _Resp()

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", RelayDownloadClient)

    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={777},
        media_parser_relay_target_group_ids={888888},
        media_parser_telegram_relay_source_user_id={777},
        media_parser_telegram_relay_target_group_ids={-100111, -100222},
        media_parser_telegram_relay_target_private_ids={99901},
        media_parser_modify_hash=True,
        media_parser_relay_unique_image=True,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    fake_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="42",
                url="https://x.com/u/status/42",
                title="Tweet",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(18, 18, "yellow"), media_type="image"),
                MediaFile(filename="2.png", data=make_png(19, 18, "cyan"), media_type="image"),
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "42", fake_parser)] if "x.com/u/status/42" in text else [],
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(100, 80, "white"))
    )

    bot, calls = make_real_tg_bot(monkeypatch)

    # 1. 实时私聊转发（带图片），验证：只发负数群 + 私聊，忽略正数 QQ 群，且两个负数群收到不同哈希的图片
    rt_event = make_tg_update_event(
        chat_id=777,
        chat_type="private",
        user_id=777,
        caption="原图分享",
        photo_file_id="relay_src_photo",
    )
    await plugin.handle_message(bot, rt_event)

    photo_calls = [(api, data) for api, data in calls if api == "send_photo"]
    assert [data["chat_id"] for _, data in photo_calls] == [-100222, -100111, 99901]
    hash_g1 = hashlib.sha256(photo_calls[0][1]["photo"][1]).hexdigest()
    hash_g2 = hashlib.sha256(photo_calls[1][1]["photo"][1]).hexdigest()
    orig_hash = hashlib.sha256(raw_photo).hexdigest()
    assert hash_g1 != orig_hash
    assert hash_g2 != orig_hash
    assert hash_g1 != hash_g2

    # 2. `合并转发` ... `end` 录制模式，验证与 OneBot RelayService 录制池互不干扰，且解析产物按相册批量转发
    calls.clear()
    ob_relay = RelayService(cfg)
    assert ob_relay.start_recording(777) is True
    ob_relay.append_recording_message(777, OneBotMessage("onebot-msg"))

    start_ev = make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="合并转发")
    rec_ev = make_tg_update_event(
        chat_id=777,
        chat_type="private",
        user_id=777,
        text="https://x.com/u/status/42",
    )
    end_ev = make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="end")

    await plugin.handle_message(bot, start_ev)
    assert ob_relay.is_recording(777) is True
    await plugin.handle_message(bot, rec_ev)
    await plugin.handle_message(bot, end_ev)

    # OneBot 侧录制内容完好无损
    assert [str(m) for m in ob_relay.finish_recording(777)] == ["onebot-msg"]

    # Telegram 侧：开始提示 + 3 个目标转发原文本 + 3 个目标转发卡片 + 3 个目标转发双图相册 + 完成提示 ("已合并转发")
    media_group_targets = [
        data["chat_id"] for api, data in calls if api == "send_media_group"
    ]
    assert media_group_targets == [-100222, -100111, 99901]
    source_confirmations = [
        data["text"]
        for api, data in calls
        if api == "send_message" and data["chat_id"] == 777
    ]
    assert source_confirmations == ["开始记录合并转发消息，输入end结束", "已合并转发"]


@pytest.mark.asyncio
async def test_outgoing_album_cached_for_reply_translation_and_128mb_total_cap(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="sk-test",
        media_parser_rate_limit_enabled=False,
        media_parser_modify_hash=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    # 1. Bot 发送相册后，record_outgoing 自动缓存 (chat_id, out_grp_1)，用户回复其中一张即可翻译整组
    bot, calls = make_real_tg_bot(monkeypatch)
    trigger_ev = make_tg_update_event(chat_id=-100333, message_id=10, text="https://x.com/a/status/1")
    await tg_core.dispatch_telegram_units(
        bot,
        trigger_ev,
        [
            File.photo(("media_1.png", make_png(12, 12, "red"))),
            File.photo(("media_2.png", make_png(14, 14, "blue"))),
        ],
        platform="twitter",
        resource_id="1",
    )
    sent_album_msg_id = 9011  # make_real_tg_bot 为第 1 次 call (send_media_group) 生成的 message_id
    assert TELEGRAM_MEDIA_GROUP_CACHE.find_group_id(-100333, sent_album_msg_id) == "out_grp_1"

    out_imgs = {
        "out_photo_1": make_png(12, 12, "red"),
        "out_photo_2": make_png(14, 14, "blue"),
    }

    class OutgoingStreamClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            payload = out_imgs["out_photo_1"] if "out_photo_1" in url else out_imgs["out_photo_2"]

            class _Resp:
                status_code = 200

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return False

                async def aiter_bytes(self_inner):
                    yield payload

            return _Resp()

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", OutgoingStreamClient)
    monkeypatch.setattr(
        ImageTranslationSession,
        "_request",
        AsyncMock(side_effect=["出站图1译文", "出站图2译文"]),
    )
    calls.clear()
    # 即使 reply_to_message 未携带 media_group_id，也能通过 message_id 关联整组相册
    reply_ev = make_tg_update_event(
        chat_id=-100333,
        message_id=20,
        text="翻译图片",
        reply_to_message={
            "message_id": sent_album_msg_id,
            "date": 1700000002,
            "chat": {"id": -100333, "type": "supergroup", "title": "Test Group"},
            "from": {"id": 999999, "is_bot": True, "first_name": "Bot"},
            "photo": [
                {
                    "file_id": "out_photo_1",
                    "file_unique_id": "u_out_1",
                    "width": 100,
                    "height": 100,
                }
            ],
        },
    )
    await plugin.handle_message(bot, reply_ev)
    assert [data["text"] for api, data in calls if api == "send_message"] == [
        "图片 1\n出站图1译文",
        "图片 2\n出站图2译文",
    ]

    # 2. 验证 128 MiB 累计下载预算上限
    reader = TelegramImageReader(bot, cfg)
    reader._total_bytes = TelegramImageReader.MAX_TOTAL_BYTES - 5
    with pytest.raises(ValueError, match="大小限制"):
        await reader.read(tg_core.ImageCandidate(segment=File.photo("out_photo_1")))


@pytest.mark.asyncio
async def test_self_message_ignored_and_negative_group_exempt_from_rate_limit(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_telegram_group_mode="blacklist",
        media_parser_telegram_group_list={-100999},
        media_parser_rate_limit_enabled=True,
        media_parser_telegram_rate_limit_exempt_groups={-100888},
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    limiter = SimpleNamespace(
        is_exempt=RateLimiter(cfg).is_exempt,
        check_and_count=AsyncMock(),
    )
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)

    bot, calls = make_real_tg_bot(monkeypatch, token="999999:TEST_TOKEN")

    # 1. Bot 自身消息直接忽略
    self_ev = make_tg_update_event(
        chat_id=-100888,
        user_id=999999,
        text="https://x.com/a/status/1",
    )
    await plugin.handle_message(bot, self_ev)
    assert calls == []

    # 2. 黑名单负数群直接忽略
    blocked_ev = make_tg_update_event(
        chat_id=-100999,
        user_id=10001,
        text="https://x.com/a/status/1",
    )
    await plugin.handle_message(bot, blocked_ev)
    assert calls == []

    # 3. 负数豁免群跳过配额计数
    fake_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="1",
                url="https://x.com/a/status/1",
                title="T",
            )
        ),
        download_media=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(plugin.LinkRouter, "match", lambda text: [("twitter", "1", fake_parser)])
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(40, 40))
    )
    exempt_ev = make_tg_update_event(
        chat_id=-100888,
        user_id=10001,
        text="https://x.com/a/status/1",
    )
    await plugin.handle_message(bot, exempt_ev)
    limiter.check_and_count.assert_not_called()
    assert [api for api, _ in calls] == ["send_photo"]


@pytest.mark.asyncio
async def test_spoiler_segments_and_real_telegram_bot_api_calls_and_http_payloads(monkeypatch):
    """验证真实 TelegramBot.send / send_to 与 TelegramAdapter._call_api 对单文件及相册 Spoiler 的完整序列化。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    # 1. 非 photo/video/animation 媒体段绝不设置 has_spoiler
    for non_spoiler_seg in (
        File.document(("doc.png", make_png(600, 9600))),
        File.voice(("v.ogg", b"ogg")),
        File.audio(("a.mp3", b"mp3")),
        UnCombinFile.sticker(("s.webp", b"webp")),
        UnCombinFile("sticker", {"file": "stk_id", "has_spoiler": True}),
        UnCombinFile.video_note(("vn.mp4", b"mp4")),
        UnCombinFile("video_note", {"file": "vn_id", "has_spoiler": True}),
    ):
        rewritten = apply_telegram_spoiler_to_segment(non_spoiler_seg)
        assert "has_spoiler" not in rewritten.data

    # 2. 真实 TelegramAdapter._call_api HTTP 请求体校验（在 monkeypatch BaseBot.call_api 之前执行，确保 multipart/json 序列化完整走到底层）
    ev = make_tg_update_event(chat_id=-100444, message_id=88, text="https://x.com/u/status/1")
    captured_requests = []
    adapter = object.__new__(TelegramAdapter)
    adapter.adapter_config = SimpleNamespace(proxy=None)

    async def fake_request(request):
        captured_requests.append(request)
        url_str = str(request.url)
        if url_str.endswith("/sendMediaGroup"):
            return Response(200, content=json.dumps({"ok": True, "result": []}).encode("utf-8"))
        msg_payload = {
            "message_id": 1,
            "date": 1700000000,
            "chat": {"id": -100444, "type": "supergroup"},
            "text": "ok",
        }
        return Response(200, content=json.dumps({"ok": True, "result": msg_payload}).encode("utf-8"))

    adapter.request = fake_request  # type: ignore[method-assign]
    real_http_bot = TelegramBot(adapter, "123456", config=BotConfig(token="123456:TEST_TOKEN"))

    await tg_core.dispatch_telegram_units(
        real_http_bot,
        ev,
        [
            TelegramMessage([File.photo(("c.png", make_png(20, 20))), Entity.text("标题")]),
            File.photo(("p1.png", make_png(20, 20))),
            File.photo(("p2.png", make_png(22, 20))),
            File.animation(("a.gif", make_gif())),
            File.video(("v.mp4", b"mp4")),
            Entity.text("正文"),
        ],
        platform="twitter",
        resource_id="1",
        spoiler=True,
    )
    assert len(captured_requests) == 5
    assert json.loads(captured_requests[0].data["has_spoiler"]) is True
    assert json.loads(captured_requests[0].data["caption_entities"]) == [
        {"type": "spoiler", "offset": 0, "length": 2}
    ]
    media_json = json.loads(captured_requests[1].data["media"])
    assert [m["has_spoiler"] for m in media_json] == [True, True]
    assert json.loads(captured_requests[2].data["has_spoiler"]) is True
    assert json.loads(captured_requests[3].data["has_spoiler"]) is True
    assert json.loads(captured_requests[4].json["entities"]) == [
        {"type": "spoiler", "offset": 0, "length": 2}
    ]

    # 3. 真实 TelegramBot + BaseBot.call_api 拦截：验证 send_photo / send_video / send_animation / send_media_group / send_document / send_message
    bot, calls = make_real_tg_bot(monkeypatch)

    card_msg = TelegramMessage(
        [
            File.photo(("card.png", make_png(40, 40))),
            Entity.text("🎉画廊标题"),
        ]
    )
    oversized_doc_with_caption = TelegramMessage(
        [
            File.document(("tall_card.png", make_png(600, 9600))),
            Entity.text("超长卡标题"),
        ]
    )
    units = [
        card_msg,
        oversized_doc_with_caption,
        File.photo(("p1.png", make_png(20, 20))),
        File.video(("v1.mp4", b"video-bytes")),
        File.animation(("a1.gif", make_gif())),
        File.video(("v_single.mp4", b"single-video-bytes")),
        File.document(("d1.png", make_png(600, 9600))),
        File.document(("d2.png", make_png(601, 9600))),
        Entity.text("独立剧透文本 🚀"),
    ]

    res = await tg_core.dispatch_telegram_units(
        bot,
        ev,
        units,
        platform="twitter",
        resource_id="1",
        spoiler=True,
    )
    assert res.status == "success"
    assert [api for api, _ in calls] == [
        "send_photo",
        "send_document",
        "send_media_group",
        "send_animation",
        "send_video",
        "send_media_group",
        "send_message",
    ]

    # 单张卡片 photo：必须通过顶层 kwargs 传入 has_spoiler=True，且 caption_entities 为 spoiler（含 UTF-16 emoji 长度）
    _, photo_data = calls[0]
    assert photo_data["has_spoiler"] is True
    assert photo_data["caption"] == "🎉画廊标题"
    assert photo_data["caption_entities"] == [
        MessageEntity(type="spoiler", offset=0, length=len("🎉画廊标题".encode("utf-16-le")) // 2)
    ]

    # 超限降级单张 document：绝不传 has_spoiler，但 caption 仍为 spoiler
    _, doc_data = calls[1]
    assert doc_data.get("has_spoiler") is None
    assert "has_spoiler" not in {k: v for k, v in doc_data.items() if v is not None}
    assert doc_data["caption"] == "超长卡标题"
    assert doc_data["caption_entities"] == [
        MessageEntity(type="spoiler", offset=0, length=len("超长卡标题"))
    ]

    # photo + video 相册：send_media_group 顶层无 has_spoiler，每个 InputMedia 分项 has_spoiler=True
    _, album_data = calls[2]
    assert "has_spoiler" not in album_data
    assert len(album_data["media"]) == 2
    assert all(item.has_spoiler is True for item in album_data["media"])

    # 单张 animation 与单条 video：均收到顶层 has_spoiler=True
    assert calls[3][1]["has_spoiler"] is True
    assert calls[4][1]["has_spoiler"] is True

    # 多文档 send_media_group：InputMediaDocument 校验通过且不含 has_spoiler
    _, doc_group_data = calls[5]
    assert len(doc_group_data["media"]) == 2
    assert all(not hasattr(item, "has_spoiler") for item in doc_group_data["media"])

    # 独立文本 send_message：entities 为 MessageEntity(type="spoiler")
    _, text_data = calls[6]
    expected_utf16_len = len("独立剧透文本 🚀".encode("utf-16-le")) // 2
    assert text_data["text"] == "独立剧透文本 🚀"
    assert text_data["entities"] == [
        MessageEntity(type="spoiler", offset=0, length=expected_utf16_len)
    ]

    # 4. 相册 ActionFailed 回退单发时，每条单图仍保留 has_spoiler=True，且失败提示不加遮罩
    def reject_album_and_second(api, data):
        if api == "send_media_group":
            raise ActionFailed("Bad Request: MEDIA_GROUP_INVALID")
        if api == "send_photo" and data["photo"][0] == "media_2.png":
            raise ActionFailed("Bad Request: PHOTO_INVALID_DIMENSIONS")
        return None

    fallback_bot, fb_calls = make_real_tg_bot(monkeypatch, api_handler=reject_album_and_second)
    fb_album = TelegramMessage(
        [
            File.photo(("media_1.png", make_png(20, 20)), has_spoiler=True),
            File.photo(("media_2.png", make_png(21, 20)), has_spoiler=True),
            Entity.spoiler("相册标题"),
        ]
    )
    fb_res = await tg_core.dispatch_telegram_units(
        fallback_bot, ev, [fb_album], platform="twitter", resource_id="99", spoiler=True
    )
    assert fb_res == DeliveryResult(sent=1, failed=1)
    assert [api for api, _ in fb_calls] == [
        "send_media_group",
        "send_photo",
        "send_photo",
        "send_message",
    ]
    assert fb_calls[1][1]["has_spoiler"] is True
    assert fb_calls[1][1]["caption_entities"] == [
        MessageEntity(type="spoiler", offset=0, length=4)
    ]
    assert fb_calls[2][1]["has_spoiler"] is True
    # 投递异常汇报保持明文（不加 spoiler）
    assert "部分发送失败" in fb_calls[3][1]["text"]
    assert fb_calls[3][1]["entities"] is None

    # 5. spoiler=False 时不传任何额外 kwargs，兼容仅接受 (event, msg) 签名的简易 Mock Bot
    sent_simple = []

    class StrictSignatureMockBot:
        async def send(self, event_arg, msg_arg):
            sent_simple.append((event_arg, msg_arg))
            return {"message_id": 1}

    strict_res = await tg_core.dispatch_telegram_units(
        StrictSignatureMockBot(),  # type: ignore[arg-type]
        ev,
        [File.photo(("p.png", make_png(16, 16))), Entity.text("hi")],
        platform="twitter",
        spoiler=False,
    )
    assert strict_res.status == "success"
    assert len(sent_simple) == 2


@pytest.mark.asyncio
async def test_normal_telegram_spoiler_switch_and_notice_scope_isolation(monkeypatch, tmp_path):
    """验证 MEDIA_PARSER_TELEGRAM_SPOILER 覆盖解析/拼图/图片翻译，保持限速与失败提示明文，且不影响 Relay。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    cfg = MediaParserConfig(
        media_parser_telegram_spoiler=True,
        media_parser_telegram_relay_spoiler=False,
        media_parser_ehentai_enabled=True,
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="sk-test",
        media_parser_modify_hash=False,
        media_parser_rate_limit_enabled=True,
        media_parser_rate_limit_per_message=1,
        media_parser_rate_limit_hourly=2,
        media_parser_rate_limit_db_path=str(tmp_path / "spoiler_rl.db"),
        media_parser_relay_enabled=True,
        media_parser_telegram_relay_source_user_id={777},
        media_parser_telegram_relay_target_group_ids={-100999},
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)

    eh_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="ehentai",
                resource_id="100/abc",
                url="https://e-hentai.org/g/100/abc/",
                title="EH Title",
                title_jpn="日本語EHタイトル",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(20, 20), media_type="image"),
                MediaFile(filename="2.png", data=make_png(22, 20), media_type="image"),
                MediaFile(filename="tall.png", data=make_png(600, 9600), media_type="image"),
                MediaFile(filename="anim.gif", data=make_gif(), media_type="gif"),
                MediaFile(filename="vid.mp4", data=b"mp4-video", media_type="video"),
            ]
        ),
    )
    failing_parser = SimpleNamespace(
        parse=AsyncMock(side_effect= TimeoutError("upstream timed out")),
        download_media=AsyncMock(return_value=[]),
    )

    def match_links(text: str):
        out = []
        if "e-hentai.org/g/100/abc" in text:
            out.append(("ehentai", "100/abc", eh_parser))
        if "x.com/fail/status/2" in text:
            out.append(("twitter", "2", failing_parser))
        return out

    monkeypatch.setattr(plugin.LinkRouter, "match", match_links)
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(80, 60))
    )
    monkeypatch.setattr(
        ImageTranslationSession,
        "_request",
        AsyncMock(side_effect=["图1译文", "图2译文", "长图译文", "动图译文"]),
    )

    bot, calls = make_real_tg_bot(monkeypatch)

    try:
        # 1. 群消息含 2 个链接（触发单条上限提示 = 明文）+ 翻译图片：
        #    第 1 个链接正常解析并全部加遮罩（超限图除外），单条上限提示保持明文
        ev = make_tg_update_event(
            chat_id=-100555,
            user_id=20001,
            message_id=11,
            text="翻译图片 https://e-hentai.org/g/100/abc/ https://x.com/fail/status/2",
        )
        await plugin.handle_message(bot, ev)

        # 第 1 条为单条链接上限提示 -> 明文（entities is None）
        assert calls[0][0] == "send_message"
        assert "单条消息最多解析 1 个链接" in calls[0][1]["text"]
        assert calls[0][1]["entities"] is None

        # 卡片 send_photo -> has_spoiler=True + 标题 spoiler
        assert calls[1][0] == "send_photo"
        assert calls[1][1]["has_spoiler"] is True
        assert calls[1][1]["caption"] == "日本語EHタイトル"
        assert calls[1][1]["caption_entities"][0].type == "spoiler"

        # 双图相册 send_media_group -> 每个 InputMediaPhoto 均 has_spoiler=True
        assert calls[2][0] == "send_media_group"
        assert all(m.has_spoiler is True for m in calls[2][1]["media"])

        # 超限长图 send_document -> 无 has_spoiler
        assert calls[3][0] == "send_document"
        assert calls[3][1].get("has_spoiler") is None

        # 动图 send_animation 与视频 send_video -> has_spoiler=True
        assert calls[4][0] == "send_animation" and calls[4][1]["has_spoiler"] is True
        assert calls[5][0] == "send_video" and calls[5][1]["has_spoiler"] is True

        # 图片翻译文本输出 -> 全部带 spoiler entity
        trans_msgs = [data for api, data in calls[6:] if api == "send_message"]
        assert len(trans_msgs) == 4
        assert all(
            d["entities"] and d["entities"][0].type == "spoiler"
            for d in trans_msgs
        )

        # 2. 第 2 次请求解析失败 -> 解析失败汇总保持明文（entities is None）
        calls.clear()
        fail_ev = make_tg_update_event(
            chat_id=-100555,
            user_id=20001,
            message_id=12,
            text="https://x.com/fail/status/2",
        )
        await plugin.handle_message(bot, fail_ev)
        assert len(calls) == 1 and calls[0][0] == "send_message"
        assert "解析失败" in calls[0][1]["text"]
        assert calls[0][1]["entities"] is None

        # 3. 第 3 次请求触发单独 `翻译图片` -> 命中每小时配额上限（2 次），限速提示保持明文！
        calls.clear()
        rl_img_ev = make_tg_update_event(
            chat_id=-100555,
            user_id=20001,
            message_id=13,
            caption="翻译图片",
            photo_file_id="p_rl",
        )
        await plugin.handle_message(bot, rl_img_ev)
        assert len(calls) == 1 and calls[0][0] == "send_message"
        assert "每小时" in calls[0][1]["text"]
        assert calls[0][1]["entities"] is None

        # 4. 作用域隔离：MEDIA_PARSER_TELEGRAM_SPOILER=True 但 MEDIA_PARSER_TELEGRAM_RELAY_SPOILER=False 时，
        #    Relay 目标群收到的原消息与解析结果均不加遮罩
        calls.clear()
        relay_ev = make_tg_update_event(
            chat_id=777,
            chat_type="private",
            user_id=777,
            message_id=50,
            text="分享 https://e-hentai.org/g/100/abc/",
        )
        await plugin.handle_message(bot, relay_ev)
        target_calls = [(api, data) for api, data in calls if data.get("chat_id") == -100999]
        assert target_calls
        for api, data in target_calls:
            if api == "send_message":
                assert data["entities"] is None
            elif api in ("send_photo", "send_animation", "send_video"):
                assert data.get("has_spoiler") is None
                assert data.get("caption_entities") is None
            elif api == "send_media_group":
                assert all(not getattr(m, "has_spoiler", None) for m in data["media"])
    finally:
        await limiter.aclose()


@pytest.mark.asyncio
async def test_telegram_relay_spoiler_text_links_incoming_preservation_and_isolation(monkeypatch):
    """验证 MEDIA_PARSER_TELEGRAM_RELAY_SPOILER、隐藏 text_link 保留、入站自带遮罩保留及与普通会话隔离。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    normal_photo = make_png(24, 24, "green")
    tall_photo = make_png(600, 9600, "blue")

    class RelayMediaStreamClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            if "tall_spoiler" in url:
                payload = tall_photo
            elif "vid" in url:
                payload = b"mp4-video-stream"
            elif "anim" in url:
                payload = make_gif()
            else:
                payload = normal_photo

            class _Resp:
                status_code = 200

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return False

                async def aiter_bytes(self_inner):
                    yield payload

            return _Resp()

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", RelayMediaStreamClient)

    cfg = MediaParserConfig(
        media_parser_telegram_spoiler=False,
        media_parser_telegram_relay_spoiler=True,
        media_parser_relay_enabled=True,
        media_parser_telegram_relay_source_user_id={777},
        media_parser_telegram_relay_target_group_ids={-100111, -100222},
        media_parser_telegram_relay_target_private_ids={88801},
        media_parser_modify_hash=True,
        media_parser_relay_unique_image=True,
        media_parser_rate_limit_enabled=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    seen_resource_ids: list[str] = []
    tw_parser = SimpleNamespace(
        parse=AsyncMock(
            side_effect=lambda rid: (
                seen_resource_ids.append(rid)
                or MediaInfo(
                    platform="twitter",
                    resource_id=rid,
                    url=f"https://x.com/u/status/{rid}",
                    title="Relay Tweet",
                )
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(18, 18, "orange"), media_type="image"),
                MediaFile(filename="2.mp4", data=b"vid-bytes", media_type="video"),
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: (
            [("twitter", "12345", tw_parser)]
            if "https://x.com/u/status/12345)" not in text and "https://x.com/u/status/12345" in text
            else (
                # LinkRouter 真实正则若遇到紧贴括号会截断，此处专门断言传入 extract_telegram_text 的是未拼括号的原始消息！
                [("twitter", "POLLUTED", tw_parser)]
                if "https://x.com/u/status/12345)" in text
                else []
            )
        ),
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(60, 50, "white"))
    )

    bot, calls = make_real_tg_bot(monkeypatch)

    # 1. 实时转发含隐藏 text_link 与已显式包含 URL 的 text_link + 图片：
    #    - 链接提取在加遮罩前对原始消息执行（resource_id == "12345"，绝非 "POLLUTED"）
    #    - 转发后的 caption 保留隐藏 URL `点此查看 (https://x.com/u/status/12345)`，显式 URL 不重复拼接，且全部为 spoiler entity
    #    - 多群唯一哈希开启下每个目标群与私聊均收到 has_spoiler=True
    caption_text = "推荐 点此查看 与 https://example.com/same"
    link1_offset = len("推荐 ".encode("utf-16-le")) // 2
    link1_len = len("点此查看".encode("utf-16-le")) // 2
    link2_offset = len("推荐 点此查看 与 ".encode("utf-16-le")) // 2
    link2_len = len("https://example.com/same".encode("utf-16-le")) // 2

    rt_ev = make_tg_update_event(
        chat_id=777,
        chat_type="private",
        user_id=777,
        caption=caption_text,
        caption_entities=[
            {
                "type": "text_link",
                "offset": link1_offset,
                "length": link1_len,
                "url": "https://x.com/u/status/12345",
            },
            {
                "type": "text_link",
                "offset": link2_offset,
                "length": link2_len,
                "url": "https://example.com/same",
            },
        ],
        photo_file_id="src_p1",
    )
    await plugin.handle_message(bot, rt_ev)

    assert seen_resource_ids == ["12345"]
    relayed_photos = [
        data for api, data in calls if api == "send_photo" and data.get("caption") is not None
    ]
    assert [d["chat_id"] for d in relayed_photos] == [-100222, -100111, 88801]
    for d in relayed_photos:
        assert d["has_spoiler"] is True
        assert "点此查看 (https://x.com/u/status/12345)" in d["caption"]
        assert d["caption"].count("https://example.com/same") == 1
        assert d["caption_entities"] and all(e.type == "spoiler" for e in d["caption_entities"])

    # 附带解析出的卡片与相册也全部带遮罩
    relayed_cards = [
        data for api, data in calls if api == "send_photo" and data.get("caption") is None
    ]
    assert len(relayed_cards) == 3 and all(d["has_spoiler"] is True for d in relayed_cards)
    relayed_albums = [data for api, data in calls if api == "send_media_group"]
    assert len(relayed_albums) == 3
    for d in relayed_albums:
        assert all(m.has_spoiler is True for m in d["media"])

    # 2. `合并转发` ... `end` 录制模式：源用户收到的录制提示与完成提示保持明文，目标会话收到的录制内容带遮罩
    calls.clear()
    await plugin.handle_message(
        bot, make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="合并转发")
    )
    await plugin.handle_message(
        bot, make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="合并转发")
    )
    await plugin.handle_message(
        bot,
        make_tg_update_event(
            chat_id=777,
            chat_type="private",
            user_id=777,
            text="录制文本",
        ),
    )
    await plugin.handle_message(
        bot, make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="end")
    )

    source_msgs = [
        data for api, data in calls if api == "send_message" and data["chat_id"] == 777
    ]
    assert [d["text"] for d in source_msgs] == [
        "开始记录合并转发消息，输入end结束",
        "正在记录合并转发消息，输入end结束",
        "已合并转发",
    ]
    assert all(d["entities"] is None for d in source_msgs)

    target_msgs = [
        data for api, data in calls if api == "send_message" and data["chat_id"] != 777
    ]
    assert len(target_msgs) == 3
    assert all(
        d["text"] == "录制文本" and d["entities"] == [MessageEntity(type="spoiler", offset=0, length=4)]
        for d in target_msgs
    )

    # 空文本 text_link 直接测试：保留裸 URL 并转为 spoiler
    empty_link_msg = apply_telegram_spoiler_to_message(
        TelegramMessage([Entity("text_link", {"text": "", "url": "https://example.org/hidden"}, 0)])
    )
    assert len(empty_link_msg) == 1
    assert empty_link_msg[0].type == "spoiler"
    assert empty_link_msg[0].data["text"] == "https://example.org/hidden"
    assert apply_telegram_spoiler_to_units([Entity.text("")])[0].type == "text"

    # 3. 作用域隔离：MEDIA_PARSER_TELEGRAM_RELAY_SPOILER=True 但 MEDIA_PARSER_TELEGRAM_SPOILER=False 时，
    #    普通群聊解析结果保持无遮罩
    calls.clear()
    grp_ev = make_tg_update_event(
        chat_id=-100333,
        user_id=10001,
        text="https://x.com/u/status/12345",
    )
    await plugin.handle_message(bot, grp_ev)
    assert [api for api, _ in calls] == ["send_photo", "send_media_group"]
    assert calls[0][1].get("has_spoiler") is None
    assert all(not getattr(m, "has_spoiler", None) for m in calls[1][1]["media"])

    # 4. MEDIA_PARSER_TELEGRAM_RELAY_SPOILER=False 时，入站消息自带的 has_spoiler=True 在改哈希与多群唯一图后仍被完整保留；
    #    若超限自动降级为 document 则安全剥离 has_spoiler
    cfg.media_parser_telegram_relay_spoiler = False
    relay_svc = TelegramRelayService(cfg)
    calls.clear()

    incoming_spoiler_photo = TelegramMessage([File.photo("normal_spoiler", has_spoiler=True)])
    incoming_spoiler_tall = TelegramMessage([File.photo("tall_spoiler", has_spoiler=True)])
    incoming_spoiler_video = TelegramMessage([File.video("vid_spoiler", has_spoiler=True)])
    incoming_spoiler_anim = TelegramMessage([File.animation("anim_spoiler", has_spoiler=True)])

    for incoming in (
        incoming_spoiler_photo,
        incoming_spoiler_tall,
        incoming_spoiler_video,
        incoming_spoiler_anim,
    ):
        built = await relay_svc.build_relay_message(bot, incoming)
        await relay_svc.forward_message(bot, built)

    sent_photos = [d for api, d in calls if api == "send_photo"]
    sent_docs = [d for api, d in calls if api == "send_document"]
    sent_videos = [d for api, d in calls if api == "send_video"]
    sent_anims = [d for api, d in calls if api == "send_animation"]
    assert len(sent_photos) == 3 and all(d["has_spoiler"] is True for d in sent_photos)
    assert len(sent_docs) == 3 and all(d.get("has_spoiler") is None for d in sent_docs)
    assert len(sent_videos) == 3 and all(d["has_spoiler"] is True for d in sent_videos)
    assert len(sent_anims) == 3 and all(d["has_spoiler"] is True for d in sent_anims)


def _make_onebot_private_event(
    *,
    user_id: int = 10001,
    message: OneBotMessage,
    nickname: str = "QQUser",
) -> OneBotPrivateMessageEvent:
    raw_text = message.extract_plain_text()
    return OneBotPrivateMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 999,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": 801,
            "user_id": user_id,
            "message": message,
            "original_message": message,
            "raw_message": raw_text,
            "font": 0,
            "sender": {"user_id": user_id, "nickname": nickname},
        }
    )


def _make_onebot_group_event(
    *,
    group_id: int = 8888,
    user_id: int = 10001,
    text: str = "https://x.com/u/status/1",
) -> OneBotGroupMessageEvent:
    return OneBotGroupMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 999,
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "message_id": 802,
            "group_id": group_id,
            "user_id": user_id,
            "message": OneBotMessage(text),
            "raw_message": text,
            "font": 0,
            "sender": {"user_id": user_id, "nickname": "QQUser"},
        }
    )


@pytest.mark.asyncio
async def test_dedicated_telegram_group_and_rate_limit_exemptions_independent_from_qq(
    monkeypatch, tmp_path
):
    """验证 Telegram 专属群组黑白名单与专属限速豁免配置与 QQ 侧彻底解耦。"""
    cfg = MediaParserConfig(
        # QQ 为白名单且仅放行 8888；TG 为白名单且仅放行 -100222
        media_parser_group_mode="whitelist",
        media_parser_group_list={8888},
        media_parser_telegram_group_mode="whitelist",
        media_parser_telegram_group_list={-100222},
        media_parser_rate_limit_enabled=True,
        media_parser_rate_limit_hourly=1,
        media_parser_rate_limit_db_path=str(tmp_path / "indep_rl.db"),
        # 仅在 TG 豁免名单中加入 user_id=5555 与 group_id=-100222（不应豁免同号 QQ 用户 5555）
        media_parser_telegram_rate_limit_exempt_users={5555},
        media_parser_telegram_rate_limit_exempt_groups={-100333},
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)

    fake_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="1",
                url="https://x.com/u/status/1",
                title="T",
            )
        ),
        download_media=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(plugin.LinkRouter, "match", lambda text: [("twitter", "1", fake_parser)])
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(30, 30))
    )

    try:
        # 1. RateLimiter.is_exempt 平台隔离校验
        assert limiter.is_exempt(5555, None) is False  # 默认 onebot -> 不命中 TG 专属豁免
        assert limiter.is_exempt(5555, None, "telegram") is True
        assert limiter.is_exempt(9999, -100333) is False
        assert limiter.is_exempt(9999, -100333, "telegram") is True

        # 2. Telegram 群白名单独立控制：-100111 被拒绝，-100222 被允许
        tg_bot, tg_calls = make_real_tg_bot(monkeypatch)
        await plugin.handle_message(
            tg_bot,
            make_tg_update_event(chat_id=-100111, user_id=5555, text="https://x.com/u/status/1"),
        )
        assert tg_calls == []

        # TG 豁免用户 5555 在放行群 -100222 连续触发 2 次均不受 hourly=1 限制
        for _ in range(2):
            await plugin.handle_message(
                tg_bot,
                make_tg_update_event(
                    chat_id=-100222, user_id=5555, text="https://x.com/u/status/1"
                ),
            )
        assert [api for api, _ in tg_calls] == ["send_photo", "send_photo"]

        # 3. 相同数字 ID 5555 的 QQ 用户在 QQ 放行群 8888 触发第 2 次时仍正常命中每小时上限 1！
        ob_bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
        await plugin.handle_message(
            ob_bot, _make_onebot_group_event(group_id=8888, user_id=5555)
        )
        await plugin.handle_message(
            ob_bot, _make_onebot_group_event(group_id=8888, user_id=5555)
        )
        sent_texts = [str(c.args[1]) for c in ob_bot.send.call_args_list]
        assert any("每小时" in t for t in sent_texts)
    finally:
        await limiter.aclose()


@pytest.mark.asyncio
async def test_cross_platform_qq_to_telegram_relay_single_and_recording_and_failure_merge(
    monkeypatch,
):
    """验证 QQ 私聊触发跨平台转发（实时单条 + 合并转发录制）：单次解析、双端投递、TG 遮罩与双端失败汇总。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={10001},
        media_parser_relay_target_group_ids={8888},
        media_parser_relay_target_private_ids={9999},
        media_parser_telegram_relay_target_group_ids={-100111, -100222},
        media_parser_telegram_relay_target_private_ids={77701},
        media_parser_telegram_relay_spoiler=True,
        media_parser_modify_hash=True,
        media_parser_relay_unique_image=True,
        media_parser_forward_message=True,
        media_parser_rate_limit_enabled=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    parse_calls = 0
    download_calls = 0

    async def fake_parse(rid: str):
        nonlocal parse_calls
        parse_calls += 1
        return MediaInfo(
            platform="twitter",
            resource_id=rid,
            url=f"https://x.com/u/status/{rid}",
            title="Cross Tweet",
        )

    async def fake_download(info: MediaInfo):
        nonlocal download_calls
        download_calls += 1
        return [
            MediaFile(filename="1.png", data=make_png(20, 20, "orange"), media_type="image"),
            MediaFile(filename="2.png", data=make_png(22, 20, "cyan"), media_type="image"),
        ]

    tw_parser = SimpleNamespace(
        parse=AsyncMock(side_effect=fake_parse),
        download_media=AsyncMock(side_effect=fake_download),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "777", tw_parser)] if "x.com/u/status/777" in text else [],
    )
    card_mock = AsyncMock(return_value=make_png(80, 60, "white"))
    monkeypatch.setattr(plugin.CardGenerator, "generate", card_mock)

    tg_fail_chat: set[int] = set()

    def tg_api_handler(api, data):
        if data.get("chat_id") in tg_fail_chat and api != "get_file":
            raise ActionFailed("Bad Request: chat not found")
        return None

    tg_bot, tg_calls = make_real_tg_bot(monkeypatch, api_handler=tg_api_handler)

    ob_adapter = SimpleNamespace(get_name=lambda: "OneBot V11")
    ob_bot = OneBotBot(ob_adapter, "999")  # type: ignore[arg-type]
    ob_api_calls: list[tuple[str, dict]] = []
    ob_fail_group: set[int] = set()

    async def ob_call_api(api: str, **kwargs):
        ob_api_calls.append((api, kwargs))
        if kwargs.get("group_id") in ob_fail_group:
            raise OneBotActionFailed(retcode=100)
        return {"message_id": 1}

    ob_send_mock = AsyncMock()
    monkeypatch.setattr(ob_bot, "call_api", ob_call_api)
    monkeypatch.setattr(ob_bot, "send", ob_send_mock)
    monkeypatch.setattr(plugin, "get_bots", lambda: {"999": ob_bot, tg_bot.self_id: tg_bot})

    # 1. 实时单条转发：文本 + @提及 + 图片 + 推文链接
    src_img = make_png(16, 16, "green")
    single_msg = OneBotMessage(
        [
            OneBotMessageSegment.text("看看这张图 "),
            OneBotMessageSegment.at(123456),
            OneBotMessageSegment.text(" https://x.com/u/status/777"),
            OneBotMessageSegment.image(src_img),
        ]
    )
    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=single_msg)
    )

    # 核心断言：链接解析、原图下载与卡片生成严格只执行 1 次！
    assert parse_calls == 1
    assert download_calls == 1
    assert card_mock.await_count == 1

    # QQ 目标收到原消息 + 解析合并转发
    assert any(
        api == "send_group_msg" and kw.get("group_id") == 8888 for api, kw in ob_api_calls
    )
    assert any(
        api == "send_group_forward_msg" and kw.get("group_id") == 8888
        for api, kw in ob_api_calls
    )
    assert any(
        api == "send_private_msg" and kw.get("user_id") == 9999 for api, kw in ob_api_calls
    )

    # Telegram 目标（-100222, -100111, 77701）收到转换后的带 caption 原图 + 预览卡片 + 双图相册，且全部带 Spoiler！
    relayed_tg_orig = [
        d for api, d in tg_calls if api == "send_photo" and d.get("caption") is not None
    ]
    assert [d["chat_id"] for d in relayed_tg_orig] == [-100222, -100111, 77701]
    for d in relayed_tg_orig:
        assert "@123456" in d["caption"]
        assert "https://x.com/u/status/777" in d["caption"]
        assert d["has_spoiler"] is True
        assert d["caption_entities"] and d["caption_entities"][0].type == "spoiler"

    relayed_tg_cards = [
        d for api, d in tg_calls if api == "send_photo" and d.get("caption") is None
    ]
    assert [d["chat_id"] for d in relayed_tg_cards] == [-100222, -100111, 77701]
    assert all(d["has_spoiler"] is True for d in relayed_tg_cards)

    relayed_tg_albums = [d for api, d in tg_calls if api == "send_media_group"]
    assert [d["chat_id"] for d in relayed_tg_albums] == [-100222, -100111, 77701]
    assert all(
        all(item.has_spoiler is True for item in d["media"]) for d in relayed_tg_albums
    )

    # 2. `合并转发` ... `end` 录制模式 + 双端部分目标投递失败报告合并（群 8888 + TG群 -100111）
    parse_calls = 0
    download_calls = 0
    card_mock.reset_mock()
    tg_calls.clear()
    ob_api_calls.clear()
    ob_send_mock.reset_mock()
    ob_fail_group.add(8888)
    tg_fail_chat.add(-100111)

    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=OneBotMessage("合并转发"))
    )
    await plugin.handle_message(
        ob_bot,
        _make_onebot_private_event(
            user_id=10001,
            message=OneBotMessage([OneBotMessageSegment.image(make_gif())]),
        ),
    )
    await plugin.handle_message(
        ob_bot,
        _make_onebot_private_event(
            user_id=10001,
            message=OneBotMessage("第二条 https://x.com/u/status/777"),
        ),
    )
    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=OneBotMessage("end"))
    )

    # 录制模式下同样仅解析 1 次，GIF 自动映射为 Telegram send_animation
    assert parse_calls == 1
    assert download_calls == 1
    assert card_mock.await_count == 1
    assert any(api == "send_animation" and d["has_spoiler"] is True for api, d in tg_calls)

    # QQ 发送者收到合并后的双端失败通知（同时包含 `群 8888` 与 `TG群 -100111`，且不误报“已合并转发”）
    feedback_texts = [str(c.args[1]) for c in ob_send_mock.call_args_list]
    assert any("开始记录合并转发消息" in t for t in feedback_texts)
    assert any("群 8888：" in t and "失败" in t for t in feedback_texts)
    assert any("TG群 -100111：" in t and "失败" in t for t in feedback_texts)
    assert not any("已合并转发" in t for t in feedback_texts)


@pytest.mark.asyncio
async def test_qq_to_telegram_only_relay_without_qq_targets(monkeypatch):
    """验证 QQ 私聊触发转发时仅配置 MEDIA_PARSER_TELEGRAM_RELAY_TARGET_GROUP_IDS（无 QQ 目标群/私聊）正常工作。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={10001},
        media_parser_relay_target_group_ids=set(),
        media_parser_relay_target_private_ids=set(),
        media_parser_telegram_relay_target_group_ids={-100555},
        media_parser_modify_hash=False,
        media_parser_rate_limit_enabled=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    tw_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="88",
                url="https://x.com/u/status/88",
                title="TG Only",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(16, 16), media_type="image"),
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "88", tw_parser)] if "x.com/u/status/88" in text else [],
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(50, 40))
    )

    tg_bot, tg_calls = make_real_tg_bot(monkeypatch)
    ob_bot = OneBotBot(SimpleNamespace(get_name=lambda: "OneBot V11"), "999")  # type: ignore[arg-type]
    ob_call_api = AsyncMock()
    ob_send = AsyncMock()
    monkeypatch.setattr(ob_bot, "call_api", ob_call_api)
    monkeypatch.setattr(ob_bot, "send", ob_send)
    monkeypatch.setattr(plugin, "get_bots", lambda: {"999": ob_bot, tg_bot.self_id: tg_bot})

    await plugin.handle_message(
        ob_bot,
        _make_onebot_private_event(
            user_id=10001,
            message=OneBotMessage("直发TG https://x.com/u/status/88"),
        ),
    )

    # OneBot 侧不调用任何目标群/私聊发送 API；Telegram -100555 收到原文本 + 卡片 + 媒体图
    ob_call_api.assert_not_called()
    ob_send.assert_not_called()
    assert tw_parser.parse.await_count == 1
    assert [(api, d["chat_id"]) for api, d in tg_calls] == [
        ("send_message", -100555),
        ("send_photo", -100555),
        ("send_photo", -100555),
    ]


@pytest.mark.asyncio
async def test_telegram_to_qq_cross_platform_relay_single_and_recording(monkeypatch):
    """验证 Telegram 私聊触发转发（实时单条 + 合并转发录制）同步桥接至 QQ 目标群/私聊且仅解析一次。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    raw_photo = make_png(20, 20, "blue")

    class StreamClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            class _Resp:
                status_code = 200

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return False

                async def aiter_bytes(self_inner):
                    yield raw_photo

            return _Resp()

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", StreamClient)

    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_telegram_relay_source_user_id={777},
        media_parser_telegram_relay_target_group_ids={-100111},
        media_parser_relay_target_group_ids={8888},
        media_parser_relay_target_private_ids={9999},
        media_parser_forward_message=True,
        media_parser_modify_hash=True,
        media_parser_telegram_relay_spoiler=True,
        media_parser_rate_limit_enabled=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    tw_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="555",
                url="https://x.com/u/status/555",
                title="From TG",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(18, 18), media_type="image"),
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "555", tw_parser)] if "x.com/u/status/555" in text else [],
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(60, 40))
    )

    tg_bot, tg_calls = make_real_tg_bot(monkeypatch)
    ob_bot = OneBotBot(SimpleNamespace(get_name=lambda: "OneBot V11"), "999")  # type: ignore[arg-type]
    ob_calls: list[tuple[str, dict]] = []
    fail_qq_group = False

    async def ob_call_api(api: str, **kwargs):
        ob_calls.append((api, kwargs))
        if fail_qq_group and kwargs.get("group_id") == 8888:
            raise OneBotActionFailed(retcode=100)
        return {"message_id": 1}

    monkeypatch.setattr(ob_bot, "call_api", ob_call_api)
    monkeypatch.setattr(plugin, "get_bots", lambda: {"999": ob_bot, tg_bot.self_id: tg_bot})

    # 1. Telegram 私聊单条消息（带图片 + 链接）-> 同时投递到 TG 群 -100111 与 QQ 群 8888 / QQ 私聊 9999
    ev = make_tg_update_event(
        chat_id=777,
        chat_type="private",
        user_id=777,
        caption="来自TG https://x.com/u/status/555",
        photo_file_id="tg_src_photo",
    )
    await plugin.handle_message(tg_bot, ev)

    assert tw_parser.parse.await_count == 1
    assert tw_parser.download_media.await_count == 1

    # TG 源文件仅下载 1 次；TG 目标收到带遮罩的原图与解析图
    assert [api for api, _ in tg_calls if api == "get_file"] == ["get_file"]
    tg_send_calls = [(api, d) for api, d in tg_calls if api != "get_file"]
    assert [d["chat_id"] for _, d in tg_send_calls] == [-100111, -100111, -100111]
    assert all(d.get("has_spoiler") is True for _, d in tg_send_calls)

    # QQ 目标收到转换后的图文消息（明文文本 + base64 图片）+ 解析合并转发
    qq_grp_orig = [
        kw["message"]
        for api, kw in ob_calls
        if api == "send_group_msg" and kw.get("group_id") == 8888
    ]
    assert len(qq_grp_orig) == 1
    assert "来自TG https://x.com/u/status/555" in qq_grp_orig[0].extract_plain_text()
    assert any(seg.type == "image" for seg in qq_grp_orig[0])
    assert any(
        api == "send_group_forward_msg" and kw.get("group_id") == 8888 for api, kw in ob_calls
    )
    assert any(
        api == "send_private_msg" and kw.get("user_id") == 9999 for api, kw in ob_calls
    )

    # 2. Telegram `合并转发` ... `end` 录制模式 + QQ 目标失败时向 TG 发送者报告 `QQ群 8888`
    tw_parser.parse.reset_mock()
    tg_calls.clear()
    ob_calls.clear()
    fail_qq_group = True

    await plugin.handle_message(
        tg_bot, make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="合并转发")
    )
    await plugin.handle_message(
        tg_bot,
        make_tg_update_event(
            chat_id=777,
            chat_type="private",
            user_id=777,
            text="录制跨端 https://x.com/u/status/555",
        ),
    )
    await plugin.handle_message(
        tg_bot, make_tg_update_event(chat_id=777, chat_type="private", user_id=777, text="end")
    )

    assert tw_parser.parse.await_count == 1
    tg_source_notices = [
        d["text"] for api, d in tg_calls if api == "send_message" and d["chat_id"] == 777
    ]
    assert any("QQ群 8888：" in t and "失败" in t for t in tg_source_notices)


@pytest.mark.asyncio
async def test_napcat_multi_container_media_resolution_url_and_base64_fallbacks(monkeypatch):
    """验证 NapCat 与 NoneBot 分属不同容器（file=/app/.config/QQ/... 本地不存在）时 url/base64 回退且仅下载/改哈希一次。"""
    import base64 as b64_mod

    raw_png = make_png(16, 16, "red")
    raw_ogg = b"OggS-fake-voice-payload"
    raw_mp4 = b"ftypisom-fake-video-payload"

    img_hash_calls = 0
    bin_hash_calls = 0
    orig_img_hash = tg_core.MediaProcessor.modify_hash_for_image
    orig_bin_hash = tg_core.MediaProcessor.modify_hash

    def tracked_img_hash(data: bytes) -> bytes:
        nonlocal img_hash_calls
        img_hash_calls += 1
        return orig_img_hash(data)

    def tracked_bin_hash(data: bytes) -> bytes:
        nonlocal bin_hash_calls
        bin_hash_calls += 1
        return orig_bin_hash(data)

    monkeypatch.setattr(tg_core.MediaProcessor, "modify_hash_for_image", staticmethod(tracked_img_hash))
    monkeypatch.setattr(tg_core.MediaProcessor, "modify_hash", staticmethod(tracked_bin_hash))

    cfg = MediaParserConfig(media_parser_modify_hash=True, media_parser_timeout=5)
    relay_svc = RelayService(cfg)

    # 场景 A：segment 无直连 url，get_image 返回跨容器不可读路径 + 可用 url + base64 -> 优先下载 url 1 次、改哈希 1 次
    download_urls: list[str] = []

    async def fake_download_ok(url: str) -> bytes | None:
        download_urls.append(url)
        return raw_png

    monkeypatch.setattr(relay_svc, "_download_bytes", fake_download_ok)

    api_calls_a: list[tuple[str, dict]] = []

    async def napcat_api_a(api: str, **kwargs):
        api_calls_a.append((api, kwargs))
        return {
            "file": "/app/.config/QQ/nt_qq_xxx/pic/missing_in_nonebot.png",
            "url": "https://multimedia.nt.qq.com.cn/download?appid=1406",
            "base64": b64_mod.b64encode(raw_png).decode(),
        }

    bot_a = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=napcat_api_a))
    src_msg_a = OneBotMessage([OneBotMessageSegment("image", {"file": "napcat_img_id_1"})])
    rewritten_a = await relay_svc.build_relay_message(bot_a, src_msg_a)
    tg_batches_a = await tg_core.convert_onebot_message_for_telegram_relay(
        bot_a, rewritten_a, cfg, already_rewritten=True
    )

    assert len(api_calls_a) == 1 and api_calls_a[0][0] == "get_image"
    assert download_urls == ["https://multimedia.nt.qq.com.cn/download?appid=1406"]
    assert img_hash_calls == 1
    assert len(tg_batches_a) == 1 and tg_batches_a[0][0].type == "photo"

    # 场景 B：image / record / video 的 url 全部失效抛错，且容器内路径不存在 -> 独立 try/except 平滑回退至 base64，不二次下载或改哈希
    img_hash_calls = 0
    bin_hash_calls = 0

    async def fake_download_fail(url: str) -> bytes | None:
        raise httpx.ConnectError("CDN unreachable")

    monkeypatch.setattr(relay_svc, "_download_bytes", fake_download_fail)

    api_calls_b: list[tuple[str, dict]] = []

    async def napcat_api_b(api: str, **kwargs):
        api_calls_b.append((api, kwargs))
        if api == "get_image":
            return {
                "file": "/app/.config/QQ/missing.png",
                "url": "https://expired.example.com/1.png",
                "base64": b64_mod.b64encode(raw_png).decode(),
            }
        if api == "get_record":
            return {
                "file": "/app/.config/QQ/missing.ogg",
                "base64": f"base64://{b64_mod.b64encode(raw_ogg).decode()}",
            }
        if api == "get_file":
            return {
                "file": "/app/.config/QQ/missing.mp4",
                "url": "https://expired.example.com/1.mp4",
                "base64": b64_mod.b64encode(raw_mp4).decode(),
            }
        return {}

    bot_b = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=napcat_api_b))
    src_msg_b = OneBotMessage(
        [
            OneBotMessageSegment("image", {"file": "fid_img"}),
            OneBotMessageSegment("record", {"file": "fid_rec"}),
            OneBotMessageSegment("video", {"file": "fid_vid"}),
        ]
    )
    rewritten_b = await relay_svc.build_relay_message(bot_b, src_msg_b)
    tg_batches_b = await tg_core.convert_onebot_message_for_telegram_relay(
        bot_b, rewritten_b, cfg, already_rewritten=True
    )

    assert [name for name, _ in api_calls_b] == ["get_image", "get_record", "get_file"]
    assert img_hash_calls == 1
    assert bin_hash_calls == 2
    assert [seg.type for batch in tg_batches_b for seg in batch] == ["photo", "voice", "video"]

    # 场景 C：modify_hash=False（QQ->TG 直转）时，_extract_onebot_segment_bytes 遇到 info.url 抛错同样回退至 info.base64
    class FailingHttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            raise httpx.ConnectError("dead url")

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", FailingHttpClient)
    cfg_no_hash = MediaParserConfig(media_parser_modify_hash=False)
    api_calls_b.clear()
    tg_batches_c = await tg_core.convert_onebot_message_for_telegram_relay(
        bot_b, src_msg_b, cfg_no_hash, already_rewritten=False
    )
    assert [name for name, _ in api_calls_b] == ["get_image", "get_record", "get_file"]
    assert [seg.type for batch in tg_batches_c for seg in batch] == ["photo", "voice", "video"]


@pytest.mark.asyncio
async def test_qq_recording_with_reply_face_json_segments_cross_relays_cleanly(monkeypatch):
    """验证 QQ 合并转发录制期间 original_message 含 reply / face / json 等非标准段时，跨端转发不崩溃且正常确认。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={10001},
        media_parser_relay_target_group_ids={8888},
        media_parser_telegram_relay_target_group_ids={-100111},
        media_parser_modify_hash=True,
        media_parser_rate_limit_enabled=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)

    tw_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="321",
                url="https://x.com/u/status/321",
                title="Rec",
            )
        ),
        download_media=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "321", tw_parser)] if "x.com/u/status/321" in text else [],
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(40, 40))
    )

    tg_bot, tg_calls = make_real_tg_bot(monkeypatch)
    ob_bot = OneBotBot(SimpleNamespace(get_name=lambda: "OneBot V11"), "999")  # type: ignore[arg-type]
    ob_api_calls: list[tuple[str, dict]] = []
    ob_send = AsyncMock()
    monkeypatch.setattr(
        ob_bot,
        "call_api",
        AsyncMock(side_effect=lambda api, **kw: ob_api_calls.append((api, kw)) or {"message_id": 1}),
    )
    monkeypatch.setattr(ob_bot, "send", ob_send)
    monkeypatch.setattr(plugin, "get_bots", lambda: {"999": ob_bot, tg_bot.self_id: tg_bot})

    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=OneBotMessage("合并转发"))
    )
    complex_msg = OneBotMessage(
        [
            OneBotMessageSegment.reply(500),
            OneBotMessageSegment.face(14),
            OneBotMessageSegment("json", {"data": '{"app":"com.tencent.miniapp"}'}),
            OneBotMessageSegment.at("all"),
            OneBotMessageSegment.text(" 复杂消息 https://x.com/u/status/321"),
            OneBotMessageSegment.image(make_png(16, 16)),
        ]
    )
    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=complex_msg)
    )
    await plugin.handle_message(
        ob_bot, _make_onebot_private_event(user_id=10001, message=OneBotMessage("end"))
    )

    assert tw_parser.parse.await_count == 1
    assert any(api == "send_group_forward_msg" for api, _ in ob_api_calls)
    tg_photos = [d for api, d in tg_calls if api == "send_photo"]
    assert len(tg_photos) == 2
    assert "@全体成员 复杂消息 https://x.com/u/status/321" in (tg_photos[0].get("caption") or "")
    sent_confirmations = [str(c.args[1]) for c in ob_send.call_args_list]
    assert sent_confirmations == ["开始记录合并转发消息，输入end结束", "已合并转发"]


@pytest.mark.asyncio
async def test_cross_platform_image_translation_link_and_reply_both_directions(
    monkeypatch, tmp_path
):
    """验证跨平台转发下 `翻译图片 https://...` 与回复图片 `翻译图片`（QQ->TG 及 TG->QQ）：视觉模型与限速器均只调用一次且双端送达。"""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reply_png = make_png(18, 18, "yellow")

    class StreamClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            class _Resp:
                status_code = 200

                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return False

                async def aiter_bytes(self_inner):
                    yield reply_png

            return _Resp()

    monkeypatch.setattr(tg_core.httpx, "AsyncClient", StreamClient)

    cfg = MediaParserConfig(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={10001},
        media_parser_relay_target_group_ids={8888},
        media_parser_telegram_relay_source_user_id={777},
        media_parser_telegram_relay_target_group_ids={-100111},
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="sk-test",
        media_parser_translate_image_enabled=True,
        media_parser_rate_limit_enabled=True,
        media_parser_rate_limit_relay_exempt=False,
        media_parser_rate_limit_hourly=20,
        media_parser_rate_limit_db_path=str(tmp_path / "cross_img_trans.db"),
        media_parser_modify_hash=False,
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    counted_calls: list[tuple[int, int]] = []
    orig_check = limiter.check_and_count

    async def tracked_check_and_count(uid: int, req: int):
        counted_calls.append((uid, req))
        return await orig_check(uid, req)

    monkeypatch.setattr(limiter, "check_and_count", tracked_check_and_count)
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)

    tw_parser = SimpleNamespace(
        parse=AsyncMock(
            return_value=MediaInfo(
                platform="twitter",
                resource_id="901",
                url="https://x.com/u/status/901",
                title="ImgTrans",
            )
        ),
        download_media=AsyncMock(
            return_value=[
                MediaFile(filename="1.png", data=make_png(14, 14, "red"), media_type="image"),
                MediaFile(filename="2.png", data=make_png(16, 16, "blue"), media_type="image"),
            ]
        ),
    )
    monkeypatch.setattr(
        plugin.LinkRouter,
        "match",
        lambda text: [("twitter", "901", tw_parser)] if "x.com/u/status/901" in text else [],
    )
    monkeypatch.setattr(
        plugin.CardGenerator, "generate", AsyncMock(return_value=make_png(40, 40))
    )
    vision_mock = AsyncMock(return_value="跨端译文")
    monkeypatch.setattr(ImageTranslationSession, "_request", vision_mock)

    tg_bot, tg_calls = make_real_tg_bot(monkeypatch)
    ob_bot = OneBotBot(SimpleNamespace(get_name=lambda: "OneBot V11"), "999")  # type: ignore[arg-type]
    ob_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        ob_bot,
        "call_api",
        AsyncMock(side_effect=lambda api, **kw: ob_calls.append((api, kw)) or {"message_id": 1}),
    )
    monkeypatch.setattr(ob_bot, "send", AsyncMock())
    monkeypatch.setattr(plugin, "get_bots", lambda: {"999": ob_bot, tg_bot.self_id: tg_bot})

    try:
        # 1A. QQ -> QQ + TG：链接图片翻译 (`翻译图片 https://x.com/u/status/901`)
        await plugin.handle_message(
            ob_bot,
            _make_onebot_private_event(
                user_id=10001,
                message=OneBotMessage("翻译图片 https://x.com/u/status/901"),
            ),
        )
        assert vision_mock.await_count == 2  # 两张图各请求视觉模型 1 次，绝不翻倍
        assert counted_calls == [(10001, 1)]
        assert any(
            "图片 1\n跨端译文" in str(kw.get("message", ""))
            for api, kw in ob_calls
            if api == "send_group_msg"
        )
        assert any(
            "图片 1\n跨端译文" in d.get("text", "")
            for api, d in tg_calls
            if api == "send_message" and d.get("chat_id") == -100111
        )

        # 1B. QQ -> QQ + TG：回复图片触发 `翻译图片`
        vision_mock.reset_mock()
        counted_calls.clear()
        ob_calls.clear()
        tg_calls.clear()
        qq_reply_ev = OneBotPrivateMessageEvent.model_validate(
            {
                "time": 1700000000,
                "self_id": 999,
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "message_id": 850,
                "user_id": 10001,
                "message": OneBotMessage("翻译图片"),
                "original_message": OneBotMessage("翻译图片"),
                "raw_message": "翻译图片",
                "font": 0,
                "sender": {"user_id": 10001, "nickname": "QQUser"},
                "reply": {
                    "time": 1700000000,
                    "message_type": "private",
                    "message_id": 849,
                    "real_id": 849,
                    "sender": {"user_id": 10001},
                    "message": OneBotMessage(OneBotMessageSegment.image(reply_png)),
                },
            }
        )
        await plugin.handle_message(ob_bot, qq_reply_ev)
        assert vision_mock.await_count == 1
        assert counted_calls == [(10001, 1)]
        assert any("图片 1\n跨端译文" in str(kw.get("message", "")) for _, kw in ob_calls)
        assert any(
            "图片 1\n跨端译文" in d.get("text", "")
            for api, d in tg_calls
            if api == "send_message" and d.get("chat_id") == -100111
        )

        # 2A. TG -> TG + QQ：链接图片翻译
        vision_mock.reset_mock()
        counted_calls.clear()
        ob_calls.clear()
        tg_calls.clear()
        await plugin.handle_message(
            tg_bot,
            make_tg_update_event(
                chat_id=777,
                chat_type="private",
                user_id=777,
                text="翻译图片 https://x.com/u/status/901",
            ),
        )
        assert vision_mock.await_count == 2
        assert counted_calls == [(777, 1)]
        assert any("图片 1\n跨端译文" in str(kw.get("message", "")) for _, kw in ob_calls)
        assert any(
            "图片 1\n跨端译文" in d.get("text", "")
            for api, d in tg_calls
            if api == "send_message" and d.get("chat_id") == -100111
        )

        # 2B. TG -> TG + QQ：回复图片触发 `翻译图片`
        vision_mock.reset_mock()
        counted_calls.clear()
        ob_calls.clear()
        tg_calls.clear()
        tg_reply_ev = make_tg_update_event(
            chat_id=777,
            chat_type="private",
            user_id=777,
            text="翻译图片",
            reply_to_message={
                "message_id": 600,
                "date": 1700000000,
                "chat": {"id": 777, "type": "private", "first_name": "Alice"},
                "from": {"id": 777, "is_bot": False, "first_name": "Alice"},
                "photo": [
                    {
                        "file_id": "tg_reply_p1",
                        "file_unique_id": "u_rp1",
                        "width": 100,
                        "height": 100,
                    }
                ],
            },
        )
        await plugin.handle_message(tg_bot, tg_reply_ev)
        assert vision_mock.await_count == 1
        assert counted_calls == [(777, 1)]
        assert any("图片 1\n跨端译文" in str(kw.get("message", "")) for _, kw in ob_calls)
        assert any(
            "图片 1\n跨端译文" in d.get("text", "")
            for api, d in tg_calls
            if api == "send_message" and d.get("chat_id") == -100111
        )
    finally:
        await limiter.aclose()


