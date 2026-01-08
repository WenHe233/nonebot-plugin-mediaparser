# Nonebot 媒体解析插件

自动解析 Twitter、Pixiv、E-hentai 链接，生成预览卡片并发送媒体文件。

## 功能特性

- 🐦 **Twitter/X 解析**：支持推文、视频、动图解析
- 🎨 **Pixiv 解析**：支持插画、多图、Ugoira 动图（自动转 GIF）
- 📚 **E-hentai 解析**：支持画廊解析（支持 Cookies 访问 exhentai/赞助画廊）
- 🖼️ **预览卡片**：自适应宽度、精美排版、支持 dark mode 风格
- 📦 **合并转发**：可配置合并转发模式，避免刷屏
- 🔒 **防屏蔽处理**：自动修改文件哈希，降低屏蔽风险
- ⚙️ **灵活配置**：支持模块开关、黑白名单、GIF 转换开关等

## 安装

### 方式一：作为插件集成到现有 Bot

如果你已经维护一个 Nonebot2 项目，可以将此项目作为插件安装：

1. **克隆并安装**：
   ```bash
   # 在你的 bot 项目根目录下
   git clone https://gitea.wen-he.icu:65000/Wen_He/nonebot-plugin-mediaparser
   cd nonebot-plugin-media-parser
   pip install -e .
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

3. **启动**：
   ```bash
   docker compose up -d --build
   ```

## 配置

复制 `.env.example` 为 `.env` 并根据需要修改：

```env
# 模块开关
MEDIA_PARSER_TWITTER_ENABLED=true
MEDIA_PARSER_PIXIV_ENABLED=true
MEDIA_PARSER_EHENTAI_ENABLED=false

# 群组控制（whitelist / blacklist）
MEDIA_PARSER_GROUP_MODE=blacklist
MEDIA_PARSER_GROUP_LIST=[]

# 功能开关
MEDIA_PARSER_SEND_CARD=true
MEDIA_PARSER_SEND_MEDIA=true
MEDIA_PARSER_MODIFY_HASH=true
MEDIA_PARSER_CONVERT_TO_GIF=true
MEDIA_PARSER_FORWARD_MESSAGE=false

# 网络设置
MEDIA_PARSER_TIMEOUT=30
MEDIA_PARSER_PROXY=

# API 设置
MEDIA_PARSER_PIXIV_MIRROR=i.pixiv.re
MEDIA_PARSER_EHENTAI_COOKIES=
```

## 使用

直接发送支持的链接即可自动解析：

- **Twitter**：`https://twitter.com/user/status/123456789` 或 `https://x.com/...`
- **Pixiv**：`https://www.pixiv.net/artworks/123456789`
- **E-hentai**：`https://e-hentai.org/g/123456/abcdef1234/`

## 项目结构

```
nonebot-plugin-media-parser/
├── bot.py                          # Nonebot 入口
├── pyproject.toml                  # 项目配置
├── Dockerfile                      # Docker 构建
├── docker-compose.yml              # Docker 编排
├── .env.example                    # 配置示例
└── nonebot_plugin_media_parser/
    ├── __init__.py                 # 插件入口
    ├── config.py                   # 配置模型
    ├── core/                       # 核心模块
    ├── parsers/                    # 平台解析器
    ├── models/                     # 数据模型
    ├── templates/                  # 卡片模板
    └── utils/                      # 工具函数
```

## 许可证

MIT License
