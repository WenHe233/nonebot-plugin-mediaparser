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
) -> bytes:
    user = {"username": username, "avatar": avatar} if username is not None else {}
    payload = {
        "data": {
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
                    "content": "首楼正文",
                    "postdate": "1720000000",
                    "author": thread_author,
                    "attachs": {},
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
