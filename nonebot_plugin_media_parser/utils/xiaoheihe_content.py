"""小黑盒主贴富文本安全解析器：支持 JSON 块数组、内嵌 HTML、纯文本、cube 表情与原图还原。"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlparse

_CUBE_EMOJI: dict[str, str] = {
    "cube_哭泣": "😢",
    "cube_捂脸哭": "😭",
    "cube_笑哭": "😂",
    "cube_喜欢": "😍",
    "cube_生气": "😡",
    "cube_无语": "😓",
    "cube_疑问": "❓",
    "cube_震惊": "😱",
    "cube_害怕": "😰",
    "cube_尴尬": "😅",
    "cube_流汗": "😅",
    "cube_翻白眼": "🙄",
    "cube_亲亲": "😘",
    "cube_爱心": "❤️",
    "cube_心碎": "💔",
    "cube_赞": "👍",
    "cube_弱": "👎",
    "cube_OK": "👌",
    "cube_抱拳": "🙏",
    "cube_握手": "🤝",
    "cube_庆祝": "🎉",
    "cube_烟花": "🎆",
    "cube_下雨": "🌧️",
    "cube_太阳": "☀️",
    "cube_月亮": "🌙",
    "cube_星星": "⭐",
    "cube_骷髅": "💀",
    "cube_嘴唇": "👄",
    "cube_老虎": "🐯",
    "cube_猫": "🐱",
    "cube_狗": "🐶",
    "cube_火箭": "🚀",
    "cube_爆米花": "🍿",
    "cube_啤酒": "🍺",
    "cube_蛋糕": "🎂",
}

_CUBE_PATTERN = re.compile(r"\[(cube_[^\[\]\r\n]{1,32})\]")
_THUMB_PATH_RE = re.compile(r"^(.*/)([0-9a-fA-F]{16,})/thumb\.([A-Za-z0-9]+)$")
_HTML_HINT_RE = re.compile(
    r"<(?:p|br|div|img|h[1-6]|blockquote|ul|ol|li|strong|em|a)\b", re.IGNORECASE
)
_CDN_SUFFIXES = ("max-c.com", "xiaoheihe.cn")

_DROP_CONTENT_TAGS = frozenset({"script", "style", "iframe", "object", "svg", "form"})
_DROP_VOID_TAGS = frozenset({"embed", "param", "track", "area", "base", "col", "link", "meta"})
_ALLOWED_INLINE_TAGS = frozenset({"strong", "b", "em", "i", "u", "s", "del", "code"})
_ALLOWED_BLOCK_TAGS = frozenset({"p", "blockquote", "h1", "h2", "h3", "h4", "ul", "ol", "li", "pre"})


@dataclass(frozen=True)
class RenderedXiaoheiheContent:
    """小黑盒正文渲染结果。"""

    html: str
    image_urls: tuple[str, ...]
    video_urls: tuple[str, ...]
    plain_summary: str


def replace_cube_emojis(text: str) -> str:
    """将小黑盒 [cube_xxx] 表情映射为 Unicode Emoji，未知表情保留原文。"""
    if not text:
        return ""
    return _CUBE_PATTERN.sub(lambda m: _CUBE_EMOJI.get(m.group(1), m.group(0)), text)


def _is_heybox_cdn(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _CDN_SUFFIXES)


def to_original_image_url(raw_url: str, *, unescape: bool = True) -> str:
    """将小黑盒 CDN 缩略图地址还原为原图 HTTPS 地址。"""
    if not isinstance(raw_url, str):
        return ""
    value = (html.unescape(raw_url) if unescape else raw_url).strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = f"https:{value}"
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""

    if _is_heybox_cdn(parsed.hostname):
        base = parsed._replace(scheme="https", query="", fragment="").geturl()
        match = _THUMB_PATH_RE.match(base)
        if match:
            return f"{match.group(1)}{match.group(2)}.{match.group(3)}"
        return base

    return parsed._replace(fragment="").geturl()


def _safe_href(raw_url: str) -> str | None:
    value = raw_url.strip()
    if not value or re.search(r"[\x00-\x20\x7f\"'<>\\]", value):
        return None
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 80, 443)
    ):
        return None
    return html.escape(value, quote=True)


def _render_image_tag(url: str, image_data_uris: dict[str, str | None] | None) -> str:
    if image_data_uris is not None:
        data_uri = image_data_uris.get(url)
        if data_uri:
            return f'<img class="xhh-inline-img" src="{html.escape(data_uri, quote=True)}" alt="">'
        return '<span class="xhh-image-placeholder">图片加载失败</span>'
    return f'<img class="xhh-inline-img" src="{html.escape(url, quote=True)}" alt="">'


class _SafeHtmlSanitizer(HTMLParser):
    """严格白名单清洗小黑盒内嵌 HTML 片段，提取内联图片并防 XSS。"""

    def __init__(
        self,
        *,
        image_data_uris: dict[str, str | None] | None,
        collected_images: list[str],
        seen_images: set[str],
        plain_parts: list[str],
        max_inline_images: int,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.image_data_uris = image_data_uris
        self.collected_images = collected_images
        self.seen_images = seen_images
        self.plain_parts = plain_parts
        self.max_inline_images = max_inline_images
        self.parts: list[str] = []
        self._stack: list[str] = []
        self._drop_stack: list[str] = []
        self._in_code = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_open(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_open(tag, attrs, self_closing=True)

    def _handle_open(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> None:
        lower = tag.lower()
        if lower in _DROP_VOID_TAGS:
            return
        if self._drop_stack:
            if not self_closing and lower in _DROP_CONTENT_TAGS:
                self._drop_stack.append(lower)
            return
        if lower in _DROP_CONTENT_TAGS:
            if not self_closing:
                self._drop_stack.append(lower)
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if lower == "img":
            raw_src = (
                attr_map.get("data-original")
                or attr_map.get("data-src")
                or attr_map.get("src")
                or ""
            )
            img_url = to_original_image_url(raw_src, unescape=False)
            if img_url:
                if img_url not in self.seen_images:
                    self.seen_images.add(img_url)
                    self.collected_images.append(img_url)
                if len(self.collected_images) <= self.max_inline_images or (
                    self.image_data_uris is not None and self.image_data_uris.get(img_url)
                ):
                    self.parts.append(_render_image_tag(img_url, self.image_data_uris))
            return

        if lower == "br":
            self.parts.append("<br>")
            self.plain_parts.append("\n")
            return

        if lower == "hr":
            self.parts.append("<hr>")
            return

        if lower == "a":
            href = _safe_href(attr_map.get("href", ""))
            if href:
                if self_closing:
                    self.parts.append(f'<a class="xhh-link" href="{href}"></a>')
                else:
                    self.parts.append(f'<a class="xhh-link" href="{href}">')
                    self._stack.append("a")
            return

        if lower in _ALLOWED_INLINE_TAGS:
            mapped = "strong" if lower == "b" else ("em" if lower == "i" else lower)
            if self_closing:
                self.parts.append(f"<{mapped}></{mapped}>")
            else:
                if mapped == "code":
                    self._in_code += 1
                self.parts.append(f"<{mapped}>")
                self._stack.append(mapped)
            return

        if lower in _ALLOWED_BLOCK_TAGS:
            mapped = "h3" if lower in {"h1", "h2"} else lower
            cls_attr = {
                "blockquote": ' class="xhh-quote"',
                "pre": ' class="xhh-code"',
                "ul": ' class="xhh-list"',
                "ol": ' class="xhh-list"',
            }.get(mapped, "")
            if self_closing:
                self.parts.append(f"<{mapped}{cls_attr}></{mapped}>")
            else:
                if mapped == "pre":
                    self._in_code += 1
                self.parts.append(f"<{mapped}{cls_attr}>")
                self._stack.append(mapped)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._drop_stack:
            if lower in self._drop_stack:
                while self._drop_stack:
                    popped = self._drop_stack.pop()
                    if popped == lower:
                        break
            return

        mapped = {
            "b": "strong",
            "i": "em",
            "h1": "h3",
            "h2": "h3",
        }.get(lower, lower)

        if mapped not in self._stack:
            return
        while self._stack:
            top = self._stack.pop()
            if top in {"code", "pre"} and self._in_code > 0:
                self._in_code -= 1
            self.parts.append(f"</{top}>")
            if top in _ALLOWED_BLOCK_TAGS or top == "h3":
                self.plain_parts.append("\n")
            if top == mapped:
                break

    def handle_data(self, data: str) -> None:
        if self._drop_stack or not data:
            return
        text = data if self._in_code > 0 else replace_cube_emojis(data)
        self.parts.append(html.escape(text, quote=True))
        if text.strip():
            self.plain_parts.append(text)

    def finish(self) -> str:
        while self._stack:
            top = self._stack.pop()
            self.parts.append(f"</{top}>")
        return "".join(self.parts)


def _decode_blocks(raw_text: object) -> tuple[list[dict], str | None]:
    """将小黑盒 text 字段解析为结构化块列表，非结构化内容保留为纯字符串兜底。"""
    if raw_text is None:
        return [], None
    if isinstance(raw_text, list):
        dict_items = [b for b in raw_text if isinstance(b, dict)]
        return dict_items, None
    if isinstance(raw_text, dict):
        nested = raw_text.get("blocks") or raw_text.get("content")
        if isinstance(nested, list):
            return [b for b in nested if isinstance(b, dict)], None
        return [raw_text], None
    if isinstance(raw_text, str):
        stripped = raw_text.strip()
        if not stripped:
            return [], None
        if stripped.startswith(("[", "{")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return [], stripped
            if isinstance(parsed, list):
                dict_items = [b for b in parsed if isinstance(b, dict)]
                if dict_items or not parsed:
                    return dict_items, None
                return [], stripped
            if isinstance(parsed, dict):
                nested = parsed.get("blocks") or parsed.get("content")
                if isinstance(nested, list):
                    return [b for b in nested if isinstance(b, dict)], None
                return [parsed], None
        return [], stripped
    return [], str(raw_text)


def _render_plain_text_block(text: str, plain_parts: list[str]) -> str:
    cleaned = replace_cube_emojis(text.strip())
    if not cleaned:
        return ""
    plain_parts.append(cleaned)
    paragraphs: list[str] = []
    for line in cleaned.splitlines():
        line_stripped = line.strip()
        if line_stripped:
            paragraphs.append(f"<p>{html.escape(line_stripped, quote=True)}</p>")
    return "".join(paragraphs)


def render_xiaoheihe_content(
    raw_text: object,
    *,
    image_data_uris: dict[str, str | None] | None = None,
    extra_imgs: list[str] | None = None,
    extra_video_urls: list[str] | None = None,
    max_inline_images: int = 25,
) -> RenderedXiaoheiheContent:
    """渲染小黑盒主贴正文为安全 HTML，并提取有序原图与视频列表。"""
    blocks, fallback_text = _decode_blocks(raw_text)
    html_parts: list[str] = []
    collected_images: list[str] = []
    seen_images: set[str] = set()
    collected_videos: list[str] = []
    seen_videos: set[str] = set()
    plain_parts: list[str] = []

    def add_image_block(raw_url: object) -> None:
        if not isinstance(raw_url, str) or not raw_url.strip():
            return
        img_url = to_original_image_url(raw_url)
        if not img_url or img_url in seen_images:
            return
        seen_images.add(img_url)
        collected_images.append(img_url)
        if len(collected_images) <= max_inline_images:
            html_parts.append(_render_image_tag(img_url, image_data_uris))

    def add_video(raw_url: object) -> None:
        if not isinstance(raw_url, str) or not raw_url.strip():
            return
        url = raw_url.strip()
        if url.startswith("//"):
            url = f"https:{url}"
        try:
            parsed = urlparse(url)
        except ValueError:
            return
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return
        if parsed.username is not None or parsed.password is not None:
            return
        if parsed.scheme == "http" and _is_heybox_cdn(parsed.hostname):
            url = parsed._replace(scheme="https").geturl()
        if url not in seen_videos:
            seen_videos.add(url)
            collected_videos.append(url)

    if fallback_text is not None:
        if _HTML_HINT_RE.search(fallback_text):
            sanitizer = _SafeHtmlSanitizer(
                image_data_uris=image_data_uris,
                collected_images=collected_images,
                seen_images=seen_images,
                plain_parts=plain_parts,
                max_inline_images=max_inline_images,
            )
            sanitizer.feed(fallback_text)
            sanitizer.close()
            rendered = sanitizer.finish()
            if rendered:
                html_parts.append(rendered)
        else:
            rendered = _render_plain_text_block(fallback_text, plain_parts)
            if rendered:
                html_parts.append(rendered)

    for block in blocks:
        block_type = str(block.get("type") or "").strip().lower()
        if not block_type and ("text" in block or "content" in block):
            block_type = "text"

        if block_type in {"text", "p", "paragraph", "html", "rich_text"}:
            raw = block.get("text")
            if raw is None:
                raw = block.get("content")
            if raw is None:
                raw = block.get("data")
            if not isinstance(raw, str) or not raw.strip():
                continue

            if block_type == "html" or _HTML_HINT_RE.search(raw):
                sanitizer = _SafeHtmlSanitizer(
                    image_data_uris=image_data_uris,
                    collected_images=collected_images,
                    seen_images=seen_images,
                    plain_parts=plain_parts,
                    max_inline_images=max_inline_images,
                )
                sanitizer.feed(raw)
                sanitizer.close()
                rendered = sanitizer.finish()
                if rendered:
                    html_parts.append(rendered)
            else:
                rendered = _render_plain_text_block(raw, plain_parts)
                if rendered:
                    html_parts.append(rendered)

        elif block_type in {"h1", "h2", "h3", "h4", "title", "heading"}:
            raw = str(block.get("text") or block.get("content") or "").strip()
            if raw:
                cleaned = replace_cube_emojis(raw)
                plain_parts.append(cleaned)
                html_parts.append(f"<h3>{html.escape(cleaned, quote=True)}</h3>")

        elif block_type in {"quote", "blockquote"}:
            raw = str(block.get("text") or block.get("content") or "").strip()
            if raw:
                cleaned = replace_cube_emojis(raw)
                plain_parts.append(cleaned)
                html_parts.append(
                    f'<blockquote class="xhh-quote">{html.escape(cleaned, quote=True)}</blockquote>'
                )

        elif block_type in {"img", "image", "picture"}:
            raw_url = block.get("url") or block.get("src") or block.get("data") or ""
            add_image_block(raw_url)

        elif block_type == "video":
            video_src = block.get("url") or block.get("video_url") or block.get("src")
            add_video(video_src)
            poster = block.get("thumb") or block.get("cover") or block.get("poster")
            if isinstance(poster, str) and poster.strip():
                add_image_block(poster)

    for raw_url in extra_imgs or []:
        add_image_block(raw_url)

    for raw_vid in extra_video_urls or []:
        add_video(raw_vid)

    if len(collected_images) > max_inline_images:
        skipped = len(collected_images) - max_inline_images
        html_parts.append(f'<p class="xhh-image-placeholder">另有 {skipped} 张图片未内嵌展示</p>')

    summary = "\n".join(part.strip() for part in plain_parts if part and part.strip())
    return RenderedXiaoheiheContent(
        html="".join(html_parts),
        image_urls=tuple(collected_images),
        video_urls=tuple(collected_videos),
        plain_summary=summary,
    )
