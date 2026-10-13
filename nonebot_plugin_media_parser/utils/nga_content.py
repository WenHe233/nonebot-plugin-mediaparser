"""NGA BBCode 的保守解析：只解释配对且受支持的标记。"""

import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from .text import html_to_plain_text

_SOURCE_BREAK = re.compile(r"<(?:br\s*/?|/?(?:p|div)\s*)>", re.IGNORECASE)


def _text(value: str, *, code: bool = False) -> str:
    if not code:
        # 只转换明确的换行包装，普通尖括号文本留给 HTML 转义。
        value = _SOURCE_BREAK.sub("\n", value)
    escaped = html.escape(html.unescape(value), quote=True)
    return (
        escaped if code else escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    )


@dataclass
class _Node:
    name: str
    argument: str | None = None
    children: list["_Node | str"] = field(default_factory=list)
    start: int = 0
    raw: str = ""
    closed: bool = False
    opening: str = ""
    closing: str = ""
    broken: bool = False


@dataclass(frozen=True)
class RenderedContent:
    html: str
    image_urls: tuple[str, ...]


_TOKEN = re.compile(r"\[(?:/?[a-z]+(?:=[^\[\]\r\n]*)?|\*|s:[^\[\]\r\n]{1,100})\]", re.IGNORECASE)
_PAIR = re.compile(r"\[(/?)([a-z]+)(?:=([^\[\]\r\n]*))?\]", re.IGNORECASE)
_SIMPLE = frozenset({"b", "i", "u", "s", "code", "img", "list", "table", "tr", "td"})
_WITH_ARGUMENT = frozenset({"color", "size", "collapse", "align", "tid", "pid"})
_PAIRED = _SIMPLE | _WITH_ARGUMENT | {"quote", "url"}
_MAX_DEPTH = 128
_RAW_CLOSE = {name: re.compile(rf"\[/{name}\]", re.IGNORECASE) for name in ("code", "img")}


def _valid_opening(name: str, argument: str | None) -> bool:
    if name in _SIMPLE:
        return argument is None
    if name in {"quote", "url"}:
        return argument is None or bool(argument)
    if name not in _WITH_ARGUMENT or not argument:
        return False
    value = html.unescape(argument).strip()
    if name == "align":
        return value.lower() in {"left", "right", "center", "justify", "start", "end"}
    if name == "size":
        return bool(re.fullmatch(r"[0-9]{1,3}%?", value)) and 50 <= int(value.rstrip("%")) <= 200
    if name == "color":
        if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?|[a-zA-Z]+", value):
            return True
        rgb = re.fullmatch(r"rgb\(([0-9]{1,3}),\s*([0-9]{1,3}),\s*([0-9]{1,3})\)", value)
        return bool(rgb and all(int(part) <= 255 for part in rgb.groups()))
    if name == "tid":
        return bool(re.fullmatch(r"[0-9]+", value))
    return True


def _parse(source: str) -> _Node:
    root = _Node("root", closed=True)
    stack = [root]
    position = 0
    while match := _TOKEN.search(source, position):
        stack[-1].children.append(source[position : match.start()])
        token = match.group()
        position = match.end()
        if token == "[*]" or token.lower().startswith("[s:"):
            stack[-1].children.append(
                _Node("item" if token == "[*]" else "smiley", raw=token, closed=True)
            )
            continue
        pair = _PAIR.fullmatch(token)
        if pair is None:
            stack[-1].children.append(token)
            continue
        closing, name, argument = pair.groups()
        name = name.lower()
        if name not in _PAIRED:
            stack[-1].children.append(token)
        elif closing:
            if argument is None and len(stack) > 1 and stack[-1].name == name:
                node = stack.pop()
                node.raw = source[node.start : position]
                node.closed = True
                node.closing = token
            else:
                for index, node in enumerate(stack[1:], start=1):
                    if node.name == name:
                        for invalid in stack[index:]:
                            invalid.broken = True
                        break
                stack[-1].children.append(token)
        elif not _valid_opening(name, argument) or len(stack) >= _MAX_DEPTH:
            stack[-1].children.append(token)
        elif name in {"code", "img"}:
            end = _RAW_CLOSE[name].search(source, position)
            if end is None:
                stack[-1].children.append(
                    _Node("literal", raw=source[match.start() :], closed=True)
                )
                position = len(source)
                break
            content_end = end.start()
            closing_end = end.end()
            stack[-1].children.append(
                _Node(
                    name,
                    children=[source[position:content_end]],
                    raw=source[match.start() : closing_end],
                    closed=True,
                )
            )
            position = closing_end
        else:
            node = _Node(name, argument=argument, start=match.start(), opening=token)
            stack[-1].children.append(node)
            stack.append(node)
    stack[-1].children.append(source[position:])
    return root


def render_nga_content(
    source: str,
    *,
    image_url: Callable[[str], str],
    safe_url: Callable[[str], str],
    smiley_url: Callable[[str], str | None],
) -> RenderedContent:
    """图片提取与 HTML 渲染共用解析树，不读取代码块或损坏标记中的资源。"""
    image_urls: list[str] = []

    def image_tag(url: str, class_name: str, fallback: str) -> str:
        escaped_url = safe_url(url)
        if escaped_url == "#":
            return _text(fallback)
        image_urls.append(url)
        return f'<img class="{class_name}" src="{escaped_url}">'

    def render(node: _Node | str) -> str:
        if isinstance(node, str):
            return _text(node)
        if not node.closed or node.broken:
            content = "".join(render(child) for child in node.children)
            return _text(node.opening) + content + _text(node.closing)
        if node.name == "literal":
            return _text(node.raw, code=True).replace("\n", "<br>")
        if node.name == "code":
            return f'<pre class="nga-code">{_text(str(node.children[0]), code=True)}</pre>'
        if node.name == "img":
            value = html.unescape(str(node.children[0])).strip()
            return image_tag(image_url(value), "nga-inline-img", node.raw)
        if node.name == "smiley":
            url = smiley_url(html.unescape(node.raw[3:-1]))
            return image_tag(url, "nga-smiley", node.raw) if url else _text(node.raw)
        if node.name == "item":
            return "[*]"
        if node.name == "list":
            items: list[list[_Node | str]] = [[]]
            for child in node.children:
                if isinstance(child, _Node) and child.name == "item":
                    items.append([])
                else:
                    items[-1].append(child)
            values = ["".join(render(child) for child in item).strip() for item in items]
            return (
                '<ul class="nga-list">'
                + "".join(f"<li>{value}</li>" for value in values if value)
                + "</ul>"
            )
        content = "".join(render(child) for child in node.children)
        argument = html.unescape(node.argument or "").strip()
        if node.name in {"root", "tid", "pid"}:
            return content
        tag = {"b": "strong", "i": "em", "u": "u", "s": "s", "tr": "tr", "td": "td"}.get(node.name)
        if tag:
            return f"<{tag}>{content}</{tag}>"
        if node.name == "quote":
            return f'<blockquote class="nga-quote">{content}</blockquote>'
        if node.name == "color":
            return f'<span style="color:{html.escape(argument, quote=True)}">{content}</span>'
        if node.name == "size":
            return f'<span style="font-size:{int(argument.rstrip("%"))}%">{content}</span>'
        if node.name == "align":
            return f'<div style="text-align:{argument.lower()}">{content}</div>'
        if node.name == "url":
            if node.argument is None:
                argument = html_to_plain_text(content)
            return f'<a class="nga-link" href="{safe_url(argument)}">{content}</a>'
        if node.name == "collapse":
            title = html.escape(argument, quote=True)
            return f'<div class="nga-collapse"><div class="nga-collapse-title">{title}</div><div class="nga-collapse-body">{content}</div></div>'
        if node.name == "table":
            return f'<table class="nga-table">{content}</table>'
        return _text(node.raw)

    return RenderedContent(render(_parse(source)).strip(), tuple(dict.fromkeys(image_urls)))
