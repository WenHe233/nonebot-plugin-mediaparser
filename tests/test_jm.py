import asyncio
import threading
from types import SimpleNamespace

import pytest

from nonebot_plugin_media_parser.parsers import jm as jm_module
from nonebot_plugin_media_parser.parsers.jm import JmParser


def _album():
    return SimpleNamespace(
        name="JM 测试",
        description="简介",
        author="作者",
        likes=1,
        views=2,
        page_count=3,
        tags=["tag"],
        works=[],
        actors=[],
    )


@pytest.mark.asyncio
async def test_parse_passes_global_proxy_to_worker(monkeypatch):
    seen = []
    config = SimpleNamespace(
        media_parser_timeout=1,
        media_parser_proxy="http://127.0.0.1:7890",
    )
    monkeypatch.setattr(jm_module, "get_config", lambda: config)

    def fetch(resource_id, proxy):
        seen.append((resource_id, proxy))
        return _album()

    monkeypatch.setattr(JmParser, "_fetch_album", staticmethod(fetch))
    result = await JmParser().parse("123")

    assert result.title == "JM 测试"
    assert seen == [("123", "http://127.0.0.1:7890")]


def test_fetch_album_writes_proxy_into_jmcomic_option(monkeypatch):
    meta_data = {}
    client = SimpleNamespace(get_album_detail=lambda resource_id: resource_id)
    option = SimpleNamespace(
        client=SimpleNamespace(postman=SimpleNamespace(src_dict={"meta_data": meta_data})),
        new_jm_client=lambda: client,
    )
    monkeypatch.setattr(
        jm_module.jmcomic.JmOption,
        "default",
        lambda: option,
    )

    assert JmParser._fetch_album("456", "socks5://127.0.0.1:1080") == "456"
    assert meta_data["proxies"] == "socks5://127.0.0.1:1080"


@pytest.mark.asyncio
async def test_worker_capacity_stays_occupied_until_threads_finish(monkeypatch):
    release = threading.Event()
    started = threading.Barrier(3)
    config = SimpleNamespace(media_parser_timeout=0.05, media_parser_proxy=None)
    monkeypatch.setattr(jm_module, "get_config", lambda: config)

    def blocking_fetch(resource_id, proxy):
        started.wait(timeout=1)
        release.wait(timeout=2)
        return _album()

    monkeypatch.setattr(JmParser, "_fetch_album", staticmethod(blocking_fetch))
    first = asyncio.create_task(JmParser().parse("1"))
    second = asyncio.create_task(JmParser().parse("2"))
    await asyncio.to_thread(started.wait, 1)

    with pytest.raises(TimeoutError, match="元数据请求"):
        await first
    with pytest.raises(TimeoutError, match="元数据请求"):
        await second
    with pytest.raises(TimeoutError, match="工作池已占满"):
        await JmParser().parse("3")

    release.set()
    await asyncio.sleep(0.05)
