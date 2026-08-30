import io
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.parsers import pixiv as pixiv_module
from nonebot_plugin_media_parser.parsers.pixiv import PixivParser


def _install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(pixiv_module.httpx, "AsyncClient", client_factory)


@pytest.fixture
def pixiv_config(monkeypatch):
    config = SimpleNamespace(
        media_parser_timeout=2,
        media_parser_proxy=None,
        media_parser_pixiv_mirror="i.pixiv.re",
        media_parser_convert_to_gif=True,
    )
    monkeypatch.setattr(pixiv_module, "get_config", lambda: config)
    return config


def _info_body(*, illust_type: int = 0) -> dict:
    return {
        "error": False,
        "message": "",
        "body": {
            "id": "149057833",
            "illustId": "149057833",
            "title": "宮舞",
            "description": "第一行<br>第二行 &amp; <strong>加粗</strong>",
            "illustType": illust_type,
            "userId": "2520952",
            "userName": "カンパ",
            "likeCount": 1234,
            "viewCount": "5678",
            "tags": {
                "tags": [
                    {"tag": "宮舞モカ", "translation": {"zh": "宫舞摩卡"}},
                    {"tag": "被り物", "translation": None},
                ]
            },
        },
    }


def _pages_body(count: int = 1) -> dict:
    return {
        "error": False,
        "message": "",
        "body": [
            {
                "urls": {
                    "regular": (
                        "https://i.pximg.net/img-master/img/2026/08/30/"
                        f"149057833_p{index}_master1200.jpg"
                    ),
                    "original": (
                        "https://i.pximg.net/img-original/img/2026/08/30/"
                        f"149057833_p{index}.jpg"
                    ),
                }
            }
            for index in range(count)
        ],
    }


def _json_response(request: httpx.Request, payload: dict, status: int = 200):
    return httpx.Response(status, request=request, json=payload)


@pytest.mark.asyncio
async def test_parse_maps_pixiv_ajax_fields_and_multipage_urls(monkeypatch, pixiv_config):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request):
        requests.append(request)
        if request.url.path.endswith("/pages"):
            return _json_response(request, _pages_body(2))
        return _json_response(request, _info_body())

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")

    assert result.title == "宮舞"
    assert result.author == "カンパ"
    assert result.author_id == "2520952"
    assert result.description == "第一行\n第二行 & 加粗"
    assert result.likes == 1234
    assert result.views == 5678
    assert result.tags == ["宫舞摩卡", "被り物"]
    assert result.media_count == 2
    assert result.thumbnail == (
        "https://i.pixiv.re/img-master/img/2026/08/30/149057833_p0_master1200.jpg"
    )
    assert [media["url"] for media in result.media_urls] == [
        "https://i.pixiv.re/img-original/img/2026/08/30/149057833_p0.jpg",
        "https://i.pixiv.re/img-original/img/2026/08/30/149057833_p1.jpg",
    ]
    assert requests[0].url.params["lang"] == "zh"
    assert requests[0].headers["referer"].endswith("/artworks/149057833")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"error": True, "message": "", "body": []},
        {"error": False, "message": "", "body": []},
        {"message": "The phixiv API is no longer available"},
    ],
)
async def test_parse_rejects_business_errors_and_invalid_bodies(
    monkeypatch, pixiv_config, payload
):
    def handler(request: httpx.Request):
        return _json_response(request, payload)

    _install_transport(monkeypatch, handler)

    with pytest.raises(ValueError, match="Pixiv"):
        await PixivParser().parse("149057833")


@pytest.mark.asyncio
async def test_parse_rejects_missing_page_urls(monkeypatch, pixiv_config):
    def handler(request: httpx.Request):
        if request.url.path.endswith("/pages"):
            return _json_response(request, {"error": False, "body": [{}]})
        return _json_response(request, _info_body())

    _install_transport(monkeypatch, handler)

    with pytest.raises(ValueError, match="没有可用图片地址"):
        await PixivParser().parse("149057833")


@pytest.mark.asyncio
async def test_parse_ugoira_uses_mirror_zip_and_frame_metadata(monkeypatch, pixiv_config):
    def handler(request: httpx.Request):
        if request.url.path.endswith("/pages"):
            return _json_response(request, _pages_body())
        if request.url.path.endswith("/ugoira_meta"):
            return _json_response(
                request,
                {
                    "error": False,
                    "body": {
                        "src": (
                            "https://i.pximg.net/img-zip-ugoira/img/2026/08/30/"
                            "149057833_ugoira600x600.zip"
                        ),
                        "frames": [
                            {"file": "000000.jpg", "delay": 40},
                            {"file": "000001.jpg", "delay": 80},
                        ],
                    },
                },
            )
        return _json_response(request, _info_body(illust_type=2))

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")

    assert result.media_count == 1
    assert result.media_urls == [
        {
            "url": (
                "https://i.pixiv.re/img-zip-ugoira/img/2026/08/30/"
                "149057833_ugoira600x600.zip"
            ),
            "type": "ugoira",
            "frames": [
                {"file": "000000.jpg", "delay": 40},
                {"file": "000001.jpg", "delay": 80},
            ],
            "fallback_url": (
                "https://i.pixiv.re/img-original/img/2026/08/30/149057833_p0.jpg"
            ),
        }
    ]


def _ugoira_zip() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for index, color in enumerate(((255, 0, 0), (0, 255, 0))):
            image_data = io.BytesIO()
            Image.new("RGB", (8, 8), color).save(image_data, format="JPEG")
            archive.writestr(f"{index:06d}.jpg", image_data.getvalue())
    return output.getvalue()


def _ugoira_media_info() -> MediaInfo:
    return MediaInfo(
        platform="pixiv",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="宮舞",
        media_count=1,
        media_urls=[
            {
                "url": "https://i.pximg.net/ugoira.zip",
                "type": "ugoira",
                "frames": [
                    {"file": "000000.jpg", "delay": 40},
                    {"file": "000001.jpg", "delay": 80},
                ],
                "fallback_url": "https://i.pximg.net/149057833_p0.jpg",
            }
        ],
    )


@pytest.mark.asyncio
async def test_download_ugoira_converts_zip_to_animated_gif(monkeypatch, pixiv_config):
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            request=request,
            content=_ugoira_zip(),
            headers={"Content-Type": "application/zip"},
        )

    _install_transport(monkeypatch, handler)
    files = await PixivParser().download_media(_ugoira_media_info())

    assert len(files) == 1
    assert files[0].media_type == "gif"
    with Image.open(io.BytesIO(files[0].data)) as image:
        assert image.n_frames == 2
        assert image.info["loop"] == 0
        assert image.info["duration"] == 40
        image.seek(1)
        assert image.info["duration"] == 80


@pytest.mark.asyncio
async def test_download_ugoira_disabled_falls_back_to_first_frame(
    monkeypatch, pixiv_config
):
    pixiv_config.media_parser_convert_to_gif = False
    requested_paths: list[str] = []

    def handler(request: httpx.Request):
        requested_paths.append(request.url.path)
        return httpx.Response(
            200,
            request=request,
            content=b"jpeg-data",
            headers={"Content-Type": "image/jpeg"},
        )

    _install_transport(monkeypatch, handler)
    files = await PixivParser().download_media(_ugoira_media_info())

    assert len(files) == 1
    assert files[0].media_type == "image"
    assert requested_paths == ["/149057833_p0.jpg"]


@pytest.mark.asyncio
async def test_download_rejects_non_image_content(monkeypatch, pixiv_config):
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            request=request,
            content=b"<html>error</html>",
            headers={"Content-Type": "text/html"},
        )

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="pixiv",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="宮舞",
        media_count=1,
        media_urls=[
            {"url": "https://i.pximg.net/149057833_p0.jpg", "type": "image"}
        ],
    )

    assert await PixivParser().download_media(info) == []


def test_mirror_rewrite_accepts_bare_host_and_full_origin():
    source = "https://i.pximg.net/img-original/example.jpg?token=1"

    assert PixivParser._rewrite_pixiv_url(source, "i.pixiv.re") == (
        "https://i.pixiv.re/img-original/example.jpg?token=1"
    )
    assert PixivParser._rewrite_pixiv_url(source, "http://mirror.example/") == (
        "http://mirror.example/img-original/example.jpg?token=1"
    )
