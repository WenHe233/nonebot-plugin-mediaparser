import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.parsers import nga as nga_module
from nonebot_plugin_media_parser.parsers.nga import NgaParser


def _api_body(
    *,
    username: str | None = "lolilolilolix3",
    thread_author: str | None = None,
    avatar: str = "",
    content: str = "首楼正文",
    attachs: dict | None = None,
    globals_: dict | None = None,
) -> bytes:
    user = {"username": username, "avatar": avatar} if username is not None else {}
    payload = {
        "data": {
            "__GLOBAL": globals_ or {},
            "__T": {
                "subject": "测试主题",
                "authorid": 60953640,
                "author": thread_author,
                "replies": 7,
            },
            "__U": {"60953640": user} if user else {},
            "__F": {"name": "测试版面"},
            "__R": {
                "0": {
                    "content": content,
                    "postdate": "1720000000",
                    "author": thread_author,
                    "attachs": attachs or {},
                }
            },
        }
    }
    text = "window.script_muti_get_var_store=" + json.dumps(payload, ensure_ascii=True)
    return text.encode("gbk")


def _install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(nga_module.httpx, "AsyncClient", client_factory)


@pytest.fixture
def nga_config(monkeypatch):
    config = SimpleNamespace(
        media_parser_timeout=2,
        media_parser_proxy=None,
        media_parser_nga_cookies="ngaPassportUid=secret",
    )
    monkeypatch.setattr(nga_module, "get_config", lambda: config)
    return config


@pytest.mark.asyncio
async def test_parse_uses_first_post_query_and_user_table(monkeypatch, nga_config):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=_api_body())

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert result.author == "lolilolilolix3"
    assert result.author_id == "60953640"
    assert result.user_avatar is None
    assert result.description == "首楼正文"
    assert len(requests) == 1
    assert requests[0].url.params["tid"] == "47265260"
    assert requests[0].url.params["page"] == "1"
    assert requests[0].url.params["ppp"] == "1"
    assert requests[0].url.params["lite"] == "js"
    assert "v2" in requests[0].url.params


@pytest.mark.asyncio
async def test_incomplete_response_retries_once(monkeypatch, nga_config):
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            incomplete = 'window.script_muti_get_var_store={"data":{"__T":{"subject":"partial"}}'
            return httpx.Response(200, content=incomplete.encode())
        return httpx.Response(200, content=_api_body())

    _install_transport(monkeypatch, handler)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(nga_module.asyncio, "sleep", no_sleep)
    result = await NgaParser().parse("47265260")

    assert attempts == 2
    assert result.author == "lolilolilolix3"


@pytest.mark.asyncio
async def test_truncated_response_without_thread_uses_first_post(monkeypatch, nga_config):
    payload = {
        "data": {
            "__GLOBAL": {},
            "__U": {
                "60953640": {
                    "username": "lolilolilolix3",
                    "avatar": "",
                }
            },
            "__R": {
                "0": {
                    "tid": 47265260,
                    "subject": "来自首楼的主题",
                    "authorid": 60953640,
                    "author": "首楼作者",
                    "content": "首楼正文",
                    "postdate": "1720000000",
                    "attachs": {},
                }
            },
        }
    }
    body = "window.script_muti_get_var_store=" + json.dumps(payload, ensure_ascii=True)
    body = body[:-2].encode("gbk")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert result.title == "来自首楼的主题"
    assert result.author == "lolilolilolix3"
    assert result.author_id == "60953640"
    assert result.description == "首楼正文"


@pytest.mark.asyncio
async def test_username_falls_back_to_thread_then_uid(monkeypatch, nga_config):
    responses = [
        _api_body(username=None, thread_author="主题作者"),
        _api_body(username=None, thread_author=None),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=responses.pop(0))

    _install_transport(monkeypatch, handler)
    assert (await NgaParser().parse("1")).author == "主题作者"
    assert (await NgaParser().parse("2")).author == "UID 60953640"


def _png_bytes() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="PNG")
    return output.getvalue()


@pytest.mark.asyncio
async def test_avatar_normalization_validation_and_cookie_isolation(monkeypatch):
    seen_headers: dict[str, httpx.Headers] = {}
    png = _png_bytes()

    async def public_host(_hostname: str) -> bool:
        return True

    monkeypatch.setattr(NgaParser, "_is_public_host", staticmethod(public_host))

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers[request.url.host] = request.headers
        return httpx.Response(
            200,
            content=png,
            headers={"Content-Type": "image/png"},
        )

    _install_transport(monkeypatch, handler)

    own = await NgaParser._fetch_avatar_data_uri(
        "https://img.nga.178.com/avatar.png",
        "ngaPassportUid=secret",
        2,
    )
    external = await NgaParser._fetch_avatar_data_uri(
        "https://images.example/avatar.png",
        "ngaPassportUid=secret",
        2,
    )

    assert own and own.startswith("data:image/png;base64,")
    assert external and external.startswith("data:image/png;base64,")
    assert "cookie" in seen_headers["img.nga.178.com"]
    assert "cookie" not in seen_headers["images.example"]
    assert NgaParser._normalize_avatar_url("//img.nga.178.com/a.png") == (
        "https://img.nga.178.com/a.png"
    )
    assert NgaParser._normalize_avatar_url("/a.png") == "https://ngabbs.com/a.png"
    assert NgaParser._normalize_avatar_url("http://images.example/a.png") is None


@pytest.mark.asyncio
async def test_avatar_rejects_oversized_or_non_image(monkeypatch):
    responses = [
        httpx.Response(
            200,
            content=b"x",
            headers={
                "Content-Type": "image/png",
                "Content-Length": str(NgaParser.AVATAR_MAX_BYTES + 1),
            },
        ),
        httpx.Response(
            200,
            content=b"not an image",
            headers={"Content-Type": "text/plain"},
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    _install_transport(monkeypatch, handler)
    assert await NgaParser._fetch_avatar_data_uri("https://example.com/large", None, 2) is None
    assert await NgaParser._fetch_avatar_data_uri("https://example.com/text", None, 2) is None


@pytest.mark.asyncio
async def test_avatar_cross_domain_redirect_does_not_forward_cookie(monkeypatch):
    seen_headers: dict[str, httpx.Headers] = {}

    async def public_host(_hostname: str) -> bool:
        return True

    monkeypatch.setattr(NgaParser, "_is_public_host", staticmethod(public_host))

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers[request.url.host] = request.headers
        if request.url.host == "img.nga.178.com":
            return httpx.Response(
                302,
                headers={"Location": "https://images.example/avatar.png"},
            )
        return httpx.Response(
            200,
            content=_png_bytes(),
            headers={"Content-Type": "image/png"},
        )

    _install_transport(monkeypatch, handler)
    result = await NgaParser._fetch_avatar_data_uri(
        "https://img.nga.178.com/redirect",
        "ngaPassportUid=secret",
        2,
    )

    assert result and result.startswith("data:image/png;base64,")
    assert "cookie" in seen_headers["img.nga.178.com"]
    assert "cookie" not in seen_headers["images.example"]


@pytest.mark.asyncio
async def test_guest_challenge_is_solved_once(monkeypatch, nga_config):
    requests: list[httpx.Request] = []
    challenge = (
        'window.script_muti_get_var_store={"error":{"0":"15:访客不能直接访问","3":403}}'
        "<script>document.cookie = 'guestJs=challenge-token;domain=ngabbs.com;path=/'</script>"
    ).encode("gbk")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                403,
                content=challenge,
                headers={"Set-Cookie": "ngaPassportUid=guest-user; Path=/"},
            )
        return httpx.Response(200, content=_api_body())

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert result.title == "测试主题"
    assert len(requests) == 2
    retry_cookie = requests[1].headers.get("cookie", "")
    assert "guestJs=challenge-token" in retry_cookie
    assert "ngaPassportUid=guest-user" in retry_cookie


@pytest.mark.asyncio
async def test_unrelated_forbidden_response_is_not_retried(monkeypatch, nga_config):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, content=b"ordinary forbidden")

    _install_transport(monkeypatch, handler)
    with pytest.raises(httpx.HTTPStatusError):
        await NgaParser().parse("47265260")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_dynamic_attachment_base_https_fallback_and_cache(monkeypatch, nga_config):
    png = _png_bytes()
    requests: list[httpx.Request] = []
    body = _api_body(
        content="before[img]./mon_2026/example.png[/img]after",
        attachs={
            "0": {
                "type": "img",
                "attachurl": "mon_2026/example.png",
            }
        },
        globals_={"_ATTACH_BASE_VIEW": "img.nga.cn/attachments"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "ngabbs.com":
            return httpx.Response(200, content=body)
        if request.url.scheme == "https":
            return httpx.Response(
                567,
                content=b"edge error",
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    _install_transport(monkeypatch, handler)
    parser = NgaParser()
    result = await parser.parse("47265260")
    files = await parser.download_media(result)

    assert result.media_urls[0]["url"] == (
        "https://img.nga.cn/attachments/mon_2026/example.png"
    )
    assert "data:image/png;base64," in result.description
    assert len(files) == 1
    assert files[0].filename.endswith(".png")
    asset_requests = [r for r in requests if r.url.host == "img.nga.cn"]
    assert [r.url.scheme for r in asset_requests] == ["https", "http"]
    assert "cookie" in asset_requests[0].headers
    assert "cookie" not in asset_requests[1].headers


@pytest.mark.asyncio
async def test_smiley_uses_new_resource_host(monkeypatch, nga_config):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "ngabbs.com":
            return httpx.Response(200, content=_api_body(content="hello [s:ac:blink]"))
        return httpx.Response(200, content=_png_bytes(), headers={"Content-Type": "image/png"})

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert "data:image/png;base64," in result.description
    assert any(request.url.host == "img4.nga.cn" for request in requests)
    assert all(request.url.host != "img4.nga.178.com" for request in requests)


@pytest.mark.asyncio
async def test_actual_image_format_controls_download_extension(monkeypatch, nga_config):
    jpeg_output = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(jpeg_output, format="JPEG")
    body = _api_body(
        attachs={
            "0": {
                "type": "img",
                "attachurl": "mon_2026/disguised.png",
            }
        },
        globals_={"_ATTACH_BASE_VIEW": "img.nga.cn/attachments"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ngabbs.com":
            return httpx.Response(200, content=body)
        return httpx.Response(
            200,
            content=jpeg_output.getvalue(),
            headers={"Content-Type": "image/png"},
        )

    _install_transport(monkeypatch, handler)
    parser = NgaParser()
    result = await parser.parse("47265260")
    files = await parser.download_media(result)

    assert len(files) == 1
    assert files[0].filename.endswith(".jpg")


@pytest.mark.asyncio
async def test_external_private_image_is_not_requested(monkeypatch, nga_config):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=_api_body(content="[img]https://127.0.0.1/private.png[/img]"),
        )

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert "图片加载失败" in result.description
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_proxy_is_applied_to_api_and_image_clients(monkeypatch, nga_config):
    nga_config.media_parser_proxy = "http://proxy.example:8080"
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=(
                _api_body(content="[img]./mon_2026/example.png[/img]")
                if request.url.host == "ngabbs.com"
                else _png_bytes()
            ),
            headers=(
                {}
                if request.url.host == "ngabbs.com"
                else {"Content-Type": "image/png"}
            ),
        )
    )
    seen_proxies: list[str | None] = []

    def client_factory(*args, **kwargs):
        seen_proxies.append(kwargs.pop("proxy", None))
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(nga_module.httpx, "AsyncClient", client_factory)
    await NgaParser().parse("47265260")

    assert seen_proxies == ["http://proxy.example:8080", "http://proxy.example:8080"]


def test_untrusted_attachment_base_and_absolute_attachment_are_rejected():
    parser = NgaParser()
    inner = {"__GLOBAL": {"_ATTACH_BASE_VIEW": "internal.example/attachments"}}
    assert parser._attachment_base_from_response(inner) == parser.ATTACH_BASE
    assert parser._extract_images(
        {
            "attachs": {
                "0": {
                    "type": "img",
                    "attachurl": "https://internal.example/private.png",
                }
            }
        }
    ) == []


@pytest.mark.asyncio
async def test_post_image_total_limit_degrades_to_placeholder(monkeypatch, nga_config):
    monkeypatch.setattr(NgaParser, "IMAGE_TOTAL_MAX_BYTES", 1)
    body = _api_body(content="[img]./mon_2026/example.png[/img]")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ngabbs.com":
            return httpx.Response(200, content=body)
        return httpx.Response(200, content=_png_bytes(), headers={"Content-Type": "image/png"})

    _install_transport(monkeypatch, handler)
    result = await NgaParser().parse("47265260")

    assert "图片加载失败" in result.description


def test_content_html_escapes_encoded_markup_and_malicious_attributes():
    parser = NgaParser()
    result = parser._content_to_html(
        "&#60;img src=x onerror=alert(1)&#62;"
        '[url=https://example.com/" onclick="alert(2)]click[/url]'
        '[img]https://example.com/" onerror="alert(3)[/img]'
    )

    assert "&lt;img src=x onerror=alert(1)&gt;" in result
    assert '<a class="nga-link" href="#">click</a>' in result
    assert ' onclick="' not in result
    assert ' onerror="' not in result


def test_content_html_rejects_credential_urls_and_unsafe_style_values():
    parser = NgaParser()
    result = parser._content_to_html(
        "[url=https://user:pass@example.com/private]private[/url]"
        '[align=center" onclick="alert(1)]aligned[/align]'
        "[size=9999]huge[/size]"
    )

    assert '<a class="nga-link" href="#">private</a>' in result
    assert 'style="text-align:center"' not in result
    assert 'font-size:9999%' not in result


def test_content_html_preserves_supported_bbcode_and_emoji():
    parser = NgaParser()
    result = parser._content_to_html(
        "[b]bold[/b] [i]italic[/i] "
        "[url=https://example.com/a?x=1&y=2]link[/url] "
        "[align=center]centered[/align] [size=150%]large[/size] &#129300;"
    )

    assert "<strong>bold</strong>" in result
    assert "<em>italic</em>" in result
    assert 'href="https://example.com/a?x=1&amp;y=2"' in result
    assert 'style="text-align:center"' in result
    assert 'style="font-size:150%"' in result
    assert "🤔" in result
