import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.models.media import MediaInfo


def test_nga_template_uses_username_initial_without_avatar():
    generator = CardGenerator()
    environment = Environment(
        loader=FileSystemLoader(generator.template_path),
        autoescape=select_autoescape(),
    )
    template = environment.get_template("nga_card.html.jinja2")
    rendered = template.render(
        title="title",
        author="Alice",
        user_avatar=None,
        text="",
        date="",
        forum_name="",
        replies_count=0,
        url="https://example.test",
        translated_title=None,
        translated_text=None,
        fonts_css="",
    )
    assert "nga-avatar-initial" in rendered
    assert ">A<" in rendered.replace("\n", "").replace(" ", "")


def test_generic_template_renders_content_rating_badge():
    generator = CardGenerator()
    environment = Environment(
        loader=FileSystemLoader(generator.template_path),
        autoescape=select_autoescape(),
    )
    template = environment.get_template("card.html.jinja2")
    rendered = template.render(
        platform="PIXIV",
        platform_color="#0096FA",
        content_rating="R-18",
        title="title",
        author="author",
        description="",
        likes=None,
        views=None,
        retweets=None,
        media_count=1,
        url="https://www.pixiv.net/artworks/1",
        preview_image=None,
        tags=[],
        rating=None,
        translated_title=None,
        translated_description=None,
        fonts_css="",
    )
    assert 'class="content-rating"' in rendered
    assert ">R-18<" in rendered.replace("\n", "").replace(" ", "")


def test_htmlrender_has_a_render_backend():
    if hasattr(card_module, "plugin_config"):
        assert card_module.plugin_config.render_backend is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "template_name"),
    [
        ("pixiv", "card.html.jinja2"),
        ("twitter", "twitter_card.html.jinja2"),
        ("nga", "nga_card.html.jinja2"),
        ("xiaohongshu", "xiaohongshu_card.html.jinja2"),
        ("xiaoheihe", "xiaoheihe_card.html.jinja2"),
    ],
)
async def test_card_base_url_points_to_template_file(
    monkeypatch, platform, template_name
):
    captured = {}

    async def skip_fonts(self, text=""):
        return None

    async def fake_template_to_pic(**kwargs):
        captured.update(kwargs)
        return b"picture"

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", skip_fonts)
    monkeypatch.setattr(card_module, "template_to_pic", fake_template_to_pic)

    generator = CardGenerator()
    info = MediaInfo(
        platform=platform,
        resource_id="1",
        url="https://example.test/1",
        title="title",
        author="author",
    )
    assert await generator.generate(info) == b"picture"
    assert captured["pages"]["base_url"] == (
        generator.template_path / template_name
    ).resolve().as_uri()


@pytest.mark.asyncio
async def test_pixiv_restricted_card_gets_rating_badge(monkeypatch):
    captured = {}

    async def skip_fonts(self, text=""):
        return None

    async def fake_template_to_pic(**kwargs):
        captured.update(kwargs)
        return b"picture"

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", skip_fonts)
    monkeypatch.setattr(card_module, "template_to_pic", fake_template_to_pic)

    info = MediaInfo(
        platform="pixiv",
        content_rating="r18g",
        resource_id="1",
        url="https://www.pixiv.net/artworks/1",
        title="title",
    )
    assert await CardGenerator().generate(info) == b"picture"
    assert captured["templates"]["content_rating"] == "R-18G"
