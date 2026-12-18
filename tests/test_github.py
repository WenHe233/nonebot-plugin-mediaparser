import io
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from nonebot_plugin_media_parser.core import card_generator as card_module
from nonebot_plugin_media_parser.core.card_generator import CardGenerator
from nonebot_plugin_media_parser.models.media import MediaInfo
from nonebot_plugin_media_parser.parsers import github as gh_module
from nonebot_plugin_media_parser.parsers.base import ParserUpstreamError
from nonebot_plugin_media_parser.parsers.github import GithubParser
from nonebot_plugin_media_parser.utils import remote_media
from nonebot_plugin_media_parser.utils.github_html import (
    extract_repo_page_data,
    resolve_github_image_url,
    sanitize_github_readme_html,
)


def _make_png_bytes(size=(840, 600), color=(13, 17, 23)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(gh_module.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(remote_media.httpx, "AsyncClient", client_factory)

    async def always_public(_host: str) -> bool:
        return True

    monkeypatch.setattr(remote_media, "is_public_host", always_public)


@pytest.fixture
def gh_config(monkeypatch):
    config = SimpleNamespace(
        media_parser_timeout=5,
        media_parser_proxy=None,
        media_parser_github_token=None,
        media_parser_github_readme_max_height=4500,
        media_parser_github_readme_width=840,
    )
    monkeypatch.setattr(gh_module, "get_config", lambda: config)
    monkeypatch.setattr(card_module, "get_config", lambda: config)
    return config


def test_resolve_github_image_url_variants():
    assert (
        resolve_github_image_url("./docs/logo.png", "owner", "repo", "main")
        == "https://raw.githubusercontent.com/owner/repo/main/docs/logo.png"
    )
    assert (
        resolve_github_image_url("/owner/repo/raw/main/img.png", "owner", "repo", "main")
        == "https://github.com/owner/repo/raw/main/img.png"
    )
    assert (
        resolve_github_image_url("https://github.com/owner/repo/blob/main/a.png", "owner", "repo")
        == "https://raw.githubusercontent.com/owner/repo/main/a.png"
    )
    assert resolve_github_image_url("javascript:alert(1)", "owner", "repo") is None


def test_extract_and_sanitize_github_readme_dark_picture_and_xss():
    page_html = """
    <html>
    <head>
      <meta property="og:image" content="https://opengraph.githubassets.com/abc/anidl/multi-downloader-nx">
      <meta property="og:description" content="Downloader CLI and GUI - anidl/multi-downloader-nx">
    </head>
    <body>
      <article class="markdown-body entry-content">
        <div class="markdown-heading">
          <h1>Title</h1>
          <a class="anchor" href="#title"><svg><path d="M0 0"></path></svg></a>
        </div>
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://example.test/logo-dark.png">
          <source media="(prefers-color-scheme: light)" srcset="https://example.test/logo-light.png">
          <img src="https://example.test/logo-light.png" alt="Logo" onerror="alert(1)">
        </picture>
        <script>window.evil = 1</script>
        <div class="markdown-alert markdown-alert-tip">
          <p class="markdown-alert-title"><svg></svg>Tip</p>
          <p>Useful tip</p>
        </div>
        <a href="javascript:alert(1)">bad</a>
      </article>
    </body>
    </html>
    """
    extracted = extract_repo_page_data(page_html, "anidl", "multi-downloader-nx")
    assert (
        extracted.og_image_url
        == "https://opengraph.githubassets.com/abc/anidl/multi-downloader-nx"
    )
    assert extracted.readme_html is not None
    assert extracted.is_plain_readme is False

    sanitized = sanitize_github_readme_html(extracted.readme_html, "anidl", "multi-downloader-nx")
    assert "<script" not in sanitized.html
    assert "<svg" not in sanitized.html
    assert 'class="anchor"' not in sanitized.html
    assert "onerror" not in sanitized.html
    assert "javascript:" not in sanitized.html
    assert "markdown-alert-tip" in sanitized.html
    # 深色模式优先使用 prefers-color-scheme: dark 图片源
    assert sanitized.image_urls == ("https://example.test/logo-dark.png",)


def test_extract_plain_text_readme():
    page_html = """
    <html><head>
      <meta property="og:image" content="https://opengraph.githubassets.com/1/torvalds/linux">
    </head><body>
      <div class="plain"><pre>Linux kernel release 6.x</pre></div>
    </body></html>
    """
    extracted = extract_repo_page_data(page_html, "torvalds", "linux")
    assert extracted.is_plain_readme is True
    assert extracted.readme_html and "Linux kernel release 6.x" in extracted.readme_html


@pytest.mark.asyncio
async def test_remote_media_ssrf_and_fake_ip_policy(monkeypatch):
    # 字面量内网/回环/元数据/Fake-IP/组播/NAT64/6to4/site-local/zone-ID/八进制等非规范IPv4/重绑定域 均必须拒绝
    for bad_host in (
        "127.0.0.1",
        "127.1",
        "0127.1",
        "010.1",
        "0127.0.0.1",
        "010.0.0.1",
        "0x7f.0.0.1",
        "169.254.43518",
        "10.0.0.1",
        "169.254.169.254",
        "192.168.1.1",
        "198.18.0.77",
        "224.0.0.1",
        "100.64.0.1",
        "192.0.0.10",
        "ff0e::1",
        "fec0::1",
        "2002:7f00:1::",
        "2002:a9fe:a9fe::",
        "2606:4700:4700::1111%25eth0",
        "64:ff9b::127.0.0.1",
        "::ffff:0:0:127.0.0.1",
        "::ffff:100.64.0.1",
        "localhost",
        "a.local",
        "metadata.goog",
        "127.0.0.1.nip.io",
        "169.254.169.254.sslip.io",
        "127.0.0.1\u3002nip.io",
        "127.0.0.1\uff0enip.io",
        "169.254.169.254\u3002sslip.io",
        "127.0.0.1\uff61xip.io",
        "foo\u3002lvh.me",
        "a.b\u3002home.arpa",
    ):
        assert await remote_media.is_public_host(bad_host) is False, bad_host
        url = f"https://[{bad_host}]/x.png" if ":" in bad_host else f"https://{bad_host}/x.png"
        assert await remote_media.validate_public_url(url) is None, bad_host
        assert await remote_media.validate_public_url(url, via_proxy=True) is None, bad_host

    # 含控制字符的畸形 URL 必须被拦截（不得抛出未捕获 httpx.InvalidURL）
    assert await remote_media.validate_public_url("https://example.com/\x00foo.png", check_dns=False) is None
    assert await remote_media.fetch_image_bytes("https://example.com/\x00foo.png", check_dns=False) is None

    # 域名解析到 Clash/Mihomo TUN Fake-IP (198.18.0.0/15) 应放行，但解析到内网/组播/CGNAT 仍拒绝
    fake_dns = {
        "opengraph.githubassets.com": [(2, 1, 6, "", ("198.18.0.77", 0))],
        "internal.example.com": [(2, 1, 6, "", ("127.0.0.1", 0))],
        "metadata.example.com": [(2, 1, 6, "", ("169.254.169.254", 0))],
        "multicast.example.com": [(2, 1, 6, "", ("224.0.0.1", 0))],
        "cgnat6.example.com": [(23, 1, 6, "", ("::ffff:100.64.0.1", 0, 0, 0))],
    }
    monkeypatch.setattr(remote_media.socket, "getaddrinfo", lambda host, *a, **kw: fake_dns[host])

    assert await remote_media.is_public_host("opengraph.githubassets.com") is True
    assert await remote_media.is_public_host("internal.example.com") is False
    assert await remote_media.is_public_host("metadata.example.com") is False
    assert await remote_media.is_public_host("multicast.example.com") is False
    assert await remote_media.is_public_host("cgnat6.example.com") is False
    assert (
        await remote_media.validate_public_url(
            "https://opengraph.githubassets.com/1/a/b", via_proxy=True
        )
        == "https://opengraph.githubassets.com/1/a/b"
    )


def test_github_html_regressions_unicode_line_sep_embed_colspan_picture_and_blob():
    # Finding #4: \u2028 / \r 不得偏移 HTMLParser 行号定位
    page_html = (
        '<html><head><title>a\u2028b\rc</title>\n'
        '<meta property="og:image" content="https://opengraph.githubassets.com/1/o/r">\n'
        '</head>\n<body>\n'
        '<a href="/o/r/blob/feat/new-ui/packages/core/README.md">README</a>\n'
        '<article class="markdown-body">\n<h1>Hello World</h1>\n</article>\n'
        '</body></html>'
    )
    extracted = extract_repo_page_data(page_html, "o", "r")
    assert extracted.readme_html and "<h1>Hello World</h1>" in extracted.readme_html
    assert extracted.readme_raw_base == "https://raw.githubusercontent.com/o/r/feat/new-ui/packages/core/"

    # Findings #5, #6, #12, #15 + Round 2 MEDIUM-3 (<details/> 自闭合非空标签) & avif source 跳过
    tricky = (
        '<table><tr><td colspan="²">ok</td><td rowspan="2">r</td></tr></table>'
        '<details/><p>Before</p><embed src="x.swf"><p>AfterEmbed</p>'
        '<svg></script><p>LeakedInsideSvg</p></svg>'
        '<picture>'
        '<source media="(prefers-color-scheme: dark)" type="image/avif" srcset="https://example.test/skip.avif">'
        '<source media="not (prefers-color-scheme: dark)" srcset="https://example.test/not-dark.png">'
        '<img src="https://example.test/fallback.png?a=1&amp;copy=2">'
        '</picture>'
        '<img src="https://github.com/o/r/blob/main/a.png#gh-dark-mode-only">'
        '<img src="https://github.com/o/r/blob/main/light.png#gh-light-mode-only">'
        '<img src="./demo.png">'
    )
    sanitized = sanitize_github_readme_html(
        tricky,
        "o",
        "r",
        "feat/new-ui",
        raw_base="https://raw.githubusercontent.com/o/r/feat/new-ui/packages/core/",
    )
    assert "<details></details>" in sanitized.html
    assert "AfterEmbed" in sanitized.html
    assert "LeakedInsideSvg" not in sanitized.html
    assert 'rowspan="2"' in sanitized.html
    assert "colspan" not in sanitized.html
    assert sanitized.image_urls == (
        "https://example.test/fallback.png?a=1&copy=2",
        "https://raw.githubusercontent.com/o/r/main/a.png",
        "https://raw.githubusercontent.com/o/r/feat/new-ui/packages/core/demo.png",
    )


@pytest.mark.asyncio
async def test_parse_github_repo_defers_badge_prefetch_to_download_media(monkeypatch, gh_config):
    svg_badge = b'\xef\xbb\xbf<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd"><svg xmlns="http://www.w3.org/2000/svg" width="60" height="20"></svg>'
    badge_hits = 0
    captured_html: list[str] = []

    repo_html = """
    <html><head>
      <meta property="og:image" content="https://opengraph.githubassets.com/hash/anidl/multi-downloader-nx">
      <meta property="og:description" content="Anime downloader - anidl/multi-downloader-nx">
    </head><body>
      <article class="markdown-body">
        <h1>AniDL</h1>
        <p><img src="https://camo.githubusercontent.com/badge.svg" alt="license"></p>
      </article>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal badge_hits
        url = str(request.url)
        if url == "https://github.com/anidl/multi-downloader-nx":
            return httpx.Response(200, text=repo_html)
        if "camo.githubusercontent.com/badge.svg" in url:
            badge_hits += 1
            assert "image/avif" not in request.headers.get("accept", "")
            assert "image/svg+xml" in request.headers.get("accept", "")
            return httpx.Response(200, content=svg_badge)
        return httpx.Response(404)

    _install_transport(monkeypatch, handler)
    parser = GithubParser()
    info = await parser.parse("anidl/multi-downloader-nx")

    assert info.platform == "github"
    assert info.title == "anidl/multi-downloader-nx"
    assert info.extra["og_image_url"] == "https://opengraph.githubassets.com/hash/anidl/multi-downloader-nx"
    assert info.extra["repo_description"] == "Anime downloader"
    assert info.extra["has_readme"] is True
    # parse() 阶段不应下载 README 内嵌图片（SEND_MEDIA=False 时零带宽浪费）
    assert badge_hits == 0

    async def fake_generate_readme(self, render_info):
        captured_html.append(render_info.description)
        return _make_png_bytes(size=(840, 400))

    monkeypatch.setattr(CardGenerator, "generate_github_readme", fake_generate_readme)
    files = await parser.download_media(info)
    assert len(files) == 1
    assert badge_hits == 1
    assert "data:image/svg+xml;base64," in captured_html[0]


@pytest.mark.asyncio
async def test_github_rejects_traversal_and_login_redirect(monkeypatch, gh_config):
    with pytest.raises(ParserUpstreamError, match="无效"):
        await GithubParser().parse("owner/repo/tree/../../../settings")

    def login_redirect(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith("https://github.com/login"):
            return httpx.Response(200, text="<html>Sign in</html>")
        return httpx.Response(302, headers={"Location": "https://github.com/login?return_to=x"})

    _install_transport(monkeypatch, login_redirect)
    with pytest.raises(ParserUpstreamError, match="私有|不存在"):
        await GithubParser().parse("owner/private-repo")


@pytest.mark.asyncio
async def test_github_renamed_repo_sso_redirect_and_tree_subpath_fallback(monkeypatch, gh_config):
    seen_urls: list[str] = []
    mode = {"current": "rename"}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if mode["current"] == "rename":
            if url == "https://github.com/old-owner/repo":
                return httpx.Response(301, headers={"Location": "https://github.com/renamed-owner/repo"})
            if url == "https://github.com/renamed-owner/repo":
                return httpx.Response(
                    200,
                    text='<html><head><meta property="og:image" content="https://opengraph.githubassets.com/1/renamed-owner/repo"></head><body></body></html>',
                )
            return httpx.Response(404)
        if mode["current"] == "tree":
            if url == "https://github.com/o/r/tree/main/docs":
                return httpx.Response(200, text="<html><head></head><body>no readme here</body></html>")
            if url == "https://github.com/o/r":
                return httpx.Response(
                    200,
                    text='<html><head><meta property="og:image" content="https://opengraph.githubassets.com/1/o/r"></head>'
                    '<body><article class="markdown-body"><img src="./logo.png"></article></body></html>',
                )
            return httpx.Response(404)
        if "/orgs/corp/sso" in url:
            return httpx.Response(200, text="<html>SSO</html>")
        return httpx.Response(302, headers={"Location": "https://github.com/orgs/corp/sso"})

    _install_transport(monkeypatch, handler)

    # 1. 更名重定向不应重复抓取主页，且 url 同步更新为新仓库地址
    info = await GithubParser().parse("old-owner/repo")
    assert info.title == "renamed-owner/repo"
    assert info.url == "https://github.com/renamed-owner/repo"
    assert seen_urls.count("https://github.com/renamed-owner/repo") == 1

    # 2. /tree/main/docs 无 README 回退到仓库主页时，相对图片不得污染为 main/docs/logo.png
    mode["current"] = "tree"
    tree_info = await GithubParser().parse("o/r/tree/main/docs")
    assert tree_info.extra["readme_image_urls"] == ["https://raw.githubusercontent.com/o/r/HEAD/logo.png"]

    # 3. 组织 SAML SSO 重定向应视为受保护仓库，不得将 owner 覆盖为 orgs
    mode["current"] = "sso"
    with pytest.raises(ParserUpstreamError, match="私有|不存在"):
        await GithubParser().parse("corp/secret")


@pytest.mark.asyncio
async def test_image_fetch_budget_streaming_rollback(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if "invalid" in str(request.url):
            return httpx.Response(200, content=b"not-an-image-bytes" * 20)
        return httpx.Response(200, content=_make_png_bytes(size=(20, 20)))

    _install_transport(monkeypatch, handler)
    budget = remote_media.ImageFetchBudget(2000)
    # 无效图片触发校验失败后必须释放预留预算
    assert await remote_media.fetch_image_bytes("https://example.test/invalid.png", budget=budget) is None
    assert budget.remaining == 2000
    # 合法图片成功扣减预算
    ok = await remote_media.fetch_image_bytes("https://example.test/ok.png", budget=budget)
    assert ok is not None and budget.remaining < 2000


@pytest.mark.asyncio
async def test_github_fallback_to_rest_api_and_no_readme(monkeypatch, gh_config):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://github.com/octocat/empty":
            return httpx.Response(
                200,
                text='<html><head><meta property="og:image" content="https://opengraph.githubassets.com/1/octocat/empty"></head><body></body></html>',
            )
        if url.startswith("https://api.github.com/repos/octocat/empty/readme"):
            return httpx.Response(404)
        return httpx.Response(404)

    _install_transport(monkeypatch, handler)
    parser = GithubParser()
    info = await parser.parse("octocat/empty")

    assert info.extra["has_readme"] is False
    assert await parser.download_media(info) == []


@pytest.mark.asyncio
async def test_github_404_raises_upstream_error(monkeypatch, gh_config):
    _install_transport(monkeypatch, lambda req: httpx.Response(404))
    with pytest.raises(ParserUpstreamError, match="不存在|私有"):
        await GithubParser().parse("octocat/nonexistent")


@pytest.mark.asyncio
async def test_github_readme_truncates_only_when_height_exceeds_limit(monkeypatch, gh_config):
    gh_config.media_parser_github_readme_max_height = 1000
    calls: list[dict] = []

    async def skip_fonts(self, text=""):
        return ""

    async def fake_template_to_pic(**kwargs):
        calls.append(kwargs["templates"])
        if kwargs["templates"]["truncated"]:
            return _make_png_bytes(size=(1260, 990))
        return _make_png_bytes(size=(1260, 1400))

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", skip_fonts)
    monkeypatch.setattr(card_module, "template_to_pic", fake_template_to_pic)

    info = MediaInfo(
        platform="github",
        resource_id="owner/repo",
        url="https://github.com/owner/repo",
        title="owner/repo",
        description="<h1>Very Long</h1>",
        extra={"has_readme": True, "branch": "main"},
    )
    png = await CardGenerator().generate_github_readme(info)
    assert len(calls) == 2
    assert calls[0]["truncated"] is False
    assert calls[1]["truncated"] is True
    with Image.open(io.BytesIO(png)) as rendered:
        assert rendered.height <= 1000


@pytest.mark.asyncio
async def test_github_preview_card_returns_official_og_image_and_falls_back(monkeypatch, gh_config):
    og_png = _make_png_bytes(size=(1200, 600), color=(255, 255, 255))
    should_fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(503)
        return httpx.Response(200, content=og_png)

    _install_transport(monkeypatch, handler)
    info = MediaInfo(
        platform="github",
        resource_id="anidl/multi-downloader-nx",
        url="https://github.com/anidl/multi-downloader-nx",
        title="anidl/multi-downloader-nx",
        thumbnail="https://opengraph.githubassets.com/1/anidl/multi-downloader-nx",
        extra={"og_image_url": "https://opengraph.githubassets.com/1/anidl/multi-downloader-nx"},
    )
    result = await CardGenerator().generate(info)
    assert result == og_png

    # 官方 OG 图拉取失败时降级到通用卡片
    should_fail = True

    async def skip_fonts(self, text=""):
        return ""

    async def fake_template_to_pic(**kwargs):
        assert kwargs["template_name"] == "card.html.jinja2"
        return b"fallback_card"

    monkeypatch.setattr(CardGenerator, "_ensure_fonts", skip_fonts)
    monkeypatch.setattr(card_module, "template_to_pic", fake_template_to_pic)
    assert await CardGenerator().generate(info) == b"fallback_card"
