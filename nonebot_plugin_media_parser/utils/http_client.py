"""
HTTP 客户端封装

提供统一的 HTTP 请求接口
"""

import httpx

from ..config import get_config


async def get_client() -> httpx.AsyncClient:
    """
    获取配置好的 HTTP 客户端

    返回:
        httpx.AsyncClient 实例
    """
    config = get_config()
    return httpx.AsyncClient(
        timeout=config.media_parser_timeout,
        proxy=config.media_parser_proxy if config.media_parser_proxy else None,
    )


async def download_file(url: str, headers: dict | None = None) -> bytes | None:
    """
    下载文件

    参数:
        url: 文件 URL
        headers: 请求头

    返回:
        文件数据，如果下载失败返回 None
    """
    config = get_config()

    try:
        async with httpx.AsyncClient(
            timeout=config.media_parser_timeout,
            proxy=config.media_parser_proxy if config.media_parser_proxy else None,
        ) as client:
            response = await client.get(url, headers=headers)
            if response.status_code == 200:
                return response.content
    except Exception:
        pass
    return None
