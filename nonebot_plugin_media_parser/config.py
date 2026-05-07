"""
配置模型定义

定义插件的所有配置项，支持通过 .env 文件或环境变量配置
"""

from typing import Literal, Set

from nonebot import get_driver
from pydantic import BaseModel


class MediaParserConfig(BaseModel):
    """媒体解析器配置"""

    # ========== 模块开关 ==========
    # 是否启用 Twitter 解析
    media_parser_twitter_enabled: bool = True
    # 是否启用 Pixiv 解析
    media_parser_pixiv_enabled: bool = True
    # 是否启用 E-hentai 解析
    media_parser_ehentai_enabled: bool = False  # 默认关闭
    # 是否启用 NGA 解析
    media_parser_nga_enabled: bool = True
    # 是否启用 JM 解析
    media_parser_jm_enabled: bool = False

    # ========== 群组控制 ==========
    # 控制模式：whitelist（白名单）/ blacklist（黑名单）
    media_parser_group_mode: Literal["whitelist", "blacklist"] = "blacklist"
    # 群组列表
    media_parser_group_list: Set[int] = set()

    # ========== 功能开关 ==========
    # 是否发送预览卡片
    media_parser_send_card: bool = True
    # 是否发送原始媒体
    media_parser_send_media: bool = True
    # 是否修改文件哈希
    media_parser_modify_hash: bool = True
    # 是否将视频动图转换为 GIF（如 Twitter 动图）
    media_parser_convert_to_gif: bool = True
    # 是否使用合并转发发送（减少刷屏）
    media_parser_forward_message: bool = False
    media_parser_forward_retry_times: int = 0
    media_parser_relay_enabled: bool = False
    media_parser_relay_source_user_id: Set[int] = set()
    media_parser_relay_target_group_ids: Set[int] = set()
    media_parser_relay_target_private_ids: Set[int] = set()
    # 转发多群时对图片注入不同随机字节，使各群哈希各异（缓解相同图片被去重的风控问题）
    media_parser_relay_unique_image: bool = False

    # ========== 网络设置 ==========
    # 请求超时时间（秒）
    media_parser_timeout: int = 30
    # 代理设置（可选）
    media_parser_proxy: str | None = None

    # ========== API 设置 ==========
    # Pixiv 图片镜像站（用于下载原图）
    media_parser_pixiv_mirror: str = "i.pixiv.re"
    # E-hentai Cookies（用于访问 exhentai 或赞助画廊，可选）
    # 格式: "ipb_member_id=xxx; ipb_pass_hash=xxx; igneous=xxx"
    media_parser_ehentai_cookies: str | None = None
    # NGA Cookies（访问 NGA API 必需）
    # 浏览器登录 NGA 后，F12 → Network → 复制 Cookie 头的值
    media_parser_nga_cookies: str | None = None

    # ========== 翻译设置 ==========
    # 翻译总开关
    media_parser_translate_enabled: bool = False
    # 各平台翻译开关（仅在总开关开启时生效）
    media_parser_translate_twitter: bool = True
    media_parser_translate_pixiv: bool = True
    media_parser_translate_ehentai: bool = True
    media_parser_translate_nga: bool = False  # NGA 基本是中文，默认关闭
    media_parser_translate_jm: bool = True
    # OpenAI 兼容 API 设置
    media_parser_translate_api_base: str = "https://api.openai.com/v1"
    media_parser_translate_api_key: str = ""
    media_parser_translate_model: str = "gpt-4o-mini"
    # 目标语言
    media_parser_translate_target_lang: str = "简体中文"

    # ========== 自动翻译设置 ==========
    # 自动翻译总开关（无需发送"翻译"关键词，自动触发）
    media_parser_auto_translate_enabled: bool = False
    # 各平台自动翻译开关（仅在自动翻译总开关开启时生效）
    media_parser_auto_translate_twitter: bool = True
    media_parser_auto_translate_pixiv: bool = True
    media_parser_auto_translate_ehentai: bool = True
    media_parser_auto_translate_nga: bool = False  # NGA 基本是中文，默认关闭
    media_parser_auto_translate_jm: bool = True
    # 自动翻译触发的最小字符数（排除链接、标签等无关内容后）
    media_parser_auto_translate_min_chars: int = 20


# 全局配置实例
_config: MediaParserConfig | None = None


def get_config() -> MediaParserConfig:
    """获取插件配置"""
    global _config
    if _config is None:
        _config = MediaParserConfig.model_validate(get_driver().config.model_dump())
    return _config
