# Nonebot 媒体解析插件

自动解析 Twitter、Pixiv、E-hentai、NGA、JM、Magnet 链接，生成预览卡片并发送媒体文件。

## 功能特性

- 🐦 **Twitter/X 解析**：支持推文、视频、动图、引用推文 (QRT)、回复解析，原生深色主题卡片
- 🎨 **Pixiv 解析**：支持插画、多图、Ugoira 动图（自动转 GIF）
- 📚 **E-hentai 解析**：支持画廊解析（支持 Cookies 访问 exhentai/赞助画廊），优先显示日文标题
- 💬 **NGA 解析**：支持帖子解析，显示首楼内容、附件图片，NGA 风格深色卡片
- 🈲 **JM 解析**：支持 `jm123456` 与专辑链接解析，返回封面、标题、标签，并单独发送标题文本
- 🧲 **Magnet 解析**：通过 [whatslink.info](https://whatslink.info) 查询资源名/大小/文件数，并将多张内容截图合成一张自适应网格图发送
- 🖼️ **预览卡片**：各平台专属模板 + 通用模板，自适应宽度
- 🌐 **翻译功能**：支持手动翻译与自动翻译，按平台独立开关，兼容 OpenAI 接口
- 📝 **图片翻译**：链接附带“翻译图片”，或回复图片、合并转发记录触发，按图片编号返回译文
- 🧩 **推特横向拼图**：链接附带“横向拼图”，卡片完整横排，并额外发送无缝拼接图
- 📦 **合并转发**：可配置合并转发模式，避免刷屏（含超时保护，防止大文件重复发送）
- 📨 **私聊来源转发**：支持指定来源 QQ，转发到指定群聊/私聊，媒体自动改 hash
- 🚦 **速率限制**：用户级滑动窗口配额（小时/日）+ 单条消息链接数上限 + 群/用户豁免名单 + SQLite 持久化；超额提示模板可定制
- 🔒 **防屏蔽处理**：自动修改文件哈希，降低屏蔽风险
- ⚙️ **灵活配置**：支持模块开关、黑白名单、GIF 转换开关等
- 🧩 **高可扩展性**：统一解析器接口，添加新平台仅需 4 步

## 安装

### 方式一：作为插件集成到现有 Bot

如果你已经维护一个 Nonebot2 项目，可以将此项目作为插件安装：

1. **克隆并安装**：
   ```bash
   # 在你的 bot 项目根目录下
   git clone https://gitea.wen-he.icu:65000/Wen_He/nonebot-plugin-mediaparser
   cd nonebot-plugin-media-parser
   pip install .
   ```

2. **加载插件**：
   在你的 `pyproject.toml` 中添加：
   ```toml
   [tool.nonebot]
   plugins = ["nonebot_plugin_media_parser"]
   ```
   或者在 `bot.py` 中添加：
   ```python
   nonebot.load_plugin("nonebot_plugin_media_parser")
   ```

### 方式二：独立部署 (Docker)

如果你想单独运行此插件作为 Bot：

1. **克隆仓库**：
   ```bash
   git clone https://gitea.wen-he.icu:65000/Wen_He/nonebot-plugin-mediaparser
   cd nonebot-plugin-media-parser
   ```

2. **配置**：
   ```bash
   cp .env.example .env
   # 编辑 .env 填入必要的配置（如 Cookies）
   ```

   国内网络构建时可在 `.env` 中启用镜像源：

   ```env
   MEDIA_PARSER_BUILD_USE_CN_MIRROR=true
   ```

   该开关会同时切换 Debian APT、PyPI 与 Playwright 浏览器下载源；对应地址可通过
   `MEDIA_PARSER_BUILD_APT_MIRROR`、`MEDIA_PARSER_BUILD_PYPI_INDEX_URL` 和
   `MEDIA_PARSER_BUILD_PLAYWRIGHT_DOWNLOAD_HOST` 单独覆盖。关闭开关则使用官方源。

3. **启动**：
   ```bash
   docker compose up -d --build
   ```

4. **查看日志**：
   ```bash
   docker compose logs -f nonebot
   ```

普通安装方式下，插件使用 NoneBot 的统一日志输出；日志文件与轮转策略由 Bot
项目自身的 Loguru/NoneBot 配置管理。解析完全失败时，聊天中只返回简短原因，
详细的失败阶段和异常堆栈记录在统一日志中。

### 字体与正文渲染

卡片会按标题、正文、译文、引用和回复中的字符下载所需字体，并缓存在运行目录的
`data/fonts/`。字体包括思源黑体、Noto 专项字体和彩色 Emoji、Plangothic 扩展汉字字体，
以及用于最后回退的 Unifont。代码块保留等宽字体，并使用相同的补充字体。

首次遇到新的文字种类时需要联网下载字体；缓存完整后，同类内容可离线渲染。
Docker Compose 已挂载 `./data:/app/data`，重建容器后仍会复用字体。
普通插件安装也需要保留 Bot 运行目录下的 `data/fonts/`。下载只请求固定字体文件，
不会把正文发送给字体服务。

字体文件按固定版本、SHA256 和实际字符映射校验。损坏缓存会重新下载，网络失败会
进入冷却期；目录不可写或字体下载失败时，卡片继续使用已有字体，原因记录在日志中。
私用字符、未分配码位及字体尚未支持的新 Emoji 或变体序列仍可能无法显示。

NGA 正文只解释支持的标签，普通方括号、未知标签和不完整标签保留原文。
代码块内的标签和图片地址按文字显示。正文翻译只发送提取后的文字，不包含内联图片。

## 配置

复制 `.env.example` 为 `.env` 并根据需要修改：

```env
# 模块开关
MEDIA_PARSER_TWITTER_ENABLED=true
MEDIA_PARSER_PIXIV_ENABLED=true
# Pixiv 成人内容默认关闭，按需分别开启
MEDIA_PARSER_PIXIV_R18_ENABLED=false
MEDIA_PARSER_PIXIV_R18G_ENABLED=false
MEDIA_PARSER_EHENTAI_ENABLED=false
MEDIA_PARSER_NGA_ENABLED=true
MEDIA_PARSER_JM_ENABLED=false
MEDIA_PARSER_MAGNET_ENABLED=true

# 群组控制（whitelist / blacklist）
MEDIA_PARSER_GROUP_MODE=blacklist
MEDIA_PARSER_GROUP_LIST=[]

# 功能开关
MEDIA_PARSER_SEND_CARD=true
MEDIA_PARSER_SEND_MEDIA=true
MEDIA_PARSER_MODIFY_HASH=true
MEDIA_PARSER_CONVERT_TO_GIF=true
MEDIA_PARSER_FORWARD_MESSAGE=false
MEDIA_PARSER_RELAY_ENABLED=false
MEDIA_PARSER_RELAY_SOURCE_USER_ID=[]
MEDIA_PARSER_RELAY_TARGET_GROUP_IDS=[]
MEDIA_PARSER_RELAY_TARGET_PRIVATE_IDS=[]

# 网络设置
MEDIA_PARSER_TIMEOUT=30
MEDIA_PARSER_PROXY=

# API 设置
MEDIA_PARSER_PIXIV_MIRROR=i.pixiv.re
MEDIA_PARSER_EHENTAI_COOKIES=
# 公开帖可留空；登录可见或权限帖需要。HTTP 图片回退始终不携带 Cookie。
MEDIA_PARSER_NGA_COOKIES=

# 翻译设置
MEDIA_PARSER_TRANSLATE_ENABLED=false
MEDIA_PARSER_TRANSLATE_TWITTER=true
MEDIA_PARSER_TRANSLATE_PIXIV=true
MEDIA_PARSER_TRANSLATE_EHENTAI=true
MEDIA_PARSER_TRANSLATE_NGA=false
MEDIA_PARSER_TRANSLATE_JM=true
MEDIA_PARSER_TRANSLATE_API_BASE=https://api.openai.com/v1
MEDIA_PARSER_TRANSLATE_API_KEY=
MEDIA_PARSER_TRANSLATE_MODEL=gpt-4o-mini
MEDIA_PARSER_TRANSLATE_TARGET_LANG=简体中文
MEDIA_PARSER_TRANSLATE_IMAGE_ENABLED=true
MEDIA_PARSER_TRANSLATE_IMAGE_MODEL=
MEDIA_PARSER_TRANSLATE_IMAGE_MAX_IMAGES=10
MEDIA_PARSER_TRANSLATE_IMAGE_TIMEOUT=120

# 自动翻译设置
MEDIA_PARSER_AUTO_TRANSLATE_ENABLED=false
MEDIA_PARSER_AUTO_TRANSLATE_TWITTER=true
MEDIA_PARSER_AUTO_TRANSLATE_PIXIV=true
MEDIA_PARSER_AUTO_TRANSLATE_EHENTAI=true
MEDIA_PARSER_AUTO_TRANSLATE_NGA=false
MEDIA_PARSER_AUTO_TRANSLATE_JM=true
MEDIA_PARSER_AUTO_TRANSLATE_MIN_CHARS=20

# Magnet 解析（whatslink.info）
MEDIA_PARSER_MAGNET_API_BASE=https://whatslink.info/api/v1/link
MEDIA_PARSER_MAGNET_MAX_SCREENSHOTS=6
MEDIA_PARSER_MAGNET_GRID_MAX_WIDTH=1600

# 速率限制
MEDIA_PARSER_RATE_LIMIT_ENABLED=true
MEDIA_PARSER_RATE_LIMIT_HOURLY=8
MEDIA_PARSER_RATE_LIMIT_DAILY=30
MEDIA_PARSER_RATE_LIMIT_PER_MESSAGE=3
MEDIA_PARSER_RATE_LIMIT_EXEMPT_USERS=[]
MEDIA_PARSER_RATE_LIMIT_EXEMPT_GROUPS=[]
MEDIA_PARSER_RATE_LIMIT_RELAY_EXEMPT=true
MEDIA_PARSER_RATE_LIMIT_DB_PATH=./data/media_parser/rate_limit.db
MEDIA_PARSER_RATE_LIMIT_HOURLY_MSG="@{user} 已达每小时解析上限 {limit} 次，{reset_in} 后可继续。"
MEDIA_PARSER_RATE_LIMIT_DAILY_MSG="@{user} 已达今日解析上限 {limit} 次，{reset_in} 后可继续。"
MEDIA_PARSER_RATE_LIMIT_PER_MESSAGE_MSG="单条消息最多解析 {limit} 个链接，已丢弃 {dropped} 个。"
```

## 使用

直接发送支持的链接即可自动解析：

- **Twitter**：`https://twitter.com/user/status/123456789` 或 `https://x.com/...`（支持 vxtwitter / fxtwitter / fixupx 链接）
- **Pixiv**：`https://www.pixiv.net/artworks/123456789`（支持 phixiv 镜像链接；R-18/R-18G 需分别开启对应配置）
- **E-hentai**：`https://e-hentai.org/g/123456/abcdef1234/`（支持 exhentai）
- **NGA**：`https://bbs.nga.cn/read.php?tid=12345678`（支持 ngabbs.com / nga.178.com）
- **JM**：`jm123456` 或 `https://18comic.xxx/album/123456`（支持大小写 `JM`）
- **Magnet**：`magnet:?xt=urn:btih:<hash>...`，调用 [whatslink.info](https://whatslink.info) 获取资源信息与内容截图，返回卡片 + 自适应网格拼图

### Pixiv 成人内容

- R-18 与 R-18G 使用两个独立开关，默认均关闭；开启后卡片会显示对应分级标识。
- 成人作品通过 Pixiv 匿名详情中的公开缩略图信息派生各页地址，再使用 `MEDIA_PARSER_PIXIV_MIRROR` 下载，不需要 Pixiv 登录或 Cookies。
- 成人 Ugoira 在匿名状态下无法取得帧延迟元数据，因此会安全降级为静态首帧；普通 Ugoira 仍按配置转换为 GIF。
- 仅登录可见、私密或已删除作品不会尝试绕过访问限制。

### Twitter 引用、转推与回复

卡片会沿明确的引用、转推和回复关系补齐上下文，包括引用中的引用、转推中的引用，
以及被引用推文的回复链。各层纵向排列，标明来源账号和关系，不会越嵌套越窄。
已取得的正文、译文和预览图都会保留；无法读取、重复引用或未展开的部分会显示提示和原推链接。

主推回复链最多回溯 10 层，其他关系最多展开 5 层，每次最多保留 30 个上下文节点、
发起 20 次额外请求，上下文获取总时限为 30 秒。同一推文只补查一次，部分获取失败不影响主推卡片。
上下文正文沿用手动或自动翻译设置，同一推文的相同正文只翻译一次。

### 翻译用法

- **手动翻译**：消息中包含“翻译”关键词并携带链接，例如：`翻译 https://x.com/...`
- **自动翻译**：开启 `MEDIA_PARSER_AUTO_TRANSLATE_ENABLED=true` 后，满足平台开关与最小字符数阈值时自动触发
- **触发条件**：翻译总开关开启、配置了 `MEDIA_PARSER_TRANSLATE_API_KEY`、对应平台翻译开关开启

### 图片翻译

先开启 `MEDIA_PARSER_TRANSLATE_ENABLED=true` 并填写 API 地址和密钥，然后使用：

- `翻译图片 https://x.com/用户/status/推文ID`：翻译解析器下载的原图，正文继续遵循自动翻译设置。
- 回复任意图片或合并转发记录发送 `翻译图片`：按出现顺序返回“图片 1”“图片 2”等译文；也支持图片和关键词一起发送。
- 回复聊天记录时，预览卡片、原图和拼接图都属于待翻译图片；完全重复的图片只翻译一次。
- 同条消息含链接时优先处理链接里的图片，否则处理当前附图或回复内容。两个关键词可组合，例如 `翻译图片 横向拼图 https://x.com/用户/status/推文ID`。

图片翻译受翻译总开关和 `MEDIA_PARSER_TRANSLATE_IMAGE_ENABLED` 控制，各平台的正文翻译开关不影响它。
`MEDIA_PARSER_TRANSLATE_IMAGE_MODEL` 留空时继承正文翻译模型，API 地址、密钥和目标语言也沿用现有配置。
默认每条消息最多翻译 10 张图片，跨链接累计；每张模型请求超时 120 秒，最多同时处理两张。
聊天记录最多展开三层、100 个消息节点，超出部分会提示跳过。

图片会按实际格式解码、校正方向，并在需要时压缩到最长边 4096 像素、上传大小 8 MiB 以内；原始输入最大 32 MiB、4000 万像素，动图只翻译首帧。回复图片的网络下载累计上限为 128 MiB。
未识别到文字、已是目标语言、无法辨识以及单图失败都会单独说明，其他图片仍继续处理。
关闭 `MEDIA_PARSER_SEND_MEDIA` 后仍可翻译，但不会发送原图。E-hentai 和 JM 翻译当前解析器取得的封面。

DeepSeek 官方支持标准 Chat Completions 的 `image_url` Base64 输入，本功能不需要单独上传文件。
截至 2026-09-19，官方图像理解示例使用 `deepseek-flash`，详见[DeepSeek 图像理解文档](https://api-docs.deepseek.com/zh-cn/guides/vision/)。
配置示例：

```env
MEDIA_PARSER_TRANSLATE_ENABLED=true
MEDIA_PARSER_TRANSLATE_API_BASE=https://api.deepseek.com
MEDIA_PARSER_TRANSLATE_API_KEY=填写你的密钥
MEDIA_PARSER_TRANSLATE_IMAGE_ENABLED=true
MEDIA_PARSER_TRANSLATE_IMAGE_MODEL=deepseek-flash
```

正文模型继续由 `MEDIA_PARSER_TRANSLATE_MODEL` 指定。图片模型不支持视觉输入、认证失败或限流时，聊天中会返回对应原因。
链接翻译沿用现有链接配额；不带链接的图片或回复翻译按一次请求计数，沿用用户、群组和私聊转发豁免。

### 推特横向拼图

发送 `横向拼图 https://x.com/用户/status/推文ID`，可将本条推文的两张或更多静态图片按原顺序等高、无缝拼接。
图片保持比例，不裁切、不放大小图，成品为最长边不超过 4096 像素的 PNG。
卡片完整显示拼图，原图和额外拼接图遵循 `MEDIA_PARSER_SEND_MEDIA`，卡片遵循 `MEDIA_PARSER_SEND_CARD`。
不带关键词时保留原有网格布局；单图、混合视频、动图或原图下载不完整时会提示，并保留正常解析结果。
组合“翻译图片”时翻译各张原图，额外生成的拼图不会再次计入本次翻译。

### 私聊来源转发

- **启用转发**：`MEDIA_PARSER_RELAY_ENABLED=true`
- **来源账号**：`MEDIA_PARSER_RELAY_SOURCE_USER_ID=[123456789,987654321]`
- **目标列表**：`MEDIA_PARSER_RELAY_TARGET_GROUP_IDS=[111111,222222]`、`MEDIA_PARSER_RELAY_TARGET_PRIVATE_IDS=[333333]`
- **转发规则**：来源私聊消息若命中可解析链接，则转发原消息并附带解析结果；若未命中则直接转发原消息
- **媒体处理**：原消息中图片/视频/语音会先改 hash 再转发

发送失败或部分目标失败时，会向来源会话返回提示。超时或连接中断表示发送结果未知，
不会自动重试或拆成逐条补发，以免重复发送；明确失败时按配置执行重试。

### 速率限制

防止单个用户/群体高频解析占用第三方 API 配额。

- **计数语义**：按链接计数；同一消息内 `(平台, 资源ID)` 去重；全局按用户（跨群累加）；所有平台合并；滑动窗口（最近 1h / 24h）
- **平台开关**：禁用平台不占用单条消息上限和用户配额；已启用平台在开始解析时计数，解析失败仍计数
- **三类上限**：每小时 (`HOURLY`)、每日 (`DAILY`)、单条消息链接数 (`PER_MESSAGE`)。任一值设为 `0` 表示该类不限制
- **豁免**：`EXEMPT_USERS` 或 `EXEMPT_GROUPS` **任一命中即豁免**全部三类上限
- **Relay 路径**：`RATE_LIMIT_RELAY_EXEMPT=true`（默认）使来源私聊转发路径不受速率限制
- **持久化**：SQLite，默认 `./data/media_parser/rate_limit.db`，自动建表/清理；DB 故障时 fail-open 放行
- **超额提示**：三类上限分别可定制模板，可用变量：`{user}` 用户昵称、`{user_id}` 用户 QQ、`{limit}` 上限值、`{used}` 当前已用、`{reset_in}` 距离 +1 的剩余时间（人类可读）、`{dropped}` 本次被丢弃的链接数。未知变量会保留原样，可在模板中写 `[CQ:at,qq={user_id}]` 进行真实 @提及

## 项目结构

```
nonebot-plugin-media-parser/
├── bot.py                          # Nonebot 入口
├── pyproject.toml                  # 项目配置
├── Dockerfile                      # Docker 构建
├── docker-compose.yml              # Docker 编排
├── .env.example                    # 配置示例
└── nonebot_plugin_media_parser/
    ├── __init__.py                 # 插件入口 & 消息处理
    ├── config.py                   # 配置模型
    ├── core/
    │   ├── card_generator.py       # 卡片生成（模板路由）
    │   ├── link_router.py          # 链接识别 & 解析器路由
    │   ├── media_processor.py      # 哈希修改 & 文件处理
    │   ├── permission.py           # 权限 & 平台开关检查
    │   ├── rate_limit.py           # 速率限制（SQLite 滑动窗口）
    │   ├── relay.py                # 私聊来源转发
    │   └── translator.py           # 翻译器（OpenAI 兼容）
    ├── parsers/
    │   ├── base.py                 # 解析器基类
    │   ├── twitter.py              # Twitter 解析器
    │   ├── pixiv.py                # Pixiv 解析器
    │   ├── ehentai.py              # E-hentai 解析器
    │   ├── nga.py                  # NGA 解析器
    │   ├── jm.py                   # JM 解析器
    │   └── magnet.py               # Magnet 解析器（whatslink.info）
    ├── models/
    │   └── media.py                # MediaInfo / MediaFile 数据模型
    ├── templates/
    │   ├── card.html.jinja2        # 通用卡片模板
    │   ├── card.css
    │   ├── twitter_card.html.jinja2 # Twitter 专用模板
    │   ├── twitter_card.css
    │   ├── nga_card.html.jinja2    # NGA 专用模板
    │   └── nga_card.css
    └── utils/
        └── video.py                # MP4 → GIF 转换
```

## 添加新平台解析

本插件采用统一的解析器接口设计，添加一个新平台只需以下 4 步：

### 1. 创建解析器

在 `parsers/` 目录下新建文件，继承 `BaseParser` 并实现两个方法：

```python
# parsers/mysite.py
from ..models.media import MediaFile, MediaInfo
from .base import BaseParser

class MySiteParser(BaseParser):
    platform = "mysite"

    async def parse(self, resource_id: str) -> MediaInfo:
        """调用 API 获取数据，返回统一的 MediaInfo"""
        # 请求 API、解析数据...
        return MediaInfo(
            platform=self.platform,
            resource_id=resource_id,
            url=f"https://mysite.com/{resource_id}",
            title="...",
            description="...",
            author="...",
            # ... 更多字段见 models/media.py
        )

    async def download_media(self, media_info: MediaInfo) -> list[MediaFile]:
        """下载媒体文件，返回 MediaFile 列表"""
        # 下载文件...
        return [MediaFile(filename="...", data=b"...", media_type="image")]
```

### 2. 注册链接路由

在 `core/link_router.py` 中添加 URL 匹配正则和解析器映射：

```python
# PATTERNS 字典中添加
"mysite": [
    re.compile(r"(?:https?://)?(?:www\.)?mysite\.com/post/(\d+)"),
],

# _get_parser_map() 中添加
from ..parsers.mysite import MySiteParser
cls._parser_map["mysite"] = MySiteParser
```

### 3. 添加配置开关

```python
# config.py — 添加配置项
media_parser_mysite_enabled: bool = True

# core/permission.py — 添加到 platform_config_map
"mysite": self.config.media_parser_mysite_enabled,
```

### 4.（可选）创建专用卡片模板

如果通用模板无法满足需求，可以在 `templates/` 下新建专用模板，并在 `card_generator.py` 的 `generate()` 方法中添加平台路由：

```python
if media_info.platform == "mysite":
    return await self._generate_mysite(media_info)
```

> 如果不需要专用模板，通用模板会自动处理标题、描述、作者、统计数据、标签等常见字段，无需额外改动。

## 许可证

MIT License
