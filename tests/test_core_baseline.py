import re
from pathlib import Path

import pytest

from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.permission import PermissionChecker
from nonebot_plugin_media_parser.core.rate_limit import RateLimiter


def test_code_defaults_match_documented_translation_defaults():
    config = MediaParserConfig()
    assert config.media_parser_translate_ehentai is True
    assert config.media_parser_translate_jm is True
    assert config.media_parser_auto_translate_pixiv is True
    assert config.media_parser_auto_translate_ehentai is True
    assert config.media_parser_auto_translate_jm is True
    assert config.media_parser_translate_xiaohongshu is False
    assert config.media_parser_translate_xiaoheihe is False
    assert config.media_parser_auto_translate_xiaohongshu is False
    assert config.media_parser_auto_translate_xiaoheihe is False
    assert config.media_parser_github_readme_max_height == 4500
    assert config.media_parser_github_readme_width == 840
    assert config.media_parser_pixiv_r18_enabled is False
    assert config.media_parser_pixiv_r18g_enabled is False
    assert config.media_parser_telegram_spoiler is False
    assert config.media_parser_telegram_relay_spoiler is False
    assert config.media_parser_telegram_group_mode == "blacklist"
    assert config.media_parser_telegram_group_list == set()
    assert config.media_parser_telegram_relay_source_user_id == set()
    assert config.media_parser_telegram_relay_target_group_ids == set()
    assert config.media_parser_telegram_relay_target_private_ids == set()
    assert config.media_parser_telegram_rate_limit_exempt_users == set()
    assert config.media_parser_telegram_rate_limit_exempt_groups == set()
    assert config.media_parser_onebot_max_ws_payload_mb == 32

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    assert re.search(r'^version\s*=\s*"1\.1\.1"$', pyproject_text, re.MULTILINE)


def test_platform_permissions_preserve_existing_defaults():
    checker = PermissionChecker(MediaParserConfig())
    assert checker.check_platform("twitter") is True
    assert checker.check_platform("pixiv") is True
    assert checker.check_platform("nga") is True
    assert checker.check_platform("magnet") is True
    assert checker.check_platform("xiaohongshu") is True
    assert checker.check_platform("xiaoheihe") is True
    assert checker.check_platform("github") is True
    assert checker.check_platform("ehentai") is False
    assert checker.check_platform("jm") is False


@pytest.mark.asyncio
async def test_rate_limiter_counts_before_any_parse_result(tmp_path):
    config = MediaParserConfig(
        media_parser_rate_limit_db_path=str(tmp_path / "rate.db"),
        media_parser_rate_limit_hourly=2,
        media_parser_rate_limit_daily=10,
    )
    limiter = RateLimiter(config)
    await limiter.setup()
    try:
        first = await limiter.check_and_count(10001, 2)
        second = await limiter.check_and_count(10001, 1)
        assert first.allowed == 2
        assert second.allowed == 0
        assert second.hit == "hourly"
    finally:
        await limiter.aclose()
