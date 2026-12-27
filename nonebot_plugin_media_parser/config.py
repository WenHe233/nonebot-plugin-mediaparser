"""
配置模型定义

定义插件的所有配置项，支持通过 .env 文件或环境变量配置
"""

from typing import Literal, Set

from nonebot import get_driver
from pydantic import BaseModel, Field


class MediaParserConfig(BaseModel):
    """媒体解析器配置"""

    # ========== 模块开关 ==========
    # 是否启用 Twitter 解析
    media_parser_twitter_enabled: bool = True
    # 是否启用 Pixiv 解析
    media_parser_pixiv_enabled: bool = True
    # 是否允许解析 Pixiv R-18 / R-18G 作品（默认关闭，需管理员显式开启）
    media_parser_pixiv_r18_enabled: bool = False
    media_parser_pixiv_r18g_enabled: bool = False
    # 是否启用 E-hentai 解析
    media_parser_ehentai_enabled: bool = False  # 默认关闭
    # 是否启用 NGA 解析
    media_parser_nga_enabled: bool = True
    # 是否启用 JM 解析
    media_parser_jm_enabled: bool = False
    # 是否启用 magnet 链接解析（whatslink.info）
    media_parser_magnet_enabled: bool = True
    # 是否启用小红书解析
    media_parser_xiaohongshu_enabled: bool = True
    # 是否启用小黑盒解析
    media_parser_xiaoheihe_enabled: bool = True
    # 是否启用 GitHub 仓库解析
    media_parser_github_enabled: bool = True

    # ========== 群组控制 ==========
    # QQ（OneBot V11）群组控制模式：whitelist（白名单）/ blacklist（黑名单）
    media_parser_group_mode: Literal["whitelist", "blacklist"] = "blacklist"
    # QQ 群号列表
    media_parser_group_list: Set[int] = set()
    # Telegram 群组独立控制模式：whitelist（白名单）/ blacklist（黑名单）
    media_parser_telegram_group_mode: Literal["whitelist", "blacklist"] = "blacklist"
    # Telegram 群组/超级群组/话题群列表（负整数 chat_id，如 -1001234567890）
    media_parser_telegram_group_list: Set[int] = set()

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
    # OneBot WebSocket 单帧 JSON 最大负载预算（MiB，0 表示不限制；用于自动拆分超大合并转发并防止触发 NapCat Max payload size exceeded）
    media_parser_onebot_max_ws_payload_mb: int = Field(default=32, ge=0)
    # Telegram 普通会话（群组 / 超级群 / 话题群 / 非转发私聊）是否对媒体与文本启用防剧透遮罩（Spoiler）
    media_parser_telegram_spoiler: bool = False
    # 私聊来源转发（Relay）总开关（双端在线时支持 QQ <-> Telegram 跨平台同步转发）
    media_parser_relay_enabled: bool = False
    # QQ 私聊转发来源与目标
    media_parser_relay_source_user_id: Set[int] = set()
    media_parser_relay_target_group_ids: Set[int] = set()
    media_parser_relay_target_private_ids: Set[int] = set()
    # Telegram 私聊转发来源与目标（与 QQ 独立配置）
    media_parser_telegram_relay_source_user_id: Set[int] = set()
    media_parser_telegram_relay_target_group_ids: Set[int] = set()
    media_parser_telegram_relay_target_private_ids: Set[int] = set()
    # 转发多群时对图片注入不同随机字节，使各群哈希各异（缓解相同图片被去重的风控问题）
    media_parser_relay_unique_image: bool = False
    # Telegram 私聊来源转发（Relay）目标投递是否对媒体与文本启用防剧透遮罩（Spoiler）
    media_parser_telegram_relay_spoiler: bool = False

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
    # 小红书 Cookies（可选，默认免登录解析；云服务器 IP 频繁触发风控时可按需填写）
    media_parser_xiaohongshu_cookies: str | None = None
    # 小黑盒 Cookies（可选，默认免登录解析；高频触发频控时可填写 x_xhh_tokenid=...）
    media_parser_xiaoheihe_cookies: str | None = None
    # GitHub Personal Access Token（可选，仅页面未内联 README 需回退 REST API 时提升限额）
    media_parser_github_token: str | None = None

    # ========== 翻译设置 ==========
    # 翻译总开关
    media_parser_translate_enabled: bool = False
    # 各平台翻译开关（仅在总开关开启时生效）
    media_parser_translate_twitter: bool = True
    media_parser_translate_pixiv: bool = True
    media_parser_translate_ehentai: bool = True
    media_parser_translate_nga: bool = False  # NGA 基本是中文，默认关闭
    media_parser_translate_jm: bool = True
    media_parser_translate_xiaohongshu: bool = False  # 小红书基本是中文，默认关闭
    media_parser_translate_xiaoheihe: bool = False  # 小黑盒基本是中文，默认关闭
    # OpenAI 兼容 API 设置
    media_parser_translate_api_base: str = "https://api.openai.com/v1"
    media_parser_translate_api_key: str = ""
    media_parser_translate_model: str = "gpt-4o-mini"
    # 目标语言
    media_parser_translate_target_lang: str = "简体中文"

    # 图片翻译沿用翻译总开关、API 地址、密钥和目标语言。
    media_parser_translate_image_enabled: bool = True
    media_parser_translate_image_model: str = ""
    media_parser_translate_image_max_images: int = Field(default=10, ge=1)
    media_parser_translate_image_timeout: int = Field(default=120, ge=1)

    # ========== 自动翻译设置 ==========
    # 自动翻译总开关（无需发送"翻译"关键词，自动触发）
    media_parser_auto_translate_enabled: bool = False
    # 各平台自动翻译开关（仅在自动翻译总开关开启时生效）
    media_parser_auto_translate_twitter: bool = True
    media_parser_auto_translate_pixiv: bool = True
    media_parser_auto_translate_ehentai: bool = True
    media_parser_auto_translate_nga: bool = False  # NGA 基本是中文，默认关闭
    media_parser_auto_translate_jm: bool = True
    media_parser_auto_translate_xiaohongshu: bool = False
    media_parser_auto_translate_xiaoheihe: bool = False
    # 自动翻译触发的最小字符数（排除链接、标签等无关内容后）
    media_parser_auto_translate_min_chars: int = 20

    # ========== Magnet 解析 ==========
    # whatslink.info API 端点
    media_parser_magnet_api_base: str = "https://whatslink.info/api/v1/link"
    # screenshots 拼图最大张数
    media_parser_magnet_max_screenshots: int = 6
    # 拼图成品最大宽度（像素）
    media_parser_magnet_grid_max_width: int = 1600

    # ========== GitHub 解析 ==========
    # README 渲染图片最大高度（像素，0 表示不截断）
    media_parser_github_readme_max_height: int = Field(default=4500, ge=0)
    # README 渲染视口宽度（像素）
    media_parser_github_readme_width: int = Field(default=840, ge=400, le=1600)

    # ========== 速率限制 ==========
    # 总开关
    media_parser_rate_limit_enabled: bool = True
    # 单用户每小时最多解析次数（0 = 不限）
    media_parser_rate_limit_hourly: int = 8
    # 单用户每天最多解析次数（0 = 不限）
    media_parser_rate_limit_daily: int = 30
    # 单条消息最多可解析的链接数（0 = 不限）
    media_parser_rate_limit_per_message: int = 3
    # QQ（OneBot V11）与通用豁免用户名单（命中即不计数也不限制）
    media_parser_rate_limit_exempt_users: Set[int] = set()
    # QQ（OneBot V11）与通用豁免群名单（命中即不计数也不限制）
    media_parser_rate_limit_exempt_groups: Set[int] = set()
    # Telegram 独立豁免用户名单（正整数 user_id）
    media_parser_telegram_rate_limit_exempt_users: Set[int] = set()
    # Telegram 独立豁免群组名单（负整数 chat_id，如 -1001234567890）
    media_parser_telegram_rate_limit_exempt_groups: Set[int] = set()
    # relay 路径是否豁免速率限制
    media_parser_rate_limit_relay_exempt: bool = True
    # SQLite 持久化路径
    media_parser_rate_limit_db_path: str = "./data/media_parser/rate_limit.db"
    # 超额提示模板（支持变量 {user} {limit} {used} {reset_in} {dropped}，未知变量保留原样）
    media_parser_rate_limit_hourly_msg: str = (
        "@{user} 已达每小时解析上限 {limit} 次，{reset_in} 后可继续。"
    )
    media_parser_rate_limit_daily_msg: str = (
        "@{user} 已达今日解析上限 {limit} 次，{reset_in} 后可继续。"
    )
    media_parser_rate_limit_per_message_msg: str = (
        "单条消息最多解析 {limit} 个链接，已丢弃 {dropped} 个。"
    )


# 全局配置实例
_config: MediaParserConfig | None = None


def get_config() -> MediaParserConfig:
    """获取插件配置"""
    global _config
    if _config is None:
        _config = MediaParserConfig.model_validate(get_driver().config.model_dump())
    return _config
