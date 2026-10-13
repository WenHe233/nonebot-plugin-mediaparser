"""Validate real cmap coverage and Chromium font selection, then save a PNG.

python tools/smoke_fonts.py --font-dir data/fonts --output preview/fonts
Use --executable /path/to/chromium when Playwright's default install is elsewhere.
An empty cache exercises the pinned downloads; a populated cache works offline.
"""

import argparse
import asyncio
import html
import json
from pathlib import Path

import nonebot
from playwright.async_api import async_playwright

nonebot.init()

from nonebot_plugin_media_parser.core.font_manager import (  # noqa: E402
    FontManager,
    required_codepoints,
    validate_font,
)

SAMPLES = [
    ("basic", "中文 English e\u0301", None),
    ("cjk-b", "\U00020BB7\U00020000", "Plangothic"),
    ("cjk-h", "\U00031350", "Plangothic"),
    ("cjk-j", "\U000323B0", "Plangothic"),
    ("arabic", "السَّلَامُ عَلَيْكُمْ", "NotoSansArabic"),
    ("devanagari", "क्षि नमस्ते", "NotoSansDevanagari"),
    ("bengali", "বাংলা", "NotoSansBengali"),
    ("tamil", "தமிழ்", "NotoSansTamil"),
    ("tibetan", "བོད་ཡིག", "NotoSerifTibetan"),
    ("thai", "ภาษาไทย", "NotoSansThai"),
    ("music", "𝄞𝄢", "NotoMusic"),
    ("unifont-bmp", "\u1B05", "Unifont"),
    ("unifont-smp", "\U00010E80", "Unifont"),
    ("emoji-heart", "❤️", "NotoColorEmoji"),
    ("emoji-zwj", "👩🏽‍💻", "NotoColorEmoji"),
    ("emoji-flag", "🇨🇳", "NotoColorEmoji"),
    ("emoji-keycap", "1️⃣", "NotoColorEmoji"),
]


async def main(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manager = FontManager(args.font_dir, budget=args.budget)
    text = "\n".join(sample for _, sample, _ in SAMPLES)
    fonts = await manager.ensure(text)
    missing = [f"U+{point:04X}" for point in required_codepoints(text)
               if not any(font.covers(point) for font in fonts)]
    assert not missing, f"Missing cmap coverage: {missing}"
    for font in fonts:
        assert validate_font(manager.directory / font.filename, font), font.id
    css = manager.build_css(fonts)
    rows = "".join(f'<tr><td>{name}</td><td><span id="{name}">{html.escape(sample)}</span></td></tr>'
                   for name, sample, _ in SAMPLES)
    document = (
        '<meta charset="utf-8"><style>' + css
        + 'body{font-family:var(--media-parser-fonts);background:#fff;color:#111;padding:24px}'
          'td{padding:8px 20px;border-bottom:1px solid #ddd}td:first-child{font:14px sans-serif}'
          'td:nth-child(2){font-size:30px}table{border-collapse:collapse}</style><table>'
        + rows + '</table>'
    )
    html_path = output / "fonts.html"
    html_path.write_text(document, encoding="utf-8")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=args.executable)
        page = await browser.new_page(viewport={"width": 850, "height": 1200}, device_scale_factor=2)
        errors = []
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        await page.goto(html_path.as_uri())
        await page.evaluate("document.fonts.ready")
        faces = await page.evaluate("Array.from(document.fonts).map(f=>({family:f.family,status:f.status}))")
        assert all(face["status"] == "loaded" for face in faces), faces
        session = await page.context.new_cdp_session(page)
        await session.send("DOM.enable")
        await session.send("CSS.enable")
        root = (await session.send("DOM.getDocument"))["root"]["nodeId"]
        usage = {}
        for name, _, expected in SAMPLES:
            node = (await session.send("DOM.querySelector", {"nodeId": root, "selector": f"#{name}"}))["nodeId"]
            used = (await session.send("CSS.getPlatformFontsForNode", {"nodeId": node}))["fonts"]
            usage[name] = used
            assert any(font["isCustomFont"] for font in used), (name, used)
            if expected:
                assert any(expected.lower() in (font["familyName"] + font["postScriptName"]).replace(" ", "").lower()
                           and font["isCustomFont"] for font in used), (name, used)
            if name.startswith("emoji-"):
                assert sum(font["glyphCount"] for font in used) == 1, (name, used)
        assert not any("OTS parsing error" in error or "Failed to decode downloaded font" in error
                       for error in errors), errors
        await page.screenshot(path=str(output / "fonts.png"), full_page=True)
        (output / "fonts.json").write_text(json.dumps(
            {"selected": [font.id for font in fonts], "faces": faces,
             "platform_fonts": usage, "console_errors": errors},
            ensure_ascii=False, indent=2,
        ) + "\n", encoding="utf-8")
        await browser.close()
    print(f"Validated {len(fonts)} font assets and {len(SAMPLES)} samples: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font-dir", type=Path, default=Path("data/fonts"))
    parser.add_argument("--output", type=Path, default=Path("preview/fonts"))
    parser.add_argument("--budget", type=float, default=45)
    parser.add_argument("--executable")
    asyncio.run(main(parser.parse_args()))
