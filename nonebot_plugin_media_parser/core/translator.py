"""
翻译器模块

使用 OpenAI 兼容 API 调用大模型进行翻译
支持思维链模式兼容（<think> 标签 和 reasoning_content 字段）
"""

import re

import httpx
from nonebot import logger

from ..config import MediaParserConfig
from ..models.media import MediaInfo
from ..utils.text import html_to_plain_text
from ..utils.twitter_context import iter_twitter_contexts

# 思维链标签正则（匹配 <think>...</think>，包括跨行）
_THINK_TAG_PATTERN = re.compile(r"<think>.*?</think>", re.DOTALL)

# 用于清理可翻译文本的正则模式
_URL_PATTERN = re.compile(r"https?://\S+")
_HASHTAG_PATTERN = re.compile(r"#\S+")
_MENTION_PATTERN = re.compile(r"@\S+")


class Translator:
    """大模型翻译器（OpenAI 兼容 API）"""

    SYSTEM_PROMPT_TEMPLATE = (
        "你是一个专业翻译。用户会发送由 <<<编号>>> 分隔的多段文本，请将每段翻译为{target_lang}。\n"
        "\n"
        "规则：\n"
        "1. 如果某段已经是{target_lang}，对该段返回 NO\n"
        "2. 保持原文的换行和格式\n"
        "3. 按原编号分隔格式返回翻译结果\n"
        "4. 只返回翻译结果，不要解释"
    )

    # 段落分隔符正则
    _BLOCK_SEP_PATTERN = re.compile(r"<<<(\d+)>>>")

    def __init__(self, config: MediaParserConfig):
        self.api_base = config.media_parser_translate_api_base.rstrip("/")
        self.api_key = config.media_parser_translate_api_key
        self.model = config.media_parser_translate_model
        self.target_lang = config.media_parser_translate_target_lang
        self.timeout = config.media_parser_timeout

    @staticmethod
    def _get_translatable_text_length(text: str) -> int:
        """
        计算文本中可翻译内容的字符数
        输入为纯文本，仅排除 URL、#标签和 @提及

        参数:
            text: 原始文本

        返回:
            可翻译内容的字符数
        """
        if not text:
            return 0
        cleaned = text
        cleaned = _URL_PATTERN.sub("", cleaned)
        cleaned = _HASHTAG_PATTERN.sub("", cleaned)
        cleaned = _MENTION_PATTERN.sub("", cleaned)
        # 移除多余空白后统计字符数
        cleaned = cleaned.strip()
        return len(cleaned)

    @staticmethod
    def _twitter_text_groups(media_info: MediaInfo) -> list[tuple[str, list[dict | None]]]:
        """同 ID 同正文请求一次，保留每个展示位置供译文回填。None 代表主推。"""
        groups: dict[tuple[str, str], tuple[str, list[dict | None]]] = {}

        def add(tweet_id: object, text: object, target: dict | None) -> None:
            if not isinstance(text, str) or not text.strip():
                return
            identifier = str(tweet_id) if isinstance(tweet_id, (str, int)) else ""
            key = (identifier, text)
            if key not in groups:
                groups[key] = (text, [])
            groups[key][1].append(target)

        add(media_info.resource_id, media_info.description, None)
        for context in iter_twitter_contexts(media_info):
            # 达到展开上限的节点可能仍有已取得的正文，照常翻译这部分文字。
            add(context.get("tweet_id"), context.get("text"), context)
        return list(groups.values())

    @staticmethod
    def should_auto_translate(media_info: MediaInfo, min_chars: int) -> bool:
        """
        判断是否应该自动翻译该 MediaInfo

        收集所有可翻译文本字段，排除链接/标签等无关内容后，
        检查总字符数是否达到阈值。

        参数:
            media_info: 媒体信息
            min_chars: 最小字符数阈值

        返回:
            是否应该触发自动翻译
        """
        total_chars = 0
        calc = Translator._get_translatable_text_length

        # 各平台的文本字段
        if media_info.platform == "twitter":
            total_chars += sum(calc(text) for text, _ in Translator._twitter_text_groups(media_info))
        elif media_info.platform == "pixiv":
            total_chars += calc(media_info.title)
            total_chars += calc(media_info.description)
        elif media_info.platform == "ehentai":
            total_chars += calc(media_info.title)
        elif media_info.platform == "nga":
            total_chars += calc(media_info.title)
            total_chars += calc(html_to_plain_text(media_info.description))
        elif media_info.platform == "jm":
            total_chars += calc(media_info.title)
            total_chars += calc(media_info.description)
        elif media_info.platform == "xiaohongshu":
            total_chars += calc(media_info.title)
            total_chars += calc(media_info.description)
        elif media_info.platform == "xiaoheihe":
            total_chars += calc(media_info.title)
            total_chars += calc(html_to_plain_text(media_info.description))

        return total_chars >= min_chars

    def _build_system_prompt(self) -> str:
        """构建 system prompt"""
        return self.SYSTEM_PROMPT_TEMPLATE.format(target_lang=self.target_lang)

    def _build_user_message(self, texts: dict[str, str]) -> str:
        """
        构建用户消息（多字段使用 <<<编号>>> 分隔，保留原始格式）

        参数:
            texts: {编号: 文本} 字典

        返回:
            格式化的用户消息

        示例输出:
            <<<1>>>
            First paragraph with
            multiple lines
            <<<2>>>
            Second paragraph
        """
        parts = []
        for idx, text in texts.items():
            text = text.strip()
            if text:
                parts.append(f"<<<{idx}>>>\n{text}")
        return "\n".join(parts)

    def _extract_content(self, response_data: dict) -> str:
        """
        从 API 响应中提取翻译文本，兼容思维链模式

        处理逻辑:
        1. 检测 reasoning_content 字段（DeepSeek 等），忽略之，取 content
        2. 对 content 做 <think>...</think> 标签过滤（通用思维链格式）
        """
        choices = response_data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("模型响应缺少 choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ValueError("模型响应缺少 message")

        # 取 content（reasoning_content 直接忽略）
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("模型响应没有文本内容")

        # 过滤 <think>...</think> 标签
        content = _THINK_TAG_PATTERN.sub("", content).strip()
        if not content:
            raise ValueError("模型返回了空内容")

        return content

    def _parse_response(self, content: str) -> dict[str, str | None]:
        """
        解析模型响应，提取各字段的翻译结果
        使用 <<<编号>>> 分隔符拆分多段翻译

        返回:
            {编号: 翻译文本 或 None}
        """
        results: dict[str, str | None] = {}

        # 按 <<<N>>> 分隔符拆分
        parts = self._BLOCK_SEP_PATTERN.split(content)
        # parts 格式: ['前导文本', '1', '翻译1', '2', '翻译2', ...]
        # 从 index 1 开始，每两个为一组 (编号, 翻译)

        i = 1
        while i < len(parts) - 1:
            idx = parts[i].strip()
            translation = parts[i + 1].strip()
            i += 2

            if translation.upper() == "NO":
                results[idx] = None
            else:
                results[idx] = translation

        return results

    async def _call_api(self, texts: dict[str, str]) -> dict[str, str | None]:
        """
        调用 LLM API 翻译

        参数:
            texts: {编号: 文本} 字典

        返回:
            {编号: 翻译文本 或 None}
        """
        if not texts:
            return {}

        user_message = self._build_user_message(texts)
        if not user_message:
            return {}

        url = f"{self.api_base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self._build_system_prompt()},
                {"role": "user", "content": user_message},
            ],
            "temperature": 0.3,
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()

        content = self._extract_content(data)
        logger.debug(f"[Translator] Raw response content: {content}")

        return self._parse_response(content)

    async def translate_media_info(self, media_info: MediaInfo) -> MediaInfo:
        """
        翻译 MediaInfo 中的文本字段

        根据平台收集需翻译的文本，合并为一次 API 调用，
        然后将翻译结果填充回 MediaInfo。

        参数:
            media_info: 媒体信息

        返回:
            填充了翻译字段的 MediaInfo（原对象修改后返回）
        """
        # 收集需要翻译的文本
        texts: dict[str, str] = {}
        field_mapping: dict[str, str] = {}  # 编号 -> 字段名映射
        twitter_targets: dict[str, list[dict | None]] = {}

        platform = media_info.platform
        counter = 1

        if platform == "twitter":
            for text, targets in self._twitter_text_groups(media_info):
                key = str(counter)
                texts[key] = text
                field_mapping[key] = "twitter.text"
                twitter_targets[key] = targets
                counter += 1

        elif platform == "pixiv":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1
            if media_info.description:
                key = str(counter)
                texts[key] = media_info.description
                field_mapping[key] = "description"
                counter += 1

        elif platform == "ehentai":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1

        elif platform == "nga":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1
            description = html_to_plain_text(media_info.description)
            if description:
                key = str(counter)
                texts[key] = description
                field_mapping[key] = "description"
                counter += 1

        elif platform == "jm":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1
            if media_info.description:
                key = str(counter)
                texts[key] = media_info.description
                field_mapping[key] = "description"
                counter += 1

        elif platform == "xiaohongshu":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1
            if media_info.description:
                key = str(counter)
                texts[key] = media_info.description
                field_mapping[key] = "description"
                counter += 1

        elif platform == "xiaoheihe":
            if media_info.title:
                key = str(counter)
                texts[key] = media_info.title
                field_mapping[key] = "title"
                counter += 1
            description = html_to_plain_text(media_info.description)
            if description:
                key = str(counter)
                texts[key] = description
                field_mapping[key] = "description"
                counter += 1

        if not texts:
            return media_info

        # 调用 API
        try:
            results = await self._call_api(texts)
        except Exception as e:
            logger.error(f"[Translator] API call failed: {e}")
            return media_info

        # 填充翻译结果
        for key, translation in results.items():
            field = field_mapping.get(key)
            if not field or translation is None:
                continue

            if field == "twitter.text":
                for target in twitter_targets[key]:
                    if target is None:
                        media_info.translated_description = translation
                    else:
                        target["translated_text"] = translation
            elif field == "title":
                media_info.translated_title = translation
            elif field == "description":
                media_info.translated_description = translation

        if media_info.reply_chain:
            media_info.reply_to_tweet = media_info.reply_chain[-1]

        logger.info(
            f"[Translator] Translated {platform} "
            f"(fields: {list(field_mapping.values())}, "
            f"translated: {[k for k, v in results.items() if v is not None]})"
        )

        return media_info
