import base64
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.models.media import MediaFile, MediaInfo
from nonebot_plugin_media_parser.parsers.base import ContentRatingDisabledError
from nonebot_plugin_media_parser.utils import video as video_module


def _config(**overrides):
    values = {
        "media_parser_modify_hash": True,
        "media_parser_convert_to_gif": False,
        "media_parser_timeout": 1,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _segment_bytes(segment) -> bytes:
    encoded = segment.data["file"].removeprefix("base64://")
    return base64.b64decode(encoded)


def test_restricted_content_failure_reason_is_explicit():
    assert plugin._failure_reason(ContentRatingDisabledError("R-18")) == "R-18 未启用"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["twitter_gif", "pixiv_ugoira"])
async def test_animated_video_fallback_uses_modified_bytes(monkeypatch, media_type):
    monkeypatch.setattr(
        plugin.MediaProcessor,
        "modify_hash",
        staticmethod(lambda data: data + b"-changed"),
    )
    segment = await plugin.process_media_file(
        MediaFile(filename="a.mp4", data=b"original", media_type=media_type),
        _config(media_parser_convert_to_gif=False),
    )
    assert _segment_bytes(segment) == b"original-changed"


@pytest.mark.asyncio
async def test_animated_conversion_hashes_generated_gif(monkeypatch):
    async def convert(data, **kwargs):
        assert data == b"original"
        assert kwargs["timeout"] == 1
        return b"GIF89a"

    monkeypatch.setattr(video_module, "mp4_to_gif", convert)
    monkeypatch.setattr(
        plugin.MediaProcessor,
        "modify_hash_for_image",
        staticmethod(lambda data: data + b"-gif-hash"),
    )

    segment = await plugin.process_media_file(
        MediaFile(filename="a.mp4", data=b"original", media_type="twitter_gif"),
        _config(media_parser_convert_to_gif=True),
    )
    assert _segment_bytes(segment) == b"GIF89a-gif-hash"


def test_failure_notice_is_deduplicated_and_magnet_is_redacted():
    assert (
        plugin._format_failure_notice(
            [("nga", "请求超时"), ("nga", "请求超时"), ("jm", "响应无效")]
        )
        == "解析失败：NGA（请求超时）、JM（响应无效）"
    )
    assert (
        plugin._safe_resource_id("magnet", "magnet:?xt=urn:btih:ABCDEF1234567890&dn=private")
        == "btih:ABCDEF123456"
    )


@pytest.mark.asyncio
async def test_relay_collects_only_total_failures(monkeypatch):
    async def matches(**kwargs):
        return [("nga", "47265260", object())], []

    async def fail(**kwargs):
        raise TimeoutError("timeout")

    monkeypatch.setattr(plugin, "filter_and_count_matches", matches)
    monkeypatch.setattr(plugin, "build_messages_for_match", fail)
    permission = SimpleNamespace(check_platform=lambda platform: True)

    segments, notices = await plugin.collect_parsed_segments_from_messages(
        messages=[Message("https://bbs.nga.cn/read.php?tid=47265260")],
        config=SimpleNamespace(),
        permission_checker=permission,
        card_generator=object(),
        user_id=1,
        group_id=None,
        user_nickname="user",
        apply_rate_limit=False,
    )
    assert segments == []
    assert notices == ["解析失败：NGA（请求超时）"]


@pytest.mark.asyncio
async def test_relay_partial_success_does_not_add_failure_notice(monkeypatch):
    async def matches(**kwargs):
        return [("nga", "47265260", object())], []

    async def succeed(**kwargs):
        return [MessageSegment.text("ok")]

    monkeypatch.setattr(plugin, "filter_and_count_matches", matches)
    monkeypatch.setattr(plugin, "build_messages_for_match", succeed)
    permission = SimpleNamespace(check_platform=lambda platform: True)

    segments, notices = await plugin.collect_parsed_segments_from_messages(
        messages=[Message("https://bbs.nga.cn/read.php?tid=47265260")],
        config=SimpleNamespace(),
        permission_checker=permission,
        card_generator=object(),
        user_id=1,
        group_id=None,
        user_nickname="user",
        apply_rate_limit=False,
    )
    assert len(segments) == 1
    assert notices == []


@pytest.mark.parametrize(
    "platform",
    ["twitter", "pixiv", "ehentai", "nga", "jm", "magnet"],
)
def test_media_info_core_contract(platform):
    info = MediaInfo(
        platform=platform,
        resource_id="1",
        url="https://example.test/1",
        title="title",
    )
    assert info.platform == platform
    assert info.media_urls == []
    assert info.tags == []
