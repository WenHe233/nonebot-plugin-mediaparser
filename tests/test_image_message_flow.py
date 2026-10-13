import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from PIL import Image

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.image_translator import ImageTranslationSession
from nonebot_plugin_media_parser.core.permission import PermissionChecker
from nonebot_plugin_media_parser.core.rate_limit import RateLimiter


def event(*, private=False, text="翻译图片"):
    output = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="PNG")
    data = dict(
        time=1,
        self_id=999,
        post_type="message",
        message_id=123,
        user_id=1,
        message=Message(text),
        raw_message=text,
        font=0,
        sender={"user_id": 1, "nickname": "user"},
        reply={
            "time": 1,
            "message_type": "group",
            "message_id": 100,
            "real_id": 100,
            "sender": {"user_id": 2},
            "message": Message(MessageSegment.image(output.getvalue())),
        },
    )
    if private:
        return PrivateMessageEvent.model_validate(
            {**data, "message_type": "private", "sub_type": "friend"}
        )
    return GroupMessageEvent.model_validate(
        {**data, "message_type": "group", "sub_type": "normal", "group_id": 10}
    )


def config(**overrides):
    return MediaParserConfig(
        media_parser_translate_enabled=True, media_parser_translate_api_key="test", **overrides
    )


@pytest.mark.asyncio
async def test_image_reply_is_counted_once_and_quota_prevents_model_call(monkeypatch, tmp_path):
    cfg = config(
        media_parser_rate_limit_db_path=str(tmp_path / "quota.db"), media_parser_rate_limit_hourly=1
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)
    request = AsyncMock(return_value="译文")
    monkeypatch.setattr(ImageTranslationSession, "_request", request)
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    try:
        await plugin.handle_message(bot, event())
        assert bot.send.call_args.args[1].data["text"] == "图片 1\n译文"
        await plugin.handle_message(bot, event())
        assert "每小时" in str(bot.send.call_args.args[1])
        assert request.await_count == 1
    finally:
        await limiter.aclose()


@pytest.mark.asyncio
async def test_group_permission_and_user_exemption(monkeypatch, tmp_path):
    cfg = config(media_parser_group_list={10})
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    request = AsyncMock(return_value="译文")
    monkeypatch.setattr(ImageTranslationSession, "_request", request)
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    await plugin.handle_message(bot, event())
    request.assert_not_called()
    bot.send.assert_not_called()
    cfg.media_parser_group_list = set()
    cfg.media_parser_rate_limit_exempt_users = {1}
    limiter = SimpleNamespace(is_exempt=lambda *args: True, check_and_count=AsyncMock())
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)
    await plugin.handle_message(bot, event())
    limiter.check_and_count.assert_not_called()
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_reply_translation_obeys_forward_delivery(monkeypatch):
    cfg = config(media_parser_rate_limit_enabled=False, media_parser_forward_message=True)
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(ImageTranslationSession, "_request", AsyncMock(return_value="译文"))
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    await plugin.handle_message(bot, event())
    bot.send.assert_not_called()
    assert bot.call_api.call_args.args[0] == "send_group_forward_msg"
    node = bot.call_api.call_args.kwargs["messages"][0]
    assert node["data"]["content"].extract_plain_text() == "图片 1\n译文"


@pytest.mark.asyncio
async def test_relay_reply_translation_uses_source_reply_and_exemption(monkeypatch):
    cfg = config(
        media_parser_relay_enabled=True,
        media_parser_relay_source_user_id={1},
        media_parser_relay_target_group_ids={10},
        media_parser_modify_hash=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    limiter = AsyncMock()
    monkeypatch.setattr(plugin, "get_limiter", limiter)
    forward_original = AsyncMock(return_value={})
    forward_result = AsyncMock(return_value={})
    monkeypatch.setattr(plugin.RelayService, "forward_message", forward_original)
    monkeypatch.setattr(plugin.RelayService, "forward_segments", forward_result)
    monkeypatch.setattr(ImageTranslationSession, "_request", AsyncMock(return_value="译文"))
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    await plugin.handle_message(bot, event(private=True))
    limiter.assert_not_called()
    forward_original.assert_awaited_once()
    assert forward_result.call_args.args[1][0].data["text"] == "图片 1\n译文"


@pytest.mark.asyncio
async def test_link_translation_intents_shared_for_normal_and_relay(monkeypatch):
    cfg = config(media_parser_rate_limit_enabled=False)
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    matches = [("twitter", "1", object()), ("twitter", "2", object())]
    monkeypatch.setattr(plugin.LinkRouter, "match", lambda text: matches)
    build = AsyncMock(return_value=[MessageSegment.text("result")])
    monkeypatch.setattr(plugin, "build_messages_for_match", build)
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    current = event(text="翻译图片 横向拼图 https://x.com/a/status/1 https://x.com/a/status/2")
    await plugin.handle_message(bot, current)
    calls = build.call_args_list
    assert calls[0].kwargs["image_session"] is calls[1].kwargs["image_session"]
    assert calls[0].kwargs["need_translate"] is False
    assert calls[0].kwargs["need_image_translation"] is True
    assert calls[0].kwargs["stitch_images"] is True
    build.reset_mock()
    await plugin.collect_parsed_segments_from_messages(
        [current.message],
        cfg,
        PermissionChecker(cfg),
        object(),
        1,
        None,
        "user",
        False,
        bot=bot,
    )
    assert build.call_args_list[0].kwargs["need_translate"] is False
    assert build.call_args_list[0].kwargs["stitch_images"] is True


@pytest.mark.asyncio
async def test_quota_rejected_link_does_not_fall_back_to_reply(monkeypatch):
    cfg = config()
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(plugin.LinkRouter, "match", lambda text: [("twitter", "1", object())])
    monkeypatch.setattr(
        plugin, "filter_and_count_matches", AsyncMock(return_value=([], ["已超额"]))
    )
    request = AsyncMock()
    monkeypatch.setattr(ImageTranslationSession, "_request", request)
    bot = SimpleNamespace(self_id="999", send=AsyncMock(), call_api=AsyncMock())
    await plugin.handle_message(bot, event(text="翻译图片 https://x.com/a/status/1"))
    request.assert_not_called()
    assert bot.send.call_args.args[1] == "已超额"
