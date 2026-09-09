import asyncio

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.models.media import MediaInfo


class _Response:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        return None


class _Client:
    def __init__(self, responses, counter, *args, **kwargs):
        self.responses = responses
        self.counter = counter

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, *args, **kwargs):
        self.counter.append(1)
        await asyncio.sleep(0)
        return _Response(self.responses.pop(0))


@pytest.fixture
def font_state(monkeypatch, tmp_path):
    monkeypatch.setattr(card_module, "_SUPPLEMENT_FONTS", {"test.woff2": "https://font"})
    monkeypatch.setattr(
        CardGenerator,
        "_get_font_dir",
        staticmethod(lambda: tmp_path),
    )
    CardGenerator._fonts_ready = False
    CardGenerator._fonts_lock = None
    return tmp_path


@pytest.mark.asyncio
async def test_font_download_is_locked_and_atomic(monkeypatch, font_state):
    calls = []
    responses = [b"wOF2valid-font"]
    monkeypatch.setattr(
        card_module.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _Client(responses, calls, *args, **kwargs),
    )

    generator = CardGenerator()
    await asyncio.gather(generator._ensure_fonts(), generator._ensure_fonts())

    assert len(calls) == 1
    assert (font_state / "test.woff2").read_bytes() == b"wOF2valid-font"
    assert not list(font_state.glob("*.tmp"))
    assert CardGenerator._fonts_ready is True


@pytest.mark.asyncio
async def test_invalid_font_is_retried(monkeypatch, font_state):
    calls = []
    responses = [b"not-font", b"wOF2valid-font"]
    monkeypatch.setattr(
        card_module.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _Client(responses, calls, *args, **kwargs),
    )

    generator = CardGenerator()
    await generator._ensure_fonts()
    assert CardGenerator._fonts_ready is False
    await generator._ensure_fonts()

    assert len(calls) == 2
    assert CardGenerator._fonts_ready is True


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
    ],
)
async def test_card_base_url_points_to_template_file(
    monkeypatch, platform, template_name
):
    captured = {}

    async def skip_fonts(self):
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

    async def skip_fonts(self):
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
