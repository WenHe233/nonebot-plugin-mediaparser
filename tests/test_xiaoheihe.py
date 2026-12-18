import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.parsers import xiaoheihe as xhh_module
from nonebot_plugin_media_parser.parsers.base import ParserUpstreamError
from nonebot_plugin_media_parser.parsers.xiaoheihe import XiaoheiheParser
from nonebot_plugin_media_parser.utils import remote_media
from nonebot_plugin_media_parser.utils.xiaoheihe_content import (
    render_xiaoheihe_content,
    replace_cube_emojis,
    to_original_image_url,
)


def _make_png_bytes(color=(30, 144, 255), size=(24, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, url: str, payload: dict, *, method: str = "GET", status: int = 200):
        self.url = url
        self._payload = payload
        self.request = SimpleNamespace(method=method)
        self.status = status

    async def json(self):
        return self._payload


class _FakePage:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = responses
        self._listeners: list = []
        self.added_cookies: list = []
        self.routed = False
        self.visited_url: str | None = None
        self.context = SimpleNamespace(add_cookies=self._add_cookies)

    async def _add_cookies(self, cookies):
        self.added_cookies.extend(cookies)

    async def route(self, pattern, handler):
        self.routed = True

    def on(self, event, callback):
        if event == "response":
            self._listeners.append(callback)

    def remove_listener(self, event, callback):
        if callback in self._listeners:
            self._listeners.remove(callback)

    async def goto(self, url, **kwargs):
        self.visited_url = url
        for resp in self._responses:
            for cb in list(self._listeners):
                cb(resp)


@pytest.fixture
def xhh_config(monkeypatch):
    config = SimpleNamespace(
        media_parser_timeout=5,
        media_parser_proxy=None,
        media_parser_xiaoheihe_cookies=None,
    )
    monkeypatch.setattr(xhh_module, "get_config", lambda: config)
    return config


def test_to_original_image_url_restores_cdn_thumb():
    thumb = "https://imgheybox1.max-c.com/bbs/2026/07/18/abcdef0123456789abcdef/thumb.png?imageMogr2/thumbnail/850x"
    assert (
        to_original_image_url(thumb)
        == "https://imgheybox1.max-c.com/bbs/2026/07/18/abcdef0123456789abcdef.png"
    )
    assert to_original_image_url("javascript:alert(1)") == ""


def test_xiaoheihe_content_sanitizes_html_preserves_inline_order_and_emojis():
    raw_blocks = json.dumps(
        [
            {
                "type": "html",
                "text": (
                    '<p>第一段[cube_笑哭]<script>alert(1)</script></p>'
                    '<p><img data-original="https://imgheybox1.max-c.com/bbs/2026/01/01/0123456789abcdef01/thumb.jpg?q=80" onerror="evil()"></p>'
                    '<p><a href="javascript:alert(1)">危险链接</a> <a href="https://www.xiaoheihe.cn">官网</a></p>'
                ),
            },
            # 与内嵌 HTML 重复的 img 块应自动去重
            {
                "type": "img",
                "url": "https://imgheybox1.max-c.com/bbs/2026/01/01/0123456789abcdef01/thumb.jpg?q=50",
            },
            {"type": "text", "text": "结尾说明[cube_未知表情]"},
        ]
    )
    rendered = render_xiaoheihe_content(raw_blocks)

    assert "😂" in rendered.html
    assert "[cube_未知表情]" in rendered.html
    assert "<script" not in rendered.html
    assert "onerror" not in rendered.html
    assert "javascript:" not in rendered.html
    assert 'href="https://www.xiaoheihe.cn"' in rendered.html
    assert rendered.image_urls == (
        "https://imgheybox1.max-c.com/bbs/2026/01/01/0123456789abcdef01.jpg",
    )
    # 保证图片位于两段文字之间，保留原文顺序
    assert rendered.html.index("第一段") < rendered.html.index("xhh-inline-img") < rendered.html.index("结尾说明")


def test_replace_cube_emojis():
    assert replace_cube_emojis("太强了[cube_赞][cube_不存在]") == "太强了👍[cube_不存在]"


@pytest.mark.asyncio
async def test_parse_xiaoheihe_post_and_reuse_image_cache(monkeypatch, xhh_config):
    img_bytes = _make_png_bytes()
    img_hits = 0

    payload = {
        "status": "ok",
        "result": {
            "link": {
                "title": "黑神话 Boss 逃课心得[cube_赞]",
                "text": json.dumps(
                    [
                        {"type": "text", "text": "开局先蓄力"},
                        {
                            "type": "img",
                            "url": "https://imgheybox1.max-c.com/bbs/2026/05/01/abcdef1234567890ab/thumb.png?x=1",
                        },
                        {"type": "text", "text": "二阶段注意闪避"},
                    ]
                ),
                "user": {
                    "username": "盒友一号",
                    "userid": 9988,
                    "avatar": "https://imgheybox1.max-c.com/avatar/u9988.png",
                },
                "create_at": 1740000000,
                "ip_location": "广东",
                "topics": [{"name": "黑神话：悟空"}, {"name": "攻略"}],
                "link_award_num": 520,
                "favour_count": 131,
                "comment_num": 44,
                "click": 9000,
            }
        },
    }

    fake_page = _FakePage(
        [
            # 确认会忽略 OPTIONS 预检请求
            _FakeResponse("https://api.xiaoheihe.cn/bbs/app/link/tree?link_id=179245676", {}, method="OPTIONS", status=204),
            _FakeResponse("https://api.xiaoheihe.cn/bbs/app/link/tree?link_id=179245676", payload, method="GET", status=200),
        ]
    )

    @asynccontextmanager
    async def fake_open_page(**kwargs):
        yield fake_page

    monkeypatch.setattr(xhh_module, "_open_htmlrender_page", fake_open_page)

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal img_hits
        img_hits += 1
        return httpx.Response(200, content=img_bytes)

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(http_handler)
    monkeypatch.setattr(
        remote_media.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": transport}),
    )

    async def always_public(_host: str) -> bool:
        return True

    monkeypatch.setattr(remote_media, "is_public_host", always_public)

    xhh_config.media_parser_xiaoheihe_cookies = "raw_token_only"

    parser = XiaoheiheParser()
    info = await parser.parse("179245676")

    assert fake_page.visited_url == "https://www.xiaoheihe.cn/app/bbs/link/179245676"
    assert fake_page.routed is True
    assert fake_page.added_cookies == [
        {
            "name": "x_xhh_tokenid",
            "value": "raw_token_only",
            "domain": ".xiaoheihe.cn",
            "path": "/",
            "secure": True,
        }
    ]
    assert info.platform == "xiaoheihe"
    assert info.title == "黑神话 Boss 逃课心得👍"
    assert info.author == "盒友一号"
    assert info.likes == 520
    assert info.replies_count == 44
    assert info.extra["forum_name"] == "黑神话：悟空"
    assert info.extra["favour_count"] == 131
    assert info.extra["ip_location"] == "广东"
    assert "data:image/png;base64," in info.description
    assert img_hits == 2  # 1 avatar + 1 inline image

    files = await parser.download_media(info)
    assert len(files) == 1
    assert files[0].media_type == "image"
    assert img_hits == 2  # 复用缓存，未重复下载


@pytest.mark.asyncio
async def test_xiaoheihe_show_captcha_raises_clear_error(monkeypatch, xhh_config):
    fake_page = _FakePage(
        [
            _FakeResponse(
                "https://api.xiaoheihe.cn/bbs/app/link/tree?link_id=179245676",
                {"status": "show_captcha", "msg": "captcha"},
            )
        ]
    )

    @asynccontextmanager
    async def fake_open_page(**kwargs):
        yield fake_page

    monkeypatch.setattr(xhh_module, "_open_htmlrender_page", fake_open_page)

    with pytest.raises(ParserUpstreamError, match="频控"):
        await XiaoheiheParser().parse("179245676")


def test_xiaoheihe_content_embed_void_svg_stack_and_non_dict_json():
    rendered = render_xiaoheihe_content(
        '<p>Before</p><pre/><strong/><embed src="x"><p>AfterEmbed</p><svg></script><p>Hidden</p></svg>',
        extra_video_urls=["http://imgheybox1.max-c.com/v/1.mp4"],
    )
    assert '<pre class="xhh-code"></pre>' in rendered.html
    assert "<strong></strong>" in rendered.html
    assert "AfterEmbed" in rendered.html
    assert "Hidden" not in rendered.html
    assert rendered.video_urls == ("https://imgheybox1.max-c.com/v/1.mp4",)

    plain_list = render_xiaoheihe_content("[1, 2, 3]")
    assert "[1, 2, 3]" in plain_list.html
    assert xhh_module._build_playwright_proxy("http://[::1]:7890") == {
        "server": "http://[::1]:7890"
    }


@pytest.mark.asyncio
async def test_open_htmlrender_page_does_not_double_yield_on_caller_error(monkeypatch):
    calls: list[dict] = []

    @asynccontextmanager
    async def fake_ctx(**kwargs):
        calls.append(kwargs)
        yield SimpleNamespace(tag="proxied")

    fake_hr = SimpleNamespace(get_render_context=fake_ctx, get_new_page=fake_ctx)
    import sys

    monkeypatch.setattr("nonebot.require", lambda name: None)
    monkeypatch.setitem(sys.modules, "nonebot_plugin_htmlrender", fake_hr)

    with pytest.raises(TimeoutError, match="goto timeout"):
        async with xhh_module._open_htmlrender_page(proxy="http://user:pass@127.0.0.1:7890") as page:
            assert page.tag == "proxied"
            raise TimeoutError("goto timeout")

    # 调用体异常不得触发直连二次打开或双重 yield
    assert len(calls) == 1
    assert calls[0]["proxy"] == {
        "server": "http://127.0.0.1:7890",
        "username": "user",
        "password": "pass",
    }


def test_parse_cookie_header_ignores_set_cookie_attributes():
    cookies = remote_media.parse_cookie_header(
        "x_xhh_tokenid=abc; Path=/; HttpOnly; SameSite=Lax; other=1",
        domain=".xiaoheihe.cn",
    )
    assert [(c["name"], c["value"]) for c in cookies] == [("x_xhh_tokenid", "abc"), ("other", "1")]
    assert all(c["secure"] is True for c in cookies)
