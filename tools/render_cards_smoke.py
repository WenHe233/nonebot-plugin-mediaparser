"""Render all real card templates without contacting any media platform.

Run after installing the project and Chromium:
    python tools/render_cards_smoke.py --output preview/cards
The output includes PNGs and their dimensions for Windows/container comparison.
"""

import argparse
import asyncio
import io
import json
from pathlib import Path

import nonebot
from PIL import Image

TEXT = (
    '正文 [讨论] a[i]，引号 Bob\'s "quote"，比较 1 < 2。\n'
    "扩展汉字：𠮷 𠀀 𱍐\n"
    "العربية हिन्दी বাংলা தமிழ் ไทย ລາວ བོད་\n"
    "数学与音乐：𝔸 ∑ 𝄞  Emoji：👩🏽‍💻 🇨🇳 ❤️"
)


async def render(output: Path) -> None:
    nonebot.init()
    nonebot.require("nonebot_plugin_htmlrender")
    from nonebot_plugin_htmlrender import shutdown_htmlrender

    from nonebot_plugin_media_parser.core.card_generator import CardGenerator
    from nonebot_plugin_media_parser.models.media import MediaInfo
    from nonebot_plugin_media_parser.parsers.nga import NgaParser

    output.mkdir(parents=True, exist_ok=True)
    quote = {
        "tweet_id": "20",
        "user_name": '引用者 <name> "quote"',
        "user_screen_name": "quote_user",
        "text": "引用与回复中的生僻字：𠮷 𱍐 👩🏽‍💻",
        "translated_text": "译文 <literal> & [正文]",
        "quote_tweet": {
            "tweet_id": "21",
            "user_name": "第二层引用",
            "user_screen_name": "quote_two",
            "text": "引用里面的引用：𱍐 [正文]",
            "translated_text": "第二层译文",
            "retweet_tweet": {
                "tweet_id": "22",
                "user_name": "第三层转推",
                "user_screen_name": "retweet_three",
                "text": "继续转推中的正文 👩🏽‍💻",
                "translated_text": "第三层译文",
                "reply_chain": [
                    {
                        "tweet_id": "23",
                        "user_name": "回复上下文",
                        "user_screen_name": "reply_four",
                        "text": "引用里的回复上下文",
                        "translated_text": "回复译文",
                    }
                ],
                "quote_tweet": {
                    "tweet_id": "24",
                    "user_name": "暂不可见",
                    "text": "",
                    "context_status": "unavailable",
                    "url": "https://x.com/i/status/24",
                },
            },
        },
    }
    cards = [
        MediaInfo(
            platform="pixiv",
            resource_id="1",
            url="https://example.test/1",
            title="通用卡片：𠮷 [正文] <标题>",
            author='Bob\'s "name" <作者>',
            description=TEXT,
            translated_title="译文 <标题> & [正文]",
            translated_description=TEXT,
        ),
        MediaInfo(
            platform="twitter",
            resource_id="2",
            url="https://example.test/2",
            title="",
            author="作者 𠮷",
            author_id="test_user",
            description=TEXT,
            translated_description="译文 <literal> & [正文]",
            quote_tweet=quote,
            reply_chain=[quote],
            likes=10,
        ),
        MediaInfo(
            platform="nga",
            resource_id="3",
            url="https://example.test/3",
            title="NGA：𠮷 [讨论] <标题>",
            author='Bob\'s "name"',
            tags=["测试版块"],
            description=NgaParser()._content_to_html(
                TEXT + "\n[b]粗体 [b]嵌套[/b] 结束[/b]\n"
                "[code]a[i] [b]字面标签[/b] x<y && y>z\n𠮷 𱍐 👩🏽‍💻[/code]"
            ),
            translated_description="译文 <literal> & [正文]",
            replies_count=3,
        ),
    ]
    results = []
    try:
        generator = CardGenerator()
        for card in cards:
            data = await generator.generate(card)
            filename = f"{card.platform}.png"
            (output / filename).write_bytes(data)
            with Image.open(io.BytesIO(data)) as image:
                results.append({"file": filename, "width": image.width, "height": image.height})
    finally:
        await shutdown_htmlrender()
    (output / "cards.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("preview/cards"))
    args = parser.parse_args()
    asyncio.run(render(args.output))
