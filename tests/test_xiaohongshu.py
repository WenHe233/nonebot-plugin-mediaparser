import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.parsers import xiaohongshu as xhs_module
from nonebot_plugin_media_parser.parsers.base import ParserUpstreamError
from nonebot_plugin_media_parser.parsers.xiaohongshu import (
    XiaohongshuParser,
    _parse_cn_count,
    _replace_js_undefined,
)
from nonebot_plugin_media_parser.utils import remote_media


def _make_png_bytes(color=(220, 40, 60), size=(24, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(xhs_module.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(remote_media.httpx, "AsyncClient", client_factory)

    async def always_public(_host: str) -> bool:
        return True

    monkeypatch.setattr(remote_media, "is_public_host", always_public)


@pytest.fixture
def xhs_config(monkeypatch):
    config = SimpleNamespace(
        media_parser_timeout=5,
        media_parser_proxy=None,
        media_parser_xiaohongshu_cookies=None,
    )
    monkeypatch.setattr(xhs_module, "get_config", lambda: config)
    return config


def test_replace_js_undefined_preserves_string_literals():
    raw = '{"title":"literal undefined value","empty":undefined,"arr":[1,undefined,"undefined"]}'
    cleaned = _replace_js_undefined(raw)
    data = json.loads(cleaned)
    assert data == {
        "title": "literal undefined value",
        "empty": None,
        "arr": [1, None, "undefined"],
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (123, 123),
        ("456", 456),
        ("1.2万", 12000),
        ("2.5w+", 25000),
        ("10+", 10),
        ("1,234", 1234),
        ("", None),
        (None, None),
    ],
)
def test_parse_cn_count(raw, expected):
    assert _parse_cn_count(raw) == expected


@pytest.mark.asyncio
async def test_parse_short_link_and_explore_image_note(monkeypatch, xhs_config):
    img_bytes = _make_png_bytes()
    avatar_bytes = _make_png_bytes(color=(10, 20, 30))
    image_hits = 0

    state_json = (
        '{"note":{"noteDetailMap":{"68feefe40000000007030c4a":{"note":{'
        '"type":"normal",'
        '"title":"周末露营攻略",'
        '"desc":"超棒的营地 #露营[话题]# 推荐\\n注意带外套",'
        '"time":1740000000000,'
        '"ipLocation":"浙江",'
        '"user":{"nickname":"露营达人","userId":"u100","avatar":"https://sns-avatar-qc.xhscdn.com/a.png"},'
        '"interactInfo":{"likedCount":"1.5万","collectedCount":"3200","commentCount":"88","shareCount":"12"},'
        '"tagList":[{"name":"露营"},{"name":"周末去哪儿"}],'
        '"imageList":['
        '{"infoList":[{"imageScene":"WB_PRV","url":"http://sns-webpic-qc.xhscdn.com/p1.png"},{"imageScene":"WB_DFT","url":"http://sns-webpic-qc.xhscdn.com/1.png"}]},'
        '{"urlDefault":"http://sns-webpic-qc.xhscdn.com/2.png"}'
        '],'
        '"video":undefined'
        '}}}}}'
    )
    html_page = f"<html><script>window.__INITIAL_STATE__={state_json}</script></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal image_hits
        url = str(request.url)
        if url.startswith("https://xhslink.com/a/abc123"):
            return httpx.Response(
                302,
                headers={
                    "Location": "https://www.xiaohongshu.com/discovery/item/68feefe40000000007030c4a?xsec_token=TOK123&xsec_source=app_share"
                },
            )
        if "/explore/68feefe40000000007030c4a" in url:
            assert "xsec_token=TOK123" in url
            return httpx.Response(200, text=html_page)
        if "sns-avatar-qc.xhscdn.com" in url:
            return httpx.Response(200, content=avatar_bytes)
        if "sns-webpic-qc.xhscdn.com" in url:
            image_hits += 1
            return httpx.Response(200, content=img_bytes)
        return httpx.Response(404)

    _install_transport(monkeypatch, handler)
    parser = XiaohongshuParser()
    info = await parser.parse("https://xhslink.com/a/abc123")

    assert info.platform == "xiaohongshu"
    assert info.resource_id == "68feefe40000000007030c4a"
    assert info.url == "https://www.xiaohongshu.com/explore/68feefe40000000007030c4a"
    assert info.title == "周末露营攻略"
    assert "#露营 推荐" in info.description
    assert "[话题]" not in info.description
    assert info.author == "露营达人"
    assert info.user_avatar and info.user_avatar.startswith("data:image/png;base64,")
    assert info.likes == 15000
    assert info.replies_count == 88
    assert info.extra["collected_count"] == 3200
    assert info.extra["ip_location"] == "浙江"
    assert info.extra["note_type"] == "image"
    assert len(info.extra["preview_images"]) == 2
    assert info.media_count == 2
    assert image_hits == 2

    # download_media 复用预取缓存，不重复发起图片下载
    files = await parser.download_media(info)
    assert len(files) == 2
    assert all(f.media_type == "image" for f in files)
    assert image_hits == 2


@pytest.mark.asyncio
async def test_explore_fallback_to_discovery_video_note(monkeypatch, xhs_config):
    cover_bytes = _make_png_bytes()
    video_bytes = b"\x00\x00\x00\x18ftypmp42fakevideo"

    discovery_state = {
        "noteData": {
            "data": {
                "noteData": {
                    "type": "video",
                    "title": "",
                    "desc": "猫咪跳舞视频\n第二行说明",
                    "time": 1740000000000,
                    "user": {"nickName": "猫奴", "avatar": ""},
                    "imageList": [{"url": "http://sns-webpic-qc.xhscdn.com/cover.png"}],
                    "video": {
                        "media": {
                            "stream": {
                                "h265": [
                                    {
                                        "masterUrl": "https://sns-video-bd.xhscdn.com/broken.mp4",
                                        "backupUrls": ["https://sns-video-bd.xhscdn.com/ok.mp4"],
                                    }
                                ]
                            }
                        }
                    },
                }
            },
            "normalNotePreloadData": {
                "imagesList": [{"urlSizeLarge": "https://sns-webpic-qc.xhscdn.com/cover.png"}]
            },
        }
    }
    discovery_html = (
        f"<html><script>window.__INITIAL_STATE__={json.dumps(discovery_state)}</script></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/explore/" in url:
            return httpx.Response(200, text="<html>empty</html>")
        if "/discovery/item/" in url:
            return httpx.Response(200, text=discovery_html)
        if "cover.png" in url:
            return httpx.Response(200, content=cover_bytes)
        if "broken.mp4" in url:
            return httpx.Response(404)
        if "ok.mp4" in url:
            return httpx.Response(200, content=video_bytes)
        return httpx.Response(404)

    _install_transport(monkeypatch, handler)
    parser = XiaohongshuParser()
    info = await parser.parse("https://www.xiaohongshu.com/explore/abc999?xsec_token=xyz")

    assert info.title == "猫咪跳舞视频"
    assert info.extra["note_type"] == "video"
    files = await parser.download_media(info)
    assert len(files) == 1
    assert files[0].media_type == "video"
    assert files[0].data == video_bytes


@pytest.mark.asyncio
async def test_login_redirect_raises_clear_upstream_error(monkeypatch, xhs_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "https://www.xiaohongshu.com/website-login/captcha"},
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ParserUpstreamError, match="风控|登录"):
        await XiaohongshuParser().parse("https://www.xiaohongshu.com/explore/abc123")


@pytest.mark.asyncio
async def test_short_link_rejects_untrusted_redirect_host(monkeypatch, xhs_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(ParserUpstreamError, match="无效"):
        await XiaohongshuParser().parse("https://xhslink.com/a/bad")


@pytest.mark.asyncio
async def test_cookie_not_sent_to_short_link_and_webp_transcoded_and_video_safety(
    monkeypatch, xhs_config
):
    xhs_config.media_parser_xiaohongshu_cookies = "a1=secret_session"
    buf = io.BytesIO()
    webp_img = Image.new("RGB", (40, 20), color=(255, 100, 100))
    exif = webp_img.getexif()
    exif[274] = 6  # Orientation=6 (90° CW -> 应转置为 20x40 竖图)
    webp_img.save(buf, format="WEBP", exif=exif)
    webp_bytes = buf.getvalue()

    gif_buf = io.BytesIO()
    Image.new("P", (16, 16)).save(gif_buf, format="GIF")
    gif_bytes = gif_buf.getvalue()

    short_link_had_cookie = False
    explore_had_cookie = False

    state = {
        "note": {
            "noteDetailMap": {
                "n123": {
                    "note": {
                        "type": "normal",
                        "title": "WebP测试",
                        "desc": "正文",
                        "user": {"nickname": "作者", "avatar": ""},
                        "imageList": [
                            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/pic.webp"},
                            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/anim.gif"},
                        ],
                    }
                }
            }
        }
    }
    # 包含前置注释干扰与尾部其他 JS 语句，验证 finditer + 括号配平提取器不受干扰
    html_page = (
        "<html><script>// window.__INITIAL_STATE__ = null;\n"
        f"window.__INITIAL_STATE__={json.dumps(state)};window.__OTHER__={{a:1}};</script></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal short_link_had_cookie, explore_had_cookie
        url = str(request.url)
        if "xhslink.com" in url:
            short_link_had_cookie = "cookie" in request.headers
            return httpx.Response(
                302,
                headers={"Location": "https://www.xiaohongshu.com/explore/n123?xsec_token=T"},
            )
        if "/explore/n123" in url:
            explore_had_cookie = request.headers.get("cookie") == "a1=secret_session"
            return httpx.Response(200, text=html_page)
        if "pic.webp" in url:
            assert "image/avif" not in request.headers.get("accept", "")
            return httpx.Response(200, content=webp_bytes)
        if "anim.gif" in url:
            return httpx.Response(200, content=gif_bytes)
        return httpx.Response(404)

    _install_transport(monkeypatch, handler)
    parser = XiaohongshuParser()
    info = await parser.parse("http://xhslink.com/a/short")

    assert short_link_had_cookie is False
    assert explore_had_cookie is True
    files = await parser.download_media(info)
    assert len(files) == 2
    # WebP 已按 EXIF 方向校正并转为兼容性 JPEG (40x20 -> 20x40)
    assert files[0].filename.endswith(".jpg")
    assert files[0].media_type == "image"
    assert files[0].data[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(files[0].data)) as out_im:
        assert out_im.size == (20, 40)
    # GIF 正确标记为 media_type="gif"，保证 Telegram 按动图发送
    assert files[1].filename.endswith(".gif")
    assert files[1].media_type == "gif"


def test_xiaohongshu_video_urls_handles_str_and_invalid_backup_and_inf():
    assert _parse_cn_count("inf") is None
    assert _parse_cn_count(float("inf")) is None
    note = {
        "video": {
            "media": {
                "stream": {
                    "h264": [
                        {
                            "masterUrl": "https://v.xhscdn.com/a.mp4",
                            "backupUrl": "https://v.xhscdn.com/b.mp4",
                            "backupUrls": 12345,
                        }
                    ]
                }
            }
        }
    }
    assert XiaohongshuParser._extract_video_urls(note) == [
        "https://v.xhscdn.com/a.mp4",
        "https://v.xhscdn.com/b.mp4",
    ]


@pytest.mark.asyncio
async def test_xiaohongshu_video_rejects_html_error_page_and_uses_backup(monkeypatch, xhs_config):
    video_bytes = b"\x00\x00\x00\x18ftypmp42valid"

    def handler(request: httpx.Request) -> httpx.Response:
        if "bad.mp4" in str(request.url):
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>Expired</html>")
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=video_bytes)

    _install_transport(monkeypatch, handler)
    from nonebot_plugin_media_parser.models.media import MediaInfo

    info = MediaInfo(
        platform="xiaohongshu",
        resource_id="v1",
        url="https://www.xiaohongshu.com/explore/v1",
        title="t",
        media_urls=[
            {
                "url": "https://v.xhscdn.com/bad.mp4",
                "backup_urls": ["https://v.xhscdn.com/good.mp4"],
                "type": "video",
            }
        ],
    )
    files = await XiaohongshuParser().download_media(info)
    assert len(files) == 1
    assert files[0].data == video_bytes
