import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.delivery import DeliveryResult, deliver
from nonebot_plugin_media_parser.core.relay import RelayService


def event(*, private=False, text="test"):
    values = dict(
        time=1, self_id=999, post_type="message", message_id=123, user_id=1,
        message=Message(text), raw_message=text, font=0,
        sender={"user_id": 1, "nickname": "user"},
    )
    if private:
        return PrivateMessageEvent.model_validate(
            {**values, "message_type": "private", "sub_type": "friend"}
        )
    return GroupMessageEvent.model_validate(
        {**values, "message_type": "group", "sub_type": "normal", "group_id": 10}
    )


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError(), NetworkError("WebSocket call timeout")])
async def test_forward_unknown_is_not_retried_or_resent_and_reports_source(error):
    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=error), send=AsyncMock())
    cfg = MediaParserConfig(media_parser_forward_message=True, media_parser_forward_retry_times=3)
    result = await plugin.dispatch_messages(
        bot, event(), [MessageSegment.text("media")], cfg, "twitter", "1"
    )
    assert result.status == "unknown"
    assert result.unknown == 1
    bot.call_api.assert_awaited_once()
    bot.send.assert_awaited_once()
    assert "发送结果未知" in str(bot.send.call_args.args[1])


@pytest.mark.asyncio
async def test_forward_rejection_retries_then_reports_without_direct_fallback():
    bot = SimpleNamespace(
        self_id="999", call_api=AsyncMock(side_effect=ActionFailed(retcode=100)), send=AsyncMock()
    )
    cfg = MediaParserConfig(media_parser_forward_message=True, media_parser_forward_retry_times=2)
    result = await plugin.dispatch_messages(
        bot, event(), [MessageSegment.text("media")], cfg, "twitter", "1"
    )
    assert result.status == "failure"
    assert bot.call_api.await_count == 3
    bot.send.assert_awaited_once()
    assert "发送失败" in str(bot.send.call_args.args[1])


@pytest.mark.asyncio
async def test_direct_partial_failure_keeps_sending_and_reports_counts():
    bot = SimpleNamespace(send=AsyncMock(side_effect=[ActionFailed(retcode=100), {}, {}]))
    result = await plugin.dispatch_messages(
        bot, event(), [MessageSegment.text("a"), MessageSegment.text("b")],
        MediaParserConfig(), "nga", "1",
    )
    assert result == DeliveryResult(sent=1, failed=1)
    assert result.status == "partial_failure"
    assert bot.send.await_count == 3
    assert "1 条已发送，1 条失败" in str(bot.send.call_args.args[1])


@pytest.mark.asyncio
async def test_successful_retry_is_confirmed_without_failure_notice():
    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=[ActionFailed(), {}]), send=AsyncMock())
    cfg = MediaParserConfig(media_parser_forward_message=True, media_parser_forward_retry_times=1)
    result = await plugin.dispatch_messages(
        bot, event(), [MessageSegment.text("a"), MessageSegment.text("b")], cfg, "nga", "1"
    )
    assert result == DeliveryResult(sent=2)
    bot.send.assert_not_called()


@pytest.mark.asyncio
async def test_actual_timeout_does_not_retry():
    started = asyncio.Event()
    async def pending():
        started.set()
        await asyncio.Event().wait()
    request = AsyncMock(side_effect=pending)
    result = await deliver(request, timeout=0.01, retry_times=3)
    assert started.is_set()
    assert result.status == "unknown"
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_propagates_without_retry():
    request = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await deliver(request, retry_times=3)
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_relay_targets_have_independent_results_and_no_new_direct_fallback():
    async def api(name, **kwargs):
        target = kwargs.get("group_id", kwargs.get("user_id"))
        if target == 10:
            raise ActionFailed(retcode=100)
        if target == 12:
            raise TimeoutError()
        return {}
    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=api))
    cfg = MediaParserConfig(
        media_parser_forward_message=True, media_parser_forward_retry_times=1,
        media_parser_relay_target_group_ids={10, 11, 12}, media_parser_relay_target_private_ids={20},
    )
    reports = await RelayService(cfg).forward_segments(bot, [MessageSegment.text("media")])
    assert {target: result.status for target, result in reports.items()} == {
        "群 10": "failure", "群 11": "success", "群 12": "unknown", "私聊 20": "success",
    }
    calls = bot.call_api.call_args_list
    assert len(calls) == 5
    assert all(call.args[0] != "send_group_msg" for call in calls)
    assert sum(call.kwargs.get("group_id") == 12 for call in calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("unknown", [False, True])
async def test_recording_only_falls_back_after_explicit_failure(private, unknown):
    async def api(name, **kwargs):
        if "forward" in name:
            if unknown:
                raise TimeoutError()
            raise ActionFailed(retcode=100)
        return {}
    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=api))
    target = "media_parser_relay_target_private_ids" if private else "media_parser_relay_target_group_ids"
    cfg = MediaParserConfig(media_parser_modify_hash=False, **{target: {10}})
    reports = await RelayService(cfg).forward_recording(bot, [Message("a"), Message("b")])
    result = next(iter(reports.values()))
    assert result == (DeliveryResult(unknown=2) if unknown else DeliveryResult(sent=2))
    assert bot.call_api.await_count == (1 if unknown else 3)


@pytest.mark.asyncio
async def test_recording_unknown_does_not_claim_completion(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_relay_enabled=True, media_parser_relay_source_user_id={1},
        media_parser_relay_target_group_ids={10}, media_parser_modify_hash=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(RelayService, "_recording_messages", {1: [Message("hello")]})
    monkeypatch.setattr(plugin, "collect_parsed_segments_from_messages", AsyncMock(return_value=([], [])))
    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=TimeoutError()), send=AsyncMock())
    await plugin.handle_message(bot, event(private=True, text="end"))
    texts = [str(call.args[1]) for call in bot.send.call_args_list]
    assert len(texts) == 1
    assert "群 10" in texts[0] and "发送结果未知" in texts[0]
    assert not any("已合并转发" in text for text in texts)


@pytest.mark.asyncio
async def test_relay_source_notice_merges_original_and_parsed_deliveries(monkeypatch):
    cfg = MediaParserConfig(
        media_parser_relay_enabled=True, media_parser_relay_source_user_id={1},
        media_parser_relay_target_group_ids={10}, media_parser_modify_hash=False,
    )
    monkeypatch.setattr(plugin, "get_config", lambda: cfg)
    monkeypatch.setattr(RelayService, "forward_message", AsyncMock(return_value={"群 10": DeliveryResult(sent=1)}))
    monkeypatch.setattr(RelayService, "forward_segments", AsyncMock(return_value={"群 10": DeliveryResult(failed=2)}))
    monkeypatch.setattr(plugin, "collect_parsed_segments_from_messages", AsyncMock(return_value=([MessageSegment.text("media")], [])))
    bot = SimpleNamespace(self_id="999", send=AsyncMock())
    await plugin.handle_message(bot, event(private=True))
    bot.send.assert_awaited_once()
    assert "群 10：部分发送失败：1 条已发送，2 条失败" in str(bot.send.call_args.args[1])
