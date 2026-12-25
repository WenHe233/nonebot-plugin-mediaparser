import asyncio
import io
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.parsers import pixiv as pixiv_module
from nonebot_plugin_media_parser.parsers.base import ContentRatingDisabledError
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
        media_parser_pixiv_r18_enabled=False,
        media_parser_pixiv_r18g_enabled=False,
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


def _restricted_info_body(
    *, x_restrict: int = 1, illust_type: int = 1, page_count: int = 4
) -> dict:
    payload = _info_body(illust_type=illust_type)
    body = payload["body"]
    body.update(
        {
            "xRestrict": x_restrict,
            "pageCount": page_count,
            "urls": {
                "mini": None,
                "thumb": None,
                "small": None,
                "regular": None,
                "original": None,
            },
            "userIllusts": {
                "149057833": {
                    "url": (
                        "https://i.pximg.net/c/250x250_80_a2/custom-thumb/img/"
                        "2026/08/30/17/49/20/149057833_p0_custom1200.jpg"
                    ),
                    "pageCount": page_count,
                    "xRestrict": x_restrict,
                }
            },
        }
    )
    return payload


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
        "https://i.pximg.net/img-master/img/2026/08/30/149057833_p0_master1200.jpg"
    )
    assert [media["url"] for media in result.media_urls] == [
        "https://i.pximg.net/img-original/img/2026/08/30/149057833_p0.jpg",
        "https://i.pximg.net/img-original/img/2026/08/30/149057833_p1.jpg",
    ]
    assert result.media_urls[0]["fallback_urls"] == [
        "https://i.pximg.net/img-master/img/2026/08/30/149057833_p0_master1200.jpg"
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
async def test_parse_restricted_work_derives_all_pages_without_cookie(
    monkeypatch, pixiv_config
):
    pixiv_config.media_parser_pixiv_r18_enabled = True
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request):
        requests.append(request)
        assert not request.url.path.endswith("/pages")
        assert not request.url.path.endswith("/ugoira_meta")
        return _json_response(request, _restricted_info_body())

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")

    assert result.content_rating == "r18"
    assert result.media_count == 4
    assert result.thumbnail == (
        "https://i.pximg.net/img-master/img/2026/08/30/17/49/20/"
        "149057833_p0_master1200.jpg"
    )
    assert [media["url"] for media in result.media_urls] == [
        "https://i.pximg.net/img-original/img/2026/08/30/17/49/20/"
        f"149057833_p{page}.jpg"
        for page in range(4)
    ]
    assert result.media_urls[0]["fallback_urls"] == [
        "https://i.pximg.net/img-original/img/2026/08/30/17/49/20/"
        "149057833_p0.png",
        "https://i.pximg.net/img-original/img/2026/08/30/17/49/20/"
        "149057833_p0.gif",
        "https://i.pximg.net/img-master/img/2026/08/30/17/49/20/"
        "149057833_p0_master1200.jpg",
    ]
    assert len(requests) == 1
    assert "cookie" not in requests[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("x_restrict", "rating_label"),
    [(1, "R-18"), (2, "R-18G")],
)
async def test_parse_restricted_work_requires_its_own_switch(
    monkeypatch, pixiv_config, x_restrict, rating_label
):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request):
        requests.append(request)
        return _json_response(
            request, _restricted_info_body(x_restrict=x_restrict)
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ContentRatingDisabledError, match=rating_label):
        await PixivParser().parse("149057833")

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_parse_rejects_login_only_work_without_requesting_pages(
    monkeypatch, pixiv_config
):
    payload = _info_body()
    payload["body"]["isLoginOnly"] = True
    requested_paths: list[str] = []

    def handler(request: httpx.Request):
        requested_paths.append(request.url.path)
        return _json_response(request, payload)

    _install_transport(monkeypatch, handler)
    with pytest.raises(ValueError, match="仅登录可见"):
        await PixivParser().parse("149057833")

    assert requested_paths == ["/ajax/illust/149057833"]


@pytest.mark.asyncio
async def test_parse_r18g_uses_separate_switch(monkeypatch, pixiv_config):
    pixiv_config.media_parser_pixiv_r18_enabled = False
    pixiv_config.media_parser_pixiv_r18g_enabled = True

    def handler(request: httpx.Request):
        return _json_response(request, _restricted_info_body(x_restrict=2))

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")
    assert result.content_rating == "r18g"


@pytest.mark.asyncio
async def test_parse_restricted_ugoira_falls_back_to_static_first_frame(
    monkeypatch, pixiv_config
):
    pixiv_config.media_parser_pixiv_r18_enabled = True
    requested_paths: list[str] = []

    def handler(request: httpx.Request):
        requested_paths.append(request.url.path)
        return _json_response(
            request, _restricted_info_body(illust_type=2, page_count=1)
        )

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")

    assert requested_paths == ["/ajax/illust/149057833"]
    assert result.media_count == 1
    assert result.media_urls[0]["type"] == "image"


@pytest.mark.asyncio
async def test_parse_restricted_ugoira_without_p0_anchor_derives_ugoira0(
    monkeypatch, pixiv_config
):
    """现网 Ugoira 的 userIllusts.url 为 {id}_square1200.jpg（无 _p0），受限降级应正确派生 _ugoira0。"""
    pixiv_config.media_parser_pixiv_r18_enabled = True
    payload = _restricted_info_body(illust_type=2, page_count=1)
    payload["body"]["userIllusts"]["149057833"]["url"] = (
        "https://i.pximg.net/c/250x250_80_a2/img-master/img/"
        "2026/12/22/06/07/53/149057833_square1200.jpg"
    )

    def handler(request: httpx.Request):
        return _json_response(request, payload)

    _install_transport(monkeypatch, handler)
    result = await PixivParser().parse("149057833")

    assert result.media_count == 1
    assert result.media_urls[0]["url"] == (
        "https://i.pximg.net/img-original/img/2026/12/22/06/07/53/149057833_ugoira0.jpg"
    )
    assert (
        "https://i.pximg.net/img-master/img/2026/12/22/06/07/53/149057833_master1200.jpg"
        in result.media_urls[0]["fallback_urls"]
    )
    assert result.thumbnail == (
        "https://i.pximg.net/img-master/img/2026/12/22/06/07/53/149057833_master1200.jpg"
    )


def test_restricted_url_derivation_preserves_salted_filename():
    body = _restricted_info_body(page_count=2)["body"]
    body["userIllusts"]["149057833"]["url"] = (
        "https://i.pximg.net/c/250x250_80_a2/img-master/img/"
        "2026/08/30/17/49/20/149057833-a1b2c3_p0_square1200.jpg"
    )

    media, thumbnail = PixivParser._derive_restricted_media(
        body, "149057833", "i.pixiv.re"
    )
    assert "149057833-a1b2c3_p1.jpg" in media[1]["url"]
    assert "149057833-a1b2c3_p0_master1200.jpg" in thumbnail


def test_restricted_url_derivation_rejects_untrusted_anchor():
    body = _restricted_info_body()["body"]
    body["userIllusts"]["149057833"]["url"] = (
        "https://images.example/149057833_p0.jpg"
    )

    with pytest.raises(ValueError, match="没有可派生"):
        PixivParser._derive_restricted_media(body, "149057833", "i.pixiv.re")


@pytest.mark.asyncio
async def test_parse_ugoira_uses_direct_zip_and_frame_metadata(monkeypatch, pixiv_config):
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
                "https://i.pximg.net/img-zip-ugoira/img/2026/08/30/"
                "149057833_ugoira600x600.zip"
            ),
            "type": "ugoira",
            "frames": [
                {"file": "000000.jpg", "delay": 40},
                {"file": "000001.jpg", "delay": 80},
            ],
            "fallback_url": (
                "https://i.pximg.net/img-original/img/2026/08/30/149057833_p0.jpg"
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


@pytest.mark.asyncio
async def test_download_image_tries_original_extensions_then_regular(
    monkeypatch, pixiv_config
):
    requested_paths: list[str] = []

    def handler(request: httpx.Request):
        requested_paths.append(request.url.path)
        if request.url.path.endswith(".jpg"):
            return httpx.Response(404, request=request)
        return httpx.Response(
            200,
            request=request,
            content=b"png-data",
            headers={"Content-Type": "image/png"},
        )

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="pixiv",
        content_rating="r18",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="restricted",
        media_count=1,
        media_urls=[
            {
                "url": "https://i.pixiv.re/path/149057833_p0.jpg",
                "fallback_urls": [
                    "https://i.pixiv.re/path/149057833_p0.png",
                    "https://i.pixiv.re/path/149057833_p0.gif",
                    "https://i.pixiv.re/path/149057833_p0_master1200.jpg",
                ],
                "type": "image",
            }
        ],
    )

    files = await PixivParser().download_media(info)
    assert requested_paths == [
        "/path/149057833_p0.jpg",
        "/path/149057833_p0.png",
    ]
    assert len(files) == 1
    assert files[0].filename == "149057833_p0.png"


def test_mirror_rewrite_accepts_bare_host_and_full_origin():
    source = "https://i.pximg.net/img-original/example.jpg?token=1"

    assert PixivParser._rewrite_pixiv_url(source, "i.pixiv.re") == (
        "https://i.pixiv.re/img-original/example.jpg?token=1"
    )
    assert PixivParser._rewrite_pixiv_url(source, "http://mirror.example/") == (
        "http://mirror.example/img-original/example.jpg?token=1"
    )


def test_host_priority_prefers_direct_on_default_and_custom_mirror_first():
    assert PixivParser._resolve_host_origins("i.pixiv.re") == [
        "https://i.pximg.net",
        "https://i.pixiv.re",
        "https://i.pixiv.cat",
    ]
    assert PixivParser._resolve_host_origins("") == [
        "https://i.pximg.net",
        "https://i.pixiv.re",
        "https://i.pixiv.cat",
    ]
    assert PixivParser._resolve_host_origins("http://mirror.example/") == [
        "http://mirror.example",
        "https://i.pximg.net",
        "https://i.pixiv.cat",
    ]


@pytest.mark.asyncio
async def test_download_failover_degrades_failing_host_and_remembers_r18_extension(
    monkeypatch, pixiv_config
):
    """验证主机故障立即切换且记忆降级，R-18 多图 PNG 仅在首页探测一次 .jpg 404，后续页直接命中 .png。"""
    requested: list[tuple[str, str]] = []

    def handler(request: httpx.Request):
        host = request.url.host
        path = request.url.path
        requested.append((host, path))
        if host == "i.pximg.net":
            return httpx.Response(502, request=request)
        if path.endswith(".jpg"):
            return httpx.Response(404, request=request)
        if path.endswith(".png"):
            return httpx.Response(
                200,
                request=request,
                content=f"png-{path}".encode(),
                headers={"Content-Type": "image/png"},
            )
        return httpx.Response(404, request=request)

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="pixiv",
        content_rating="r18",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="r18 multipage",
        media_count=3,
        media_urls=[
            {
                "url": f"https://i.pximg.net/img-original/img/2026/08/30/149057833_p{p}.jpg",
                "fallback_urls": [
                    f"https://i.pximg.net/img-original/img/2026/08/30/149057833_p{p}.png",
                    f"https://i.pximg.net/img-original/img/2026/08/30/149057833_p{p}.gif",
                    f"https://i.pximg.net/img-master/img/2026/08/30/149057833_p{p}_master1200.jpg",
                ],
                "type": "image",
            }
            for p in range(3)
        ],
    )

    files = await PixivParser().download_media(info)
    assert [f.filename for f in files] == [
        "149057833_p0.png",
        "149057833_p1.png",
        "149057833_p2.png",
    ]
    assert sum(1 for host, _ in requested if host == "i.pximg.net") == 1
    assert ("i.pixiv.re", "/img-original/img/2026/08/30/149057833_p1.jpg") not in requested
    assert ("i.pixiv.re", "/img-original/img/2026/08/30/149057833_p2.jpg") not in requested


@pytest.mark.asyncio
async def test_download_custom_mirror_primary_with_direct_fallback(
    monkeypatch, pixiv_config
):
    pixiv_config.media_parser_pixiv_mirror = "https://custom.mirror.test"
    requested_hosts: list[str] = []

    def handler(request: httpx.Request):
        requested_hosts.append(request.url.host)
        if request.url.host == "custom.mirror.test":
            raise httpx.ConnectTimeout("mirror timeout", request=request)
        return httpx.Response(
            200,
            request=request,
            content=b"direct-ok",
            headers={"Content-Type": "image/jpeg"},
        )

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="pixiv",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="custom",
        media_count=1,
        media_urls=[
            {"url": "https://custom.mirror.test/img-original/149057833_p0.jpg", "type": "image"}
        ],
    )
    files = await PixivParser().download_media(info)
    assert len(files) == 1
    assert files[0].data == b"direct-ok"
    assert requested_hosts == ["custom.mirror.test", "i.pximg.net"]


@pytest.mark.asyncio
async def test_download_aborts_trickling_stream_at_wall_clock_deadline_and_fails_over(
    monkeypatch, pixiv_config
):
    """模拟慢镜像持续滴水式返回数据（不触发单次 read timeout），验证墙钟总超时立即中断并切换主机。"""
    pixiv_config.media_parser_timeout = 0.2
    hit_hosts: list[str] = []

    class TrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(50):
                await asyncio.sleep(0.05)
                yield b"x" * 16

    async def handler(request: httpx.Request):
        hit_hosts.append(request.url.host)
        if request.url.host == "i.pximg.net":
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Type": "image/jpeg"},
                stream=TrickleStream(),
            )
        return httpx.Response(
            200,
            request=request,
            content=b"fast-mirror-bytes",
            headers={"Content-Type": "image/jpeg"},
        )

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="pixiv",
        resource_id="149057833",
        url="https://www.pixiv.net/artworks/149057833",
        title="slow",
        media_count=1,
        media_urls=[{"url": "https://i.pximg.net/149057833_p0.jpg", "type": "image"}],
    )

    files = await PixivParser().download_media(info)
    assert len(files) == 1
    assert files[0].data == b"fast-mirror-bytes"
    assert hit_hosts == ["i.pximg.net", "i.pixiv.re"]


@pytest.mark.asyncio
async def test_fetch_thumbnail_data_uri_inlines_preview_via_failover(
    monkeypatch, pixiv_config
):
    img_buf = io.BytesIO()
    Image.new("RGB", (800, 600), color=(40, 120, 200)).save(img_buf, format="JPEG")
    img_bytes = img_buf.getvalue()

    def handler(request: httpx.Request):
        if request.url.host == "i.pximg.net":
            return httpx.Response(503, request=request)
        return httpx.Response(
            200,
            request=request,
            content=img_bytes,
            headers={"Content-Type": "image/jpeg"},
        )

    _install_transport(monkeypatch, handler)
    uri = await PixivParser().fetch_thumbnail_data_uri(
        "https://i.pximg.net/img-master/img/2026/08/30/149057833_p0_master1200.jpg",
        referer="https://www.pixiv.net/artworks/149057833",
    )
    assert uri is not None
    assert uri.startswith("data:image/jpeg;base64,")
