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
    "https://fake.xiaohongshu.com/explore/abc123",
    "https://notxhslink.com/a/abc123",
    "https://fake.xiaoheihe.cn/app/bbs/link/123",
    "https://fake.github.com/owner/repo",
    "https://notgithub.com/owner/repo",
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


@pytest.mark.parametrize(
    ("text", "expected_id"),
    [
        (
            "47 推荐笔记 http://xhslink.com/a/abcXYZ123，复制本条信息",
            "https://xhslink.com/a/abcXYZ123",
        ),
        (
            "快来看 http://xhslink.com/a/abcXYZ123【小红书】",
            "https://xhslink.com/a/abcXYZ123",
        ),
        (
            "http://xhslink.com/a/abcXYZ123快来看",
            "https://xhslink.com/a/abcXYZ123",
        ),
        (
            "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a/?xsec_token=AB12=&xsec_source=pc_feed",
            "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a/?xsec_token=AB12=&xsec_source=pc_feed",
        ),
        (
            "(https://www.xiaohongshu.com/explore/68feefe40000000007030c4a?xsec_token=TOK),check",
            "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a?xsec_token=TOK",
        ),
        (
            "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a?xsec_token=AB12=&xsec_source=pc_feed【小红书】",
            "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a?xsec_token=AB12=&xsec_source=pc_feed",
        ),
        (
            "https://m.xiaohongshu.com/discovery/item/68e8e3fa00000000030342ec?xsec_token=CB99",
            "https://m.xiaohongshu.com/discovery/item/68e8e3fa00000000030342ec?xsec_token=CB99",
        ),
        (
            "xiaohongshu.com/user/profile/123abc/68feefe40000000007030c4a?xsec_token=ZZ",
            "https://xiaohongshu.com/user/profile/123abc/68feefe40000000007030c4a?xsec_token=ZZ",
        ),
    ],
)
def test_xiaohongshu_url_matching(text, expected_id):
    assert [(p, rid) for p, rid, _ in LinkRouter.match(text)] == [("xiaohongshu", expected_id)]


def test_xiaohongshu_rejects_empty_short_link_path():
    assert LinkRouter.match("https://xhslink.com/.") == []


def test_markdown_and_parenthetical_links_do_not_bleed():
    md_xhs = "[n1](https://xhslink.com/a/abc123)[n2](https://xhslink.com/a/def456)"
    assert [(p, rid) for p, rid, _ in LinkRouter.match(md_xhs)] == [
        ("xiaohongshu", "https://xhslink.com/a/abc123"),
        ("xiaohongshu", "https://xhslink.com/a/def456"),
    ]
    md_gh = "[branch](https://github.com/owner/repo/tree/main),see"
    assert [(p, rid) for p, rid, _ in LinkRouter.match(md_gh)] == [
        ("github", "owner/repo/tree/main")
    ]


@pytest.mark.parametrize(
    ("text", "expected_id"),
    [
        ("https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=179245676", "179245676"),
        ("https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?foo=1&link_id=977e70c3b33f&bar=2", "977e70c3b33f"),
        ("https://www.xiaoheihe.cn/app/bbs/link/179245676?from=share", "179245676"),
        ("https://m.xiaoheihe.cn/app/bbs/link/179245676", "179245676"),
        ("https://www.xiaoheihe.cn/bbs/post_share?link_id=abc123def", "abc123def"),
    ],
)
def test_xiaoheihe_url_matching(text, expected_id):
    assert [(p, rid) for p, rid, _ in LinkRouter.match(text)] == [("xiaoheihe", expected_id)]


@pytest.mark.parametrize(
    ("text", "expected_id"),
    [
        ("https://github.com/anidl/multi-downloader-nx", "anidl/multi-downloader-nx"),
        ("https://github.com/AniDL/Multi-Downloader-NX", "anidl/multi-downloader-nx"),
        ("<https://github.com/anidl/multi-downloader-nx>", "anidl/multi-downloader-nx"),
        ("推荐https://github.com/anidl/multi-downloader-nx很好用", "anidl/multi-downloader-nx"),
        ("See https://github.com/anidl/multi-downloader-nx.git.", "anidl/multi-downloader-nx"),
        ("看看 https://github.com/anidl/multi-downloader-nx.git。", "anidl/multi-downloader-nx"),
        ("See https://github.com/vercel/next.js, nice!", "vercel/next.js"),
        ("https://github.com/anidl/multi-downloader-nx/tree/main", "anidl/multi-downloader-nx/tree/main"),
        ("https://github.com/anidl/multi-downloader-nx/tree/feat/new-ui", "anidl/multi-downloader-nx/tree/feat/new-ui"),
        ("https://github.com/anidl/multi-downloader-nx/.", "anidl/multi-downloader-nx"),
        ("https://github.com/anidl/multi-downloader-nx/releases", "anidl/multi-downloader-nx"),
        ("https://github.com/anidl/multi-downloader-nx/releases.", "anidl/multi-downloader-nx"),
        ("https://github.com/anidl/multi-downloader-nx/releases/latest.", "anidl/multi-downloader-nx"),
        ("https://github.com/anidl/multi-downloader-nx/releases/tag/v1.0.1", "anidl/multi-downloader-nx"),
    ],
)
def test_github_url_matching(text, expected_id):
    assert [(p, rid) for p, rid, _ in LinkRouter.match(text)] == [("github", expected_id)]


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/anidl/multi-downloader-nx/issues/40",
        "https://github.com/anidl/multi-downloader-nx/pull/12",
        "https://github.com/anidl/multi-downloader-nx/blob/main/README.md",
        "https://github.com/anidl/multi-downloader-nx/releases/download/v1.0/app.zip",
        "https://github.com/anidl/multi-downloader-nx/tree/../../../settings",
        "https://github.com/anidl/multi-downloader-nx/tree/%2e%2e/settings",
        "https://github.com/a--b/repo",
        "https://github.com/topics/python",
        "https://github.com/blog/news",
        "https://github.com/features/actions",
        "https://github.com/settings/profile",
    ],
)
def test_github_excludes_non_repo_and_unsupported_subpaths(url):
    assert LinkRouter.match(url) == []
