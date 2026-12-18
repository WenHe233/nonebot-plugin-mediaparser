from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from nonebot_plugin_media_parser.core.card_generator import CardGenerator


class RenderedDocument(HTMLParser):
    def __init__(self, rendered):
        super().__init__()
        self.elements = []
        self.text = []
        self.feed(rendered)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


@pytest.mark.parametrize(
    "template",
    [
        "card",
        "nga_card",
        "twitter_card",
        "xiaohongshu_card",
        "xiaoheihe_card",
        "github_readme",
    ],
)
def test_template_escapes_untrusted_fields_without_environment_autoescape(template):
    environment = Environment(
        loader=FileSystemLoader(
            Path(__file__).resolve().parents[1] / "nonebot_plugin_media_parser" / "templates"
        ),
        autoescape=select_autoescape(),
    )
    attack = '<script>window.injected = true</script> & "正文"'
    image_url = 'https://example.test/avatar.png" onerror="window.injected=true'
    safe_body = '<strong class="validated-body">已校验正文</strong>'
    nested_tweet = {
        "user_name": attack,
        "user_screen_name": attack,
        "translated_text": attack,
        "text": safe_body,
        "user_avatar": image_url,
        "date_formatted": attack,
        "date": "2026-01-01",
        "likes_formatted": "1",
    }
    rendered = environment.get_template(f"{template}.html.jinja2").render(
        title=attack,
        author=attack,
        handle=attack,
        platform="NGA",
        platform_color="#123456",
        forum_name=attack,
        date=attack,
        url="https://example.test",
        user_avatar=image_url,
        preview_image=image_url,
        text=safe_body,
        description=safe_body,
        translated_title=attack,
        translated_text=attack,
        translated_description=attack,
        tags=[attack],
        media_count=0,
        reply_chain=[{**nested_tweet, "quote_tweet": nested_tweet}],
        quote_tweet=nested_tweet,
        preview_images=[image_url],
        total_images=1,
        note_type="image",
        ip_location=attack,
        likes="10",
        collects="5",
        comments="2",
        favours="3",
        replies_count="2",
        repo_title=attack,
        branch=attack,
        readme_html=safe_body,
        is_plain_readme=False,
        truncated=True,
        body_max_height=1000,
        fonts_css='@font-face { font-family: "Internal Font"; }',
    )
    document = RenderedDocument(rendered)

    assert not any(tag == "script" for tag, _ in document.elements)
    assert not any("onerror" in attrs for _, attrs in document.elements)
    assert any(attack in text for text in document.text)
    if template != "github_readme":
        assert any(attrs.get("src") == image_url for _, attrs in document.elements)
    assert any(attrs.get("class") == "validated-body" for _, attrs in document.elements)
    assert '@font-face { font-family: "Internal Font"; }' in rendered
    if template == "twitter_card":
        assert any(tag == "svg" for tag, _ in document.elements)


@pytest.mark.parametrize(
    "text,classes",
    [
        ('Bob\'s "quote" & 5 < 7', []),
        ("https://example.test/path#section?email=@alice", ["hl-link"]),
        ("mail@example.test #topic @alice", ["hl-tag", "hl-mention"]),
        ("<script>alert('x')</script> #标签", ["hl-tag"]),
    ],
)
def test_highlight_preserves_text_without_reprocessing_generated_markup(text, classes):
    document = RenderedDocument(CardGenerator._highlight_text(text))

    assert "".join(document.text) == text
    assert [attrs["class"] for tag, attrs in document.elements if tag == "span"] == classes
    assert all(tag == "span" for tag, _ in document.elements)
