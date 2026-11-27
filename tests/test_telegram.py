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
    GroupMessageEvent as OneBotGroupMessageEvent,
)
from nonebot.adapters.onebot.v11 import (
    Message as OneBotMessage,
)
from nonebot.adapters.onebot.v11 import (
    PrivateMessageEvent as OneBotPrivateMessageEvent,
)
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
from nonebot.adapters.telegram.message import Entity, File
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
            media_parser_group_list={-100111, 8888},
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
            media_parser_group_list={-100222, 8888},
        )
    )
    assert whitelist_checker.check_group(tg_private) is True
    assert whitelist_checker.check_group(tg_group) is False
    assert whitelist_checker.check_group(tg_topic) is True
    assert whitelist_checker.check_group(ob_group) is True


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
    )
    assert RelayService(only_tg_groups).has_targets() is False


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
        # 同时含正数 OneBot QQ 群 (888888) 与两个负数 Telegram 群 (-100111, -100222)
        media_parser_relay_target_group_ids={888888, -100111, -100222},
        media_parser_relay_target_private_ids={99901},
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
        media_parser_group_mode="blacklist",
        media_parser_group_list={-100999},
        media_parser_rate_limit_enabled=True,
        media_parser_rate_limit_exempt_groups={-100888},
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

