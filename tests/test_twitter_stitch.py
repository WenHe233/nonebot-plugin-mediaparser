import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from jinja2 import Environment, FileSystemLoader
from PIL import Image

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.core.image_translator import ImageTranslationSession
from nonebot_plugin_media_parser.core.permission import PermissionChecker
from nonebot_plugin_media_parser.models.media import MediaFile, MediaInfo
from nonebot_plugin_media_parser.parsers import twitter as twitter_module
from nonebot_plugin_media_parser.parsers.twitter import TwitterParser
from nonebot_plugin_media_parser.utils.images import compose_horizontal


def picture(color, size):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return output.getvalue()


def sample():
    files = [
        MediaFile(filename=f"{index}.png", data=picture(color, (12, 16)), media_type="image")
        for index, color in enumerate(("red", "green", "blue"))
    ]
    info = MediaInfo(
        platform="twitter",
        resource_id="2100539262399853013",
        url="https://x.com/ti_owo/status/2100539262399853013",
        title="",
        media_urls=[{"url": f"https://example.com/{i}.jpg", "type": "image"} for i in range(3)],
    )
    return info, files


def test_real_sample_dimensions_order_and_seams():
    data = compose_horizontal([picture(color, (1200, 1600)) for color in ("red", "green", "blue")])
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (3600, 1600)
        assert image.format == "PNG"
        assert image.getpixel((1199, 800)) == (255, 0, 0, 255)
        assert image.getpixel((1200, 800)) == (0, 128, 0, 255)
        assert image.getpixel((2399, 800)) == (0, 128, 0, 255)
        assert image.getpixel((2400, 800)) == (0, 0, 255, 255)


def test_different_sizes_preserve_ratios_without_upscaling():
    data = compose_horizontal([picture("red", (50, 100)), picture("blue", (200, 200))])
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (150, 100)
        assert image.getpixel((49, 0))[0] == 255
        assert image.getpixel((50, 0))[2] == 255
    data = compose_horizontal([picture("red", (3000, 100)), picture("blue", (3000, 100))])
    with Image.open(io.BytesIO(data)) as image:
        assert max(image.size) <= 4096


@pytest.mark.asyncio
async def test_twitter_download_requests_originals_and_keeps_video_urls(monkeypatch):
    cfg = MediaParserConfig()
    monkeypatch.setattr(twitter_module, "get_config", lambda: cfg)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"media")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        twitter_module.httpx,
        "AsyncClient",
        lambda **kwargs: client(
            **kwargs,
            transport=httpx.MockTransport(handler),
        ),
    )
    info, _ = sample()
    info.media_urls = [
        {"type": "image", "url": "https://pbs.twimg.com/media/a.jpg"},
        {"type": "image", "url": "https://pbs.twimg.com/media/b?format=png&name=small"},
        {"type": "video", "url": "https://video.twimg.com/c.mp4?tag=1"},
    ]
    files = await TwitterParser().download_media(info)
    assert len(files) == 3
    assert requests[0].url.params["name"] == "orig"
    assert requests[1].url.params == httpx.QueryParams({"format": "png", "name": "orig"})
    assert str(requests[2].url) == "https://video.twimg.com/c.mp4?tag=1"


@pytest.mark.asyncio
async def test_twitter_original_unavailable_falls_back_to_existing_url(monkeypatch):
    monkeypatch.setattr(twitter_module, "get_config", MediaParserConfig)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404 if "name" in request.url.params else 200, content=b"image")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        twitter_module.httpx,
        "AsyncClient",
        lambda **kwargs: client(
            **kwargs,
            transport=httpx.MockTransport(handler),
        ),
    )
    info, _ = sample()
    info.media_urls = [{"type": "image", "url": "https://pbs.twimg.com/media/a.jpg"}]
    assert len(await TwitterParser().download_media(info)) == 1
    assert len(requests) == 2
    assert "name" not in requests[1].url.params


@pytest.mark.asyncio
async def test_stitch_reuses_downloads_and_translation_reads_only_originals(monkeypatch):
    info, files = sample()
    parser = SimpleNamespace(
        parse=AsyncMock(return_value=info), download_media=AsyncMock(return_value=files)
    )
    generator = SimpleNamespace(generate=AsyncMock(return_value=b"card"))
    cfg = MediaParserConfig(
        media_parser_modify_hash=False,
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="test",
    )
    request = AsyncMock(return_value="译文")
    monkeypatch.setattr(ImageTranslationSession, "_request", request)
    messages = await plugin.build_messages_for_match(
        "twitter",
        info.resource_id,
        parser,
        cfg,
        PermissionChecker(cfg),
        generator,
        False,
        need_image_translation=True,
        stitch_images=True,
    )
    parser.download_media.assert_awaited_once_with(info)
    assert [message.type for message in messages] == ["image"] * 5 + ["text"] * 3
    request.assert_awaited()
    assert request.await_count == 3
    combined = base64.b64decode(messages[4].data["file"][9:])
    assert generator.generate.call_args.kwargs["twitter_stitched_image"] == combined
    with Image.open(io.BytesIO(combined)) as image:
        assert image.size == (36, 16)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["single", "video", "missing", "broken"])
async def test_ineligible_or_incomplete_stitch_keeps_original_results(mode):
    info, files = sample()
    if mode == "single":
        info.media_urls = info.media_urls[:1]
        files = files[:1]
    elif mode == "video":
        info.media_urls[1]["type"] = "video"
        files[1] = MediaFile(filename="a.mp4", data=b"video", media_type="video")
    elif mode == "missing":
        files = files[:2]
    else:
        files[1] = MediaFile(filename="bad.png", data=b"broken", media_type="image")
    parser = SimpleNamespace(
        parse=AsyncMock(return_value=info), download_media=AsyncMock(return_value=files)
    )
    generator = SimpleNamespace(generate=AsyncMock(return_value=b"card"))
    cfg = MediaParserConfig(media_parser_modify_hash=False)
    messages = await plugin.build_messages_for_match(
        "twitter",
        info.resource_id,
        parser,
        cfg,
        PermissionChecker(cfg),
        generator,
        False,
        stitch_images=True,
    )
    assert len(messages) == len(files) + 2
    assert messages[0].type == "image"
    assert messages[-1].type == "text"
    assert "twitter_stitched_image" not in generator.generate.call_args.kwargs


@pytest.mark.asyncio
async def test_translation_works_when_raw_media_sending_is_disabled(monkeypatch):
    info, files = sample()
    parser = SimpleNamespace(
        parse=AsyncMock(return_value=info), download_media=AsyncMock(return_value=files)
    )
    cfg = MediaParserConfig(
        media_parser_send_card=False,
        media_parser_send_media=False,
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="test",
    )
    monkeypatch.setattr(ImageTranslationSession, "_request", AsyncMock(return_value="译文"))
    messages = await plugin.build_messages_for_match(
        "twitter",
        info.resource_id,
        parser,
        cfg,
        PermissionChecker(cfg),
        object(),
        False,
        need_image_translation=True,
    )
    assert len(messages) == 3
    assert all(message.type == "text" for message in messages)
    parser.download_media.assert_awaited_once()


@pytest.mark.asyncio
async def test_horizontal_template_uses_complete_embedded_image(monkeypatch):
    info, files = sample()
    combined = compose_horizontal([file.data for file in files])
    captured = {}

    async def render(**kwargs):
        captured.update(kwargs)
        return b"card"

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", AsyncMock())
    monkeypatch.setattr(card_module, "template_to_pic", render)
    generator = CardGenerator()
    await generator.generate(info, twitter_stitched_image=combined)
    environment = Environment(loader=FileSystemLoader(generator.template_path), autoescape=True)
    html = environment.get_template("twitter_card.html.jinja2").render(**captured["templates"])
    assert 'class="tweet-media horizontal-media"' in html
    assert "data:image/png;base64," in html
    assert 'class="media-grid' not in html
    await generator.generate(info, preview_image_url="https://example.com/0.jpg")
    html = environment.get_template("twitter_card.html.jinja2").render(**captured["templates"])
    assert 'class="media-grid grid-3"' in html
