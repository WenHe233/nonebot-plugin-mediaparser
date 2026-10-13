"""有界遍历 Twitter 上下文，兼容旧回复字段并防止外部构造的循环引用。"""

from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..models.media import MediaInfo


def iter_twitter_contexts(
    media_info: MediaInfo, *, max_nodes: int = 64, max_depth: int = 16,
) -> Iterator[dict]:
    """按引用、转推、回复链顺序返回字典引用，不包含主推，不复制节点。

    这里的限制防御手工构造的数据；解析器仍负责真实请求和展示的更低上限。
    同一字典只返回一次，同 ID 的独立字典均返回，便于同步翻译结果。
    """
    if max_nodes <= 0 or max_depth <= 0:
        return

    def children(parent):
        get = parent.get if isinstance(parent, dict) else lambda key: getattr(parent, key, None)
        yield get("quote_tweet")
        yield get("retweet_tweet")
        chain = get("reply_chain")
        if isinstance(chain, list) and chain:
            yield from islice(chain, max_nodes)
        else:
            yield get("reply_to_tweet")

    seen_depth: dict[int, int] = {}
    stack = [(iter(children(media_info)), 1)]
    count = 0
    while stack and count < max_nodes:
        candidates, depth = stack[-1]
        try:
            node = next(candidates)
        except StopIteration:
            stack.pop()
            continue
        if not isinstance(node, dict):
            continue
        previous_depth = seen_depth.get(id(node))
        if previous_depth is not None and depth >= previous_depth:
            continue
        seen_depth[id(node)] = depth
        if previous_depth is None:
            count += 1
            yield node
        # 共享节点在浅层再次出现时，可继续此前因深度上限遗漏的子节点。
        if depth < max_depth:
            stack.append((iter(children(node)), depth + 1))
