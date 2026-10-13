"""按卡片字符选择已固定版本的字体，并缓存经过校验的下载。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import unicodedata
import uuid
from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import httpx
from fontTools.ttLib import TTFont
from nonebot import logger

FONT_DOWNLOAD_BUDGET = 45.0
FONT_RETRY_COOLDOWN = 300.0
FONT_DOWNLOAD_CONCURRENCY = 3


@dataclass(frozen=True)
class FontSpec:
    id: str
    family: str
    filename: str
    format: str
    weight: str
    priority: int
    urls: tuple[str, ...]
    sha256: str
    size: int
    ranges: tuple[tuple[int, int], ...]

    def covers(self, point: int) -> bool:
        index = bisect_right(self.ranges, (point, 0x110000)) - 1
        return index >= 0 and self.ranges[index][0] <= point <= self.ranges[index][1]


@lru_cache(maxsize=1)
def load_font_manifest() -> tuple[FontSpec, ...]:
    path = Path(__file__).resolve().parent.parent / "resources" / "fonts.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest["schema_version"] != 1:
        raise ValueError("Unsupported font manifest version")
    entries = []
    for item in manifest["fonts"]:
        entries.append(FontSpec(
            **{key: item[key] for key in (
                "id", "family", "filename", "format", "weight", "priority", "sha256", "size"
            )},
            urls=tuple(item["urls"]), ranges=tuple(map(tuple, item["ranges"])),
        ))
    return tuple(entries)


def required_codepoints(text: str) -> set[int]:
    """控制字符和选择器不单独查字形，原文仍完整交给浏览器排版。"""
    return {
        ord(char) for char in text
        if not char.isspace()
        and unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
        and not 0xFE00 <= ord(char) <= 0xFE0F
        and not 0xE0100 <= ord(char) <= 0xE01EF
    }


def select_fonts(
    text: str, fonts: tuple[FontSpec, ...], *, excluded: set[str] | None = None,
) -> tuple[FontSpec, ...]:
    """逐层补齐未覆盖码位，避免为公共拉丁字符下载每个文字系统的字体。"""
    remaining = required_codepoints(text)
    candidates = [font for font in fonts if font.id not in (excluded or set())]
    selected = []

    # 即便基础字符已有字形，带选择器、肤色或 ZWJ 的 emoji 仍需要完整 emoji 字体。
    emoji = next((font for font in candidates if font.id == "noto-color-emoji"), None)
    if emoji and (
        "\ufe0f" in text or "\u20e3" in text
        or any(point >= 0x1F000 and emoji.covers(point) for point in remaining)
    ):
        selected.append(emoji)
        remaining = {point for point in remaining if point < 0x2000 or not emoji.covers(point)}
        candidates.remove(emoji)

    for priority in sorted({font.priority for font in candidates}):
        layer = [font for font in candidates if font.priority == priority]
        while layer and remaining:
            best = max(layer, key=lambda font: sum(font.covers(point) for point in remaining))
            covered = {point for point in remaining if best.covers(point)}
            if not covered:
                break
            selected.append(best)
            remaining -= covered
            layer.remove(best)
    order = {font.id: index for index, font in enumerate(fonts)}
    return tuple(sorted(selected, key=lambda font: (font.priority, order[font.id])))


def _ranges(points: list[int]) -> tuple[tuple[int, int], ...]:
    result: list[tuple[int, int]] = []
    for point in sorted(points):
        if result and point == result[-1][1] + 1:
            result[-1] = (result[-1][0], point)
        else:
            result.append((point, point))
    return tuple(result)


def validate_font(path: Path, font: FontSpec) -> bool:
    """同时验证固定资产哈希及可解析的 Unicode cmap。"""
    try:
        if path.stat().st_size != font.size:
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != font.sha256:
            return False
        with TTFont(path) as parsed:
            mapping = parsed.getBestCmap() or {}
            return _ranges([point for point, glyph in mapping.items() if glyph != ".notdef"]) == font.ranges
    except Exception:
        return False


class FontManager:
    def __init__(
        self, directory: Path, fonts: tuple[FontSpec, ...] | None = None, *,
        budget: float = FONT_DOWNLOAD_BUDGET, cooldown: float = FONT_RETRY_COOLDOWN,
        proxy: str | None = None,
    ) -> None:
        self.directory = directory.resolve()
        self.fonts = load_font_manifest() if fonts is None else fonts
        self.budget = budget
        self.cooldown = cooldown
        self.proxy = proxy
        self._locks: dict[str, asyncio.Lock] = {}
        self._semaphore = asyncio.Semaphore(FONT_DOWNLOAD_CONCURRENCY)
        self._validated: dict[str, tuple[int, int]] = {}
        self._rejected: dict[str, tuple[int, int]] = {}
        self._retry_after: dict[str, float] = {}
        self._reported_missing: set[int] = set()

    def _valid_cached(self, font: FontSpec) -> bool:
        path = self.directory / font.filename
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._validated.pop(font.id, None)
            self._rejected.pop(font.id, None)
            return False
        if self._validated.get(font.id) == signature:
            return True
        if self._rejected.get(font.id) == signature:
            return False
        if validate_font(path, font):
            self._validated[font.id] = signature
            self._rejected.pop(font.id, None)
            return True
        self._validated.pop(font.id, None)
        self._rejected[font.id] = signature
        return False

    async def _ensure_one(self, font: FontSpec, client: httpx.AsyncClient) -> bool:
        lock = self._locks.setdefault(font.id, asyncio.Lock())
        async with lock:
            if await asyncio.to_thread(self._valid_cached, font):
                return True
            if time.monotonic() < self._retry_after.get(font.id, 0):
                return False
            temporary = self.directory / f".{font.filename}.{uuid.uuid4().hex}.tmp"
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                async with self._semaphore:
                    for index, url in enumerate(font.urls):
                        try:
                            count = 0
                            async with client.stream("GET", url) as response:
                                response.raise_for_status()
                                with temporary.open("wb") as target:
                                    async for chunk in response.aiter_bytes():
                                        count += len(chunk)
                                        if count > font.size:
                                            raise ValueError("Font download exceeds pinned size")
                                        target.write(chunk)
                            if not await asyncio.to_thread(validate_font, temporary, font):
                                raise ValueError("Font checksum or cmap validation failed")
                            temporary.replace(self.directory / font.filename)
                            self._retry_after.pop(font.id, None)
                            return await asyncio.to_thread(self._valid_cached, font)
                        except (OSError, httpx.HTTPError, ValueError):
                            if index == len(font.urls) - 1:
                                raise
            except asyncio.CancelledError:
                self._retry_after[font.id] = time.monotonic() + self.cooldown
                raise
            except Exception as exc:
                self._retry_after[font.id] = time.monotonic() + self.cooldown
                logger.warning(f"[FontManager] 字体不可用: {font.id}, {type(exc).__name__}")
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return False

    async def ensure(self, text: str) -> tuple[FontSpec, ...]:
        available: dict[str, FontSpec] = {}
        failed = set()

        async def cached_fallbacks():
            # 下载超时前先保留本地可用字体，冷却或离线时也能立即降级。
            cached = []
            for font in self.fonts:
                try:
                    if (self.directory / font.filename).is_file():
                        cached.append(font)
                except OSError:
                    continue
            while cached:
                selected = select_fonts(text, tuple(cached))
                checks = await asyncio.gather(*(
                    asyncio.to_thread(self._valid_cached, font) for font in selected
                ))
                invalid = set()
                for font, valid in zip(selected, checks):
                    if valid:
                        available[font.id] = font
                    else:
                        invalid.add(font.id)
                if not invalid:
                    return
                cached = [font for font in cached if font.id not in invalid]

        async def prepare():
            if all(font.id in available for font in select_fonts(text, self.fonts)):
                return
            async with httpx.AsyncClient(timeout=15, follow_redirects=True, proxy=self.proxy) as client:
                while True:
                    selected = select_fonts(text, self.fonts, excluded=failed)
                    pending = [font for font in selected if font.id not in available]
                    if not pending:
                        return
                    async def fetch(font):
                        if await self._ensure_one(font, client):
                            available[font.id] = font
                        else:
                            failed.add(font.id)
                    await asyncio.gather(*(fetch(font) for font in pending))

        try:
            await cached_fallbacks()
            await asyncio.wait_for(prepare(), timeout=self.budget)
        except asyncio.TimeoutError:
            logger.warning("[FontManager] 字体准备超时，使用已缓存字体生成卡片")
        except Exception as exc:
            logger.warning(f"[FontManager] 字体准备失败，使用系统字体: {type(exc).__name__}")
        fonts = select_fonts(text, tuple(font for font in self.fonts if font.id in available))
        missing = {point for point in required_codepoints(text)
                   if not any(font.covers(point) for font in fonts)}
        unreported = missing - self._reported_missing
        if unreported:
            preview = ", ".join(f"U+{point:04X}" for point in sorted(unreported)[:12])
            logger.warning(f"[FontManager] 补充字体未覆盖 {len(missing)} 个码位，交给系统字体: {preview}")
            # 保留有限诊断状态，避免任意输入让常驻缓存无限增长。
            if len(self._reported_missing) > 4096:
                self._reported_missing.clear()
            self._reported_missing.update(sorted(unreported)[:4096])
        return fonts

    def build_css(self, fonts: tuple[FontSpec, ...]) -> str:
        parts = []
        families = []
        for font in sorted(fonts, key=lambda entry: entry.priority):
            family = json.dumps(font.family)
            uri = (self.directory / font.filename).as_uri()
            parts.append(
                f"@font-face{{font-family:{family};src:url({json.dumps(uri)}) "
                f"format({json.dumps(font.format)});font-weight:{font.weight};"
                "font-style:normal;font-display:swap;}"
            )
            families.append(family)
        families.extend([
            '"Segoe UI"', '"Microsoft YaHei"', '"PingFang SC"', '"Noto Sans CJK SC"',
            '"Noto Color Emoji"', '"Apple Color Emoji"', '"Segoe UI Emoji"', 'sans-serif',
        ])
        parts.append(":root{--media-parser-fonts:" + ",".join(families) + ";}")
        return "\n".join(parts)


@lru_cache(maxsize=8)
def get_font_manager(directory: Path, proxy: str | None = None) -> FontManager:
    return FontManager(directory, proxy=proxy)
