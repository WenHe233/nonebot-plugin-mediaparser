import asyncio
import base64
import io
import json
import random
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import websockets
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.utils import DataclassEncoder
from PIL import Image
from pydantic import ValidationError

import nonebot_plugin_media_parser as plugin
from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.core.delivery import DeliveryResult
from nonebot_plugin_media_parser.core.onebot_payload import (
    _build_oversized_notice,
    _effective_segment_budget,
    estimate_forward_node_json_bytes,
    estimate_message_json_bytes,
    estimate_segment_json_bytes,
    guard_onebot_segment,
    max_ws_payload_bytes,
    pack_forward_batches,
    split_onebot_message,
)
from nonebot_plugin_media_parser.core.relay import RelayService
from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.parsers import nga as nga_module
from nonebot_plugin_media_parser.parsers import xiaoheihe as xhh_module
from nonebot_plugin_media_parser.parsers.nga import NgaParser
from nonebot_plugin_media_parser.parsers.xiaoheihe import XiaoheiheParser
from nonebot_plugin_media_parser.utils import remote_media
from nonebot_plugin_media_parser.utils.images import (
    MAX_JPEG_DIMENSION,
    compress_image_to_budget,
    compress_oversized_card,
    make_card_preview_data_uri,
)


def _group_event() -> GroupMessageEvent:
    return GroupMessageEvent.model_validate(
        {
            "time": 1,
            "self_id": 999,
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "message_id": 123,
            "user_id": 1,
            "group_id": 10001,
            "message": Message("test"),
            "raw_message": "test",
            "font": 0,
            "sender": {"user_id": 1, "nickname": "user"},
        }
    )


def _private_event() -> PrivateMessageEvent:
    return PrivateMessageEvent.model_validate(
        {
            "time": 1,
            "self_id": 999,
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "message_id": 124,
            "user_id": 1,
            "message": Message("test"),
            "raw_message": "test",
            "font": 0,
            "sender": {"user_id": 1, "nickname": "user"},
        }
    )


def _make_noisy_png(width: int, height: int, *, mode: str = "RGB", seed: int = 42) -> bytes:
    """生成难以压缩的噪点 PNG，便于可控构造大体积静态图或超长卡片。"""
    rng = random.Random(seed)
    channels = 4 if mode == "RGBA" else 3
    raw = rng.randbytes(width * height * channels)
    img = Image.frombytes(mode, (width, height), raw)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_animated_gif(width: int = 128, height: int = 128, frames: int = 3) -> bytes:
    rng = random.Random(7)
    imgs = [
        Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
        for _ in range(frames)
    ]
    buf = io.BytesIO()
    imgs[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=imgs[1:],
        duration=100,
        loop=0,
    )
    return buf.getvalue()


def _real_api_frame_bytes(api: str, **params) -> int:
    frame = {"action": api, "params": params, "echo": "123456"}
    return len(json.dumps(frame, cls=DataclassEncoder).encode("utf-8"))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())


def test_max_ws_payload_bytes_config_and_validation():
    default_cfg = MediaParserConfig()
    assert default_cfg.media_parser_onebot_max_ws_payload_mb == 32
    effective = max_ws_payload_bytes(default_cfg)
    assert effective == 32 * 1024 * 1024 - (32 * 1024 * 1024) // 20

    disabled_cfg = MediaParserConfig(media_parser_onebot_max_ws_payload_mb=0)
    assert max_ws_payload_bytes(disabled_cfg) == 0

    one_mb_cfg = MediaParserConfig(media_parser_onebot_max_ws_payload_mb=1)
    assert max_ws_payload_bytes(one_mb_cfg) == 1024 * 1024 - 64 * 1024

    assert max_ws_payload_bytes(SimpleNamespace()) == effective

    with pytest.raises(ValidationError):
        MediaParserConfig(media_parser_onebot_max_ws_payload_mb=-1)


def test_json_size_estimators_match_dataclass_encoder_exact_bytes():
    large_b64_img = MessageSegment.image(b"x" * 20_000)
    short_unicode = MessageSegment.text('你好世界😀 "quoted" \\ slash \n newline')
    long_unicode = MessageSegment.text(("中文测试😀\t\x00" * 1500))
    long_ascii_with_ctrl = MessageSegment("text", {"text": "A" * 9000 + "\x7f\x01" + "B" * 9000})

    for seg in (large_b64_img, short_unicode, long_unicode, long_ascii_with_ctrl):
        actual = len(json.dumps(seg, cls=DataclassEncoder).encode("utf-8"))
        assert estimate_segment_json_bytes(seg) == actual

    msg = Message([short_unicode, large_b64_img, long_unicode])
    actual_msg = len(json.dumps(msg, cls=DataclassEncoder).encode("utf-8"))
    assert estimate_message_json_bytes(msg) == actual_msg
    assert estimate_message_json_bytes(Message()) == 2

    node = {
        "type": "node",
        "data": {"name": "媒体解析器🔥", "uin": "1234567890", "content": msg},
    }
    actual_node = len(json.dumps(node, cls=DataclassEncoder).encode("utf-8"))
    assert estimate_forward_node_json_bytes(msg, "媒体解析器🔥", uin="1234567890") == actual_node


def test_pack_forward_batches_behavior_and_edge_cases():
    assert pack_forward_batches([], lambda x: 10, 1000) == []

    # 正常体积留在同一批
    items = [f"item-{i}" for i in range(6)]
    assert pack_forward_batches(items, lambda _: 100, 5000) == [items]

    # 超字节预算自动按序拆分，并保证实际 JSON 帧 <= budget
    segs = [MessageSegment.image(bytes([i % 256]) * 4000) for i in range(7)]
    budget = 14_000
    batches = pack_forward_batches(
        segs,
        lambda s: estimate_forward_node_json_bytes(Message(s), "媒体解析", uin="999"),
        budget,
    )
    assert len(batches) > 1
    assert [s for batch in batches for s in batch] == segs
    for batch in batches:
        nodes = [
            {"type": "node", "data": {"name": "媒体解析", "uin": "999", "content": Message(s)}}
            for s in batch
        ]
        assert _real_api_frame_bytes("send_group_forward_msg", group_id=10001, messages=nodes) <= budget

    # 100 节点上限分批
    many = list(range(205))
    node_batches = pack_forward_batches(many, lambda _: 50, 10 * 1024 * 1024, max_nodes_per_batch=100)
    assert [len(b) for b in node_batches] == [100, 100, 5]
    assert [x for b in node_batches for x in b] == many

    # 预算为 0 不按字节拆分（<= 100 节点保持单批）
    huge_items = list(range(5))
    assert pack_forward_batches(huge_items, lambda _: 50 * 1024 * 1024, 0) == [huge_items]

    # 单个超预算条目仍保留为独立批次，不会丢失或死循环
    assert pack_forward_batches(["big", "small"], lambda x: 99999 if x == "big" else 10, 1000) == [
        ["big"],
        ["small"],
    ]


def test_guard_onebot_segment_compresses_oversized_static_image_and_preserves_hash():
    big_png = _make_noisy_png(480, 360, mode="RGBA")
    assert len(big_png) > 200_000
    seg = MessageSegment.image(big_png)

    # 预算远小于原图（原图 base64 > 260 KB），强制触发静态图自动压缩
    budget = 48_000
    guarded_hashed = guard_onebot_segment(seg, budget, modify_hash=True, limit_mb=32)
    assert guarded_hashed.type == "image"
    assert estimate_segment_json_bytes(guarded_hashed) <= budget
    frame_bytes = _real_api_frame_bytes(
        "send_group_forward_msg",
        group_id=10001,
        messages=[
            {
                "type": "node",
                "data": {"name": "媒体解析", "uin": "999", "content": Message(guarded_hashed)},
            }
        ],
    )
    assert frame_bytes <= budget

    raw_out = base64.b64decode(guarded_hashed.data["file"].removeprefix("base64://"))
    assert raw_out[:2] == b"\xff\xd8"
    assert b"\xff\xfe" in raw_out  # JPEG COM 注释段（modify_hash_for_image 保留）
    with Image.open(io.BytesIO(raw_out)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.width > 0 and decoded.height > 0

    # 关闭 modify_hash 时不插入 COM 注释段
    guarded_plain = guard_onebot_segment(seg, budget, modify_hash=False)
    raw_plain = base64.b64decode(guarded_plain.data["file"].removeprefix("base64://"))
    assert raw_plain[:2] == b"\xff\xd8"
    assert b"\xff\xfe" not in raw_plain


def test_guard_onebot_segment_skips_oversized_video_record_and_animated_gif():
    # 超大视频：不发送超限帧，改为文本提示
    video_raw = b"\x00\x00\x00\x18ftypmp42" + b"V" * 100_000
    video_seg = MessageSegment.video(f"base64://{base64.b64encode(video_raw).decode('ascii')}")
    guarded_video = guard_onebot_segment(video_seg, 50_000, modify_hash=True, limit_mb=32)
    assert guarded_video.type == "text"
    assert "视频过大" in guarded_video.data["text"]
    assert "32 MB" in guarded_video.data["text"]
    assert "已跳过发送" in guarded_video.data["text"]
    assert "编码后" in guarded_video.data["text"]

    # 超大语音
    record_seg = MessageSegment.record(f"base64://{base64.b64encode(b'R' * 100_000).decode('ascii')}")
    guarded_record = guard_onebot_segment(record_seg, 50_000, modify_hash=True)
    assert guarded_record.type == "text"
    assert "语音过大" in guarded_record.data["text"]
    assert "已跳过发送" in guarded_record.data["text"]

    # 超大多帧动图 GIF：不破坏动画，改为动图过大提示
    gif_bytes = _make_animated_gif(160, 160, frames=4)
    assert len(gif_bytes) > 40_000
    gif_seg = MessageSegment.image(gif_bytes)
    guarded_gif = guard_onebot_segment(gif_seg, 20_000, modify_hash=True, limit_mb=32)
    assert guarded_gif.type == "text"
    assert "动图过大" in guarded_gif.data["text"]
    assert "已跳过发送" in guarded_gif.data["text"]

    # 极端超大文本段安全截断
    huge_text = MessageSegment.text("长文本测试" * 5000)
    guarded_text = guard_onebot_segment(huge_text, 4096, modify_hash=True)
    assert guarded_text.type == "text"
    assert "已截断" in guarded_text.data["text"]
    assert estimate_segment_json_bytes(guarded_text) <= 4096


def test_split_onebot_message_preserves_order_and_respects_budget():
    imgs = [MessageSegment.image(bytes([i]) * 3000) for i in range(5)]
    msg = Message([MessageSegment.text("标题"), *imgs, MessageSegment.text("结尾")])

    assert split_onebot_message(Message(), 10_000) == []
    assert split_onebot_message(msg, 0) == [msg]

    chunks = split_onebot_message(msg, 12_000, modify_hash=True)
    assert len(chunks) >= 2
    flattened = [seg for chunk in chunks for seg in chunk]
    assert flattened == list(msg)
    for chunk in chunks:
        assert _real_api_frame_bytes("send_group_msg", group_id=10001, message=chunk) <= 12_000


def test_compress_oversized_card_and_budget_edge_cases():
    # 小于等于阈值保持 PNG 原样
    small_png = _make_noisy_png(64, 64)
    assert compress_oversized_card(small_png, max_png_bytes=len(small_png)) == small_png

    # 超过阈值的超长卡片自动转为高画质 JPEG 并显著减小体积
    tall_card_png = _make_noisy_png(480, 1200)
    assert len(tall_card_png) > 400_000
    compressed = compress_oversized_card(tall_card_png, max_png_bytes=200_000)
    assert compressed[:2] == b"\xff\xd8"
    assert len(compressed) <= 200_000
    assert len(compressed) < len(tall_card_png)

    # 动图返回 None；不可能满足的极小预算不死循环且安全返回原字节
    assert compress_image_to_budget(_make_animated_gif(), max_bytes=10_000) is None
    assert compress_image_to_budget(small_png, max_bytes=50) is None
    assert compress_oversized_card(small_png, max_png_bytes=50) == small_png
    assert compress_image_to_budget(b"not-an-image", max_bytes=10_000) is None


@pytest.mark.asyncio
async def test_card_generator_compresses_oversized_png_for_generate_and_github_readme(monkeypatch):
    tall_png = _make_noisy_png(480, 1000)
    assert len(tall_png) > 300_000

    async def skip_fonts(self, text=""):
        return ""

    async def fake_template_to_pic(**kwargs):
        return tall_png

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", skip_fonts)
    monkeypatch.setattr(card_module, "template_to_pic", fake_template_to_pic)
    monkeypatch.setattr(
        card_module,
        "compress_oversized_card",
        lambda data: compress_oversized_card(data, max_png_bytes=150_000),
    )
    monkeypatch.setattr(
        card_module,
        "get_config",
        lambda: MediaParserConfig(media_parser_github_readme_max_height=0),
    )

    gen = CardGenerator()
    card_out = await gen.generate(
        MediaInfo(platform="xiaoheihe", resource_id="1", url="https://example.test", title="t")
    )
    assert card_out[:2] == b"\xff\xd8"
    assert len(card_out) <= 150_000

    readme_out = await gen.generate_github_readme(
        MediaInfo(platform="github", resource_id="o/r", url="https://github.com/o/r", title="o/r")
    )
    assert readme_out[:2] == b"\xff\xd8"
    assert len(readme_out) <= 150_000


@pytest.mark.asyncio
async def test_dispatch_messages_forward_splits_batches_and_direct_guards_oversized(monkeypatch):
    captured_calls: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        captured_calls.append((api, kwargs))
        return {}

    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=fake_call_api), send=AsyncMock())
    cfg = MediaParserConfig(
        media_parser_forward_message=True,
        media_parser_onebot_max_ws_payload_mb=1,
    )
    # 收缩预算以便单元测试快速构造真实超限分批
    budget = 25_000
    monkeypatch.setattr(plugin, "max_ws_payload_bytes", lambda _cfg: budget)

    segs = [MessageSegment.image(bytes([i % 256]) * 6000) for i in range(6)]
    result = await plugin.dispatch_messages(bot, _group_event(), segs, cfg, "xiaoheihe", "1")

    assert result == DeliveryResult(sent=6)
    assert len(captured_calls) >= 2
    assert all(api == "send_group_forward_msg" for api, _ in captured_calls)
    total_nodes = sum(len(kwargs["messages"]) for _, kwargs in captured_calls)
    assert total_nodes == 6
    for api, kwargs in captured_calls:
        assert _real_api_frame_bytes(api, **kwargs) <= budget
    bot.send.assert_not_called()

    # 逐条直发模式下：单张超大静态图自动压缩、超大视频降级提示文本
    direct_sent: list[MessageSegment] = []

    async def fake_send(_event, msg):
        direct_sent.append(msg)
        return {}

    direct_bot = SimpleNamespace(self_id="999", send=AsyncMock(side_effect=fake_send))
    direct_cfg = MediaParserConfig(
        media_parser_forward_message=False,
        media_parser_onebot_max_ws_payload_mb=32,
    )
    monkeypatch.setattr(plugin, "max_ws_payload_bytes", lambda _cfg: 40_000)

    big_png = _make_noisy_png(400, 300)
    big_video = MessageSegment.video(f"base64://{base64.b64encode(b'M' * 60_000).decode('ascii')}")
    direct_result = await plugin.dispatch_messages(
        direct_bot,
        _private_event(),
        [MessageSegment.image(big_png), big_video],
        direct_cfg,
        "pixiv",
        "99",
    )
    assert direct_result == DeliveryResult(sent=2)
    assert len(direct_sent) == 2
    assert direct_sent[0].type == "image"
    assert estimate_segment_json_bytes(direct_sent[0]) <= 40_000
    assert direct_sent[1].type == "text"
    assert "视频过大" in direct_sent[1].data["text"]


@pytest.mark.asyncio
async def test_send_as_forward_aggregates_partial_failure_and_unknown():
    # 第一批成功、第二批明确失败 -> partial_failure 且不重发第一批
    bot = SimpleNamespace(
        self_id="999",
        call_api=AsyncMock(side_effect=[{}, ActionFailed(retcode=100)]),
    )
    segs = [MessageSegment.image(bytes([i]) * 5000) for i in range(4)]
    result = await plugin.send_as_forward(
        bot,
        _group_event(),
        segs,
        nickname="媒体解析",
        max_ws_payload_bytes=18_000,
    )
    assert result == DeliveryResult(sent=2, failed=2)
    assert result.status == "partial_failure"
    assert bot.call_api.await_count == 2

    # 第一批成功、第二批超时 -> unknown 且第二批不重试
    bot2 = SimpleNamespace(
        self_id="999",
        call_api=AsyncMock(side_effect=[{}, TimeoutError()]),
    )
    result2 = await plugin.send_as_forward(
        bot2,
        _group_event(),
        segs,
        nickname="媒体解析",
        retry_times=3,
        max_ws_payload_bytes=18_000,
    )
    assert result2 == DeliveryResult(sent=2, unknown=2)
    assert result2.status == "unknown"
    assert bot2.call_api.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_relay_recording_splits_batches_and_falls_back_only_failed_batch(
    monkeypatch, private
):
    from nonebot_plugin_media_parser.core import relay as relay_module

    budget = 18_000
    monkeypatch.setattr(relay_module, "max_ws_payload_bytes", lambda _cfg: budget)

    calls: list[tuple[str, dict]] = []
    forward_attempt = 0

    async def fake_call_api(api: str, **kwargs):
        nonlocal forward_attempt
        calls.append((api, kwargs))
        if "forward" in api:
            forward_attempt += 1
            if forward_attempt == 2:
                raise ActionFailed(retcode=100)
        return {}

    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=fake_call_api))
    target_field = (
        "media_parser_relay_target_private_ids" if private else "media_parser_relay_target_group_ids"
    )
    cfg = MediaParserConfig(media_parser_modify_hash=False, **{target_field: {10}})
    recorded = [Message(MessageSegment.image(bytes([i]) * 5000)) for i in range(4)]

    reports = await RelayService(cfg).forward_recording(bot, recorded, already_built=True)
    result = next(iter(reports.values()))
    assert result == DeliveryResult(sent=4)

    forward_api = "send_private_forward_msg" if private else "send_group_forward_msg"
    direct_api = "send_private_msg" if private else "send_group_msg"
    forward_calls = [kw for api, kw in calls if api == forward_api]
    direct_calls = [kw for api, kw in calls if api == direct_api]

    # 4 条拆成 2 批（每批 2 条）；仅第 2 批失败并降级逐条补发 2 条，第 1 批未被重复发送
    assert len(forward_calls) == 2
    assert [len(kw["messages"]) for kw in forward_calls] == [2, 2]
    assert len(direct_calls) == 2
    for api, kw in calls:
        assert _real_api_frame_bytes(api, **kw) <= budget


@pytest.mark.asyncio
async def test_relay_direct_splits_multi_image_message_under_budget(monkeypatch):
    from nonebot_plugin_media_parser.core import relay as relay_module

    budget = 16_000
    monkeypatch.setattr(relay_module, "max_ws_payload_bytes", lambda _cfg: budget)

    sent_calls: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        sent_calls.append((api, kwargs))
        return {}

    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=fake_call_api))
    cfg = MediaParserConfig(
        media_parser_modify_hash=False,
        media_parser_relay_target_group_ids={10},
    )
    multi_img_msg = Message([MessageSegment.image(bytes([i]) * 4500) for i in range(4)])

    reports = await RelayService(cfg).forward_message(bot, multi_img_msg)
    assert reports["群 10"] == DeliveryResult(sent=len(sent_calls))
    assert len(sent_calls) >= 2
    for api, kw in sent_calls:
        assert api == "send_group_msg"
        assert _real_api_frame_bytes(api, **kw) <= budget


@pytest.mark.asyncio
async def test_xiaoheihe_and_nga_slim_inline_previews_while_keeping_original_downloads(monkeypatch):
    big_png = _make_noisy_png(1600, 1200)
    assert len(big_png) > 300_000

    # --- 1. Xiaoheihe ---
    xhh_cfg = SimpleNamespace(
        media_parser_timeout=5,
        media_parser_proxy=None,
        media_parser_xiaoheihe_cookies=None,
    )
    monkeypatch.setattr(xhh_module, "get_config", lambda: xhh_cfg)

    class _FakeResp:
        url = "https://api.xiaoheihe.cn/bbs/app/link/tree?link_id=abc123"
        request = SimpleNamespace(method="GET")
        status = 200

        async def json(self):
            return {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "大图测试",
                        "text": json.dumps(
                            [
                                {
                                    "type": "img",
                                    "url": "https://imgheybox1.max-c.com/bbs/2026/05/01/abcdef1234567890ab.png",
                                }
                            ]
                        ),
                        "user": {"username": "测试作者", "userid": 1},
                    }
                },
            }

    class _FakePage:
        def __init__(self):
            self._listeners = []
            self.context = SimpleNamespace(add_cookies=AsyncMock())

        async def route(self, *_a, **_kw):
            pass

        def on(self, ev, cb):
            if ev == "response":
                self._listeners.append(cb)

        async def goto(self, *_a, **_kw):
            for cb in list(self._listeners):
                cb(_FakeResp())

    @asynccontextmanager
    async def fake_open_page(**_kw):
        yield _FakePage()

    monkeypatch.setattr(xhh_module, "_open_htmlrender_page", fake_open_page)

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, content=big_png))
    monkeypatch.setattr(
        remote_media.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": transport}),
    )
    monkeypatch.setattr(remote_media, "is_public_host", AsyncMock(return_value=True))

    xhh_parser = XiaoheiheParser()
    xhh_info = await xhh_parser.parse("abc123")
    assert "data:image/jpeg;base64," in xhh_info.description
    assert len(xhh_info.description) < len(big_png)  # 远小于原图 base64
    xhh_files = await xhh_parser.download_media(xhh_info)
    assert len(xhh_files) == 1
    assert xhh_files[0].data == big_png  # 原图下载保持完整无损

    # --- 2. NGA ---
    nga_parser = NgaParser()
    url_big = "https://img.nga.178.com/attachments/big.png"
    small_smiley = _make_noisy_png(16, 16)
    url_smiley = "https://img4.nga.cn/ngabbs/post/smile/ac0.png"
    nga_parser._image_cache[url_big] = nga_module._FetchedImage(big_png, "image/png", "png")
    nga_parser._image_cache[url_smiley] = nga_module._FetchedImage(
        small_smiley, "image/png", "png"
    )
    rendered = nga_parser._inline_fetched_images(
        f'<img class="nga-inline-img" src="{url_big}" alt="">'
        f'<img class="nga-smiley" src="{url_smiley}" alt="">'
    )
    assert 'class="nga-inline-img" src="data:image/jpeg;base64,' in rendered
    assert 'class="nga-smiley" src="data:image/png;base64,' in rendered
    assert nga_parser._image_cache[url_big].data == big_png


@pytest.mark.asyncio
async def test_relay_unique_image_respects_budget_on_multi_image_direct_and_forward_boundary(
    monkeypatch,
):
    from nonebot_plugin_media_parser.core import relay as relay_module

    budget = 20_000
    eff = _effective_segment_budget(budget)
    monkeypatch.setattr(relay_module, "max_ws_payload_bytes", lambda _cfg: budget)

    # 1. 构造含 16 张 PNG 的单条消息，其原始 JSON 恰好贴近 effective_budget（未计入 unique_image 增量）
    rng = random.Random(99)
    imgs: list[MessageSegment] = []
    for _ in range(15):
        im = Image.frombytes("RGB", (16, 16), rng.randbytes(16 * 16 * 3))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        imgs.append(MessageSegment.image(buf.getvalue()))
    cur_len = estimate_message_json_bytes(Message(imgs))
    needed_raw = ((eff - cur_len - 2 - 10 - 107) // 4) * 3
    pad_png = b"\x89PNG\r\n\x1a\n" + b"A" * max(16, needed_raw - 16) + b"\x00\x00\x00\x00IEND"
    imgs.append(MessageSegment.image(pad_png))
    boundary_msg = Message(imgs)
    assert estimate_message_json_bytes(boundary_msg) <= eff

    calls: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        calls.append((api, kwargs))
        return {}

    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=fake_call_api))
    cfg = MediaParserConfig(
        media_parser_modify_hash=False,
        media_parser_relay_unique_image=True,
        media_parser_relay_target_group_ids={10, 11},
    )

    # 直发路径：必须计入每图 +48B 哈希增量并自动拆分，每帧严格 <= budget，且双群哈希互异
    reports_direct = await RelayService(cfg).forward_message(bot, boundary_msg)
    assert all(r.status == "success" for r in reports_direct.values())
    assert len(calls) >= 4  # 每群至少拆为 2 帧
    group_payloads: dict[int, list[str]] = {10: [], 11: []}
    for api, kw in calls:
        assert api == "send_group_msg"
        assert _real_api_frame_bytes(api, **kw) <= budget
        group_payloads[kw["group_id"]].extend(
            seg.data["file"] for seg in kw["message"] if seg.type == "image"
        )
    assert len(group_payloads[10]) == 16 and len(group_payloads[11]) == 16
    assert group_payloads[10] != group_payloads[11]

    # 录制合并转发路径：同样必须严格 <= budget
    calls.clear()
    reports_fwd = await RelayService(cfg).forward_recording(
        bot, [boundary_msg], already_built=True
    )
    assert all(r.status == "success" for r in reports_fwd.values())
    assert len(calls) >= 4
    for api, kw in calls:
        assert api == "send_group_forward_msg"
        assert _real_api_frame_bytes(api, **kw) <= budget

    # 2. 单张大图贴近预算边界（差 10 字节）：开启 unique_image 时必须预留 48B 触发压缩
    single_big_png = _make_noisy_png(120, 100)
    single_seg = MessageSegment.image(single_big_png)
    tight_budget = estimate_segment_json_bytes(single_seg) + 512 + 10
    monkeypatch.setattr(relay_module, "max_ws_payload_bytes", lambda _cfg: tight_budget)
    calls.clear()
    await RelayService(cfg).forward_message(bot, Message(single_seg))
    assert len(calls) == 2
    for api, kw in calls:
        assert _real_api_frame_bytes(api, **kw) <= tight_budget


@pytest.mark.asyncio
async def test_send_as_forward_long_nickname_respects_payload_budget():
    big_png = _make_noisy_png(180, 140)
    seg = MessageSegment.image(big_png)
    # 预算刚好容纳 seg + 512B，但放不下 150 个中文字符（JSON 转义约 900B）的超长昵称
    budget = estimate_segment_json_bytes(seg) + 600
    long_nickname = "超长自定义合并转发昵称" * 15

    captured: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        captured.append((api, kwargs))
        return {}

    bot = SimpleNamespace(self_id="999", call_api=AsyncMock(side_effect=fake_call_api))
    result = await plugin.send_as_forward(
        bot,
        _group_event(),
        [seg],
        nickname=long_nickname,
        max_ws_payload_bytes=budget,
    )
    assert result == DeliveryResult(sent=1)
    assert len(captured) == 1
    api, kw = captured[0]
    assert _real_api_frame_bytes(api, **kw) <= budget


def test_oversized_notice_reserve_band_and_bool_config():
    # bool 不应被误解释为 1 MiB
    assert max_ws_payload_bytes(SimpleNamespace(media_parser_onebot_max_ws_payload_mb=True)) == 0
    assert max_ws_payload_bytes(SimpleNamespace(media_parser_onebot_max_ws_payload_mb=False)) == 0

    cfg32 = MediaParserConfig(media_parser_onebot_max_ws_payload_mb=32)
    eff32 = max_ws_payload_bytes(cfg32)
    # 23.5 MB 视频编码后约 31.3 MB：位于安全预算(30.4 MB)与配置上限(32 MB)之间，提示应自洽
    raw_23_5 = int(23.5 * 1024 * 1024)
    enc_23_5 = (raw_23_5 * 4) // 3 + 80
    notice = _build_oversized_notice("视频", raw_23_5, enc_23_5, eff32, 32)
    text = notice.data["text"]
    assert "23.5 MB" in text
    assert "31.3 MB" in text
    assert "安全预算 30.4 MB / 上限 32 MB" in text

    # 编码后确实超过 32 MB 时，保持简洁的 32 MB 上限文案
    raw_26 = 26 * 1024 * 1024
    enc_26 = (raw_26 * 4) // 3 + 80
    notice2 = _build_oversized_notice("视频", raw_26, enc_26, eff32, 32)
    assert "单帧限制（32 MB）" in notice2.data["text"]


def test_make_card_preview_data_uri_opaque_rgba_vs_transparent_rgba():
    # 不透明 RGBA 大 PNG（alpha 全为 255，如常见截图导出）：直接转轻量化 JPEG
    rng = random.Random(55)
    rgb_img = Image.frombytes("RGB", (600, 600), rng.randbytes(600 * 600 * 3))
    opaque_rgba = rgb_img.convert("RGBA")
    buf_opaque = io.BytesIO()
    opaque_rgba.save(buf_opaque, format="PNG")
    opaque_png = buf_opaque.getvalue()
    assert len(opaque_png) > 256 * 1024

    uri_opaque = make_card_preview_data_uri(opaque_png, max_side=1440, max_raw_bytes=256 * 1024)
    assert uri_opaque is not None
    assert uri_opaque.startswith("data:image/jpeg;base64,")
    assert len(uri_opaque) < len(opaque_png)

    # 含真实透明像素的 RGBA 大图：保留透明通道 PNG（<= 1 MiB）
    trans_rgba = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
    trans_rgba.paste((255, 80, 80, 255), (100, 100, 500, 500))
    buf_trans = io.BytesIO()
    trans_rgba.save(buf_trans, format="PNG")
    trans_png = buf_trans.getvalue()
    uri_trans = make_card_preview_data_uri(trans_png, max_side=400, max_raw_bytes=1024)
    assert uri_trans is not None
    assert uri_trans.startswith("data:image/png;base64,")


def test_compress_image_to_budget_exif_rotation_and_tall_65535_clamp():
    # 1. EXIF Orientation=6（旋转 90°）：800x400 校正后应变为 400x800
    orig = Image.new("RGB", (800, 400), (30, 60, 90))
    exif = orig.getexif()
    exif[274] = 6
    buf_rot = io.BytesIO()
    orig.save(buf_rot, format="JPEG", exif=exif.tobytes(), quality=95)
    compressed_rot = compress_image_to_budget(buf_rot.getvalue(), max_bytes=50_000)
    assert compressed_rot is not None
    with Image.open(io.BytesIO(compressed_rot)) as im:
        assert im.format == "JPEG"
        assert im.size == (400, 800)

    # 2. 超高长图（超过 libjpeg 65535px 限制，总像素 < MAX_COMPRESS_PIXELS）：自动钳制到 <= 65000px
    tall = Image.new("RGB", (480, 68_000), (20, 22, 26))
    for y in range(0, 68_000, 200):
        tall.paste((220, 200, 180), (10, y, 470, y + 30))
    buf_tall = io.BytesIO()
    tall.save(buf_tall, format="PNG")
    compressed_tall = compress_image_to_budget(
        buf_tall.getvalue(),
        max_bytes=4 * 1024 * 1024,
        preserve_text_sharpness=True,
    )
    assert compressed_tall is not None
    with Image.open(io.BytesIO(compressed_tall)) as im:
        assert im.format == "JPEG"
        assert im.height <= MAX_JPEG_DIMENSION
        assert im.width > 0


@pytest.mark.asyncio
async def test_real_websocket_reverse_transport_enforces_max_payload(monkeypatch):
    """使用真实本地 WebSocket 连接模拟 NapCat 反向 WS 客户端的 max_size 上限。"""
    ws_cap = 32 * 1024  # 32 KiB 严格上限，等价模拟 NapCat ~50 MiB maxPayload
    segs = [MessageSegment.image(bytes([i % 256]) * 6000) for i in range(6)]

    # --- 1. 关闭保护（max_ws_payload_bytes=0）：单帧超限，真实 WS 客户端因 PayloadTooBig 断开 ---
    server_ws_holder: list = []
    connected = asyncio.Event()

    async def server_handler(ws):
        server_ws_holder.append(ws)
        connected.set()
        try:
            async for _ in ws:
                pass
        except websockets.ConnectionClosed:
            pass

    async with websockets.serve(server_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=ws_cap) as client_ws:
            await connected.wait()
            srv_ws = server_ws_holder[-1]

            async def raw_call_api(api: str, **kwargs):
                payload = json.dumps(
                    {"action": api, "params": kwargs, "echo": "1"},
                    cls=DataclassEncoder,
                )
                await srv_ws.send(payload)
                return {}

            bot_unprotected = SimpleNamespace(self_id="999", call_api=raw_call_api)
            await plugin.send_as_forward(
                bot_unprotected,
                _group_event(),
                segs,
                nickname="媒体解析",
                max_ws_payload_bytes=0,
            )
            with pytest.raises(websockets.exceptions.ConnectionClosedError) as exc_info:
                await asyncio.wait_for(client_ws.recv(), timeout=5)
            close_frame = exc_info.value.sent or exc_info.value.rcvd
            assert close_frame is not None and close_frame.code == 1009

    # --- 2. 开启保护：dispatch_messages 自动分批，真实 WS 客户端无断连完整接收全部节点 ---
    received_frames: list[dict] = []
    server_ws_holder.clear()
    connected.clear()

    async def server_handler_ok(ws):
        server_ws_holder.append(ws)
        connected.set()
        try:
            async for _ in ws:
                pass
        except websockets.ConnectionClosed:
            pass

    async with websockets.serve(server_handler_ok, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=ws_cap) as client_ws:
            await connected.wait()
            srv_ws = server_ws_holder[-1]

            async def protected_call_api(api: str, **kwargs):
                payload = json.dumps(
                    {"action": api, "params": kwargs, "echo": "2"},
                    cls=DataclassEncoder,
                )
                await srv_ws.send(payload)
                raw_recv = await asyncio.wait_for(client_ws.recv(), timeout=5)
                assert len(raw_recv.encode("utf-8")) <= ws_cap
                received_frames.append(json.loads(raw_recv))
                return {}

            bot_protected = SimpleNamespace(
                self_id="999",
                call_api=protected_call_api,
                send=AsyncMock(),
            )
            cfg = MediaParserConfig(
                media_parser_forward_message=True,
                media_parser_onebot_max_ws_payload_mb=1,
            )
            monkeypatch.setattr(plugin, "max_ws_payload_bytes", lambda _cfg: ws_cap)

            result = await plugin.dispatch_messages(
                bot_protected,
                _group_event(),
                segs,
                cfg,
                "xiaoheihe",
                "ws_test",
            )
            assert result == DeliveryResult(sent=6)
            assert len(received_frames) >= 2
            received_files = [
                node["data"]["content"][0]["data"]["file"]
                for frame in received_frames
                for node in frame["params"]["messages"]
            ]
            assert received_files == [seg.data["file"] for seg in segs]
