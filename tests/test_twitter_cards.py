from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.models.media import MediaInfo


class ContextLayout(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.divs = []
        self.context_depths = []
        self.text = []
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            context = "context-card" in dict(attrs).get("class", "").split()
            if context:
                self.context_depths.append(sum(self.divs))
            self.divs.append(context)

    def handle_endtag(self, tag):
        if tag == "div":
            self.divs.pop()

    def handle_data(self, text):
        self.text.append(text)


def tweet(identifier, text, **relations):
    return {
        "tweet_id": identifier,
        "text": text,
        "user_name": f"Name {identifier}",
        "user_screen_name": f"user{identifier}",
        **relations,
    }


def render(**data):
    root = Path(__file__).resolve().parents[1] / "nonebot_plugin_media_parser" / "templates"
    return (
        Environment(loader=FileSystemLoader(root))
        .get_template("twitter_card.html.jinja2")
        .render(
            author="Main",
            handle="main",
            text="main text",
            url="https://example.test/1",
            fonts_css="",
            **data,
        )
    )


def test_nested_quote_retweet_and_reply_contexts_render_as_siblings():
    nested = tweet(
        "2",
        "quote one",
        retweet_tweet=tweet(
            "3",
            "retweet two",
            quote_tweet=tweet(
                "4",
                "quote three <literal>",
                translated_text="deep translation <literal>",
                reply_chain=[tweet("5", "reply context")],
            ),
        ),
    )
    prepared = CardGenerator()._prepare_tweet(nested)
    document = ContextLayout(render(quote_tweet=prepared))
    visible = "".join(document.text)
    for text in [
        "quote one",
        "retweet two",
        "quote three <literal>",
        "deep translation <literal>",
        "reply context",
        "@user2",
        "@user3",
    ]:
        assert text in visible
    assert document.context_depths == [0, 0, 0, 0]


def test_quotes_in_main_reply_chain_include_deep_translation_and_status():
    quoted = tweet(
        "3",
        "deep reply quote",
        quote_tweet=tweet(
            "4",
            "",
            context_status="unavailable",
            url="https://x.com/i/status/4",
        ),
    )
    reply = tweet("2", "main reply", retweet_tweet=quoted)
    document = ContextLayout(render(reply_chain=[CardGenerator()._prepare_tweet(reply)]))
    text = "".join(document.text)
    assert "deep reply quote" in text
    assert "这条推文暂时无法读取" in text
    assert "https://x.com/i/status/4" in text
    assert document.context_depths == [0, 0]


def test_partial_context_limit_keeps_retrieved_content():
    partial = tweet("2", "retained text", context_status="limit", url="https://x.com/i/status/2")
    document = ContextLayout(render(retweet_tweet=CardGenerator()._prepare_tweet(partial)))
    text = "".join(document.text)
    assert "retained text" in text
    assert "还有上下文未展开" in text


def test_preparation_and_font_collection_handle_object_cycles():
    node = tweet("2", "𠮷 cyclic quote")
    node["quote_tweet"] = node
    prepared = CardGenerator()._prepare_tweet(node)
    assert prepared["quote_tweet"]["context_status"] == "cycle"
    assert prepared["quote_tweet"]["quote_tweet"] is None
    info = MediaInfo(
        platform="twitter",
        resource_id="1",
        url="https://x.com/i/status/1",
        title="",
        quote_tweet=node,
    )
    assert "𠮷 cyclic quote" in CardGenerator._visible_text(info)
    assert node["quote_tweet"] is node


def test_context_number_strings_and_legacy_reply_are_supported():
    prepared = CardGenerator()._prepare_tweet(
        tweet(
            "2",
            "parent",
            likes="1500",
            retweets="bad",
            replies="²",
            reply_to_tweet=tweet("3", "legacy nested reply"),
        )
    )
    assert prepared["likes_formatted"] == "1.5K"
    assert prepared["retweets_formatted"] == ""
    assert prepared["replies_formatted"] == ""
    assert prepared["reply_chain"][0]["text"] == "legacy nested reply"


@pytest.mark.asyncio
async def test_card_legacy_reply_fallback_and_context_budget(monkeypatch):
    captured = {}

    async def capture(**kwargs):
        captured.update(kwargs["templates"])
        return b"picture"

    monkeypatch.setattr(card_module, "template_to_pic", capture)
    info = MediaInfo(
        platform="twitter",
        resource_id="1",
        url="https://x.com/i/status/1",
        title="",
        reply_to_tweet=tweet("2", "legacy reply"),
    )
    await CardGenerator()._generate_twitter(info)
    assert captured["reply_chain"][0]["text"] == "legacy reply"
    assert not captured["context_limit"]

    info.reply_chain = [tweet(str(index + 2), f"reply {index}") for index in range(200)]
    await CardGenerator()._generate_twitter(info)
    assert len(captured["reply_chain"]) == 64
    assert captured["context_limit"] is True
    assert all(not node.get("context_status") for node in captured["reply_chain"])
