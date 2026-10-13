"""Rebuild the pinned font coverage manifest from upstream font binaries.

Run with the project virtualenv. Downloads stay in ignored data/fonts; font
binaries are not packaged. The manifest and upstream license references are.
"""

import argparse
import asyncio
import hashlib
import json
import uuid
from pathlib import Path

import httpx
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
NOTO_REVISION = "ffebf8c1ee449e544955a7e813c54f9b73848eac"
EMOJI_REVISION = "8998f5dd683424a73e2314a8c1f1e359c19e8742"  # v2.051
PLANGOTHIC_VERSION = "V2.9.5795"
UNIFONT_VERSION = "17.0.04"

# One standard Regular face per selected writing system. Other scripts can
# still use system fonts and the final Unifont fallback.
NOTO_FAMILIES = [
    "NotoSans", "NotoSansArabic", "NotoSansHebrew", "NotoSansDevanagari",
    "NotoSansBengali", "NotoSansGurmukhi", "NotoSansGujarati", "NotoSansOriya",
    "NotoSansTamil", "NotoSansTelugu", "NotoSansKannada", "NotoSansMalayalam",
    "NotoSansSinhala", "NotoSansThai", "NotoSansLao", "NotoSansKhmer",
    "NotoSansMyanmar", "NotoSansGeorgian", "NotoSansArmenian", "NotoSansEthiopic",
    "NotoSerifTibetan", "NotoSerifTangut", "NotoSansMongolian", "NotoSansYi",
    "NotoSansEgyptianHieroglyphs", "NotoSansSymbols", "NotoSansSymbols2",
    "NotoSansMath", "NotoMusic",
]


def sources() -> list[dict]:
    result = [{
        "id": "source-han", "family": "Source Han Sans SC", "priority": 10,
        "filename": "SourceHanSansSC-Regular.woff2", "format": "woff2",
        "weight": "100 900", "version": "2.004R",
        "urls": [
            "https://cdn.jsdelivr.net/gh/adobe-fonts/source-han-sans@2.004R/Variable/WOFF2/OTF/Subset/SourceHanSansCN-VF.otf.woff2",
            "https://raw.githubusercontent.com/adobe-fonts/source-han-sans/2.004R/Variable/WOFF2/OTF/Subset/SourceHanSansCN-VF.otf.woff2",
        ],
        "license": "SIL-OFL-1.1",
        "license_url": "https://github.com/adobe-fonts/source-han-sans/blob/2.004R/LICENSE.txt",
    }]
    for family in NOTO_FAMILIES:
        path = f"hinted/ttf/{family}/{family}-Regular.ttf"
        result.append({
            "id": family, "family": f"MediaParser {family}", "priority": 20,
            "filename": f"{family}-{NOTO_REVISION[:12]}.ttf", "format": "truetype",
            "weight": "400", "version": NOTO_REVISION,
            "urls": [
                f"https://cdn.jsdelivr.net/gh/notofonts/noto-fonts@{NOTO_REVISION}/{path}",
                f"https://raw.githubusercontent.com/notofonts/noto-fonts/{NOTO_REVISION}/{path}",
            ],
            "license": "SIL-OFL-1.1",
            "license_url": f"https://github.com/notofonts/noto-fonts/blob/{NOTO_REVISION}/LICENSE",
        })
    for plane in (1, 2):
        filename = f"PlangothicP{plane}-Regular.ttf"
        result.append({
            "id": f"plangothic-p{plane}", "family": f"MediaParser Plangothic P{plane}",
            "priority": 30, "filename": f"PlangothicP{plane}-{PLANGOTHIC_VERSION}.ttf",
            "format": "truetype", "weight": "400", "version": PLANGOTHIC_VERSION,
            "urls": [f"https://github.com/Fitzgerald-Porthmouth-Koenigsegg/Plangothic_Project/releases/download/{PLANGOTHIC_VERSION}/{filename}"],
            "license": "SIL-OFL-1.1",
            "license_url": f"https://github.com/Fitzgerald-Porthmouth-Koenigsegg/Plangothic_Project/blob/{PLANGOTHIC_VERSION}/LICENSE-OFL.txt",
        })
    result.append({
        "id": "noto-color-emoji", "family": "MediaParser Noto Color Emoji", "priority": 40,
        "filename": f"NotoColorEmoji-{EMOJI_REVISION[:12]}.ttf", "format": "truetype",
        "weight": "400", "version": EMOJI_REVISION,
        "urls": [
            f"https://cdn.jsdelivr.net/gh/googlefonts/noto-emoji@{EMOJI_REVISION}/fonts/NotoColorEmoji.ttf",
            f"https://raw.githubusercontent.com/googlefonts/noto-emoji/{EMOJI_REVISION}/fonts/NotoColorEmoji.ttf",
        ],
        "license": "SIL-OFL-1.1",
        "license_url": f"https://github.com/googlefonts/noto-emoji/blob/{EMOJI_REVISION}/fonts/LICENSE",
    })
    for name in ("unifont", "unifont_upper"):
        filename = f"{name}-{UNIFONT_VERSION}.otf"
        result.append({
            "id": name, "family": f"MediaParser {name}", "priority": 100,
            "filename": filename, "format": "opentype", "weight": "400",
            "version": UNIFONT_VERSION,
            "urls": [f"https://unifoundry.com/pub/unifont/unifont-{UNIFONT_VERSION}/font-builds/{filename}"],
            "license": "SIL-OFL-1.1 OR GPL-2.0-or-later WITH Font-exception-2.0",
            "license_url": "https://unifoundry.com/LICENSE.txt",
        })
    return result


def coverage(path: Path) -> list[list[int]]:
    with TTFont(path) as font:
        points = sorted(point for point, glyph in (font.getBestCmap() or {}).items()
                        if glyph != ".notdef")
    if not points:
        raise ValueError(f"Font has no Unicode cmap: {path}")
    ranges = []
    for point in points:
        if ranges and point == ranges[-1][1] + 1:
            ranges[-1][1] = point
        else:
            ranges.append([point, point])
    return ranges


async def build(cache: Path, output: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    previous = {}
    if output.exists():
        previous = {entry["id"]: entry for entry in json.loads(output.read_text(encoding="utf-8"))["fonts"]}
    semaphore = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
        async def fetch(entry):
            async with semaphore:
                target = cache / entry["filename"]
                pinned = previous.get(entry["id"], {})
                expected = pinned.get("sha256") if pinned.get("version") == entry["version"] else None
                cached = target.exists() and expected and hashlib.sha256(target.read_bytes()).hexdigest() == expected
                if not cached:
                    temporary = cache / f".{entry['filename']}.{uuid.uuid4().hex}.tmp"
                    for url in entry["urls"]:
                        try:
                            response = await client.get(url)
                            response.raise_for_status()
                            if expected and hashlib.sha256(response.content).hexdigest() != expected:
                                raise ValueError(f"Pinned upstream asset changed: {entry['id']}")
                            temporary.write_bytes(response.content)
                            coverage(temporary)
                            temporary.replace(target)
                            break
                        except Exception:
                            if url == entry["urls"][-1]:
                                raise
                        finally:
                            temporary.unlink(missing_ok=True)
                result = dict(entry, size=target.stat().st_size,
                              sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                              ranges=coverage(target))
                print(f"Verified {entry['id']}: {result['size']} bytes", flush=True)
                return result
        entries = await asyncio.gather(*(fetch(entry) for entry in sources()))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"schema_version": 1, "fonts": entries},
                                ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / "data" / "fonts")
    parser.add_argument("--output", type=Path,
                        default=ROOT / "nonebot_plugin_media_parser" / "resources" / "fonts.json")
    args = parser.parse_args()
    asyncio.run(build(args.cache, args.output))
