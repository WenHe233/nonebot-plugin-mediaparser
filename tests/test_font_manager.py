import asyncio
import hashlib
from dataclasses import replace
from io import BytesIO

import httpx
import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

from nonebot_plugin_media_parser.core import font_manager as module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.core.font_manager import (
    FontManager,
    FontSpec,
    load_font_manifest,
    required_codepoints,
    select_fonts,
    validate_font,
)
from nonebot_plugin_media_parser.models.media import MediaInfo


@pytest.fixture
def test_font():
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef", "A"])
    builder.setupCharacterMap({65: "A"})
    pen = TTGlyphPen(None)
    pen.moveTo((50, 0))
    pen.lineTo((450, 0))
    pen.lineTo((250, 700))
    pen.closePath()
    builder.setupGlyf({".notdef": TTGlyphPen(None).glyph(), "A": pen.glyph()})
    builder.setupHorizontalMetrics({".notdef": (500, 0), "A": (500, 0)})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Test Font", "styleName": "Regular",
                            "uniqueFontIdentifier": "Test Font Regular",
                            "fullName": "Test Font Regular", "psName": "TestFont-Regular"})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    buffer = BytesIO()
    builder.save(buffer)
    data = buffer.getvalue()
    return FontSpec("test", "Test Font", "test.ttf", "truetype", "400", 10,
                    ("https://font.test/test.ttf",), hashlib.sha256(data).hexdigest(),
                    len(data), ((65, 65),)), data


def install_transport(monkeypatch, handler):
    factory = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: factory(
        transport=httpx.MockTransport(handler), **kwargs
    ))


def test_pinned_manifest_selects_fonts_for_missing_characters_only():
    fonts = load_font_manifest()
    assert [font.id for font in select_fonts("Hello 中文", fonts)] == ["source-han"]
    chosen = select_fonts("中文\U00020bb7\U00031350 مرحبا नमस्ते བོད་ 𝄞 👩🏽‍💻", fonts)
    identifiers = {font.id for font in chosen}
    assert {"source-han", "plangothic-p1", "plangothic-p2", "NotoSansArabic",
            "NotoSansDevanagari", "NotoSerifTibetan", "noto-color-emoji"} <= identifiers
    assert not any(font.priority == 100 for font in chosen)
    assert all(any(font.covers(point) for font in chosen)
               for point in required_codepoints("\U00020bb7\U00031350𝄞"))


def test_emoji_selection_keeps_a_text_font_for_ascii():
    fonts = select_fonts("123 👩‍💻", load_font_manifest())
    assert {font.id for font in fonts} == {"source-han", "noto-color-emoji"}
    assert fonts[0].id == "source-han"


def test_variation_and_join_controls_are_not_missing_glyphs():
    text = "👩\u200d💻 ♥\ufe0f e\u0301 \U000E0100"
    assert required_codepoints(text) == {0x1F469, 0x1F4BB, 0x2665, 0x65, 0x301}
    assert required_codepoints("\U0010FFFF") == {0x10FFFF}


def test_font_validation_uses_checksum_and_actual_cmap(tmp_path, test_font):
    font, data = test_font
    path = tmp_path / font.filename
    path.write_bytes(data)
    assert validate_font(path, font)
    assert not validate_font(path, replace(font, ranges=((66, 66),)))
    path.write_bytes(b"wOF2" + b"x" * (len(data) - 4))
    assert not validate_font(path, font)
    assert not validate_font(path, replace(font, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))


@pytest.mark.asyncio
async def test_concurrent_download_is_atomic_and_cached(monkeypatch, tmp_path, test_font):
    font, data = test_font
    requests = []

    async def respond(request):
        requests.append(request)
        await asyncio.sleep(0.01)
        return httpx.Response(200, content=data)

    install_transport(monkeypatch, respond)
    manager = FontManager(tmp_path, (font,))
    results = await asyncio.gather(manager.ensure("A"), manager.ensure("A"))
    assert results == [(font,), (font,)]
    assert len(requests) == 1
    assert (tmp_path / font.filename).read_bytes() == data
    assert not list(tmp_path.glob("*.tmp"))
    assert await manager.ensure("A") == (font,)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_failed_download_cools_down_and_uses_next_font(monkeypatch, tmp_path, test_font):
    font, data = test_font
    fallback = replace(font, id="fallback", filename="fallback.ttf", priority=100,
                       urls=("https://font.test/fallback.ttf",))
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(404) if request.url.path == "/test.ttf" else httpx.Response(200, content=data)

    install_transport(monkeypatch, respond)
    manager = FontManager(tmp_path, (font, fallback), cooldown=100)
    assert await manager.ensure("A") == (fallback,)
    assert await manager.ensure("A") == (fallback,)
    assert calls == ["/test.ttf", "/fallback.ttf"]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"wOF2bad", b"x" * 4096])
async def test_invalid_download_never_replaces_cache(monkeypatch, tmp_path, test_font, content):
    font, _ = test_font
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=content))
    manager = FontManager(tmp_path, (font,))
    assert await manager.ensure("A") == ()
    assert not (tmp_path / font.filename).exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.asyncio
async def test_unwritable_font_directory_degrades(monkeypatch, tmp_path, test_font):
    font, _ = test_font
    directory = tmp_path / "not-a-directory"
    directory.write_text("blocked", encoding="utf-8")
    install_transport(monkeypatch, lambda request: pytest.fail("Should not reach network"))
    assert await FontManager(directory, (font,)).ensure("A") == ()


@pytest.mark.asyncio
async def test_invalid_client_configuration_does_not_break_cards(monkeypatch, tmp_path, test_font):
    font, _ = test_font

    def invalid_client(**kwargs):
        raise ValueError("Invalid proxy")

    monkeypatch.setattr(module.httpx, "AsyncClient", invalid_client)
    assert await FontManager(tmp_path, (font,)).ensure("A") == ()


@pytest.mark.asyncio
async def test_configured_proxy_is_passed_to_font_downloads(monkeypatch, tmp_path, test_font):
    font, data = test_font
    captured = []
    factory = httpx.AsyncClient

    def client(**kwargs):
        captured.append(kwargs.pop("proxy"))
        return factory(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data)), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", client)
    assert await FontManager(tmp_path, (font,), proxy="http://proxy.test:7890").ensure("A") == (font,)
    assert captured == ["http://proxy.test:7890"]


@pytest.mark.asyncio
async def test_download_budget_cancels_and_cleans_temporary(monkeypatch, tmp_path, test_font):
    font, data = test_font
    calls = []

    async def respond(request):
        calls.append(request)
        await asyncio.sleep(1)
        return httpx.Response(200, content=data)

    install_transport(monkeypatch, respond)
    manager = FontManager(tmp_path, (font,), budget=0.03, cooldown=100)
    assert await manager.ensure("A") == ()
    assert await manager.ensure("A") == ()
    assert len(calls) == 1
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.asyncio
async def test_download_timeout_keeps_valid_cached_fallback(monkeypatch, tmp_path, test_font):
    font, data = test_font
    fallback = replace(font, id="fallback", filename="fallback.ttf", priority=100)
    (tmp_path / fallback.filename).write_bytes(data)

    async def respond(request):
        await asyncio.sleep(1)
        return httpx.Response(200, content=data)

    install_transport(monkeypatch, respond)
    manager = FontManager(tmp_path, (font, fallback), budget=0.03)
    assert await manager.ensure("A") == (fallback,)


@pytest.mark.asyncio
async def test_valid_cache_needs_no_client(monkeypatch, tmp_path, test_font):
    font, data = test_font
    (tmp_path / font.filename).write_bytes(data)
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: pytest.fail("Cache is offline"))
    assert await FontManager(tmp_path, (font,)).ensure("A") == (font,)


@pytest.mark.asyncio
async def test_modified_cached_font_is_revalidated_and_repaired(monkeypatch, tmp_path, test_font):
    font, data = test_font
    target = tmp_path / font.filename
    target.write_bytes(data)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=data)

    install_transport(monkeypatch, respond)
    manager = FontManager(tmp_path, (font,))
    assert await manager.ensure("A") == (font,)
    target.write_bytes(data[:-1] + bytes([data[-1] ^ 255]))
    assert await manager.ensure("A") == (font,)
    assert len(requests) == 1
    assert validate_font(target, font)


def test_visible_text_includes_nested_tweets_translations_and_nga_code():
    info = MediaInfo(platform="nga", resource_id="1", url="https://example.test", title="\U00020bb7",
                     description='<pre class="nga-code">𝄞 &amp; བོད་</pre>',
                     translated_title="नमस्ते", author="مرحبا", tags=["বাংলা"],
                     quote_tweet={"text": "👩‍💻", "translated_text": "తెలుగు"},
                     reply_chain=[{"user_name": "ქართული", "text": "தமிழ்"}])
    text = CardGenerator._visible_text(info)
    for value in ["\U00020bb7", "𝄞 & བོད་", "नमस्ते", "مرحبا", "বাংলা", "👩‍💻",
                  "తెలుగు", "ქართული", "தமிழ்"]:
        assert value in text
    assert "nga-code" not in text


def test_css_has_shared_fallback_and_absolute_escaped_uri(tmp_path, test_font):
    font, _ = test_font
    manager = FontManager(tmp_path / "font cache #1", (font,))
    css = manager.build_css((font,))
    assert "--media-parser-fonts:" in css
    assert manager.directory.as_uri() in css
    assert "font-weight:400" in css
    assert "font-display:swap" in css
