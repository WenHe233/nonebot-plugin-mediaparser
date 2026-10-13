"""记录发送确认状态，避免把超时当成可安全重试的失败。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

import httpx
from nonebot import logger
from nonebot.exception import NetworkError


@dataclass(frozen=True)
class DeliveryResult:
    sent: int = 0
    failed: int = 0
    unknown: int = 0

    @property
    def status(self) -> Literal["success", "partial_failure", "failure", "unknown"]:
        if self.unknown:
            return "unknown"
        if self.failed:
            return "partial_failure" if self.sent else "failure"
        return "success"

    def __add__(self, other: "DeliveryResult") -> "DeliveryResult":
        return DeliveryResult(
            self.sent + other.sent, self.failed + other.failed, self.unknown + other.unknown
        )

    def notice(self, target: str = "") -> str:
        if self.status == "success":
            return ""
        prefix = f"{target}：" if target else ""
        if self.unknown:
            return (
                f"{prefix}发送结果未知：{self.sent} 条已确认发送，"
                f"{self.failed} 条失败，{self.unknown} 条未确认。请检查目标会话后再决定是否重发。"
            )
        if self.sent:
            return f"{prefix}部分发送失败：{self.sent} 条已发送，{self.failed} 条失败。"
        return f"{prefix}发送失败：{self.failed} 条消息未发送。"


DeliveryReports = dict[str, DeliveryResult]


def merge_reports(target: DeliveryReports, source: DeliveryReports) -> None:
    for name, result in source.items():
        target[name] = target.get(name, DeliveryResult()) + result


async def deliver(
    operation: Callable[[], Awaitable[object]],
    *,
    count: int = 1,
    timeout: float = 120,
    retry_times: int = 0,
) -> DeliveryResult:
    """仅明确失败可以重试；网络断开时对端可能已接受消息。"""
    if count <= 0:
        return DeliveryResult()
    attempts = max(1, int(retry_times) + 1)
    for attempt in range(attempts):
        try:
            await asyncio.wait_for(operation(), timeout=timeout)
            return DeliveryResult(sent=count)
        except (TimeoutError, asyncio.TimeoutError, ConnectionError, NetworkError, httpx.TransportError) as exc:
            logger.warning(f"[MediaParser] 发送结果未知: error={type(exc).__name__}")
            return DeliveryResult(unknown=count)
        except Exception as exc:
            logger.warning(f"[MediaParser] 发送失败: error={type(exc).__name__}")
            if attempt == attempts - 1:
                return DeliveryResult(failed=count)
            await asyncio.sleep(1)
    return DeliveryResult(failed=count)
