"""GitHub 仓库解析器（官方 OpenGraph 预览图 + 深色风格 README 图片，免登录优先）。"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import unquote, urlparse

import httpx
from nonebot import logger

from ..config import get_config
from ..models.media import MediaFile, MediaInfo
from ..utils.github_html import extract_repo_page_data, sanitize_github_readme_html
from ..utils.remote_media import DEFAULT_USER_AGENT, ImageFetchBudget, fetch_image_bytes
from .base import BaseParser, ParserUpstreamError

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_AUTH_REDIRECT_PREFIXES = ("/login", "/session", "/sessions")
_NON_REPO_OWNERS = frozenset(
    {
        "about",
        "account",
        "apps",
        "blog",
        "codespaces",
        "collections",
        "contact",
        "copilot",
        "customer-stories",
        "dashboard",
        "enterprise",
        "events",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "mobile",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "password_reset",
        "pricing",
        "pulls",
        "readme",
        "resources",
        "search",
        "security",
        "sessions",
        "settings",
        "signup",
        "site",
        "solutions",
        "sponsors",
        "stars",
        "status",
        "team",
        "topics",
        "trending",
        "users",
        "watching",
        "why-github",
    }
)


def _has_traversal_segment(segments: list[str]) -> bool:
    for seg in segments:
        decoded = unquote(seg).strip()
        if decoded in {"", ".", ".."} or "/" in decoded or "\\" in decoded:
            return True
    return False


class GithubParser(BaseParser):
    """GitHub 仓库解析器。"""

    platform = "github"

    README_MAX_IMAGES = 30
    README_IMAGE_MAX_BYTES = 5 * 1024 * 1024
    README_IMAGE_TOTAL_BYTES = 20 * 1024 * 1024
    README_IMAGE_CONCURRENCY = 6

    PAGE_HEADERS = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    @staticmethod
    def _parse_resource_id(resource_id: str) -> tuple[str, str, str | None]:
        """解析规范化 resource_id: 'owner/repo' 或 'owner/repo/tree/<ref_and_path>'，拒绝路径穿越。"""
        parts = [p for p in resource_id.strip().strip("/").split("/") if p]
        if len(parts) < 2:
            raise ParserUpstreamError("无效的 GitHub 仓库链接")
        owner = parts[0]
        repo = parts[1][:-4] if parts[1].lower().endswith(".git") else parts[1]
        if (
            not _OWNER_RE.fullmatch(owner)
            or not _REPO_RE.fullmatch(repo)
            or repo in {".", ".."}
        ):
            raise ParserUpstreamError("无效的 GitHub 仓库链接")

        if len(parts) >= 4 and parts[2].lower() == "tree":
            tree_segments = parts[3:]
            if _has_traversal_segment(tree_segments):
                raise ParserUpstreamError("无效的 GitHub 分支路径")
            return owner, repo, "/".join(tree_segments)
        return owner, repo, None

    async def _fetch_readme_via_api(
        self,
        client: httpx.AsyncClient,
        owner: str,
        repo: str,
        ref: str | None,
        token: str | None,
    ) -> str | None:
        """公开 HTML 未内联 README 时，回退调用官方 REST API 获取渲染后的 HTML。"""
        url = f"https://api.github.com/repos/{owner}/{repo}/readme"
        params = {"ref": ref} if ref else None
        headers = {
            "User-Agent": "nonebot-plugin-media-parser",
            "Accept": "application/vnd.github.html+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning(f"[GithubParser] REST API README 回退失败: {type(exc).__name__}")
            return None

        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            logger.warning(f"[GithubParser] REST API README 返回状态 {resp.status_code}")
            return None
        text = resp.text
        return text if text.strip() else None

    async def parse(self, resource_id: str) -> MediaInfo:
        owner, repo, tree_path = self._parse_resource_id(resource_id)
        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout
        token = (config.media_parser_github_token or "").strip() or None

        root_url = f"https://github.com/{owner}/{repo}"
        page_url = f"{root_url}/tree/{tree_path}" if tree_path else root_url

        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=proxy,
            follow_redirects=True,
        ) as client:
            resp = await client.get(page_url, headers=self.PAGE_HEADERS)
            if resp.status_code == 404:
                raise ParserUpstreamError("仓库或分支不存在，或为私有仓库")
            if resp.status_code in (403, 429):
                raise ParserUpstreamError("GitHub 请求受限，请稍后再试")
            resp.raise_for_status()

            final_parsed = urlparse(str(resp.url))
            final_path_lower = final_parsed.path.lower()
            if final_path_lower.startswith(_AUTH_REDIRECT_PREFIXES) or (
                final_path_lower.startswith("/orgs/") and "/sso" in final_path_lower
            ):
                raise ParserUpstreamError("仓库不存在或为私有仓库")

            # 若仓库已更名重定向，同步更新规范化的 owner/repo 与 page_url（排除保留路径）
            final_parts = [p for p in final_parsed.path.strip("/").split("/") if p]
            if (
                (final_parsed.hostname or "").lower() in {"github.com", "www.github.com"}
                and len(final_parts) >= 2
                and _OWNER_RE.fullmatch(final_parts[0])
                and final_parts[0].lower() not in _NON_REPO_OWNERS
                and _REPO_RE.fullmatch(final_parts[1])
                and final_parts[1] not in {".", ".."}
            ):
                owner, repo = final_parts[0], final_parts[1]
                root_url = f"https://github.com/{owner}/{repo}"
                page_url = f"{root_url}/tree/{tree_path}" if tree_path else root_url

            page_data = extract_repo_page_data(resp.text, owner, repo, branch=tree_path)
            readme_from_tree = bool(page_data.readme_html and tree_path)

            # 若 /tree/<branch>/<subpath> 目录不含 README，回退仓库主页
            if not page_data.readme_html and tree_path:
                try:
                    root_resp = await client.get(root_url, headers=self.PAGE_HEADERS)
                    if root_resp.status_code == 200:
                        root_data = extract_repo_page_data(root_resp.text, owner, repo)
                        page_data = type(page_data)(
                            og_image_url=page_data.og_image_url or root_data.og_image_url,
                            og_description=page_data.og_description or root_data.og_description,
                            page_title=page_data.page_title or root_data.page_title,
                            default_branch=root_data.default_branch,
                            readme_raw_base=root_data.readme_raw_base,
                            readme_html=root_data.readme_html,
                            is_plain_readme=root_data.is_plain_readme,
                        )
                except httpx.HTTPError:
                    pass

            # 公开页面仍未内联 README 时回退 REST API（若 tree_path 含子路径导致 404，再以默认分支重试）
            raw_readme_html = page_data.readme_html
            is_plain_readme = page_data.is_plain_readme
            if not raw_readme_html:
                api_html = await self._fetch_readme_via_api(client, owner, repo, tree_path, token)
                if not api_html and tree_path:
                    api_html = await self._fetch_readme_via_api(client, owner, repo, None, token)
                if api_html:
                    extracted = extract_repo_page_data(api_html, owner, repo)
                    raw_readme_html = extracted.readme_html or api_html
                    is_plain_readme = extracted.is_plain_readme

        effective_branch = tree_path if readme_from_tree else (page_data.default_branch or "HEAD")
        readme_raw_base = page_data.readme_raw_base or (
            f"https://raw.githubusercontent.com/{owner}/{repo}/{effective_branch}/"
        )
        og_image_url = (
            page_data.og_image_url
            or f"https://opengraph.githubassets.com/1/{owner}/{repo}"
        )

        # 第一遍清洗：仅做本地安全清洗与纯文本提取；图片/徽章预取延迟至 download_media 按需执行
        first_pass = (
            sanitize_github_readme_html(
                raw_readme_html,
                owner,
                repo,
                effective_branch,
                raw_base=readme_raw_base,
                max_images=self.README_MAX_IMAGES,
            )
            if raw_readme_html
            else None
        )

        repo_desc = (page_data.og_description or "").strip()
        suffix = f" - {owner}/{repo}"
        if repo_desc.endswith(suffix):
            repo_desc = repo_desc[: -len(suffix)].strip()

        normalized_id = f"{owner}/{repo}/tree/{tree_path}" if tree_path else f"{owner}/{repo}"
        has_readme = bool(first_pass and first_pass.html)

        return MediaInfo(
            platform=self.platform,
            resource_id=normalized_id,
            url=page_url,
            title=f"{owner}/{repo}",
            description=first_pass.html if first_pass else "",
            author=owner,
            author_id=owner,
            thumbnail=og_image_url,
            media_count=1 if has_readme else 0,
            media_urls=(
                [{"url": page_url, "type": "image", "kind": "github_readme"}]
                if has_readme
                else []
            ),
            extra={
                "owner": owner,
                "repo": repo,
                "branch": tree_path or page_data.default_branch or "",
                "og_image_url": og_image_url,
                "repo_description": repo_desc,
                "has_readme": has_readme,
                "is_plain_readme": is_plain_readme,
                "readme_plain_text": first_pass.plain_text if first_pass else "",
                "raw_readme_html": raw_readme_html or "",
                "readme_raw_base": readme_raw_base,
                "readme_image_urls": list(first_pass.image_urls) if first_pass else [],
            },
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """预取 README 图片/徽章并渲染深色风格 PNG 图片作为媒体附件返回。"""
        if not media_info.extra.get("has_readme") or not media_info.description:
            return []

        config = get_config()
        proxy = config.media_parser_proxy or None
        timeout = config.media_parser_timeout

        owner = str(media_info.extra.get("owner") or "repo")
        repo = str(media_info.extra.get("repo") or "readme")
        branch = str(media_info.extra.get("branch") or "HEAD")
        raw_readme_html = str(media_info.extra.get("raw_readme_html") or "")
        readme_raw_base = str(media_info.extra.get("readme_raw_base") or "") or None
        image_urls = media_info.extra.get("readme_image_urls") or []

        render_info = media_info
        if raw_readme_html and image_urls:
            budget = ImageFetchBudget(self.README_IMAGE_TOTAL_BYTES)
            semaphore = asyncio.Semaphore(self.README_IMAGE_CONCURRENCY)
            img_headers = {
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": f"https://github.com/{owner}/{repo}/",
            }
            img_timeout = min(float(timeout), 8.0)
            image_data_uris: dict[str, str | None] = {}

            async def prefetch_one(img_url: str) -> None:
                async with semaphore:
                    fetched = await fetch_image_bytes(
                        img_url,
                        headers=img_headers,
                        timeout=img_timeout,
                        proxy=proxy,
                        max_bytes=self.README_IMAGE_MAX_BYTES,
                        allow_http=False,
                        allow_svg=True,
                        budget=budget,
                    )
                    image_data_uris[img_url] = fetched.data_uri if fetched else None

            await asyncio.gather(*(prefetch_one(u) for u in image_urls[: self.README_MAX_IMAGES]))

            second_pass = sanitize_github_readme_html(
                raw_readme_html,
                owner,
                repo,
                branch,
                raw_base=readme_raw_base,
                image_data_uris=image_data_uris,
                max_images=self.README_MAX_IMAGES,
            )
            render_info = media_info.model_copy(update={"description": second_pass.html})

        from ..core.card_generator import CardGenerator

        readme_bytes = await CardGenerator().generate_github_readme(render_info)
        readme_ext = "jpg" if readme_bytes[:2] == b"\xff\xd8" else "png"
        safe_owner = _SAFE_SEGMENT_RE.sub("_", owner)
        safe_repo = _SAFE_SEGMENT_RE.sub("_", repo)
        return [
            MediaFile(
                filename=f"github_{safe_owner}_{safe_repo}_readme.{readme_ext}",
                data=readme_bytes,
                media_type="image",
            )
        ]
