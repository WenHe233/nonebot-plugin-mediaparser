import asyncio
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from PIL import Image

from nonebot_plugin_media_parser.config import MediaParserConfig
from nonebot_plugin_media_parser.core import image_translator as module
from nonebot_plugin_media_parser.core.image_source import ImageReader
from nonebot_plugin_media_parser.core.image_translator import ImageTranslationSession
from nonebot_plugin_media_parser.core.media_processor import MediaProcessor
from nonebot_plugin_media_parser.core.message_intent import MessageIntent
from nonebot_plugin_media_parser.models.media import MediaFile
from nonebot_plugin_media_parser.utils import images as image_utils
from nonebot_plugin_media_parser.utils.images import prepare_image


def picture(color="red", size=(16, 24), format="PNG"):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=format)
    return output.getvalue()


def media(data=None):
    return MediaFile(filename="image.jpg", data=data or picture(), media_type="image")


def config(**kwargs):
    return MediaParserConfig(
        media_parser_translate_enabled=True,
        media_parser_translate_api_key="test-key",
        media_parser_translate_api_base="https://api.deepseek.com/",
        **kwargs,
    )


def install_api(monkeypatch, handler):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def factory(**kwargs):
        kwargs["transport"] = transport
        return real_client(**kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://x.com/a/status/123", (False, False, False)),
        ("翻译图片 https://x.com/a/status/123", (False, True, False)),
        ("翻译 https://x.com/a/status/123", (True, False, False)),
        ("翻译图片 横向拼图 https://x.com/a/status/123", (False, True, True)),
        ("翻译图片，也翻译正文", (True, True, False)),
    ],
)
def test_intents_are_independent(text, expected):
    intent = MessageIntent.from_text(text)
    assert (intent.translate_text, intent.translate_images, intent.stitch_images) == expected


def test_prepare_detects_format_and_deduplicates_modified_hash():
    original = picture(format="JPEG")
    changed = MediaProcessor.modify_hash_for_image(original)
    first = prepare_image(original)
    second = prepare_image(changed)
    assert first.fingerprint == second.fingerprint
    with Image.open(io.BytesIO(first.data)) as image:
        assert image.format == "PNG"
        assert image.size == (16, 24)
    assert first.mime_type == "image/png"


def test_prepare_resizes_and_uses_first_animation_frame():
    prepared = prepare_image(picture(size=(4200, 24)))
    with Image.open(io.BytesIO(prepared.data)) as image:
        assert max(image.size) == 4096
    output = io.BytesIO()
    first = Image.new("RGB", (16, 24), "red")
    first.save(
        output, format="GIF", save_all=True, append_images=[Image.new("RGB", first.size, "blue")]
    )
    prepared = prepare_image(output.getvalue())
    with Image.open(io.BytesIO(prepared.data)) as image:
        assert image.getpixel((0, 0)) == (255, 0, 0, 255)


def test_prepare_applies_exif_orientation_and_rejects_invalid_data():
    output = io.BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (16, 24), "red").save(output, format="JPEG", exif=exif)
    with Image.open(io.BytesIO(prepare_image(output.getvalue()).data)) as image:
        assert image.size == (24, 16)
    with pytest.raises(Exception):
        prepare_image(b"<html>not an image</html>")


def test_prepare_compresses_upload_to_size_limit(monkeypatch):
    monkeypatch.setattr(image_utils, "MAX_UPLOAD_BYTES", 128 * 1024)
    output = io.BytesIO()
    Image.effect_noise((1024, 1024), 80).convert("RGB").save(output, format="PNG")
    prepared = prepare_image(output.getvalue())
    assert prepared.mime_type == "image/jpeg"
    assert len(prepared.data) <= 128 * 1024
    with Image.open(io.BytesIO(prepared.data)) as image:
        assert image.width <= 1024 and image.height <= 1024


@pytest.mark.asyncio
async def test_timeout_is_reported_per_image(monkeypatch):
    session = ImageTranslationSession(config())
    monkeypatch.setattr(session, "_request", AsyncMock(side_effect=httpx.ReadTimeout("timeout")))
    result = await session.translate_files([media()])
    assert result[0].data["text"] == "图片 1\n翻译失败：请求超时"


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["", "deepseek-flash"])
async def test_openai_compatible_payload_and_model_inheritance(monkeypatch, override):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "reasoning_content": "private reasoning",
                            "content": "<think>hidden</think>你好",
                        }
                    }
                ]
            },
        )

    install_api(monkeypatch, handler)
    session = ImageTranslationSession(
        config(
            media_parser_translate_model="vision-model",
            media_parser_translate_image_model=override,
        )
    )
    results = await session.translate_files([media()])
    assert results[0].data["text"] == "图片 1\n你好"
    request = requests[0]
    assert str(request.url) == "https://api.deepseek.com/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    body = json.loads(request.content)
    assert body["model"] == (override or "vision-model")
    assert isinstance(body["messages"][0]["content"], str)
    content = body["messages"][1]["content"]
    assert body["messages"][1]["role"] == "user"
    data_url = content[1]["image_url"]["url"]
    assert data_url.startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(data_url.split(",")[1]))) as image:
        assert image.size == (16, 24)


@pytest.mark.asyncio
async def test_partial_failures_statuses_and_stable_numbering(monkeypatch):
    responses = [
        httpx.Response(200, json={"choices": [{"message": {"content": "<NO_TEXT>"}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": "<ALREADY_TARGET>"}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": "<UNREADABLE>"}}]}),
        httpx.Response(429, json={"error": "limited"}),
        httpx.Response(400, json={"error": "model does not support image input"}),
        httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
        httpx.Response(200, json={"choices": []}),
    ]
    install_api(monkeypatch, lambda request: responses.pop(0))
    session = ImageTranslationSession(config())
    files = [media(picture(color=(index * 30, 0, 0))) for index in range(7)]
    messages = await session.translate_files(files)
    texts = [segment.data["text"] for segment in messages]
    assert texts[:3] == ["图片 1\n无文字", "图片 2\n已是目标语言", "图片 3\n无法辨识"]
    assert "请求过于频繁" in texts[3]
    assert "不支持图片" in texts[4]
    assert "响应无效" in texts[5] and "响应无效" in texts[6]


@pytest.mark.asyncio
async def test_limit_and_dedup_are_shared_between_link_results(monkeypatch):
    session = ImageTranslationSession(config(media_parser_translate_image_max_images=2))
    request = AsyncMock(return_value="译文")
    monkeypatch.setattr(session, "_request", request)
    first = picture()
    assert len(await session.translate_files([media(first), media(first)])) == 1
    messages = await session.translate_files(
        [
            media(MediaProcessor.modify_hash_for_image(first)),
            media(picture("blue")),
            media(picture("green")),
        ]
    )
    assert messages[0].data["text"] == "图片 2\n译文"
    assert "最多翻译 2 张" in messages[1].data["text"]
    assert request.await_count == 2


@pytest.mark.asyncio
async def test_concurrency_is_two_across_sessions(monkeypatch):
    active = 0
    peak = 0

    async def request(self, image):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.01)
        active -= 1
        return "译文"

    monkeypatch.setattr(ImageTranslationSession, "_request", request)
    await asyncio.gather(
        *(
            ImageTranslationSession(config()).translate_files(
                [
                    media(picture("red")),
                    media(picture("blue")),
                ]
            )
            for _ in range(3)
        )
    )
    assert peak == 2


@pytest.mark.asyncio
async def test_disabled_translation_never_fetches_and_text_is_not_cq(monkeypatch):
    session = ImageTranslationSession(MediaParserConfig())
    bot = SimpleNamespace(call_api=AsyncMock())
    result = await session.translate_message(bot, Message(MessageSegment.forward("private")))
    assert "未启用" in result[0].data["text"]
    bot.call_api.assert_not_called()
    session = ImageTranslationSession(config())
    monkeypatch.setattr(session, "_request", AsyncMock(return_value="[CQ:at,qq=1]" + "文" * 2100))
    result = await session.translate_files([media()])
    assert len(result) == 2
    assert all(segment.type == "text" and len(segment.data["text"]) <= 2000 for segment in result)


@pytest.mark.asyncio
async def test_reply_forward_cq_nested_records_and_cycles(monkeypatch):
    first = MessageSegment.image(picture("red"))
    second = MessageSegment.image(picture("blue"))

    async def call_api(name, **kwargs):
        if name == "get_msg":
            assert kwargs == {"message_id": 99}
            return {"message": [{"type": "forward", "data": {"id": "outer"}}]}
        assert name == "get_forward_msg"
        if kwargs["id"] == "outer":
            return {
                "messages": [
                    {"content": str(first)},
                    {"content": [{"type": "forward", "data": {"id": "inner"}}]},
                ]
            }
        return {
            "messages": [
                {"type": "node", "data": {"content": Message(second)}},
                {"content": [first, MessageSegment.forward("outer")]},
            ]
        }

    session = ImageTranslationSession(config())
    request = AsyncMock(return_value="译文")
    monkeypatch.setattr(session, "_request", request)
    bot = SimpleNamespace(call_api=AsyncMock(side_effect=call_api))
    messages = await session.translate_message(bot, Message(MessageSegment.reply(99)))
    assert [m.data["text"] for m in messages][:2] == ["图片 1\n译文", "图片 2\n译文"]
    assert request.await_count == 2
    assert bot.call_api.await_count == 3


@pytest.mark.asyncio
async def test_attached_image_precedes_reply_and_get_image_supports_remote_url(monkeypatch):
    bot = SimpleNamespace(
        call_api=AsyncMock(
            return_value={
                "url": "https://example.com/refreshed.png",
                "file": "/remote/container/image.png",
            }
        )
    )
    reader = ImageReader(bot, config())
    downloaded = AsyncMock(return_value=picture())
    monkeypatch.setattr(reader, "_download", downloaded)
    attachment = Message(MessageSegment("image", {"file": "opaque.image"}))
    candidates = [
        candidate
        async for candidate in reader.candidates(
            attachment, Message(MessageSegment.image(picture("blue")))
        )
    ]
    assert len(candidates) == 1
    assert await reader.read(candidates[0]) == picture()
    bot.call_api.assert_awaited_once_with("get_image", file="opaque.image")
    downloaded.assert_awaited_once_with("https://example.com/refreshed.png")


@pytest.mark.asyncio
async def test_reader_bounds_deep_and_large_records():
    async def call_api(name, **kwargs):
        return {"messages": [{"content": [MessageSegment.forward(str(int(kwargs["id"]) + 1))]}]}

    bot = SimpleNamespace(call_api=AsyncMock(side_effect=call_api))
    reader = ImageReader(bot, config())
    assert [x async for x in reader.candidates(Message(MessageSegment.forward("0")))] == []
    assert any("三层" in notice for notice in reader.notices)
    assert bot.call_api.await_count == 3
    bot = SimpleNamespace(
        call_api=AsyncMock(return_value={"messages": [{"content": "text"} for _ in range(101)]})
    )
    reader = ImageReader(bot, config())
    source = Message(MessageSegment.forward("many"))
    assert [x async for x in reader.candidates(source)] == []
    assert any("100" in notice for notice in reader.notices)


@pytest.mark.asyncio
async def test_node_limit_counts_messages_not_their_segments():
    bot = SimpleNamespace(
        call_api=AsyncMock(
            return_value={
                "messages": [
                    *[{"content": "text"} for _ in range(99)],
                    {"content": Message(MessageSegment.image(picture()))},
                ]
            }
        )
    )
    reader = ImageReader(bot, config())
    candidates = [x async for x in reader.candidates(Message(MessageSegment.forward("many")))]
    assert len(candidates) == 1
    assert reader.notices == []


@pytest.mark.asyncio
async def test_reader_rejects_local_paths_and_private_addresses(tmp_path):
    for url in (
        "http://127.0.0.1/secret",
        "https://[::1]/x",
        "file:///secret",
        "https://user:pass@example.com/x",
    ):
        with pytest.raises(ValueError):
            await ImageReader._validate_url(url)
    bot = SimpleNamespace(call_api=AsyncMock())
    reader = ImageReader(bot, config())
    message = Message(MessageSegment("image", {"file": str(tmp_path / "secret.png")}))
    candidate = [x async for x in reader.candidates(message)][0]
    with pytest.raises(ValueError):
        await reader.read(candidate)
    bot.call_api.assert_not_called()


@pytest.mark.asyncio
async def test_json_forward_card_and_broken_nodes(monkeypatch):
    bot = SimpleNamespace(
        call_api=AsyncMock(
            return_value={
                "messages": [
                    {"content": [{"type": "image", "data": {"file": "base64://YmFk"}}]},
                    {
                        "content": [
                            {"type": "image", "data": dict(MessageSegment.image(picture()).data)}
                        ]
                    },
                ]
            }
        )
    )
    session = ImageTranslationSession(config())
    monkeypatch.setattr(session, "_request", AsyncMock(return_value="译文"))
    card = MessageSegment.json(
        json.dumps(
            {
                "app": "com.tencent.multimsg",
                "meta": {"detail": {"resid": "record"}},
            }
        )
    )
    messages = await session.translate_message(bot, Message(card))
    assert "图片 1\n翻译失败" in messages[0].data["text"]
    assert messages[1].data["text"] == "图片 2\n译文"
    bot.call_api.assert_awaited_once_with("get_forward_msg", id="record")
