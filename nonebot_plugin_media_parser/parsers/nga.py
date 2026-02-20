"""
NGA 论坛解析器

使用 NGA 非官方 API 获取帖子信息
API: https://bbs.nga.cn/read.php?tid={tid}&lite=js&v2
"""

import json
import re

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser


class NgaParser(BaseParser):
    """NGA 论坛解析器"""

    platform = "nga"
    API_BASE = "https://ngabbs.com"
    ATTACH_BASE = "https://img.nga.178.com/attachments"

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

    # BBCode 标签清理正则（不含 [img]，[img] 单独处理）
    _BBCODE_PATTERNS = [
        # [quote]...[/quote] → 移除
        (re.compile(r"\[quote\].*?\[/quote\]", re.IGNORECASE | re.DOTALL), ""),
        # [b]text[/b] → text
        (re.compile(r"\[b\](.*?)\[/b\]", re.IGNORECASE), r"\1"),
        # [i]text[/i] → text
        (re.compile(r"\[i\](.*?)\[/i\]", re.IGNORECASE), r"\1"),
        # [u]text[/u] → text
        (re.compile(r"\[u\](.*?)\[/u\]", re.IGNORECASE), r"\1"),
        # [size=N]text[/size] → text
        (re.compile(r"\[size=.*?\](.*?)\[/size\]", re.IGNORECASE | re.DOTALL), r"\1"),
        # [color=...]text[/color] → text
        (re.compile(r"\[color=.*?\](.*?)\[/color\]", re.IGNORECASE | re.DOTALL), r"\1"),
        # [url=...]text[/url] → text
        (re.compile(r"\[url=.*?\](.*?)\[/url\]", re.IGNORECASE), r"\1"),
        # [url]link[/url] → link
        (re.compile(r"\[url\](.*?)\[/url\]", re.IGNORECASE), r"\1"),
        # [s]text[/s] → text
        (re.compile(r"\[s\](.*?)\[/s\]", re.IGNORECASE), r"\1"),
        # [tid=N]text[/tid] → text
        (re.compile(r"\[tid=\d+\](.*?)\[/tid\]", re.IGNORECASE), r"\1"),
        # [pid=N]text[/pid] → text
        (re.compile(r"\[pid=.*?\](.*?)\[/pid\]", re.IGNORECASE), r"\1"),
        # [collapse=...]...[/collapse] → 保留内容
        (re.compile(r"\[collapse=.*?\](.*?)\[/collapse\]", re.IGNORECASE | re.DOTALL), r"\1"),
        # [align=...]...[/align] → 保留内容
        (re.compile(r"\[align=.*?\](.*?)\[/align\]", re.IGNORECASE | re.DOTALL), r"\1"),
        # 其他未知标签 → 移除
        (re.compile(r"\[/?\w+(?:=.*?)?\]"), ""),
    ]

    # [img] 标签正则
    _IMG_PATTERN = re.compile(r"\[img\](.*?)\[/img\]", re.IGNORECASE)

    def _resolve_img_url(self, src: str) -> str:
        """将 NGA 图片路径转为完整 URL"""
        src = src.strip()
        if src.startswith("./"):
            return f"{self.ATTACH_BASE}/{src[2:]}"
        elif src.startswith("http"):
            return src
        else:
            return f"{self.ATTACH_BASE}/{src}"

    def _content_to_html(self, content: str) -> str:
        """将 NGA 内容（HTML + BBCode 混合）转为 HTML，保留图片位置"""
        if not content:
            return ""

        text = content

        # [img]./path[/img] → <img> 标签（保持原始位置）
        def replace_img(match):
            src = self._resolve_img_url(match.group(1))
            return f'<img class="nga-inline-img" src="{src}" />'

        text = self._IMG_PATTERN.sub(replace_img, text)

        # <br/> 保留为 HTML 换行
        text = text.replace("<br/>", "<br>")

        # 移除其他 HTML 标签（但保留刚生成的 <img> 和 <br>）
        text = re.sub(r"<(?!img |br|/img)[^>]+>", "", text)

        # 清理 BBCode 标签
        for pattern, replacement in self._BBCODE_PATTERNS:
            text = pattern.sub(replacement, text)

        # 清理多余换行
        text = re.sub(r"(<br>\s*){3,}", "<br><br>", text)
        text = text.strip()

        return text

    def _parse_response(self, text: str) -> dict:
        """解析 NGA API 响应（JS 格式 → dict）"""
        # 去掉可能的 BOM 和首尾空白
        text = text.strip().lstrip("\ufeff")

        # 去掉 JS 前缀: window.script_muti_get_var_store=
        prefix = "window.script_muti_get_var_store="
        if text.startswith(prefix):
            text = text[len(prefix):]
        else:
            # 尝试找到 JSON 开始的位置
            idx = text.find("{")
            if idx >= 0:
                text = text[idx:]
            else:
                logger.error(f"[NgaParser] Unexpected response format: {text[:200]}")
                raise ValueError("NGA API 返回格式异常")

        return json.loads(text, strict=False)

    def _extract_images(self, post: dict) -> list[dict]:
        """从帖子中提取图片附件"""
        images = []
        attachs = post.get("attachs", {})

        for key in sorted(attachs.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            attach = attachs[key]
            if attach.get("type") == "img" and attach.get("attachurl"):
                url = f"{self.ATTACH_BASE}/{attach['attachurl']}"
                images.append({
                    "url": url,
                    "type": "image",
                    "thumbnail": url,
                })

        return images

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

        # 构建请求头（加入 Cookie）
        headers = dict(self.HEADERS)
        if config.media_parser_nga_cookies:
            headers["Cookie"] = config.media_parser_nga_cookies
        else:
            logger.warning("[NgaParser] 未配置 NGA Cookies，API 访问可能被拒绝（403）")

        async with httpx.AsyncClient(
            timeout=timeout,
            headers=headers,
            follow_redirects=True,
        ) as client:
            url = f"{self.API_BASE}/read.php?tid={resource_id}&lite=js&v2"
            response = await client.get(url)
            response.raise_for_status()

            # NGA 使用 GBK 编码
            raw_text = response.content.decode("gbk", errors="replace")
            data = self._parse_response(raw_text)

        inner = data.get("data", {})

        # 帖子元信息
        thread = inner.get("__T", {})
        subject = thread.get("subject", "无标题")
        replies = thread.get("replies", 0)
        author_id = str(thread.get("authorid", ""))

        # 用户信息
        users = inner.get("__U", {})
        user = users.get(author_id, {})
        author_name = user.get("username", "Unknown")
        author_avatar = user.get("avatar", "")

        # 版块信息
        forum_info = inner.get("__F", {})
        forum_name = forum_info.get("name", "")

        # 首楼内容（__R 的 key "0" 或 0 即为主楼）
        posts = inner.get("__R", {})
        first_post = posts.get("0") or posts.get(0) or {}
        raw_content = first_post.get("content", "")
        post_date = first_post.get("postdate", "")

        # 处理内容（保留图片位置的 HTML）
        html_content = self._content_to_html(raw_content)

        # 提取图片
        media_urls = self._extract_images(first_post)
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
            user_avatar=author_avatar if author_avatar else None,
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

        # 构建请求头（加入 Cookie）
        headers = dict(self.HEADERS)
        if config.media_parser_nga_cookies:
            headers["Cookie"] = config.media_parser_nga_cookies

        files = []
        async with httpx.AsyncClient(
            timeout=timeout,
            headers=headers,
        ) as client:
            for idx, media in enumerate(media_info.media_urls):
                try:
                    url = media.get("url")
                    if not url:
                        continue

                    response = await client.get(url)
                    if response.status_code == 200:
                        files.append(
                            MediaFile(
                                filename=f"nga_{media_info.resource_id}_{idx}.jpg",
                                data=response.content,
                                media_type="image",
                            )
                        )
                except Exception:
                    continue

        return files
