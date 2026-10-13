import asyncio
from types import SimpleNamespace

import httpx
import pytest

from nonebot_plugin_media_parser.parsers import twitter as twitter_module
from nonebot_plugin_media_parser.parsers.twitter import TwitterParser


def tweet(identifier, **fields):
    return {
        "tweetID": str(identifier),
        "text": f"tweet {identifier}",
        "user_name": f"Author {identifier}",
        "user_screen_name": f"user{identifier}",
        "media_extended": [],
        **fields,
    }


def install_api(monkeypatch, responses):
    requests = []
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        twitter_module,
        "get_config",
        lambda: SimpleNamespace(media_parser_timeout=2, media_parser_proxy=None),
    )

    def handler(request):
        identifier = request.url.path.rsplit("/", 1)[-1]
        requests.append(identifier)
        response = responses[identifier]
        return (
            response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)
        )

    monkeypatch.setattr(
        twitter_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    return requests


@pytest.mark.asyncio
async def test_embedded_quotes_and_retweets_keep_every_level_without_extra_requests(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, qrt=tweet(2, qrt=tweet(3, retweet=tweet(4)))),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1"]
    assert result.quote_tweet["text"] == "tweet 2"
    assert result.quote_tweet["quote_tweet"]["text"] == "tweet 3"
    assert result.quote_tweet["quote_tweet"]["retweet_tweet"]["text"] == "tweet 4"


@pytest.mark.asyncio
async def test_relationship_urls_fill_context_missing_from_embedded_quotes(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, qrt=tweet(2, qrtURL="https://twitter.com/i/status/3")),
            "3": tweet(3, qrtURL="https://x.com/user4/status/4"),
            "4": tweet(4),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "3", "4"]
    assert result.quote_tweet["quote_tweet"]["quote_tweet"]["text"] == "tweet 4"


@pytest.mark.asyncio
async def test_retweet_quote_reply_context_preserves_ancestors_and_media(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, retweetURL="https://twitter.com/i/status/2"),
            "2": tweet(2, qrt=tweet(3, replyingToID="4")),
            "4": tweet(4, replyingToID=5),
            "5": tweet(
                5, media_extended=[{"type": "image", "url": "https://pbs.twimg.com/media/a.jpg"}]
            ),
        },
    )
    result = await TwitterParser().parse("1")
    quote = result.retweet_tweet["quote_tweet"]
    assert [parent["tweet_id"] for parent in quote["reply_chain"]] == ["5", "4"]
    assert quote["reply_chain"][0]["thumbnail"] == "https://pbs.twimg.com/media/a.jpg"
    assert requests == ["1", "2", "4", "5"]


@pytest.mark.asyncio
async def test_reply_chain_does_not_require_username_and_stops_before_repeating_root(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, replyingToID=2),
            "2": tweet(2, replyingToID="01"),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "2"]
    assert result.reply_to_tweet["tweet_id"] == "2"
    assert result.reply_chain[0]["tweet_id"] == "1"
    assert result.reply_chain[0]["context_status"] == "cycle"
    assert result.reply_chain[0]["text"] == ""


@pytest.mark.asyncio
async def test_shared_references_fetch_once_but_keep_both_display_locations(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(
                1, qrtURL="https://x.com/u/status/2", retweetURL="https://twitter.com/i/status/2"
            ),
            "2": tweet(2, qrtURL="https://twitter.com/i/status/3"),
            "3": tweet(3),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "2", "3"]
    assert result.quote_tweet["quote_tweet"]["text"] == "tweet 3"
    assert result.retweet_tweet["quote_tweet"]["text"] == "tweet 3"
    assert result.quote_tweet is not result.retweet_tweet


@pytest.mark.asyncio
async def test_failed_reference_is_cached_and_keeps_partial_embedded_content(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(
                1,
                qrt={"tweetID": "2", "user_name": "Known author"},
                retweetURL="https://twitter.com/i/status/2",
            ),
            "2": httpx.Response(404),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "2"]
    assert result.quote_tweet["user_name"] == "Known author"
    assert result.quote_tweet["context_status"] == "unavailable"
    assert result.retweet_tweet["context_status"] == "unavailable"
    assert result.retweet_tweet["url"] == "https://twitter.com/i/status/2"


@pytest.mark.asyncio
async def test_later_embedded_content_replaces_an_earlier_failed_lookup(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(
                1, replyingToID="3", qrt=tweet(2), retweetURL="https://twitter.com/i/status/2"
            ),
            "3": tweet(3, qrtURL="https://twitter.com/i/status/2"),
            "2": httpx.Response(404),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "3", "2"]
    assert result.reply_chain[0]["quote_tweet"]["context_status"] == "unavailable"
    assert result.quote_tweet["text"] == "tweet 2"
    assert result.retweet_tweet["text"] == "tweet 2"


@pytest.mark.asyncio
async def test_explicit_relationship_only_and_untrusted_urls_are_not_requested(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(
                1,
                text="https://twitter.com/i/status/9",
                qrtURL="https://attacker.example/user/status/2",
                retweetURL="https://twitter.com@attacker.example/user/status/3",
            ),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1"]
    assert result.quote_tweet["context_status"] == "unavailable"
    assert result.quote_tweet["url"] == ""
    assert result.retweet_tweet["context_status"] == "unavailable"


@pytest.mark.asyncio
async def test_quote_cycle_uses_normalized_ids(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, qrt=tweet(2, qrt={"tweetID": 1, "text": "duplicate root"})),
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1"]
    assert result.quote_tweet["quote_tweet"]["context_status"] == "cycle"
    assert result.quote_tweet["quote_tweet"]["text"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit", ["MAX_CONTEXT_DEPTH", "MAX_CONTEXT_NODES", "MAX_CONTEXT_REQUESTS"]
)
async def test_context_limits_retain_fetched_nodes_and_link_to_remaining_context(
    monkeypatch, limit
):
    monkeypatch.setattr(TwitterParser, limit, 2)
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, qrtURL="https://twitter.com/i/status/2"),
            "2": tweet(2, qrtURL="https://twitter.com/i/status/3"),
            "3": tweet(3, qrtURL="https://twitter.com/i/status/4"),
        },
    )
    result = await TwitterParser().parse("1")
    node = result.quote_tweet
    assert node["text"] == "tweet 2"
    assert node["quote_tweet"]["text"] == "tweet 3"
    assert node["quote_tweet"]["quote_tweet"]["context_status"] == "limit"
    assert node["quote_tweet"]["quote_tweet"]["url"] == "https://twitter.com/i/status/4"
    assert requests == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_limited_embedded_node_keeps_available_text_and_media(monkeypatch):
    monkeypatch.setattr(TwitterParser, "MAX_CONTEXT_DEPTH", 1)
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(
                1,
                qrt=tweet(
                    2,
                    qrt=tweet(
                        3,
                        media_extended=[{"type": "video", "url": "https://video.twimg.com/a.mp4"}],
                    ),
                ),
            ),
        },
    )
    result = await TwitterParser().parse("1")
    node = result.quote_tweet["quote_tweet"]
    assert node["context_status"] == "limit"
    assert node["text"] == "tweet 3"
    assert node["media_urls"][0]["type"] == "video"
    assert requests == ["1"]


@pytest.mark.asyncio
async def test_primary_reply_chain_still_supports_ten_ancestors(monkeypatch):
    responses = {
        str(identifier): tweet(identifier, replyingToID=identifier + 1)
        for identifier in range(1, 12)
    }
    requests = install_api(monkeypatch, responses)
    result = await TwitterParser().parse("1")
    assert requests == [str(identifier) for identifier in range(1, 12)]
    assert [node["tweet_id"] for node in result.reply_chain if not node.get("context_status")] == [
        str(identifier) for identifier in range(11, 1, -1)
    ]
    assert result.reply_chain[0]["tweet_id"] == "12"
    assert result.reply_chain[0]["context_status"] == "limit"


@pytest.mark.asyncio
async def test_total_context_deadline_preserves_main_tweet(monkeypatch):
    monkeypatch.setattr(TwitterParser, "CONTEXT_TIMEOUT", 0.01)
    install_api(monkeypatch, {"1": tweet(1, qrtURL="https://twitter.com/i/status/2")})
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_context(*args):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    monkeypatch.setattr(TwitterParser, "_fetch_tweet", slow_context)
    result = await TwitterParser().parse("1")
    assert started.is_set() and cancelled.is_set()
    assert result.description == "tweet 1"
    assert result.quote_tweet["context_status"] == "limit"


@pytest.mark.asyncio
async def test_malformed_context_payload_does_not_fail_main_tweet(monkeypatch):
    requests = install_api(
        monkeypatch,
        {
            "1": tweet(1, qrtURL="https://twitter.com/i/status/2"),
            "2": ["unexpected payload"],
        },
    )
    result = await TwitterParser().parse("1")
    assert requests == ["1", "2"]
    assert result.description == "tweet 1"
    assert result.quote_tweet["context_status"] == "unavailable"


@pytest.mark.asyncio
async def test_nested_numeric_strings_and_invalid_metrics_are_normalized(monkeypatch):
    install_api(
        monkeypatch,
        {
            "1": tweet(
                1,
                likes=True,
                views="①",
                qrt=tweet(2, likes="10", retweets="²", replies=True, views="42"),
            ),
        },
    )
    result = await TwitterParser().parse("1")
    assert result.likes == 0
    assert result.views is None
    assert result.quote_tweet["likes"] == 10
    assert result.quote_tweet["retweets"] == 0
    assert result.quote_tweet["replies"] == 0
    assert result.quote_tweet["views"] == 42


@pytest.mark.parametrize("value", [True, False, -1, 1.5, "²", "１２", "unknown", "9" * 100])
def test_invalid_metrics_are_not_coerced_to_counts(value):
    assert TwitterParser._metric_value(value) is None
