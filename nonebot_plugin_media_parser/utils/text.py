"""从已经生成的 HTML 提取可读文本，不重新解释实体解码后的标记。"""

from html.parser import HTMLParser


class _PlainTextParser(HTMLParser):
    _BLOCKS = frozenset({"div", "p", "blockquote", "pre", "ul", "ol", "li", "table", "tr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden_depth = 0

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden_depth += 1
        if self.hidden_depth:
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag in self._BLOCKS:
            self._newline()
            if tag == "li":
                self.parts.append("• ")
        elif tag in {"td", "th"} and self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.hidden_depth:
            self.hidden_depth -= 1
            return
        if not self.hidden_depth and tag in self._BLOCKS:
            self._newline()

    def handle_data(self, data: str) -> None:
        if not self.hidden_depth:
            self.parts.append(data)


def html_to_plain_text(content: str) -> str:
    """保留段落、列表和代码换行，忽略图片 URL、属性及内联图片数据。"""
    parser = _PlainTextParser()
    parser.feed(content)
    parser.close()
    return "".join(parser.parts).strip()
