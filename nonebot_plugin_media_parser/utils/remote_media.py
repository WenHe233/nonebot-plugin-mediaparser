"""远程媒体安全抓取工具（SSRF 防护、体积预算、图像格式校验与聊天兼容性转码）。"""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import re
import socket
import warnings
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urljoin, urlparse

import httpx
from nonebot import logger
from PIL import Image, ImageOps, UnidentifiedImageError

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_IMAGE_EXTENSIONS: dict[str, str] = {
    "JPEG": "jpg",
    "PNG": "png",
    "GIF": "gif",
    "WEBP": "webp",
    "BMP": "bmp",
}

_SVG_PREFIX_RE = re.compile(
    r"^\ufeff?\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*)*(?:<!DOCTYPE\s+svg[^>]*>\s*)?<svg\b",
    re.IGNORECASE | re.DOTALL,
)
_HTML_PREFIX_RE = re.compile(r"^\ufeff?\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b)", re.IGNORECASE)

# Clash / Mihomo / sing-box 等 TUN 代理使用的 RFC 2544 Fake-IP 段（仅对非字面量域名解析结果放行）
_TUN_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")

# 兼容 Python 3.10~3.11.9（CVE-2024-4032 前）需显式拦截的特殊/保留/过渡地址段
_EXTRA_BLOCKED_V4 = (
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("192.0.0.0/24"),  # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("192.88.99.0/24"),  # 6to4 Relay Anycast
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),  # Multicast
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved / Future
)
_EXTRA_BLOCKED_V6 = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 Well-Known Prefix
    ipaddress.ip_network("64:ff9b:1::/48"),  # NAT64 Local-Use Prefix
    ipaddress.ip_network("::ffff:0:0:0/96"),  # RFC 2765 IPv4-Translated Addresses
    ipaddress.ip_network("100::/64"),  # Discard-Only
    ipaddress.ip_network("2001::/32"),  # Teredo
    ipaddress.ip_network("2001:2::/48"),  # Benchmarking
    ipaddress.ip_network("2001:10::/28"),  # ORCHID
    ipaddress.ip_network("2001:20::/28"),  # ORCHIDv2
    ipaddress.ip_network("2001:db8::/32"),  # Documentation
    ipaddress.ip_network("2002::/16"),  # 6to4 (可内嵌 127.0.0.1 / 169.254.169.254)
    ipaddress.ip_network("fec0::/10"),  # Deprecated Site-Local
    ipaddress.ip_network("ff00::/8"),  # Multicast
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SENSITIVE_REDIRECT_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})

_LOCAL_ONLY_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
    ".lvh.me",
)
_BLOCKED_EXACT_HOSTS = frozenset(
    {
        "localhost",
        "metadata.goog",
        "metadata.google.internal",
        "localtest.me",
    }
)
_VALID_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_SET_COOKIE_ATTRS = frozenset(
    {
        "path",
        "domain",
        "expires",
        "max-age",
        "samesite",
        "secure",
        "httponly",
        "priority",
        "partitioned",
    }
)


@dataclass(frozen=True)
class FetchedImage:
    """已校验的远程图片数据。"""

    data: bytes
    mime_type: str
    extension: str

    @property
    def data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


class ImageFetchBudget:
    """跨并发下载的共享总字节预算控制（支持流式预留与失败回退）。"""

    def __init__(self, max_total_bytes: int) -> None:
        self.max_total_bytes = max_total_bytes
        self._used_bytes = 0
        self._lock = asyncio.Lock()

    @property
    def remaining(self) -> int:
        return max(0, self.max_total_bytes - self._used_bytes)

    async def reserve(self, size: int) -> bool:
        if size <= 0:
            return True
        async with self._lock:
            if self._used_bytes + size > self.max_total_bytes:
                return False
            self._used_bytes += size
            return True

    async def release(self, size: int) -> None:
        if size <= 0:
            return
        async with self._lock:
            self._used_bytes = max(0, self._used_bytes - size)


def _is_strict_global_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """严格判定 IP 为公网单播地址（展开 IPv4-mapped IPv6，拦截组播/保留/NAT64/6to4/CGNAT/zone-ID）。"""
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None or address.is_site_local:
            return False
        if address.sixtofour is not None or address.teredo is not None:
            return False
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped

    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    ):
        return False

    if isinstance(address, ipaddress.IPv4Address):
        if address in _TUN_FAKE_IP_NETWORK:
            return False
        return not any(address in net for net in _EXTRA_BLOCKED_V4)
    return not any(address in net for net in _EXTRA_BLOCKED_V6)


def _is_allowed_resolved_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """域名 DNS 解析结果判定：允许公网单播地址与 Fake-IP TUN 段。"""
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            return False
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
    if _is_strict_global_address(address):
        return True
    return isinstance(address, ipaddress.IPv4Address) and address in _TUN_FAKE_IP_NETWORK


def _is_obfuscated_ipv4(host: str) -> bool:
    """检测非规范 IPv4（八进制 0127.1 / 010.0.0.1、十六进制 0x7f.1、简写 127.1、纯整数等）。"""
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


def _canonicalize_hostname(hostname: str) -> str | None:
    """将主机名规范为小写 ASCII（执行 IDNA 编码，消除 urlparse 与 httpx 之间的 Unicode 句点差异）。"""
    raw = hostname.strip()
    if not raw or "%" in raw or _CONTROL_CHAR_RE.search(raw) or any(ch.isspace() for ch in raw):
        return None
    if not raw.isascii():
        try:
            raw = raw.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    host = raw.lower().rstrip(".")
    if not host or "%" in host:
        return None
    return host


def _is_non_local_domain(hostname: str) -> bool:
    """校验主机名为合法非本地公网域名或严格规范公网 IP（无条件拒绝一切非规范 IPv4 与本地/元数据域）。"""
    host = _canonicalize_hostname(hostname)
    if not host or host in _BLOCKED_EXACT_HOSTS or host.endswith(_LOCAL_ONLY_SUFFIXES):
        return False

    try:
        canonical_ip = ipaddress.ip_address(host)
    except ValueError:
        if _is_obfuscated_ipv4(host):
            return False
    else:
        return _is_strict_global_address(canonical_ip)

    labels = host.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        return False
    # 合法公网顶级域必须为纯字母或 punycode（杜绝一切数字/十六进制/八进制 IP 混淆）
    return bool(_VALID_TLD_RE.match(labels[-1]))


async def is_public_host(hostname: str) -> bool:
    """检查主机名解析结果是否为公网可达地址（防止 SSRF，兼容 Fake-IP 透明代理）。"""
    host = _canonicalize_hostname(hostname)
    if not host or host in _BLOCKED_EXACT_HOSTS or host.endswith(_LOCAL_ONLY_SUFFIXES):
        return False

    try:
        canonical_ip = ipaddress.ip_address(host)
    except ValueError:
        if _is_obfuscated_ipv4(host):
            return False
    else:
        # 字面量 IP 始终严格要求为公网单播地址（拒绝 127.x / 10.x / 169.254.x / 198.18.x / 6to4 / 组播等）
        return _is_strict_global_address(canonical_ip)

    if not _is_non_local_domain(host):
        return False

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            None,
            type=socket.SOCK_STREAM,
        )
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    if not addresses:
        return False
    try:
        return all(_is_allowed_resolved_address(ipaddress.ip_address(item)) for item in addresses)
    except ValueError:
        return False


async def validate_public_url(
    raw_url: str,
    *,
    allow_http: bool = False,
    allowed_hosts: frozenset[str] | None = None,
    allowed_suffixes: tuple[str, ...] = (),
    check_dns: bool = True,
    via_proxy: bool = False,
) -> str | None:
    """校验远程 URL 协议、端口、可选域名白名单与公网可达性，并返回经 httpx IDNA 规范化的 URL。"""
    if not isinstance(raw_url, str):
        return None
    value = raw_url.strip()
    if not value or _CONTROL_CHAR_RE.search(value):
        return None
    if value.startswith("//"):
        value = f"https:{value}"

    try:
        parsed = urlparse(value)
        parsed_port = parsed.port
    except ValueError:
        return None

    # 拒绝包含显式凭据或空 userinfo（如 https://@example.com/）
    if parsed.username is not None or parsed.password is not None:
        return None

    try:
        httpx_url = httpx.URL(value)
    except httpx.InvalidURL:
        return None

    if httpx_url.userinfo:
        return None

    scheme = httpx_url.scheme.lower()
    port = httpx_url.port if httpx_url.port is not None else parsed_port
    if scheme == "https":
        if port not in (None, 443):
            return None
    elif scheme == "http" and allow_http:
        if port not in (None, 80):
            return None
    else:
        return None

    hostname = _canonicalize_hostname(httpx_url.host)
    if not hostname:
        return None

    if allowed_hosts is not None or allowed_suffixes:
        host_ok = bool(allowed_hosts and hostname in allowed_hosts) or any(
            hostname == suffix.lstrip(".") or hostname.endswith(f".{suffix.lstrip('.')}")
            for suffix in allowed_suffixes
        )
        if not host_ok:
            return None

    if via_proxy:
        if not _is_non_local_domain(hostname):
            return None
    elif check_dns and not await is_public_host(hostname):
        return None

    return str(httpx_url.copy_with(fragment=None))


def detect_image_metadata(
    data: bytes,
    *,
    allow_svg: bool = False,
) -> tuple[str, str] | None:
    """识别并校验图片字节格式，返回 (mime_type, extension)。"""
    if not data:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                image_format = image.format
                image.verify()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        ValueError,
    ):
        image_format = None

    if image_format:
        mime_type = Image.MIME.get(image_format)
        extension = _IMAGE_EXTENSIONS.get(image_format.upper())
        if mime_type and extension:
            return mime_type, extension

    if allow_svg and len(data) <= 2 * 1024 * 1024:
        head = data[:4096].decode("utf-8", errors="ignore")
        if _SVG_PREFIX_RE.search(head) and not _HTML_PREFIX_RE.search(head):
            return "image/svg+xml", "svg"

    return None


def _convert_webp_sync(data: bytes) -> FetchedImage | None:
    """将 WebP/BMP 按 EXIF 方向校正后转为 JPEG（不透明）或 PNG（含透明通道）。"""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as raw_img:
                raw_img.seek(0)
                raw_img.load()
                img = ImageOps.exif_transpose(raw_img)
                has_alpha = "A" in img.getbands() or (
                    img.mode == "P" and "transparency" in img.info
                )
                buf = io.BytesIO()
                if has_alpha:
                    img.convert("RGBA").save(buf, format="PNG")
                    return FetchedImage(data=buf.getvalue(), mime_type="image/png", extension="png")
                img.convert("RGB").save(buf, format="JPEG", quality=95)
                return FetchedImage(data=buf.getvalue(), mime_type="image/jpeg", extension="jpg")
    except Exception:
        return None


async def normalize_image_for_chat(fetched: FetchedImage) -> FetchedImage:
    """将 WebP/BMP 转为广泛兼容的 JPEG/PNG，保证 OneBot/Telegram 与改哈希均稳定可用。"""
    if fetched.mime_type not in {"image/webp", "image/bmp"}:
        return fetched
    converted = await asyncio.to_thread(_convert_webp_sync, fetched.data)
    return converted if converted is not None else fetched


def _safe_host_label(url: str) -> str:
    try:
        return urlparse(url).hostname or "unknown"
    except ValueError:
        return "unknown"


async def fetch_image_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
    proxy: str | None = None,
    max_bytes: int = 20 * 1024 * 1024,
    max_redirects: int = 5,
    allow_http: bool = False,
    allow_svg: bool = False,
    budget: ImageFetchBudget | None = None,
    allowed_hosts: frozenset[str] | None = None,
    allowed_suffixes: tuple[str, ...] = (),
    check_dns: bool = True,
    client: httpx.AsyncClient | None = None,
) -> FetchedImage | None:
    """SSRF 安全、流式限额地下载并校验远程图片。"""
    if budget is not None and budget.remaining <= 0:
        return None

    via_proxy = bool(proxy)
    accept = (
        "image/png,image/jpeg,image/webp,image/gif,image/svg+xml,*/*;q=0.8"
        if allow_svg
        else "image/png,image/jpeg,image/webp,image/gif,*/*;q=0.8"
    )
    req_headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
    }
    if headers:
        req_headers.update(headers)

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(
            timeout=timeout,
            proxy=proxy if proxy else None,
            follow_redirects=False,
        )

    current_url = url
    initial_origin: tuple[str, str, int | None] | None = None
    reserved_bytes = 0
    succeeded = False
    try:
        for _ in range(max_redirects + 1):
            validated = await validate_public_url(
                current_url,
                allow_http=allow_http,
                allowed_hosts=allowed_hosts,
                allowed_suffixes=allowed_suffixes,
                check_dns=check_dns,
                via_proxy=via_proxy,
            )
            if not validated:
                raise ValueError("图片 URL 未通过安全校验")
            current_url = validated
            parsed_cur = urlparse(current_url)
            cur_origin = (parsed_cur.scheme, (parsed_cur.hostname or "").lower(), parsed_cur.port)
            if initial_origin is None:
                initial_origin = cur_origin
            hop_headers = (
                req_headers
                if cur_origin == initial_origin
                else {
                    k: v
                    for k, v in req_headers.items()
                    if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                }
            )

            if budget is not None and budget.remaining <= 0:
                raise ValueError("图片总下载预算已耗尽")

            async with client.stream(
                "GET", current_url, headers=hop_headers, follow_redirects=False
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("图片重定向缺少 Location")
                    current_url = urljoin(current_url, location)
                    continue

                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        declared_size = int(content_length)
                    except ValueError:
                        declared_size = 0
                    if declared_size > max_bytes:
                        raise ValueError("图片超过单图大小限制")
                    if budget is not None and declared_size > budget.remaining:
                        raise ValueError("图片超过总下载体积预算")

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    chunk_len = len(chunk)
                    total += chunk_len
                    if total > max_bytes:
                        raise ValueError("图片超过单图大小限制")
                    if budget is not None:
                        if not await budget.reserve(chunk_len):
                            raise ValueError("图片超过总下载体积预算")
                        reserved_bytes += chunk_len
                    chunks.append(chunk)

            data = b"".join(chunks)
            metadata = await asyncio.to_thread(detect_image_metadata, data, allow_svg=allow_svg)
            if metadata is None:
                raise ValueError("响应内容不是受支持的图片格式")

            mime_type, extension = metadata
            succeeded = True
            return FetchedImage(data=data, mime_type=mime_type, extension=extension)

        raise ValueError("图片重定向次数过多")
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
        logger.warning(
            f"[RemoteMedia] 图片抓取失败: host={_safe_host_label(url)}, error={type(exc).__name__}"
        )
        return None
    finally:
        if not succeeded and budget is not None and reserved_bytes > 0:
            await budget.release(reserved_bytes)
        if owns_client:
            await client.aclose()


def _looks_like_text_error_payload(content_type: str, head: bytes) -> bool:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype.startswith("text/") or ctype in {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
    }:
        return True
    prefix = head[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if prefix.startswith((b"<!DOCTYPE", b"<!doctype", b"<html", b"<HTML", b"<head", b"<?xml", b"{")):
        return True
    return False


async def fetch_binary_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
    proxy: str | None = None,
    max_bytes: int = 100 * 1024 * 1024,
    max_redirects: int = 5,
    allow_http: bool = False,
    check_dns: bool = True,
    expected_media: Literal["video", "any"] = "any",
) -> bytes | None:
    """SSRF 安全、流式限额地下载二进制媒体文件（如视频）。"""
    via_proxy = bool(proxy)
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    current_url = url
    initial_origin: tuple[str, str, int | None] | None = None
    async with httpx.AsyncClient(
        timeout=timeout,
        proxy=proxy if proxy else None,
        follow_redirects=False,
    ) as client:
        try:
            for _ in range(max_redirects + 1):
                validated = await validate_public_url(
                    current_url,
                    allow_http=allow_http,
                    check_dns=check_dns,
                    via_proxy=via_proxy,
                )
                if not validated:
                    raise ValueError("媒体 URL 未通过安全校验")
                current_url = validated
                parsed_cur = urlparse(current_url)
                cur_origin = (
                    parsed_cur.scheme,
                    (parsed_cur.hostname or "").lower(),
                    parsed_cur.port,
                )
                if initial_origin is None:
                    initial_origin = cur_origin
                hop_headers = (
                    req_headers
                    if cur_origin == initial_origin
                    else {
                        k: v
                        for k, v in req_headers.items()
                        if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                    }
                )

                async with client.stream(
                    "GET", current_url, headers=hop_headers, follow_redirects=False
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("媒体重定向缺少 Location")
                        current_url = urljoin(current_url, location)
                        continue

                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "")
                    if expected_media == "video" and _looks_like_text_error_payload(
                        content_type, b""
                    ):
                        raise ValueError("视频响应为文本或错误页")

                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            declared_size = int(content_length)
                        except ValueError:
                            declared_size = 0
                        if declared_size > max_bytes:
                            raise ValueError("媒体超过单文件大小限制")

                    chunks: list[bytes] = []
                    head_buf = bytearray()
                    head_checked = False
                    total = 0
                    async for chunk in response.aiter_bytes():
                        if expected_media == "video" and not head_checked and chunk:
                            head_buf.extend(chunk[: 64 - len(head_buf)])
                            if len(head_buf) >= 64:
                                head_checked = True
                                if _looks_like_text_error_payload(content_type, bytes(head_buf)):
                                    raise ValueError("视频内容头校验为错误页")
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError("媒体超过单文件大小限制")
                        chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    return None
                if expected_media == "video" and not head_checked:
                    if _looks_like_text_error_payload(content_type, data[:64]):
                        raise ValueError("视频内容头校验为错误页")
                return data

            raise ValueError("媒体重定向次数过多")
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            logger.warning(
                f"[RemoteMedia] 媒体下载失败: host={_safe_host_label(url)}, error={type(exc).__name__}"
            )
            return None


def parse_cookie_header(
    cookie_str: str | None,
    *,
    domain: str,
    default_key: str | None = None,
) -> list[dict[str, object]]:
    """将 Cookie 字符串解析为 Playwright add_cookies 可接受的列表（忽略 Set-Cookie 元属性）。"""
    if not cookie_str or not cookie_str.strip():
        return []
    raw = cookie_str.strip()
    if "=" not in raw and default_key:
        return [
            {
                "name": default_key,
                "value": raw,
                "domain": domain,
                "path": "/",
                "secure": True,
            }
        ]

    cookies: list[dict[str, object]] = []
    for part in raw.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not value or name.lower() in _SET_COOKIE_ATTRS:
            continue
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "secure": True,
            }
        )
    return cookies
