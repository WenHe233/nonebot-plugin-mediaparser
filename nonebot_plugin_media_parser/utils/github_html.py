"""GitHub 仓库页面提取与 README HTML 严格白名单清洗器。"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

_DROP_CONTENT_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "form",
        "button",
        "textarea",
        "select",
        "svg",
        "noscript",
        "template",
        "canvas",
        "audio",
        "video",
    }
)

# HTML5 空标签（无闭合标签），绝不能压入 _drop_stack，否则会吞噬后续正文
_DROP_VOID_TAGS = frozenset({"embed", "param", "track", "area", "base", "col", "keygen", "link", "meta", "wbr"})

_VOID_TAGS = frozenset({"br", "hr", "img", "input"})

_ALLOWED_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "div",
        "section",
        "blockquote",
        "pre",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "hr",
        "br",
        "details",
        "summary",
        "figure",
        "figcaption",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "span",
        "strong",
        "b",
        "em",
        "i",
        "del",
        "s",
        "ins",
        "u",
        "sub",
        "sup",
        "code",
        "kbd",
        "mark",
        "abbr",
        "q",
        "a",
        "img",
        "input",
    }
)

_SAFE_CLASS_RE = re.compile(
    r"^(?:markdown-alert(?:-(?:note|tip|important|warning|caution|title))?"
    r"|markdown-heading"
    r"|highlight(?:-[a-z0-9-]+)?"
    r"|pl-[a-z0-9-]+"
    r"|task-list-item"
    r"|contains-task-list"
    r"|footnotes"
    r"|sr-only"
    r"|notranslate)$",
    re.IGNORECASE,
)

_SAFE_ALIGN = frozenset({"left", "center", "right"})
_SAFE_DIMENSION_RE = re.compile(r"^\d{1,4}(?:px|%)?$")
_BLOB_PATH_RE = re.compile(r"^/([^/]+)/([^/]+)/blob/(.+)$")
_DARK_MEDIA_RE = re.compile(r"\(\s*prefers-color-scheme\s*:\s*dark\s*\)", re.IGNORECASE)
_NOT_DARK_MEDIA_RE = re.compile(r"\bnot\s+\(\s*prefers-color-scheme\s*:\s*dark\s*\)", re.IGNORECASE)
_README_BLOB_RE = re.compile(
    r"/(?:blob|raw)/([^\"'\s?#<>]+)/README(?:\.[A-Za-z0-9]+)?(?=$|[\"'?#\s])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RepoPageData:
    """从 GitHub 仓库 HTML 页面提取的元数据与原始 README HTML。"""

    og_image_url: str | None
    og_description: str | None
    page_title: str | None
    default_branch: str | None
    readme_raw_base: str | None
    readme_html: str | None
    is_plain_readme: bool = False


@dataclass(frozen=True)
class SanitizedReadme:
    """清洗后的安全 README HTML 与提取出的图片/纯文本信息。"""

    html: str
    image_urls: tuple[str, ...]
    plain_text: str


def _build_line_offsets(text: str) -> list[int]:
    """严格仅按 '\\n' 计算行偏移，与 Python HTMLParser.updatepos() 完全一致。"""
    offsets = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx == -1:
            break
        pos = idx + 1
        offsets.append(pos)
    return offsets


class _RepoPageExtractor(HTMLParser):
    """提取 GitHub 仓库页面的 OpenGraph 元数据与 README 容器切片。"""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self._source = source
        self._offsets = _build_line_offsets(source)
        self.og_image_url: str | None = None
        self.og_description: str | None = None
        self.meta_description: str | None = None
        self.page_title: str | None = None
        self._in_title = False
        self._title_parts: list[str] = []

        self._article_depth = 0
        self._article_inner_start: int | None = None
        self.article_html: str | None = None

        self._plain_depth = 0
        self._plain_inner_start: int | None = None
        self.plain_html: str | None = None

    def _abs_offset(self) -> int:
        lineno, col = self.getpos()
        if 1 <= lineno <= len(self._offsets):
            return self._offsets[lineno - 1] + col
        return len(self._source)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if lower == "meta":
            prop = attr_map.get("property", "").strip().lower()
            name = attr_map.get("name", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if prop == "og:image" and content and not self.og_image_url:
                self.og_image_url = content
            elif prop == "og:description" and content and not self.og_description:
                self.og_description = content
            elif name == "description" and content and not self.meta_description:
                self.meta_description = content
            return

        if lower == "title" and self.page_title is None:
            self._in_title = True
            return

        if lower == "article":
            if self._article_depth > 0:
                self._article_depth += 1
            elif self.article_html is None:
                classes = set(attr_map.get("class", "").split())
                if "markdown-body" in classes:
                    self._article_depth = 1
                    start_tag_text = self.get_starttag_text() or ""
                    self._article_inner_start = self._abs_offset() + len(start_tag_text)
            return

        if lower == "div":
            if self._plain_depth > 0:
                self._plain_depth += 1
            elif self.plain_html is None:
                classes = set(attr_map.get("class", "").split())
                if "plain" in classes:
                    self._plain_depth = 1
                    start_tag_text = self.get_starttag_text() or ""
                    self._plain_inner_start = self._abs_offset() + len(start_tag_text)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "title" and self._in_title:
            self._in_title = False
            self.page_title = "".join(self._title_parts).strip() or None
            return

        if lower == "article" and self._article_depth > 0:
            self._article_depth -= 1
            if self._article_depth == 0 and self._article_inner_start is not None:
                end_pos = self._abs_offset()
                self.article_html = self._source[self._article_inner_start : end_pos]
                self._article_inner_start = None
            return

        if lower == "div" and self._plain_depth > 0:
            self._plain_depth -= 1
            if self._plain_depth == 0 and self._plain_inner_start is not None:
                end_pos = self._abs_offset()
                snippet = self._source[self._plain_inner_start : end_pos]
                if "<pre" in snippet.lower():
                    self.plain_html = snippet
                self._plain_inner_start = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)


def extract_repo_page_data(
    html_text: str,
    owner: str,
    repo: str,
    branch: str | None = None,
) -> RepoPageData:
    """解析 GitHub 仓库 HTML 页面，提取 og:image、仓库简介、README 基址与 HTML。"""
    extractor = _RepoPageExtractor(html_text)
    extractor.feed(html_text)
    extractor.close()

    detected_branch = branch
    readme_raw_base: str | None = None

    prefix = f"/{re.escape(owner)}/{re.escape(repo)}"
    match = re.search(prefix + _README_BLOB_RE.pattern, html_text, re.IGNORECASE)
    if match:
        ref_and_dir = match.group(1).strip("/")
        if ref_and_dir and ".." not in ref_and_dir.split("/"):
            readme_raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref_and_dir}/"
            if not detected_branch:
                detected_branch = ref_and_dir

    if extractor.article_html and extractor.article_html.strip():
        readme_html = extractor.article_html
        is_plain = False
    elif extractor.plain_html and extractor.plain_html.strip():
        readme_html = extractor.plain_html
        is_plain = True
    else:
        readme_html = None
        is_plain = False

    return RepoPageData(
        og_image_url=extractor.og_image_url,
        og_description=extractor.og_description or extractor.meta_description,
        page_title=extractor.page_title,
        default_branch=detected_branch,
        readme_raw_base=readme_raw_base,
        readme_html=readme_html,
        is_plain_readme=is_plain,
    )


def resolve_github_image_url(
    raw_src: str,
    owner: str,
    repo: str,
    branch: str | None = None,
    *,
    raw_base: str | None = None,
    unescape: bool = True,
) -> str | None:
    """将 README 中的图片地址（相对路径 / /blob/ / 绝对地址）规范为 HTTPS URL。"""
    if not isinstance(raw_src, str):
        return None
    value = (html.unescape(raw_src) if unescape else raw_src).strip()
    if not value or value.startswith("data:") or value.startswith("#"):
        return None

    ref = (branch or "HEAD").strip("/") or "HEAD"
    base = raw_base or f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/"
    if value.startswith("//"):
        resolved = f"https:{value}"
    elif value.lower().startswith(("http://", "https://")):
        resolved = value
    elif value.startswith("/"):
        resolved = urljoin("https://github.com/", value)
    else:
        resolved = urljoin(base, value)

    try:
        parsed = urlparse(resolved)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    host = parsed.hostname.lower()
    # 兼容 github.com/{o}/{r}/blob/{ref}/path（无论是否携带 ?raw=true 或 #gh-dark-mode-only）
    if host in {"github.com", "www.github.com"}:
        blob_match = _BLOB_PATH_RE.match(parsed.path)
        if blob_match:
            b_owner, b_repo, b_rest = blob_match.groups()
            return f"https://raw.githubusercontent.com/{b_owner}/{b_repo}/{b_rest}"

    if parsed.scheme == "http" and (
        host in {"github.com", "www.github.com"} or host.endswith(".githubusercontent.com")
    ):
        parsed = parsed._replace(scheme="https")
    return parsed._replace(fragment="").geturl()


def _is_light_mode_only_url(raw_src: str) -> bool:
    try:
        frag = (urlparse(raw_src.strip()).fragment or "").lower()
    except ValueError:
        return False
    return frag == "gh-light-mode-only"


def _safe_href(raw_href: str, owner: str, repo: str, branch: str | None) -> str | None:
    value = raw_href.strip()
    if not value or re.search(r"[\x00-\x20\x7f\"'<>\\]", value):
        return None
    if value.startswith("#"):
        return html.escape(value, quote=True)
    if value.startswith("/"):
        value = urljoin("https://github.com/", value)
    elif not value.lower().startswith(("http://", "https://")):
        value = urljoin(f"https://github.com/{owner}/{repo}/blob/{branch or 'HEAD'}/", value)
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


def _first_srcset_url(srcset: str) -> str | None:
    if not srcset:
        return None
    first = srcset.split(",", 1)[0].strip()
    if not first:
        return None
    return first.split()[0].strip() or None


def _filter_classes(raw_class: str) -> str:
    kept = [cls for cls in raw_class.split() if _SAFE_CLASS_RE.match(cls)]
    return " ".join(kept)


class _GitHubReadmeSanitizer(HTMLParser):
    """严格白名单清洗 GitHub README HTML，支持深色 <picture> 与预取 data URI 回填。"""

    def __init__(
        self,
        *,
        owner: str,
        repo: str,
        branch: str | None,
        raw_base: str | None,
        image_data_uris: dict[str, str | None] | None,
        max_images: int,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.owner = owner
        self.repo = repo
        self.branch = branch
        self.raw_base = raw_base
        self.image_data_uris = image_data_uris
        self.max_images = max_images

        self.parts: list[str] = []
        self.plain_parts: list[str] = []
        self.image_urls: list[str] = []
        self._seen_images: set[str] = set()
        self._stack: list[str] = []
        self._drop_stack: list[str] = []
        self._skip_anchor_depth = 0
        self._picture_depth = 0
        self._picture_dark_src: str | None = None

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
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}

        if lower in _DROP_VOID_TAGS:
            return

        if self._drop_stack:
            if not self_closing and lower in _DROP_CONTENT_TAGS:
                self._drop_stack.append(lower)
            return

        if self._skip_anchor_depth > 0:
            if not self_closing and lower == "a":
                self._skip_anchor_depth += 1
            return

        if lower in _DROP_CONTENT_TAGS:
            if not self_closing:
                self._drop_stack.append(lower)
            return

        # 剥离 GitHub 标题旁的悬浮锚点 <a class="anchor">
        if lower == "a" and "anchor" in set(attr_map.get("class", "").split()):
            if not self_closing:
                self._skip_anchor_depth = 1
            return

        # 深色模式下优先提取 <picture><source media="(prefers-color-scheme: dark)">
        if lower == "picture":
            if not self_closing:
                self._picture_depth += 1
                self._picture_dark_src = None
            return

        if lower == "source":
            if self._picture_depth > 0 and self._picture_dark_src is None:
                src_type = attr_map.get("type", "").strip().lower()
                if src_type == "image/avif":
                    return
                media = attr_map.get("media", "")
                if _DARK_MEDIA_RE.search(media) and not _NOT_DARK_MEDIA_RE.search(media):
                    candidate = _first_srcset_url(attr_map.get("srcset", ""))
                    if candidate:
                        self._picture_dark_src = candidate
            return

        if lower not in _ALLOWED_TAGS:
            return

        if lower == "input":
            if attr_map.get("type", "").lower() != "checkbox":
                return
            checked = " checked" if "checked" in attr_map else ""
            self.parts.append(f'<input type="checkbox" disabled{checked}>')
            return

        if lower == "img":
            fallback_src = attr_map.get("src", "")
            dark_src = self._picture_dark_src
            # 消费后立即清空，防止未闭合 <picture> 或多张 <img> 被误覆盖
            self._picture_dark_src = None

            if not dark_src and _is_light_mode_only_url(fallback_src):
                return

            resolved = None
            if dark_src:
                resolved = resolve_github_image_url(
                    dark_src,
                    self.owner,
                    self.repo,
                    self.branch,
                    raw_base=self.raw_base,
                    unescape=False,
                )
            if not resolved:
                resolved = resolve_github_image_url(
                    fallback_src,
                    self.owner,
                    self.repo,
                    self.branch,
                    raw_base=self.raw_base,
                    unescape=False,
                )
            alt_text = attr_map.get("alt", "").strip()
            if not resolved:
                return
            if resolved not in self._seen_images and len(self.image_urls) < self.max_images:
                self._seen_images.add(resolved)
                self.image_urls.append(resolved)

            if self.image_data_uris is not None:
                data_uri = self.image_data_uris.get(resolved)
                if not data_uri:
                    if alt_text:
                        self.parts.append(
                            f'<span class="gh-img-alt">{html.escape(alt_text, quote=True)}</span>'
                        )
                    return
                src_out = data_uri
            else:
                src_out = resolved

            out_attrs = [f'src="{html.escape(src_out, quote=True)}"']
            if alt_text:
                out_attrs.append(f'alt="{html.escape(alt_text, quote=True)}"')
            for dim in ("width", "height"):
                val = attr_map.get(dim, "").strip()
                if _SAFE_DIMENSION_RE.match(val):
                    out_attrs.append(f'{dim}="{html.escape(val, quote=True)}"')
            align = attr_map.get("align", "").strip().lower()
            if align in _SAFE_ALIGN:
                out_attrs.append(f'align="{align}"')
            self.parts.append(f"<img {' '.join(out_attrs)}>")
            return

        out_attrs: list[str] = []
        safe_cls = _filter_classes(attr_map.get("class", ""))
        if safe_cls:
            out_attrs.append(f'class="{html.escape(safe_cls, quote=True)}"')

        if lower == "a":
            href = _safe_href(attr_map.get("href", ""), self.owner, self.repo, self.branch)
            if href:
                out_attrs.append(f'href="{href}"')
        elif lower in {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "th", "td", "table"}:
            align = attr_map.get("align", "").strip().lower()
            if align in _SAFE_ALIGN:
                out_attrs.append(f'align="{align}"')

        if lower in {"th", "td"}:
            for span_attr in ("colspan", "rowspan"):
                val = attr_map.get(span_attr, "").strip()
                if val.isascii() and val.isdigit() and 1 <= int(val) <= 20:
                    out_attrs.append(f'{span_attr}="{val}"')

        if lower == "details" and "open" in attr_map:
            out_attrs.append("open")

        attr_str = f" {' '.join(out_attrs)}" if out_attrs else ""
        if lower in _VOID_TAGS:
            self.parts.append(f"<{lower}{attr_str}>")
        elif self_closing:
            # HTML5 中非空元素不会自闭合，显式输出闭合标签避免 <details/>/<pre/> 吞噬后续正文
            self.parts.append(f"<{lower}{attr_str}></{lower}>")
        else:
            self.parts.append(f"<{lower}{attr_str}>")
            self._stack.append(lower)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._drop_stack:
            if lower in self._drop_stack:
                while self._drop_stack:
                    popped = self._drop_stack.pop()
                    if popped == lower:
                        break
            return

        if self._skip_anchor_depth > 0:
            if lower == "a":
                self._skip_anchor_depth -= 1
            return

        if lower == "picture" and self._picture_depth > 0:
            self._picture_depth -= 1
            if self._picture_depth == 0:
                self._picture_dark_src = None
            return

        if lower not in self._stack:
            return
        while self._stack:
            top = self._stack.pop()
            self.parts.append(f"</{top}>")
            if top in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre"}:
                self.plain_parts.append("\n")
            if top == lower:
                break

    def handle_data(self, data: str) -> None:
        if self._drop_stack or self._skip_anchor_depth > 0 or not data:
            return
        self.parts.append(html.escape(data, quote=True))
        if data.strip():
            self.plain_parts.append(data)

    def finish(self) -> SanitizedReadme:
        while self._stack:
            top = self._stack.pop()
            self.parts.append(f"</{top}>")
        return SanitizedReadme(
            html="".join(self.parts).strip(),
            image_urls=tuple(self.image_urls),
            plain_text="".join(self.plain_parts).strip(),
        )


def sanitize_github_readme_html(
    raw_html: str,
    owner: str,
    repo: str,
    branch: str | None = None,
    *,
    raw_base: str | None = None,
    image_data_uris: dict[str, str | None] | None = None,
    max_images: int = 30,
) -> SanitizedReadme:
    """对 GitHub README HTML 执行白名单安全清洗并解析图片地址。"""
    if not raw_html or not raw_html.strip():
        return SanitizedReadme(html="", image_urls=(), plain_text="")
    sanitizer = _GitHubReadmeSanitizer(
        owner=owner,
        repo=repo,
        branch=branch,
        raw_base=raw_base,
        image_data_uris=image_data_uris,
        max_images=max_images,
    )
    sanitizer.feed(raw_html)
    sanitizer.close()
    return sanitizer.finish()
