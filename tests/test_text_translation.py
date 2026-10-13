import pytest

from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core.translator import Translator
from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.utils.text import html_to_plain_text


def test_html_to_plain_text_preserves_structure_and_decodes_entities_once():
    result = html_to_plain_text(
        "<div>[正文]&lt;T&gt;<br>second</div>"
        "<ul><li>one</li><li>two</li></ul>"
        "<table><tr><td>A</td><td>B</td></tr></table>"
        "<pre>a[i]\n[b]literal[/b] &amp;lt;T&amp;gt;</pre>"
        '<img src="data:image/png;base64,secret-bytes" alt="image">'
    )
    assert "[正文]<T>\nsecond" in result
    assert "• one\n• two" in result
    assert "A\tB" in result
    assert "a[i]\n[b]literal[/b] &lt;T&gt;" in result
    assert "secret-bytes" not in result
    assert "<img" not in result


@pytest.mark.asyncio
async def test_nga_translation_uses_plain_text_without_images_or_markup(monkeypatch):
    translator = Translator(MediaParserConfig())
    captured = {}

    async def capture(texts):
        captured.update(texts)
        return {"2": "翻译 [保留]"}

    monkeypatch.setattr(translator, "_call_api", capture)
    media = MediaInfo(
        platform="nga",
        resource_id="1",
        url="https://bbs.nga.cn/read.php?tid=1",
        title="[title]",
        description=(
            "<strong>[body] &lt;T&gt;</strong><br>second"
            '<img src="data:image/png;base64,secret-bytes">'
        ),
    )
    result = await translator.translate_media_info(media)
    assert captured == {"1": "[title]", "2": "[body] <T>\nsecond"}
    assert result.translated_description == "翻译 [保留]"


@pytest.mark.parametrize("platform", ["twitter", "pixiv", "nga", "jm"])
def test_auto_translation_counts_brackets_and_literal_angle_brackets(platform):
    description = "[literal] <T>"
    media = MediaInfo(
        platform=platform,
        resource_id="1",
        url="https://example.com",
        title="",
        description="[literal] &lt;T&gt;" if platform == "nga" else description,
    )
    assert Translator.should_auto_translate(media, len(description))
    assert not Translator.should_auto_translate(media, len(description) + 1)


@pytest.mark.asyncio
async def test_image_only_nga_description_is_not_sent_for_translation(monkeypatch):
    translator = Translator(MediaParserConfig())

    async def unexpected(_):
        pytest.fail("An image-only post has no text to translate")

    monkeypatch.setattr(translator, "_call_api", unexpected)
    media = MediaInfo(
        platform="nga",
        resource_id="1",
        url="https://example.com",
        title="",
        description='<img src="data:image/png;base64,bytes">',
    )
    await translator.translate_media_info(media)
    assert not Translator.should_auto_translate(media, 1)
