from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.permission import PermissionChecker
from nonebot_plugin_media_parser.core.rate_limit import RateCheckResult, RateLimiter


@pytest.mark.asyncio
async def test_disabled_platform_does_not_take_cap_or_quota(monkeypatch):
    cfg = MediaParserConfig(media_parser_twitter_enabled=False, media_parser_rate_limit_per_message=1)
    limiter = SimpleNamespace(
        is_exempt=lambda *args: False,
        check_and_count=AsyncMock(return_value=RateCheckResult(1, None, 0, 1, 1)),
    )
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)
    matches, notices = await plugin.filter_and_count_matches(
        "https://x.com/a/status/1 https://x.com/a/status/2 https://pixiv.net/artworks/3",
        1, None, "user", cfg, True,
    )
    assert [(p, rid) for p, rid, _ in matches] == [("pixiv", "3")]
    assert notices == []
    limiter.check_and_count.assert_awaited_once_with(1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "relay_exempt", "user_exempt", "normal"])
async def test_platform_filter_applies_before_all_rate_limit_paths(monkeypatch, mode):
    cfg = MediaParserConfig(media_parser_rate_limit_enabled=mode != "disabled")
    limiter = SimpleNamespace(
        is_exempt=lambda *args: mode == "user_exempt",
        check_and_count=AsyncMock(return_value=RateCheckResult(1, None, 0, 1, 1)),
    )
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)
    matches, notices = await plugin.filter_and_count_matches(
        "jm123 https://x.com/a/status/1 https://x.com/a/status/1",
        1, None, "user", cfg, mode != "relay_exempt",
    )
    assert [(p, rid) for p, rid, _ in matches] == [("twitter", "1")]
    assert notices == []
    if mode == "normal":
        limiter.check_and_count.assert_awaited_once_with(1, 1)
    else:
        limiter.check_and_count.assert_not_called()


@pytest.mark.asyncio
async def test_message_with_only_disabled_links_does_not_touch_limiter(monkeypatch):
    limiter = AsyncMock()
    monkeypatch.setattr(plugin, "get_limiter", limiter)
    assert await plugin.filter_and_count_matches("jm123", 1, None, "user", MediaParserConfig(), True) == ([], [])
    limiter.assert_not_called()


@pytest.mark.asyncio
async def test_relay_parse_failure_still_uses_quota(monkeypatch, tmp_path):
    cfg = MediaParserConfig(
        media_parser_rate_limit_db_path=str(tmp_path / "quota.db"), media_parser_rate_limit_hourly=1,
    )
    limiter = RateLimiter(cfg)
    await limiter.setup()
    monkeypatch.setattr(plugin, "get_limiter", lambda config: limiter)
    build = AsyncMock(side_effect=ValueError("bad response"))
    monkeypatch.setattr(plugin, "build_messages_for_match", build)
    try:
        for _ in range(2):
            segments, notices = await plugin.collect_parsed_segments_from_messages(
                [Message("jm123 https://x.com/a/status/1")], cfg, PermissionChecker(cfg),
                object(), 1, None, "user", True,
            )
            assert segments == []
        build.assert_awaited_once()
        assert any("每小时解析上限" in notice for notice in notices)
    finally:
        await limiter.aclose()
