"""
NGA 论坛解析器

使用 NGA 非官方 API 获取帖子信息
API: https://bbs.nga.cn/read.php?tid={tid}&lite=js&v2
"""

import asyncio
import base64
import html
import io
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from nonebot import logger
from PIL import Image, UnidentifiedImageError

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


@dataclass(frozen=True)
class _FetchedImage:
    data: bytes
    mime_type: str
    extension: str

    @property
    def data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


class NgaParser(BaseParser):
    """NGA 论坛解析器"""

    platform = "nga"
    API_BASE = "https://ngabbs.com"
    ATTACH_BASE = "https://img.nga.cn/attachments"
    SMILE_BASE = "https://img4.nga.cn/ngabbs/post/smile/"
    AVATAR_MAX_BYTES = 2 * 1024 * 1024
    IMAGE_MAX_BYTES = 50 * 1024 * 1024
    IMAGE_TOTAL_MAX_BYTES = 200 * 1024 * 1024
    IMAGE_MAX_REDIRECTS = 5
    IMAGE_CONCURRENCY = 4
    API_HOSTS = frozenset({"ngabbs.com", "bbs.nga.cn", "nga.178.com"})
    ATTACHMENT_HOSTS = frozenset({"img.nga.cn", "img.nga.178.com"})
    RESOURCE_HOSTS = frozenset({"img4.nga.cn", "img4.nga.178.com"})
    NGA_IMAGE_HOSTS = ATTACHMENT_HOSTS | RESOURCE_HOSTS
    NGA_COOKIE_HOSTS = API_HOSTS | NGA_IMAGE_HOSTS

    def __init__(self) -> None:
        self._image_cache: dict[str, _FetchedImage | None] = {}
        self._image_total_bytes = 0
        self._image_total_lock = asyncio.Lock()

    # 完整浏览器请求头（NGA 对请求头校验严格）
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://ngabbs.com/",
        "Connection": "keep-alive",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
    }

    # NGA 表情映射表（来源：js_bbscode_core.js GBK 解码）
    # BBCode: [s:series:name]  →  URL: SMILE_BASE + filename
    _NGA_SMILES: dict[str, dict[str, str]] = {
        "ac": {
            "blink": "ac0.png",
            "goodjob": "ac1.png",
            "上": "ac2.png",
            "中枪": "ac3.png",
            "偷笑": "ac4.png",
            "冷": "ac5.png",
            "凌乱": "ac6.png",
            "反对": "ac7.png",
            "吓": "ac8.png",
            "吻": "ac9.png",
            "呆": "ac10.png",
            "咦": "ac11.png",
            "哦": "ac12.png",
            "哭": "ac13.png",
            "哭1": "ac14.png",
            "哭笑": "ac15.png",
            "哼": "ac16.png",
            "喘": "ac17.png",
            "喷": "ac18.png",
            "嘲笑": "ac19.png",
            "嘲笑1": "ac20.png",
            "囧": "ac21.png",
            "委屈": "ac22.png",
            "心": "ac23.png",
            "忧伤": "ac24.png",
            "怒": "ac25.png",
            "怕": "ac26.png",
            "惊": "ac27.png",
            "愁": "ac28.png",
            "抓狂": "ac29.png",
            "抠鼻": "ac30.png",
            "擦汗": "ac31.png",
            "无语": "ac32.png",
            "晕": "ac33.png",
            "汗": "ac34.png",
            "瞎": "ac35.png",
            "羞": "ac36.png",
            "羡慕": "ac37.png",
            "花痴": "ac38.png",
            "茶": "ac39.png",
            "衰": "ac40.png",
            "计划通": "ac41.png",
            "赞同": "ac42.png",
            "闪光": "ac43.png",
            "黑枪": "ac44.png",
        },
        "a2": {
            "goodjob": "a2_02.png",
            "偷笑": "a2_03.png",
            "怒": "a2_04.png",
            "诶嘿": "a2_05.png",
            "笑": "a2_07.png",
            "那个…": "a2_08.png",
            "哦嗬嗬嗬": "a2_09.png",
            "舔": "a2_10.png",
            "有何贵干": "a2_11.png",
            "病娇": "a2_12.png",
            "lucky": "a2_13.png",
            "鬼脸": "a2_14.png",
            "大哭": "a2_15.png",
            "冷": "a2_16.png",
            "哭": "a2_17.png",
            "妮可妮可妮": "a2_18.png",
            "惊": "a2_19.png",
            "poi": "a2_20.png",
            "恨": "a2_21.png",
            "囧2": "a2_22.png",
            "中枪": "a2_23.png",
            "囧": "a2_24.png",
            "你看看你": "a2_25.png",
            "yes": "a2_26.png",
            "doge": "a2_27.png",
            "自戳双目": "a2_28.png",
            "偷吃": "a2_30.png",
            "冷笑": "a2_31.png",
            "壁咚": "a2_32.png",
            "不活了": "a2_33.png",
            "不明觉厉": "a2_36.png",
            "jojo立": "a2_37.png",
            "jojo立2": "a2_38.png",
            "jojo立3": "a2_39.png",
            "jojo立5": "a2_40.png",
            "jojo立4": "a2_41.png",
            "威吓": "a2_42.png",
            "你已经死了": "a2_45.png",
            "异议": "a2_47.png",
            "认真": "a2_48.png",
            "你这种人…": "a2_49.png",
            "是在下输了": "a2_51.png",
            "抢镜头": "a2_52.png",
            "你为猴这么": "a2_53.png",
            "干杯": "a2_54.png",
            "干杯2": "a2_55.png",
        },
        "ng": {
            "呲牙笑": "ng_1.png",
            "奸笑": "ng_2.png",
            "问号": "ng_3.png",
            "茶": "ng_4.png",
            "笑指": "ng_5.png",
            "燃尽": "ng_6.png",
            "晕": "ng_7.png",
            "扇笑": "ng_8.png",
            "寄": "ng_9.png",
            "别急": "ng_10.png",
            "doge": "ng_11.png",
            "丧": "ng_12.png",
            "汗": "ng_13.png",
            "叹气": "ng_15.png",
            "吃饼": "ng_16.png",
            "吃瓜": "ng_17.png",
            "吐舌": "ng_18.png",
            "哭": "ng_19.png",
            "喘": "ng_20.png",
            "心": "ng_21.png",
            "喷": "ng_22.png",
            "困": "ng_24.png",
            "大哭": "ng_25.png",
            "大惊": "ng_26.png",
            "害怕": "ng_27.png",
            "惊": "ng_28.png",
            "暴怒": "ng_30.png",
            "气愤": "ng_31.png",
            "热": "ng_32.png",
            "瓜不熟": "ng_33.png",
            "瞎": "ng_34.png",
            "色": "ng_35.png",
            "斜眼": "ng_37.png",
            "问号大": "ng_38.png",
        },
        "pst": {
            "举手": "pt00.png",
            "亲": "pt01.png",
            "偷笑": "pt02.png",
            "偷笑2": "pt03.png",
            "偷笑3": "pt04.png",
            "傻眼": "pt05.png",
            "傻眼2": "pt06.png",
            "兔子": "pt07.png",
            "发光": "pt08.png",
            "呆": "pt09.png",
            "呆2": "pt10.png",
            "呆3": "pt11.png",
            "呕": "pt12.png",
            "呵欠": "pt13.png",
            "哭": "pt14.png",
            "哭2": "pt15.png",
            "哭3": "pt16.png",
            "嘲笑": "pt17.png",
            "基": "pt18.png",
            "宅": "pt19.png",
            "安慰": "pt20.png",
            "幸福": "pt21.png",
            "开心": "pt22.png",
            "开心2": "pt23.png",
            "开心3": "pt24.png",
            "怀疑": "pt25.png",
            "怒": "pt26.png",
            "怒2": "pt27.png",
            "怨": "pt28.png",
            "惊吓": "pt29.png",
            "惊吓2": "pt30.png",
            "惊呆": "pt31.png",
            "惊呆2": "pt32.png",
            "惊呆3": "pt33.png",
            "惨": "pt34.png",
            "斜眼": "pt35.png",
            "晕": "pt36.png",
            "汗": "pt37.png",
            "泪": "pt38.png",
            "泪2": "pt39.png",
            "泪3": "pt40.png",
            "泪4": "pt41.png",
            "满足": "pt42.png",
            "满足2": "pt43.png",
            "火星": "pt44.png",
            "牙疼": "pt45.png",
            "电击": "pt46.png",
            "看戏": "pt47.png",
            "眼袋": "pt48.png",
            "眼镜": "pt49.png",
            "笑而不语": "pt50.png",
            "紧张": "pt51.png",
            "美味": "pt52.png",
            "背": "pt53.png",
            "脸红": "pt54.png",
            "脸红2": "pt55.png",
            "腐": "pt56.png",
            "星星眼": "pt57.png",
            "谢": "pt58.png",
            "醉": "pt59.png",
            "闷": "pt60.png",
            "闷2": "pt61.png",
            "音乐": "pt62.png",
            "黑脸": "pt63.png",
            "鼻血": "pt64.png",
        },
        "dt": {
            "ROLL": "dt01.png",
            "上": "dt02.png",
            "傲娇": "dt03.png",
            "叉出去": "dt04.png",
            "发光": "dt05.png",
            "呵欠": "dt06.png",
            "哭": "dt07.png",
            "啃古头": "dt08.png",
            "嘲笑": "dt09.png",
            "心": "dt10.png",
            "怒": "dt11.png",
            "怒2": "dt12.png",
            "怨": "dt13.png",
            "惊": "dt14.png",
            "惊2": "dt15.png",
            "无语": "dt16.png",
            "星星眼": "dt17.png",
            "星星眼2": "dt18.png",
            "晕": "dt19.png",
            "注意": "dt20.png",
            "注意2": "dt21.png",
            "泪": "dt22.png",
            "泪2": "dt23.png",
            "烧": "dt24.png",
            "笑": "dt25.png",
            "笑2": "dt26.png",
            "笑3": "dt27.png",
            "脸红": "dt28.png",
            "药": "dt29.png",
            "衰": "dt30.png",
            "鄙视": "dt31.png",
            "闲": "dt32.png",
            "黑脸": "dt33.png",
        },
        "pg": {
            "战斗力": "pg01.png",
            "哈啤": "pg02.png",
            "满分": "pg03.png",
            "衰": "pg04.png",
            "拒绝": "pg05.png",
            "心": "pg06.png",
            "严肃": "pg07.png",
            "吃瓜": "pg08.png",
            "嘣": "pg09.png",
            "嘣2": "pg10.png",
            "冻": "pg11.png",
            "谢": "pg12.png",
            "哭": "pg13.png",
            "响指": "pg14.png",
            "转身": "pg15.png",
        },
    }

    # 数字表情 [s:N]（老式）
    _NGA_SMILES_0: dict[int, str] = {
        1: "smile.gif",
        2: "mrgreen.gif",
        3: "question.gif",
        4: "wink.gif",
        5: "redface.gif",
        6: "sad.gif",
        7: "cool.gif",
        8: "crazy.gif",
        24: "04.gif",
        25: "05.gif",
        26: "06.gif",
        27: "07.gif",
        28: "08.gif",
        29: "09.gif",
        30: "10.gif",
        32: "12.gif",
        33: "13.gif",
        34: "14.gif",
        35: "15.gif",
        36: "16.gif",
        37: "17.gif",
        38: "18.gif",
        39: "19.gif",
        40: "20.gif",
        41: "21.gif",
        42: "22.gif",
        43: "23.gif",
    }

    # [img] 标签正则
    _IMG_PATTERN = re.compile(r"\[img\](.*?)\[/img\]", re.IGNORECASE)

    def _resolve_img_url(self, src: str, attachment_base: str | None = None) -> str:
        """将 NGA 图片路径转为完整 URL"""
        src = src.strip()
        base = (attachment_base or self.ATTACH_BASE).rstrip("/")
        if src.startswith("./"):
            return f"{base}/{src[2:].lstrip('/')}"
        elif src.startswith("//"):
            return f"https:{src}"
        elif src.startswith(("http://", "https://")):
            return src
        else:
            return f"{base}/{src.lstrip('/')}"

    @classmethod
    def _attachment_base_from_response(cls, inner: dict) -> str:
        global_data = inner.get("__GLOBAL")
        raw_base = global_data.get("_ATTACH_BASE_VIEW") if isinstance(global_data, dict) else None
        if not isinstance(raw_base, str) or not raw_base.strip():
            return cls.ATTACH_BASE

        value = html.unescape(raw_base).strip().rstrip("/")
        if value.startswith("//"):
            value = f"https:{value}"
        elif not value.startswith(("http://", "https://")):
            value = f"https://{value.lstrip('/')}"

        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or hostname not in cls.ATTACHMENT_HOSTS:
            logger.warning("[NgaParser] API 返回了不受信任的附件基址，使用默认值")
            return cls.ATTACH_BASE

        path = parsed.path.rstrip("/") or "/attachments"
        if path != "/attachments" and not path.startswith("/attachments/"):
            logger.warning("[NgaParser] API 返回的附件路径无效，使用默认值")
            return cls.ATTACH_BASE
        return f"https://{hostname}{path}"

    @classmethod
    def _smiley_repl(cls, match: re.Match) -> str:
        """将 [s:series:name] 或 [s:N] 转为 NGA CDN 表情图片 <img>"""
        inner = html.unescape(match.group(1))
        if inner.isdigit():
            filename = cls._NGA_SMILES_0.get(int(inner))
        else:
            parts = inner.split(":", 1)
            if len(parts) == 2:
                filename = cls._NGA_SMILES.get(parts[0], {}).get(parts[1])
            else:
                filename = None
        if not filename:
            return ""
        url = f"{cls.SMILE_BASE}{filename}"
        return f'<img class="nga-smiley" src="{url}" alt="{html.escape(inner, quote=True)}">'

    @staticmethod
    def _safe_url(url: str) -> str:
        value = html.unescape(url).strip()
        if re.search(r"[\x00-\x20\x7f\"'<>\\]", value):
            return "#"
        try:
            parsed = urlparse(value)
            port = parsed.port
        except ValueError:
            return "#"
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 80, 443)
        ):
            return "#"
        return html.escape(value, quote=True)

    @staticmethod
    def _safe_color(color: str) -> str:
        color = html.unescape(color).strip()
        if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?|[a-zA-Z]+", color):
            return color
        rgb_match = re.fullmatch(r"rgb\((\d+),\s*(\d+),\s*(\d+)\)", color)
        if rgb_match and all(0 <= int(component) <= 255 for component in rgb_match.groups()):
            return color
        return "#e0e0e0"

    @staticmethod
    def _safe_align(align: str) -> str | None:
        value = html.unescape(align).strip().lower()
        return value if value in {"left", "right", "center", "justify", "start", "end"} else None

    @staticmethod
    def _safe_size(size: str) -> int | None:
        try:
            value = int(size)
        except ValueError:
            return None
        return value if 50 <= value <= 200 else None

    def _content_to_html(self, content: str, attachment_base: str | None = None) -> str:
        """将 NGA 内容（HTML + BBCode 混合）转为 HTML"""
        if not content:
            return ""
        text = content

        # 1. 保留换行，清理所有 HTML 标签
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)

        # 2. 实体先解码再统一转义：emoji 保持可见，编码后的标签仍只能作为文本。
        text = html.escape(html.unescape(text), quote=True)

        # 3. NGA 表情 [s:series:name] 或 [s:N] → <img>
        text = re.sub(r"\[s:(.{1,20}?)\]", self._smiley_repl, text, flags=re.IGNORECASE)

        # 4. [img] → <img class="nga-inline-img">
        def _img_repl(m: re.Match) -> str:
            src = self._resolve_img_url(html.unescape(m.group(1)).strip(), attachment_base)
            return f'<img class="nga-inline-img" src="{self._safe_url(src)}">'

        text = re.sub(r"\[img\](.*?)\[/img\]", _img_repl, text, flags=re.IGNORECASE)

        # 5. [quote=xxx] 或 [quote] → blockquote（截断超长内容）
        def _quote_repl(m: re.Match) -> str:
            inner = m.group(1).strip()
            return f'<blockquote class="nga-quote">{inner}</blockquote>'

        text = re.sub(
            r"\[quote(?:=[^\]]+)?\](.*?)\[/quote\]",
            _quote_repl,
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 6. 格式化标签
        text = re.sub(r"\[b\](.*?)\[/b\]", r"<strong>\1</strong>", text, flags=re.IGNORECASE)
        text = re.sub(r"\[i\](.*?)\[/i\]", r"<em>\1</em>", text, flags=re.IGNORECASE)
        text = re.sub(r"\[u\](.*?)\[/u\]", r"<u>\1</u>", text, flags=re.IGNORECASE)
        text = re.sub(r"\[s\](.*?)\[/s\]", r"<s>\1</s>", text, flags=re.IGNORECASE)

        # 7. [color] / [size]
        text = re.sub(
            r"\[color=([^\]]+)\](.*?)\[/color\]",
            lambda m: f'<span style="color:{self._safe_color(m.group(1))}">{m.group(2)}</span>',
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(
            r"\[size=(\d+)(%?)\](.*?)\[/size\]",
            lambda m: (
                f'<span style="font-size:{size}%">{m.group(3)}</span>'
                if (size := self._safe_size(m.group(1))) is not None
                else m.group(3)
            ),
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 8. [url]
        text = re.sub(
            r"\[url=([^\]]+)\](.*?)\[/url\]",
            lambda m: f'<a class="nga-link" href="{self._safe_url(m.group(1))}">{m.group(2)}</a>',
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\[url\](.*?)\[/url\]",
            lambda m: f'<a class="nga-link" href="{self._safe_url(m.group(1))}">{m.group(1)}</a>',
            text,
            flags=re.IGNORECASE,
        )

        # 9. [code]
        text = re.sub(
            r"\[code\](.*?)\[/code\]",
            r'<pre class="nga-code">\1</pre>',
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 10. [list][*]...[/list]
        def _list_repl(m: re.Match) -> str:
            items = [i.strip() for i in re.split(r"\[\*\]", m.group(1)) if i.strip()]
            lis = "".join(f"<li>{item}</li>" for item in items)
            return f'<ul class="nga-list">{lis}</ul>'

        text = re.sub(
            r"\[list\](.*?)\[/list\]",
            _list_repl,
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(r"\[\*\]", "• ", text)

        # 11. [collapse=title]content[/collapse]
        def _collapse_repl(m: re.Match) -> str:
            return (
                f'<div class="nga-collapse">'
                f'<div class="nga-collapse-title">{m.group(1)}</div>'
                f'<div class="nga-collapse-body">{m.group(2).strip()}</div>'
                f"</div>"
            )

        text = re.sub(
            r"\[collapse=([^\]]+)\](.*?)\[/collapse\]",
            _collapse_repl,
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 12. [align=xxx]
        text = re.sub(
            r"\[align=([^\]]+)\](.*?)\[/align\]",
            lambda m: (
                f'<div style="text-align:{align}">{m.group(2)}</div>'
                if (align := self._safe_align(m.group(1))) is not None
                else m.group(2)
            ),
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        # 13. [table][tr][td]
        text = re.sub(
            r"\[table\](.*?)\[/table\]",
            r'<table class="nga-table">\1</table>',
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(r"\[tr\](.*?)\[/tr\]", r"<tr>\1</tr>", text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r"\[td\](.*?)\[/td\]", r"<td>\1</td>", text, flags=re.IGNORECASE | re.DOTALL)

        # 14. 辅助链接标签 → 保留内容
        text = re.sub(r"\[tid=\d+\](.*?)\[/tid\]", r"\1", text, flags=re.IGNORECASE)
        text = re.sub(r"\[pid=[^\]]+\](.*?)\[/pid\]", r"\1", text, flags=re.IGNORECASE)

        # 15. catch-all：移除所有剩余 BBCode（含 [xxx:xxx] 含冒号格式）
        text = re.sub(r"\[/?[\w][\w:]*(?:=[^\]]*)?\]", "", text)

        # 16. 换行 → <br>，合并多余换行
        text = text.replace("\n", "<br>")
        text = re.sub(r"(<br>\s*){3,}", "<br><br>", text)
        return text.strip()

    @staticmethod
    def _truncate_and_close(text: str, error_pos: int) -> str:
        """截断损坏的 JSON 并补全闭合括号，用于从服务端截断响应中恢复"""
        truncated = text[:error_pos].rstrip().rstrip(",").rstrip()
        # 用栈跟踪未闭合的括号（感知字符串内容，避免误计）
        stack: list[str] = []
        in_string = False
        escape_next = False
        for ch in truncated:
            if escape_next:
                escape_next = False
                continue
            if ch == "\\" and in_string:
                escape_next = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack:
                stack.pop()
        return truncated + "".join(reversed(stack))

    def _parse_response(self, text: str) -> dict:
        """解析 NGA API 响应（JS 格式 → dict）"""
        text = text.strip().lstrip("﻿")

        prefix = "window.script_muti_get_var_store="
        if text.startswith(prefix):
            text = text[len(prefix) :]
        else:
            idx = text.find("{")
            if idx >= 0:
                text = text[idx:]
            else:
                logger.error(f"[NgaParser] Unexpected response format: {text[:200]}")
                raise ValueError("NGA API 返回格式异常")

        try:
            return json.loads(text, strict=False)
        except json.JSONDecodeError as e:
            logger.warning(
                f"[NgaParser] JSON 解析失败，尝试截断恢复 "
                f"(pos={e.pos}, length={len(text)}): {e.msg}"
            )
            error_pos = e.pos
            original_error = e

        try:
            result = json.loads(self._truncate_and_close(text, error_pos), strict=False)
            logger.warning(
                f"[NgaParser] 截断恢复成功，data 层 keys: {list(result.get('data', {}).keys())}"
            )
            return result
        except json.JSONDecodeError:
            raise original_error

    @staticmethod
    def _required_response_parts(data: dict) -> tuple[dict, dict, dict]:
        """校验并返回主题、用户表和首楼。

        NGA 的精简响应有时只返回 ``__R``，主题字段会随首楼一起返回，
        并不总是存在独立的 ``__T``。因此 ``__T`` 是可选的，但首楼必须
        存在且至少包含一个可用于构建卡片的核心字段。
        """
        inner = data.get("data")
        if not isinstance(inner, dict):
            raise ValueError("NGA API 响应缺少 data")

        thread = inner.get("__T")
        posts = inner.get("__R")
        if thread is not None and not isinstance(thread, dict):
            raise ValueError("NGA API 主题数据格式无效")
        if not isinstance(posts, dict):
            raise ValueError("NGA API 响应缺少楼层数据")

        first_post = posts.get("0") or posts.get(0)
        if not isinstance(first_post, dict):
            raise ValueError("NGA API 响应缺少首楼")
        if not any(
            first_post.get(field) not in (None, "")
            for field in ("tid", "subject", "authorid", "author", "content", "postdate")
        ):
            raise ValueError("NGA API 首楼数据不完整")

        users = inner.get("__U")
        return thread or {}, users if isinstance(users, dict) else {}, first_post

    @classmethod
    def _is_nga_host(cls, hostname: str | None) -> bool:
        if not hostname:
            return False
        return hostname.lower().rstrip(".") in cls.NGA_COOKIE_HOSTS

    @classmethod
    def _normalize_avatar_url(cls, raw_url: object, base_url: str | None = None) -> str | None:
        if not isinstance(raw_url, str):
            return None

        value = html.unescape(raw_url).strip()
        if not value:
            return None
        if value.startswith("//"):
            value = f"https:{value}"
        elif value.startswith(("/", "./", "../")):
            value = urljoin(base_url or f"{cls.API_BASE}/", value)

        parsed = urlparse(value)
        if parsed.scheme == "http" and cls._is_nga_host(parsed.hostname):
            value = parsed._replace(scheme="https").geturl()
            parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        return value

    @staticmethod
    async def _is_public_host(hostname: str) -> bool:
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            try:
                infos = await asyncio.to_thread(
                    socket.getaddrinfo,
                    hostname,
                    None,
                    type=socket.SOCK_STREAM,
                )
            except OSError:
                return False
            addresses = {info[4][0] for info in infos}
            if not addresses:
                return False
            try:
                return all(ipaddress.ip_address(item).is_global for item in addresses)
            except ValueError:
                return False
        return address.is_global

    @classmethod
    async def _validate_fetch_url(cls, raw_url: str) -> str | None:
        try:
            parsed = urlparse(raw_url)
            port = parsed.port
        except ValueError:
            return None
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if not hostname or parsed.username is not None or parsed.password is not None:
            return None
        if parsed.scheme == "http":
            if hostname not in cls.NGA_IMAGE_HOSTS or port not in (None, 80):
                return None
        elif parsed.scheme == "https":
            if port not in (None, 443):
                return None
            if hostname not in cls.NGA_COOKIE_HOSTS and not await cls._is_public_host(hostname):
                return None
        else:
            return None
        return parsed._replace(fragment="").geturl()

    @classmethod
    def _image_candidates(cls, raw_url: str) -> list[str]:
        parsed = urlparse(raw_url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if hostname not in cls.NGA_IMAGE_HOSTS:
            return [raw_url]
        secure = parsed._replace(scheme="https", netloc=hostname).geturl()
        insecure = parsed._replace(scheme="http", netloc=hostname).geturl()
        return [secure, insecure]

    @classmethod
    def _image_headers(cls, url: str, cookie: str | None) -> dict[str, str]:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        headers = {
            "User-Agent": cls.HEADERS["User-Agent"],
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Accept-Language": cls.HEADERS["Accept-Language"],
        }
        if hostname in cls.NGA_COOKIE_HOSTS:
            headers["Referer"] = "https://bbs.nga.cn/"
            # HTTP 回退绝不携带 Cookie。
            if parsed.scheme == "https" and cookie:
                headers["Cookie"] = cookie
        return headers

    @staticmethod
    def _image_metadata(data: bytes) -> tuple[str, str] | None:
        try:
            with Image.open(io.BytesIO(data)) as image:
                image_format = image.format
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError):
            return None
        if not image_format:
            return None
        mime_type = Image.MIME.get(image_format)
        extension = {
            "JPEG": "jpg",
            "PNG": "png",
            "GIF": "gif",
            "WEBP": "webp",
            "BMP": "bmp",
        }.get(image_format.upper())
        if not mime_type or not extension:
            return None
        return mime_type, extension

    async def _fetch_image(
        self,
        image_url: str | None,
        cookie: str | None,
        timeout: int,
        proxy: str | None = None,
        *,
        max_bytes: int | None = None,
    ) -> _FetchedImage | None:
        if not image_url:
            return None
        normalized = self._normalize_avatar_url(image_url)
        if not normalized:
            return None
        cached = self._image_cache.get(normalized)
        if normalized in self._image_cache:
            return cached

        limit = max_bytes or self.IMAGE_MAX_BYTES
        last_error: Exception | None = None
        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=proxy if proxy else None,
            follow_redirects=False,
        ) as client:
            for candidate in self._image_candidates(normalized):
                current_url = candidate
                try:
                    for _ in range(self.IMAGE_MAX_REDIRECTS + 1):
                        current_url = await self._validate_fetch_url(current_url) or ""
                        if not current_url:
                            raise ValueError("图片 URL 不安全")
                        headers = self._image_headers(current_url, cookie)
                        async with client.stream("GET", current_url, headers=headers) as response:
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
                                if declared_size > limit:
                                    raise ValueError("图片超过单图大小限制")

                            chunks: list[bytes] = []
                            size = 0
                            async for chunk in response.aiter_bytes():
                                size += len(chunk)
                                if size > limit:
                                    raise ValueError("图片超过单图大小限制")
                                chunks.append(chunk)
                        data = b"".join(chunks)
                        metadata = self._image_metadata(data)
                        if metadata is None:
                            raise ValueError("响应内容不是支持的图片")
                        mime_type, extension = metadata
                        fetched = _FetchedImage(data, mime_type, extension)
                        async with self._image_total_lock:
                            if self._image_total_bytes + len(data) > self.IMAGE_TOTAL_MAX_BYTES:
                                raise ValueError("帖子图片超过总大小限制")
                            self._image_total_bytes += len(data)
                        self._image_cache[normalized] = fetched
                        return fetched
                    raise ValueError("图片重定向次数过多")
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    last_error = exc
                    continue

        host = urlparse(normalized).hostname or "unknown"
        logger.warning(
            f"[NgaParser] 图片预取失败: host={host}, error={type(last_error).__name__}"
        )
        self._image_cache[normalized] = None
        return None

    @classmethod
    async def _fetch_avatar_data_uri(
        cls,
        avatar_url: str | None,
        cookie: str | None,
        timeout: int,
        proxy: str | None = None,
    ) -> str | None:
        """预取头像，避免 Chromium 缺失 NGA 请求上下文。"""
        parser = cls()
        fetched = await parser._fetch_image(
            cls._normalize_avatar_url(avatar_url),
            cookie,
            timeout,
            proxy,
            max_bytes=cls.AVATAR_MAX_BYTES,
        )
        return fetched.data_uri if fetched else None

    def _extract_images(self, post: dict, attachment_base: str | None = None) -> list[dict]:
        """从帖子中提取图片附件"""
        images = []
        attachs = post.get("attachs", {})
        if not isinstance(attachs, dict):
            return images

        for key in sorted(attachs.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
            attach = attachs[key]
            if isinstance(attach, dict) and attach.get("type") == "img" and attach.get("attachurl"):
                url = self._resolve_img_url(str(attach["attachurl"]), attachment_base)
                hostname = (urlparse(url).hostname or "").lower().rstrip(".")
                if hostname not in self.ATTACHMENT_HOSTS:
                    logger.warning("[NgaParser] 忽略不受信任的附件地址")
                    continue
                images.append(
                    {
                        "url": url,
                        "type": "image",
                        "thumbnail": url,
                    }
                )

        return images

    @staticmethod
    def _merge_cookie_header(*sources: object) -> str | None:
        cookies: dict[str, str] = {}
        for source in sources:
            if isinstance(source, str):
                parts = source.split(";")
            elif isinstance(source, dict):
                parts = [f"{key}={value}" for key, value in source.items()]
            else:
                continue
            for part in parts:
                name, separator, value = part.strip().partition("=")
                if separator and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                    cookies[name] = value
        if not cookies:
            return None
        return "; ".join(f"{name}={value}" for name, value in cookies.items())

    @staticmethod
    def _guest_challenge_cookie(text: str) -> str | None:
        if "访客不能直接访问" not in text:
            return None
        match = re.search(r"guestJs=([^;'\s]+)", text)
        return match.group(1) if match else None

    async def _request_api(
        self,
        client: httpx.AsyncClient,
        url: str,
        cookie_header: str | None,
    ) -> httpx.Response:
        current_url = url
        for _ in range(self.IMAGE_MAX_REDIRECTS + 1):
            parsed = urlparse(current_url)
            hostname = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme != "https" or hostname not in self.API_HOSTS:
                raise ValueError("NGA API 重定向目标不安全")
            headers = dict(self.HEADERS)
            if cookie_header:
                headers["Cookie"] = cookie_header
            response = await client.get(current_url, headers=headers)
            if not response.is_redirect:
                return response
            location = response.headers.get("location")
            if not location:
                raise ValueError("NGA API 重定向缺少 Location")
            current_url = urljoin(current_url, location)
        raise ValueError("NGA API 重定向次数过多")

    async def _prefetch_images(
        self,
        image_urls: list[str],
        cookie: str | None,
        timeout: int,
        proxy: str | None,
    ) -> None:
        unique_urls = list(dict.fromkeys(url for url in image_urls if url))
        semaphore = asyncio.Semaphore(self.IMAGE_CONCURRENCY)

        async def fetch(url: str) -> None:
            async with semaphore:
                await self._fetch_image(url, cookie, timeout, proxy)

        await asyncio.gather(*(fetch(url) for url in unique_urls))

    def _inline_fetched_images(self, content: str) -> str:
        pattern = re.compile(
            r'<img class="nga-(?:smiley|inline-img)" src="([^"]+)"[^>]*>',
            re.IGNORECASE,
        )

        def replace(match: re.Match) -> str:
            normalized = self._normalize_avatar_url(html.unescape(match.group(1)))
            fetched = self._image_cache.get(normalized or "")
            if not fetched:
                return '<span class="nga-image-placeholder">图片加载失败</span>'
            class_name = "nga-smiley" if "nga-smiley" in match.group(0) else "nga-inline-img"
            return f'<img class="{class_name}" src="{fetched.data_uri}" alt="">'

        return pattern.sub(replace, content)

    async def parse(self, resource_id: str) -> MediaInfo:
        """
        解析 NGA 帖子

        参数:
            resource_id: 帖子 tid

        返回:
            MediaInfo 对象
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = getattr(config, "media_parser_proxy", None)
        configured_cookie = config.media_parser_nga_cookies
        cookie_header = configured_cookie

        url = f"{self.API_BASE}/read.php?tid={resource_id}&page=1&ppp=1&lite=js&v2"
        last_error: Exception | None = None
        data: dict | None = None
        thread: dict = {}
        users: dict = {}
        first_post: dict = {}
        guest_challenge_used = False

        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=proxy if proxy else None,
            follow_redirects=False,
        ) as client:
            for attempt in range(2):
                try:
                    response = await self._request_api(client, url, cookie_header)
                    raw_text = response.content.decode("gbk", errors="replace")
                    challenge = self._guest_challenge_cookie(raw_text)
                    if response.status_code == 403 and challenge and not guest_challenge_used:
                        guest_challenge_used = True
                        cookie_header = self._merge_cookie_header(
                            configured_cookie,
                            dict(response.cookies.items()),
                            {"guestJs": challenge},
                        )
                        response = await self._request_api(client, url, cookie_header)
                        raw_text = response.content.decode("gbk", errors="replace")
                    response.raise_for_status()
                    candidate = self._parse_response(raw_text)
                    thread, users, first_post = self._required_response_parts(candidate)
                    data = candidate
                    break
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    if 400 <= exc.response.status_code < 500 and exc.response.status_code != 429:
                        raise
                except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
                    last_error = exc

                if attempt == 0:
                    logger.warning(
                        f"[NgaParser] 响应不可用，准备重试: tid={resource_id}, "
                        f"error={type(last_error).__name__}"
                    )
                    await asyncio.sleep(0.5)

        if data is None:
            if last_error is not None:
                raise last_error
            raise ValueError("NGA API 连续两次返回无效响应")

        inner = data["data"]
        subject = thread.get("subject") or first_post.get("subject") or "无标题"
        replies = thread.get("replies")
        if replies is None:
            replies = first_post.get("replies", 0)
        author_id_value = thread.get("authorid")
        if author_id_value in (None, ""):
            author_id_value = first_post.get("authorid", "")
        author_id = str(author_id_value)

        user = users.get(author_id, {})
        if not user and author_id.isdigit():
            user = users.get(int(author_id), {})
        if not isinstance(user, dict):
            user = {}

        author_name = next(
            (
                str(value).strip()
                for value in (
                    user.get("username"),
                    thread.get("author"),
                    first_post.get("author"),
                )
                if value is not None and str(value).strip()
            ),
            f"UID {author_id}" if author_id else "未知用户",
        )
        raw_avatar = user.get("avatar") or thread.get("avatar") or first_post.get("avatar") or ""
        avatar_url = self._normalize_avatar_url(raw_avatar, f"{self.API_BASE}/")

        forum_info = inner.get("__F", {})
        forum_name = forum_info.get("name", "")

        raw_content = first_post.get("content", "")
        post_date = str(first_post.get("postdate", "") or "")

        attachment_base = self._attachment_base_from_response(inner)
        html_content = self._content_to_html(raw_content, attachment_base)
        media_urls = self._extract_images(first_post, attachment_base)
        content_image_urls = re.findall(
            r'<img class="nga-(?:smiley|inline-img)" src="([^"]+)"',
            html_content,
            flags=re.IGNORECASE,
        )
        content_image_urls = [html.unescape(url) for url in content_image_urls]
        await self._prefetch_images(
            content_image_urls + [str(media.get("url", "")) for media in media_urls],
            configured_cookie,
            timeout,
            proxy,
        )
        html_content = self._inline_fetched_images(html_content)

        try:
            fetched_avatar = await self._fetch_image(
                avatar_url,
                configured_cookie,
                timeout,
                proxy,
                max_bytes=self.AVATAR_MAX_BYTES,
            )
            author_avatar = fetched_avatar.data_uri if fetched_avatar else None
        except Exception as exc:
            logger.warning(
                f"[NgaParser] 头像预取失败: tid={resource_id}, error={type(exc).__name__}"
            )
            author_avatar = None

        thumbnail = media_urls[0]["url"] if media_urls else None

        logger.debug(
            f"[NgaParser] Parsed tid={resource_id}: "
            f"title='{subject}', author='{author_name}', "
            f"images={len(media_urls)}, replies={replies}"
        )

        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://bbs.nga.cn/read.php?tid={resource_id}",
            title=subject,
            description=html_content,
            author=author_name,
            author_id=author_id,
            user_avatar=author_avatar,
            date=post_date,
            replies_count=replies,
            media_count=len(media_urls),
            media_urls=media_urls,
            thumbnail=thumbnail,
            tags=[forum_name] if forum_name else [],
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """
        下载首楼附件图片

        参数:
            media_info: 媒体信息

        返回:
            MediaFile 列表
        """
        config = get_config()
        timeout = config.media_parser_timeout
        proxy = getattr(config, "media_parser_proxy", None)

        files = []
        for idx, media in enumerate(media_info.media_urls):
            try:
                url = media.get("url")
                if not url:
                    continue

                fetched = await self._fetch_image(
                    str(url),
                    config.media_parser_nga_cookies,
                    timeout,
                    proxy,
                )
                if fetched:
                    files.append(
                        MediaFile(
                            filename=(
                                f"nga_{media_info.resource_id}_{idx}.{fetched.extension}"
                            ),
                            data=fetched.data,
                            media_type="image",
                        )
                    )
            except Exception as exc:
                logger.warning(
                    f"[NgaParser] 附件下载失败: tid={media_info.resource_id}, "
                    f"index={idx}, error={type(exc).__name__}"
                )
                continue

        return files
