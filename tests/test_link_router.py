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
