# Nonebot 媒体解析插件

自动解析 Twitter、Pixiv、E-hentai、NGA、JM、Magnet、小红书、小黑盒、GitHub 链接，生成预览卡片并发送媒体文件。原生支持 **OneBot V11（QQ）** 与 **Telegram Bot** 双适配器。

## 功能特性

- 🤖 **双平台适配**：同时支持 **OneBot V11（QQ）** 与 **Telegram Bot**（私聊、普通群、超级群、Forum Topic 话题群），可单端或双端并行部署
- 🐦 **Twitter/X 解析**：支持推文、视频、动图、引用推文 (QRT)、回复解析，原生深色主题卡片
- 🎨 **Pixiv 解析**：支持插画、多图、Ugoira 动图（自动转 GIF）
- 📚 **E-hentai 解析**：支持画廊解析（支持 Cookies 访问 exhentai/赞助画廊），优先显示日文标题
- 💬 **NGA 解析**：支持帖子解析，显示首楼内容、附件图片，NGA 风格深色卡片
- 🈲 **JM 解析**：支持 `jm123456` 与专辑链接解析，返回封面、标题、标签，并单独发送标题文本
- 🧲 **Magnet 解析**：通过 [whatslink.info](https://whatslink.info) 查询资源名/大小/文件数，并将多张内容截图合成一张自适应网格图发送
- 📕 **小红书解析**：免登录优先解析图文/视频主贴（支持 `xhslink.com` 短链与分享详情链），配备小红书专属深色卡片并优先获取无水印高清原图/视频
- 🎮 **小黑盒解析**：免登录优先解析社区主贴（支持分享链与帖子直链），参照 NGA 风格渲染深色图文混排卡片并还原原图发送
- 🐙 **GitHub 解析**：免登录解析仓库主页（含 `/tree/<分支>`）与 `/releases` 链接，返回官方 OpenGraph 预览图 + 深色 GitHub 风格 README 图片（支持高度上限渐隐截断）
- 🖼️ **预览卡片**：各平台专属模板 + 通用模板，自适应宽度
- 🌐 **翻译功能**：支持手动翻译与自动翻译，按平台独立开关，兼容 OpenAI 接口
- 📝 **图片翻译**：链接附带“翻译图片”，或附图、回复图片/相册/合并转发记录触发，按图片编号返回译文
- 🧩 **推特横向拼图**：链接附带“横向拼图”，卡片完整横排，并额外发送无缝拼接图
- 📦 **合并转发与相册聚合**：OneBot 支持合并转发防刷屏（含超时保护、单帧 WebSocket 负载保护与自动分批拆分，防止大体积多图/长图触发 NapCat `Max payload size exceeded` 断连）；Telegram 自动将多图/视频聚合为原生相册（`sendMediaGroup`），超限图片自动无损转为原文件发送
- 🫣 **Telegram 防剧透遮罩（Spoiler）**：提供普通会话（`MEDIA_PARSER_TELEGRAM_SPOILER`）与私聊来源转发（`MEDIA_PARSER_TELEGRAM_RELAY_SPOILER`）两项独立开关，可同时为图片、视频、动图以及文本/标题添加原生模糊遮罩
- 📨 **双端独立与跨平台私聊转发（Cross-Platform Relay）**：QQ 与 Telegram 分别拥有独立的群黑白名单、转发来源/目标及限速豁免配置；双端同时在线时，QQ 私聊触发转发（含实时转发与 `合并转发`…`end` 录制模式）可同时同步到 QQ 群/私聊与 Telegram 群/私聊（反之亦然），且链接与图片翻译仅执行一次
- 🚦 **速率限制**：用户级滑动窗口配额（小时/日）+ 单条消息链接数上限 + QQ/Telegram 独立群与用户豁免名单 + SQLite 持久化；超额提示模板可定制
- 🔒 **防屏蔽处理**：自动修改文件哈希，降低屏蔽风险
- ⚙️ **灵活配置**：支持模块开关、黑白名单、GIF 转换开关等
- 🧩 **高可扩展性**：统一解析器接口，添加新平台仅需 4 步

## 安装

### 方式一：作为插件集成到现有 Bot

如果你已经维护一个 Nonebot2 项目，可以将此项目作为插件安装：

1. **克隆并安装**：
   ```bash
   # 在你的 bot 项目根目录下
   git clone https://github.com/WenHe233/nonebot-plugin-mediaparser
   cd nonebot-plugin-mediaparser
   pip install .
   ```

2. **加载插件**：
   在你的 `pyproject.toml` 中添加：
   ```toml
   [tool.nonebot]
   plugins = ["nonebot_plugin_media_parser"]
   ```
   或者在 `bot.py` 中注册所需适配器（OneBot V11 / Telegram）并加载插件：
   ```python
   nonebot.load_plugin("nonebot_plugin_media_parser")
   ```
   > 若接入 Telegram Bot，请确保 `.env` 的 `DRIVER` 中包含 `~httpx`（例如 `DRIVER=~fastapi+~httpx+~websockets`）。

### 方式二：独立部署 (Docker)

如果你想单独运行此插件作为 Bot（内置 OneBot V11 与 Telegram 双适配器入口）：

1. **克隆仓库**：
   ```bash
   git clone https://github.com/WenHe233/nonebot-plugin-mediaparser
   cd nonebot-plugin-mediaparser
   ```

2. **配置**：
   ```bash
   cp .env.example .env
   # 编辑 .env 填入必要的配置（如 TELEGRAM_BOTS、Cookies、翻译密钥等）
   ```

3. **启动服务（二选一）**：

   - **方式 A：直接使用 GitHub Actions 预构建镜像（推荐）**
     ```bash
     docker compose pull && docker compose up -d
     ```
     默认使用 `ghcr.io/wenhe233/nonebot-plugin-mediaparser:latest`，也可通过环境变量 `MEDIA_PARSER_IMAGE` 指定镜像标签。

   - **方式 B：本地构建镜像并启动**
     ```bash
     docker compose up -d --build
     ```
     国内网络构建时可在 `.env` 中启用镜像源：
     ```env
     MEDIA_PARSER_BUILD_USE_CN_MIRROR=true
     ```
     该开关会同时切换 Debian APT、PyPI 与 Playwright 浏览器下载源；对应地址可通过
     `MEDIA_PARSER_BUILD_APT_MIRROR`、`MEDIA_PARSER_BUILD_PYPI_INDEX_URL` 和
     `MEDIA_PARSER_BUILD_PLAYWRIGHT_DOWNLOAD_HOST` 单独覆盖。关闭开关则使用官方源。

4. **查看日志**：
   ```bash
   docker compose logs -f nonebot
   ```

普通安装方式下，插件使用 NoneBot 的统一日志输出；日志文件与轮转策略由 Bot
项目自身的 Loguru/NoneBot 配置管理。解析完全失败时，聊天中只返回简短原因，
详细的失败阶段和异常堆栈记录在统一日志中。

## Telegram Bot 接入与使用说明

### 1. 创建机器人并关闭群隐私模式

1. 在 Telegram 中联系 `@BotFather`，发送 `/newbot` 创建机器人并获取 Bot Token。
2. **关键步骤（群聊自动解析必做）**：Telegram Bot 默认开启群隐私模式（Group Privacy Mode），在群组中仅能收到 `/` 命令或回复 Bot 的消息，无法监听普通链接消息。请任选一种方式放开权限：
   - 在 `@BotFather` 中发送 `/setprivacy` → 选择你的机器人 → 选择 **`Disable`**（若机器人已在群内，建议重新拉入群组以确保生效）；
   - 或直接将机器人设为目标群组的**管理员**。

### 2. `.env` 配置

在 `.env` 中填入 Telegram 适配器配置（未配置 `TELEGRAM_BOTS` 时不会启动 Telegram 连接，不影响纯 OneBot 部署）：

```env
# 需包含 ~httpx 驱动以供 Telegram 适配器发起请求
DRIVER=~fastapi+~httpx+~websockets

# Telegram Bot 列表（JSON 数组格式，支持配置多个 Bot）
TELEGRAM_BOTS='[{"token": "123456789:ABCDEF..."}]'

# Telegram API 代理（可选，国内服务器部署通常需要）
TELEGRAM_PROXY=http://127.0.0.1:7890

# Webhook 地址（可选；留空默认使用 Polling 长轮询模式）
TELEGRAM_WEBHOOK_URL=
```

### 3. 支持的会话与专属 `MEDIA_PARSER_TELEGRAM_*` 配置

- **支持会话类型**：私聊（Private）、普通群组（Group）、超级群组（Supergroup）以及开启话题的超级群组（Forum Topic，自动识别并携带 `message_thread_id` 回复至对应话题）。同时支持提取富文本超链接（`text_link`）中的隐藏 URL。
- **Telegram 独立配置项（与 QQ 配置完全解耦）**：Telegram 群组与超级群组的 `chat_id` 为**负整数**（例如 `-1001234567890`），私聊用户 ID 为**正整数**：
  - `MEDIA_PARSER_TELEGRAM_GROUP_MODE` / `MEDIA_PARSER_TELEGRAM_GROUP_LIST=[-1001234567890]`（Telegram 专属群组黑白名单，独立于 QQ 的 `MEDIA_PARSER_GROUP_MODE` / `MEDIA_PARSER_GROUP_LIST`）
  - `MEDIA_PARSER_TELEGRAM_RATE_LIMIT_EXEMPT_USERS=[123456789]` / `MEDIA_PARSER_TELEGRAM_RATE_LIMIT_EXEMPT_GROUPS=[-1001234567890]`（Telegram 专属限速豁免用户与群组）
  - `MEDIA_PARSER_TELEGRAM_RELAY_SOURCE_USER_ID=[123456789]`（允许触发 Telegram 私聊来源转发的用户 ID）
  - `MEDIA_PARSER_TELEGRAM_RELAY_TARGET_GROUP_IDS=[-1001234567890]` / `MEDIA_PARSER_TELEGRAM_RELAY_TARGET_PRIVATE_IDS=[987654321]`（Telegram 转发目标群组与目标私聊 ID，与 QQ 目标列表彻底分离）

### 4. Telegram 原生消息与媒体特性

- **多图/视频相册自动合并（`sendMediaGroup`）**：单次解析包含多张图片或视频时，自动按每组最多 10 项聚合为原生相册发送；若相册发送异常会自动回退为逐条发送。
- **超限图片无损转文件（`Document` 自动降级）**：当预览卡片（如超长 Twitter 引用/回复链、NGA 长帖、横向拼图）或高清原图超出 Telegram Photo 限制（体积 `> 10 MiB`、`宽 + 高 > 10000` 或长宽比 `> 20`）时，自动降级为无损 `Document` 原文件发送，避免压缩糊图或 `PHOTO_INVALID_DIMENSIONS` 发送失败。
- **动图内联播放（`Animation`）**：GIF 以及转换后的 Twitter 动图 / Pixiv Ugoira 均以 `Animation` 发送并支持聊天内自动循环播放；若关闭 `MEDIA_PARSER_CONVERT_TO_GIF` 或转换失败，直接以无损 MP4 `Animation` 发送。
- **图片与相册翻译（`翻译图片`）**：支持在发送图片、原图文件（`Document`）或多图相册时附带 `翻译图片`，也支持回复单张图片或相册中的任意一张图片发送 `翻译图片`（自动还原并按序翻译整组相册图片）。
- **Telegram 私聊转发与 QQ 双向跨平台同步（Relay）**：开启 `MEDIA_PARSER_RELAY_ENABLED=true` 后：
  - **单端与双端跨平台桥接**：在双适配器同时在线的实例中，从 QQ 私聊（匹配 `MEDIA_PARSER_RELAY_SOURCE_USER_ID`）触发转发时，会自动同步投递至已配置的 QQ 目标（`MEDIA_PARSER_RELAY_TARGET_*`）**以及** Telegram 目标（`MEDIA_PARSER_TELEGRAM_RELAY_TARGET_*`，支持仅配置 Telegram 目标实现 QQ → Telegram 桥接）；反之从 Telegram 私聊（匹配 `MEDIA_PARSER_TELEGRAM_RELAY_SOURCE_USER_ID`）触发转发时，也会同时同步至 Telegram 目标与 QQ 目标。
  - **单次解析复用**：跨平台同步转发时，消息中的链接解析、卡片渲染、媒体下载与 `翻译图片` 均**仅调用一次**，随后分别生成 OneBot 消息段与 Telegram 原生相册/卡片投递至两端目标；异常反馈会自动带 `TG群`/`TG私聊` 或 `QQ群`/`QQ私聊` 前缀汇总回发给触发者。
  - **实时转发与合并录制模式**：支持普通消息实时转发，以及发送 `合并转发` 进入录制状态、连续发送多条消息后发送 `end` 按序批量投递至双端所有目标会话（均支持 `MEDIA_PARSER_MODIFY_HASH` 与 `MEDIA_PARSER_RELAY_UNIQUE_IMAGE`）。
- **防剧透模糊遮罩（Spoiler 独立双开关）**：
  - `MEDIA_PARSER_TELEGRAM_SPOILER`（默认 `false`）：仅作用于普通 Telegram 会话（群聊、超级群、Forum Topic 话题群、非 Relay 私聊）的链接解析与 `翻译图片` 输出。
  - `MEDIA_PARSER_TELEGRAM_RELAY_SPOILER`（默认 `false`）：作用于所有投递至 Telegram Relay 目标会话的内容（含 Telegram 私聊触发及 QQ 私聊跨平台同步至 Telegram 的原消息、`合并转发`…`end` 录制消息、附带链接解析与图片翻译结果）；即使关闭此开关，来源消息自身已带的媒体/文本遮罩也会原样保留。
  - 开启对应开关后，所有 `Photo`（预览卡片、原图、横向拼图）、`Video`、`Animation`（GIF/MP4）及相册分项均附加媒体遮罩（`has_spoiler=true`，超限自动降级的无损 `Document` 文件保持原样发送），独立文本与媒体标题（如画廊标题、功能提示、`翻译图片` 译文及转发消息文本，含自动展开保留的 `text_link` 隐藏链接）均附加 `Spoiler` 文本遮罩；回发给触发者的录制状态、速率限制与异常汇总提示保持明文以便直接阅读。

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
# Telegram 适配器配置（可选）
# TELEGRAM_BOTS='[{"token": "123456789:ABCDEF..."}]'
# TELEGRAM_PROXY=http://127.0.0.1:7890
# TELEGRAM_WEBHOOK_URL=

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
MEDIA_PARSER_XIAOHONGSHU_ENABLED=true
MEDIA_PARSER_XIAOHEIHE_ENABLED=true
MEDIA_PARSER_GITHUB_ENABLED=true

# 群组控制（QQ 与 Telegram 独立配置；Telegram 群组使用负数 chat_id，如 -1001234567890）
MEDIA_PARSER_GROUP_MODE=blacklist
MEDIA_PARSER_GROUP_LIST=[]
MEDIA_PARSER_TELEGRAM_GROUP_MODE=blacklist
MEDIA_PARSER_TELEGRAM_GROUP_LIST=[]

# 功能开关与跨平台私聊转发
MEDIA_PARSER_SEND_CARD=true
MEDIA_PARSER_SEND_MEDIA=true
MEDIA_PARSER_MODIFY_HASH=true
MEDIA_PARSER_CONVERT_TO_GIF=true
MEDIA_PARSER_FORWARD_MESSAGE=false
MEDIA_PARSER_ONEBOT_MAX_WS_PAYLOAD_MB=32
MEDIA_PARSER_TELEGRAM_SPOILER=false
MEDIA_PARSER_RELAY_ENABLED=false
MEDIA_PARSER_RELAY_SOURCE_USER_ID=[]
MEDIA_PARSER_RELAY_TARGET_GROUP_IDS=[]
MEDIA_PARSER_RELAY_TARGET_PRIVATE_IDS=[]
MEDIA_PARSER_TELEGRAM_RELAY_SOURCE_USER_ID=[]
MEDIA_PARSER_TELEGRAM_RELAY_TARGET_GROUP_IDS=[]
MEDIA_PARSER_TELEGRAM_RELAY_TARGET_PRIVATE_IDS=[]
MEDIA_PARSER_RELAY_UNIQUE_IMAGE=false
MEDIA_PARSER_TELEGRAM_RELAY_SPOILER=false

# 网络设置
MEDIA_PARSER_TIMEOUT=30
MEDIA_PARSER_PROXY=

# API 设置
MEDIA_PARSER_PIXIV_MIRROR=i.pixiv.re
MEDIA_PARSER_EHENTAI_COOKIES=
# 公开帖可留空；登录可见或权限帖需要。HTTP 图片回退始终不携带 Cookie。
MEDIA_PARSER_NGA_COOKIES=
# 可选兜底凭证，默认留空即可免登录解析
MEDIA_PARSER_XIAOHONGSHU_COOKIES=
MEDIA_PARSER_XIAOHEIHE_COOKIES=
MEDIA_PARSER_GITHUB_TOKEN=

# 翻译设置
MEDIA_PARSER_TRANSLATE_ENABLED=false
MEDIA_PARSER_TRANSLATE_TWITTER=true
MEDIA_PARSER_TRANSLATE_PIXIV=true
MEDIA_PARSER_TRANSLATE_EHENTAI=true
MEDIA_PARSER_TRANSLATE_NGA=false
MEDIA_PARSER_TRANSLATE_JM=true
MEDIA_PARSER_TRANSLATE_XIAOHONGSHU=false
MEDIA_PARSER_TRANSLATE_XIAOHEIHE=false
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
MEDIA_PARSER_AUTO_TRANSLATE_XIAOHONGSHU=false
MEDIA_PARSER_AUTO_TRANSLATE_XIAOHEIHE=false
MEDIA_PARSER_AUTO_TRANSLATE_MIN_CHARS=20

# Magnet 解析（whatslink.info）
MEDIA_PARSER_MAGNET_API_BASE=https://whatslink.info/api/v1/link
MEDIA_PARSER_MAGNET_MAX_SCREENSHOTS=6
MEDIA_PARSER_MAGNET_GRID_MAX_WIDTH=1600

# GitHub 仓库解析
MEDIA_PARSER_GITHUB_README_MAX_HEIGHT=4500
MEDIA_PARSER_GITHUB_README_WIDTH=840

# 速率限制（支持 QQ 与 Telegram 独立豁免用户名单与群名单）
MEDIA_PARSER_RATE_LIMIT_ENABLED=true
MEDIA_PARSER_RATE_LIMIT_HOURLY=8
MEDIA_PARSER_RATE_LIMIT_DAILY=30
MEDIA_PARSER_RATE_LIMIT_PER_MESSAGE=3
MEDIA_PARSER_RATE_LIMIT_EXEMPT_USERS=[]
MEDIA_PARSER_RATE_LIMIT_EXEMPT_GROUPS=[]
MEDIA_PARSER_TELEGRAM_RATE_LIMIT_EXEMPT_USERS=[]
MEDIA_PARSER_TELEGRAM_RATE_LIMIT_EXEMPT_GROUPS=[]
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
- **小红书**：`https://xhslink.com/...`、`https://www.xiaohongshu.com/explore/...`、`https://www.xiaohongshu.com/discovery/item/...`（建议携带分享参数 `xsec_token`，免登录优先，风控时可按需配置 `MEDIA_PARSER_XIAOHONGSHU_COOKIES`）
- **小黑盒**：`https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=...`、`https://www.xiaoheihe.cn/app/bbs/link/...`（免登录优先，高频频控时可按需配置 `MEDIA_PARSER_XIAOHEIHE_COOKIES`）
- **GitHub**：`https://github.com/owner/repo`、`https://github.com/owner/repo/tree/branch`、`https://github.com/owner/repo/releases`（免登录返回官方 OpenGraph 预览图 + 深色风格 README 图片，支持 `MEDIA_PARSER_GITHUB_README_MAX_HEIGHT` 高度截断，可直接配合 `翻译图片` 翻译 README 图片）

### Pixiv 成人内容

- R-18 与 R-18G 使用两个独立开关，默认均关闭；开启后卡片会显示对应分级标识。
- 成人作品通过 Pixiv 匿名详情中的公开缩略图信息派生各页地址，优先直连 `i.pximg.net` 并在异常或超时时自动切换 `MEDIA_PARSER_PIXIV_MIRROR` / 备用镜像下载，不需要 Pixiv 登录或 Cookies。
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
- 回复任意图片、Telegram 相册或合并转发记录发送 `翻译图片`：按出现顺序返回“图片 1”“图片 2”等译文；也支持图片/相册和关键词一起发送。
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

### 私聊来源转发与跨平台同步

- **启用转发**：`MEDIA_PARSER_RELAY_ENABLED=true`
- **QQ 来源与目标**：`MEDIA_PARSER_RELAY_SOURCE_USER_ID=[123456789]`、`MEDIA_PARSER_RELAY_TARGET_GROUP_IDS=[111111]`、`MEDIA_PARSER_RELAY_TARGET_PRIVATE_IDS=[333333]`
- **Telegram 来源与目标**：`MEDIA_PARSER_TELEGRAM_RELAY_SOURCE_USER_ID=[987654321]`、`MEDIA_PARSER_TELEGRAM_RELAY_TARGET_GROUP_IDS=[-1001234567890]`（负数 `chat_id`）、`MEDIA_PARSER_TELEGRAM_RELAY_TARGET_PRIVATE_IDS=[888888]`（正数 `user_id`）
- **双向跨平台同步**：当同一实例同时连接 OneBot（QQ）与 Telegram Bot 时，QQ 私聊触发转发会自动同步投递到已配置的 QQ 目标与 Telegram 目标（也可仅配置 Telegram 目标实现 QQ → Telegram 转发），Telegram 私聊触发转发同样会自动同步投递到 Telegram 目标与 QQ 目标；跨平台转发期间链接与 `翻译图片` **仅解析一次**
- **转发规则**：来源私聊消息若命中可解析链接或图片翻译，则转发原消息并附带解析结果；若未命中则直接转发原消息。支持普通消息实时转发，以及发送 `合并转发` 开始录制、发送 `end` 批量转发的录制模式
- **媒体处理**：原消息中图片/视频/动图/语音/音频/文件会按配置先改 hash 再转发（开启 `MEDIA_PARSER_RELAY_UNIQUE_IMAGE=true` 时多群图片各自注入不同随机字节；Telegram 目标开启 `MEDIA_PARSER_TELEGRAM_RELAY_SPOILER=true` 可为转发媒体与文本统一附加防剧透遮罩）

发送失败或部分目标失败时，会向来源会话返回提示。超时或连接中断表示发送结果未知，
不会自动重试或拆成逐条补发，以免重复发送；明确失败时按配置执行重试。

### 速率限制

防止单个用户/群体高频解析占用第三方 API 配额。

- **计数语义**：按链接计数；同一消息内 `(平台, 资源ID)` 去重；全局按用户（跨群累加）；所有平台合并；滑动窗口（最近 1h / 24h）
- **平台开关**：禁用平台不占用单条消息上限和用户配额；已启用平台在开始解析时计数，解析失败仍计数
- **三类上限**：每小时 (`HOURLY`)、每日 (`DAILY`)、单条消息链接数 (`PER_MESSAGE`)。任一值设为 `0` 表示该类不限制
- **豁免**：`RATE_LIMIT_EXEMPT_USERS` / `RATE_LIMIT_EXEMPT_GROUPS`（或 Telegram 会话下的 `TELEGRAM_RATE_LIMIT_EXEMPT_USERS` / `TELEGRAM_RATE_LIMIT_EXEMPT_GROUPS`）**任一命中即豁免**全部三类上限
- **Relay 路径**：`RATE_LIMIT_RELAY_EXEMPT=true`（默认）使来源私聊转发路径不受速率限制
- **持久化**：SQLite，默认 `./data/media_parser/rate_limit.db`，自动建表/清理；DB 故障时 fail-open 放行
- **超额提示**：三类上限分别可定制模板，可用变量：`{user}` 用户昵称、`{user_id}` 用户 ID（QQ 或 Telegram ID）、`{limit}` 上限值、`{used}` 当前已用、`{reset_in}` 距离 +1 的剩余时间（人类可读）、`{dropped}` 本次被丢弃的链接数。未知变量会保留原样，OneBot 下可在模板中写 `[CQ:at,qq={user_id}]` 进行真实 @提及

## 项目结构

```
nonebot-plugin-mediaparser/
├── .github/
│   └── workflows/
│       └── docker.yml              # GitHub Actions 测试与 GHCR 镜像构建
├── bot.py                          # Nonebot 入口（OneBot V11 & Telegram）
├── pyproject.toml                  # 项目配置与依赖声明
├── Dockerfile                      # Docker 构建
├── docker-compose.yml              # Docker 编排（支持 GHCR 预构建镜像与本地构建）
├── .env.example                    # 配置示例
└── nonebot_plugin_media_parser/
    ├── __init__.py                 # 插件入口 & 双适配器消息处理
    ├── config.py                   # 配置模型
    ├── core/
    │   ├── card_generator.py       # 卡片生成（模板路由）
    │   ├── delivery.py             # OneBot 消息投递与合并转发控制
    │   ├── font_manager.py         # 按需字体下载、校验与缓存管理
    │   ├── image_source.py         # OneBot 图片与合并转发图片读取
    │   ├── image_translator.py     # 图片视觉翻译与配额会话编排
    │   ├── link_router.py          # 链接识别 & 解析器路由
    │   ├── media_processor.py      # 哈希修改 & 文件处理
    │   ├── message_intent.py       # 消息关键词意图识别（翻译/横向拼图等）
    │   ├── onebot_payload.py       # OneBot WebSocket 单帧负载保护与合并转发自动分批
    │   ├── permission.py           # 权限 & 平台开关检查（OneBot & Telegram）
    │   ├── rate_limit.py           # 速率限制（SQLite 滑动窗口）
    │   ├── relay.py                # OneBot 私聊来源转发与录制
    │   ├── telegram.py             # Telegram 适配（相册/超限降级/图片读取/Relay）
    │   └── translator.py           # 文本翻译器（OpenAI 兼容）
    ├── parsers/
    │   ├── base.py                 # 解析器基类
    │   ├── twitter.py              # Twitter 解析器
    │   ├── pixiv.py                # Pixiv 解析器
    │   ├── ehentai.py              # E-hentai 解析器
    │   ├── nga.py                  # NGA 解析器
    │   ├── jm.py                   # JM 解析器
    │   ├── magnet.py               # Magnet 解析器（whatslink.info）
    │   ├── xiaohongshu.py          # 小红书解析器
    │   ├── xiaoheihe.py            # 小黑盒解析器
    │   └── github.py               # GitHub 仓库与 README 解析器
    ├── models/
    │   └── media.py                # MediaInfo / MediaFile 数据模型
    ├── resources/
    │   └── fonts.json              # 字体清单与字符映射配置
    ├── templates/
    │   ├── card.html.jinja2        # 通用卡片模板
    │   ├── card.css
    │   ├── twitter_card.html.jinja2 # Twitter 专用模板
    │   ├── twitter_card.css
    │   ├── nga_card.html.jinja2    # NGA 专用模板
    │   ├── nga_card.css
    │   ├── xiaohongshu_card.html.jinja2 # 小红书专用模板
    │   ├── xiaohongshu_card.css
    │   ├── xiaoheihe_card.html.jinja2 # 小黑盒专用模板
    │   ├── xiaoheihe_card.css
    │   ├── github_readme.html.jinja2 # GitHub 深色 README 模板
    │   └── github_readme.css
    └── utils/
        ├── github_html.py          # GitHub 页面提取与 README HTML 白名单清洗
        ├── http_client.py          # 共享 HTTP 客户端封装
        ├── images.py               # 图像缩放、校验与横向拼接
        ├── nga_content.py          # NGA BBCode 标签解析
        ├── remote_media.py         # SSRF 安全校验与流式媒体抓取
        ├── text.py                 # 文本清理与字符统计
        ├── twitter_context.py      # Twitter 引用/转推/回复上下文展开
        ├── video.py                # MP4 → GIF 转换
        └── xiaoheihe_content.py    # 小黑盒图文混排富文本安全解析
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

[MITNC-1.0](LICENSE)
