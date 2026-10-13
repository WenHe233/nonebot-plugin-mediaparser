from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.translator import Translator
from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.utils.twitter_context import iter_twitter_contexts


def media(**kwargs):
    return MediaInfo(
        platform="twitter", resource_id="1", url="https://x.com/a/status/1", title="", **kwargs
    )


def node(tweet_id, text, **kwargs):
    return {"tweet_id": tweet_id, "text": text, **kwargs}


def translator_with_echo(monkeypatch):
    translator = Translator(MediaParserConfig())

    async def echo(texts):
        return {key: "译文：" + value for key, value in texts.items()}

    request = AsyncMock(side_effect=echo)
    monkeypatch.setattr(translator, "_call_api", request)
    return translator, request


@pytest.mark.asyncio
async def test_nested_quote_retweet_and_reply_text_is_translated_and_counted(monkeypatch):
    info = media(
        description="root text",
        quote_tweet=node("2", "quote text", retweet_tweet=node(
            "3", "nested retweet", reply_chain=[
                node("4", "oldest reply"),
                node("5", "direct reply", quote_tweet=node("6", "reply quote")),
            ],
        )),
        retweet_tweet=node("7", "root retweet", quote_tweet=node("8", "retweet quote")),
        reply_chain=[node("9", "root reply", retweet_tweet=node("10", "reply retweet"))],
    )
    translator, request = translator_with_echo(monkeypatch)
    originals = [context["text"] for context in iter_twitter_contexts(info)]
    expected_length = len(info.description) + sum(map(len, originals))
    assert translator.should_auto_translate(info, expected_length)
    assert not translator.should_auto_translate(info, expected_length + 1)

    await translator.translate_media_info(info)

    request.assert_awaited_once()
    assert list(request.call_args.args[0].values()) == ["root text", *originals]
    assert info.translated_description == "译文：root text"
    for context in iter_twitter_contexts(info):
        assert context["translated_text"] == "译文：" + context["text"]
    assert info.reply_to_tweet is info.reply_chain[-1]


@pytest.mark.asyncio
async def test_same_tweet_and_text_are_requested_once_and_fill_each_branch(monkeypatch):
    info = media(
        description="shared root",
        quote_tweet=node(1, "shared root", quote_tweet=node("2", "shared context")),
        retweet_tweet=node("2", "shared context"),
        reply_chain=[node("2", "shared context"), node("3", "different context")],
    )
    translator, request = translator_with_echo(monkeypatch)
    expected_length = sum(map(len, ["shared root", "shared context", "different context"]))
    assert translator.should_auto_translate(info, expected_length)
    assert not translator.should_auto_translate(info, expected_length + 1)

    await translator.translate_media_info(info)

    assert list(request.call_args.args[0].values()) == [
        "shared root", "shared context", "different context",
    ]
    assert info.translated_description == info.quote_tweet["translated_text"] == "译文：shared root"
    assert info.quote_tweet["quote_tweet"]["translated_text"] == "译文：shared context"
    assert info.retweet_tweet["translated_text"] == "译文：shared context"
    assert info.reply_chain[0]["translated_text"] == "译文：shared context"


@pytest.mark.asyncio
async def test_same_id_with_different_text_keeps_both_and_missing_ids_reuse_text(monkeypatch):
    info = media(
        quote_tweet=node("2", "first version", quote_tweet={"text": "without id"}),
        retweet_tweet=node("2", "second version", retweet_tweet={"text": "without id"}),
    )
    translator, request = translator_with_echo(monkeypatch)
    await translator.translate_media_info(info)
    assert list(request.call_args.args[0].values()) == ["first version", "without id", "second version"]
    assert info.quote_tweet["translated_text"] == "译文：first version"
    assert info.retweet_tweet["translated_text"] == "译文：second version"
    assert info.quote_tweet["quote_tweet"]["translated_text"] == "译文：without id"
    assert info.retweet_tweet["retweet_tweet"]["translated_text"] == "译文：without id"


@pytest.mark.asyncio
async def test_empty_placeholders_are_skipped_but_limit_node_body_is_translated(monkeypatch):
    info = media(
        quote_tweet=node("2", "", context_status="unavailable"),
        retweet_tweet=node("3", "already fetched", context_status="limit"),
        reply_chain=[
            node("4", "", context_status="cycle"),
            node("5", "   ", context_status="limit"),
            node("6", None),
        ],
    )
    translator, request = translator_with_echo(monkeypatch)
    assert translator.should_auto_translate(info, len("already fetched"))
    assert not translator.should_auto_translate(info, len("already fetched") + 1)
    await translator.translate_media_info(info)
    assert request.call_args.args[0] == {"1": "already fetched"}
    assert info.retweet_tweet["translated_text"] == "译文：already fetched"
    assert info.retweet_tweet["context_status"] == "limit"
    assert "translated_text" not in info.quote_tweet
    assert all("translated_text" not in context for context in info.reply_chain)


@pytest.mark.asyncio
async def test_only_empty_context_does_not_call_model(monkeypatch):
    info = media(quote_tweet=node("2", "", context_status="unavailable"))
    translator, request = translator_with_echo(monkeypatch)
    await translator.translate_media_info(info)
    assert not translator.should_auto_translate(info, 1)
    request.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_reply_without_reply_chain_is_translated(monkeypatch):
    info = media(reply_to_tweet=node("2", "legacy reply", quote_tweet=node("3", "legacy quote")))
    translator, request = translator_with_echo(monkeypatch)
    await translator.translate_media_info(info)
    assert list(request.call_args.args[0].values()) == ["legacy reply", "legacy quote"]
    assert info.reply_to_tweet["translated_text"] == "译文：legacy reply"
    assert info.reply_to_tweet["quote_tweet"]["translated_text"] == "译文：legacy quote"


@pytest.mark.asyncio
async def test_manual_object_cycle_and_shared_nodes_terminate(monkeypatch):
    info = media(quote_tweet=node("2", "one context"))
    shared = node("3", "shared child")
    info.quote_tweet["quote_tweet"] = info.quote_tweet
    info.quote_tweet["retweet_tweet"] = shared
    shared["reply_chain"] = [info.quote_tweet]
    info.retweet_tweet = shared
    translator, request = translator_with_echo(monkeypatch)
    assert len(list(iter_twitter_contexts(info))) == 2
    await translator.translate_media_info(info)
    assert list(request.call_args.args[0].values()) == ["one context", "shared child"]
    assert shared["translated_text"] == "译文：shared child"


def test_context_visitor_is_bounded_by_depth_and_node_count():
    info = media(quote_tweet=node("2", "level"))
    current = info.quote_tweet
    for index in range(100):
        current["quote_tweet"] = node(str(index + 3), "deeper")
        current = current["quote_tweet"]
    assert len(list(iter_twitter_contexts(info))) == 16
    assert len(list(iter_twitter_contexts(info, max_depth=3))) == 3

    wide = media(reply_chain=[node(str(index), f"reply {index}") for index in range(200)])
    assert len(list(iter_twitter_contexts(wide))) == 64
    assert len(list(iter_twitter_contexts(wide, max_nodes=4))) == 4
    assert list(iter_twitter_contexts(wide, max_nodes=0)) == []


def test_visitor_preserves_reply_order_and_ignores_obsolete_alias():
    info = media(
        quote_tweet=node("2", "quote"), retweet_tweet=node("3", "retweet"),
        reply_chain=[node("4", "oldest"), node("5", "direct")],
        reply_to_tweet=node("6", "obsolete"),
    )
    assert [context["text"] for context in iter_twitter_contexts(info)] == [
        "quote", "retweet", "oldest", "direct",
    ]


def test_shared_node_seen_at_depth_limit_can_expand_from_shallower_branch():
    info = media(quote_tweet=node("2", "deep parent"))
    shared = node("3", "shared", quote_tweet=node("4", "visible child"))
    info.quote_tweet["quote_tweet"] = shared
    info.retweet_tweet = shared
    assert [context["text"] for context in iter_twitter_contexts(info, max_depth=2)] == [
        "deep parent", "shared", "visible child",
    ]


@pytest.mark.asyncio
async def test_untranslated_or_unknown_model_blocks_do_not_overwrite_context(monkeypatch):
    info = media(quote_tweet=node("2", "keep original"))
    translator = Translator(MediaParserConfig())
    monkeypatch.setattr(translator, "_call_api", AsyncMock(return_value={"1": None, "999": "ignore"}))
    await translator.translate_media_info(info)
    assert "translated_text" not in info.quote_tweet
    assert info.quote_tweet["text"] == "keep original"
