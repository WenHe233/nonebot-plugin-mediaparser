import pytest

from nonebot_plugin_media_parser.core.link_router import LinkRouter


def test_nga_tid_can_follow_other_query_parameters():
    matches = LinkRouter.match("https://bbs.nga.cn/read.php?fid=-7&foo=bar&tid=47265260&page=2")
    assert [(platform, resource_id) for platform, resource_id, _ in matches] == [
        ("nga", "47265260")
    ]


def test_magnet_trims_sentence_punctuation():
    matches = LinkRouter.match("资源 magnet:?xt=urn:btih:ABC123&dn=test，后续说明")
    assert matches[0][0] == "magnet"
    assert matches[0][1] == "magnet:?xt=urn:btih:ABC123&dn=test"


def test_platform_iteration_order_is_preserved():
    text = "https://bbs.nga.cn/read.php?tid=47265260 https://x.com/user/status/123456"
    matches = LinkRouter.match(text)
    assert [platform for platform, _, _ in matches] == ["twitter", "nga"]


@pytest.mark.parametrize("separator", [" ", "\n", "，下一张："])
@pytest.mark.parametrize("second_query", ["illust_id=222&mode=medium", "mode=medium&illust_id=222"])
def test_legacy_pixiv_links_do_not_consume_the_next_url(separator, second_query):
    first = "https://www.pixiv.net/member_illust.php?mode=medium&illust_id=111"
    second = f"https://www.pixiv.net/member_illust.php?{second_query}"
    assert [(p, rid) for p, rid, _ in LinkRouter.match(first + separator + second)] == [
        ("pixiv", "111"), ("pixiv", "222")
    ]


def test_legacy_pixiv_id_must_be_a_query_parameter():
    assert LinkRouter.match("https://pixiv.net/member_illust.php?foo=illust_id=111") == []
    matches = LinkRouter.match("pixiv.net/member_illust.php?foo=illust_id=111&illust_id=222")
    assert [(p, rid) for p, rid, _ in matches] == [("pixiv", "222")]


@pytest.mark.parametrize("url", [
    "https://notx.com/user/status/123",
    "https://fake.twitter.com/user/status/123",
    "https://example.test/x.com/user/status/123",
    "https://example.test/@x.com/user/status/123",
    "https://notpixiv.net/artworks/123",
    "https://fake.pixiv.net/member_illust.php?illust_id=123",
    "https://fake.bbs.nga.cn/read.php?tid=123",
    "https://fake.e-hentai.org/g/123/abc",
    "https://fake.18comic.vip/album/123",
])
def test_platform_domain_cannot_be_part_of_another_host_or_path(url):
    assert LinkRouter.match(url) == []


@pytest.mark.parametrize("text", [
    "https://x.com/user/status/123",
    "HTTPS://X.COM/user/status/123",
    "x.com/user/status/123",
    "看看：https://x.com/user/status/123",
    "[x.com/user/status/123]",
])
def test_valid_twitter_url_boundaries(text):
    assert [(p, rid) for p, rid, _ in LinkRouter.match(text)] == [("twitter", "123")]
