FROM python:3.11-slim AS builder

ARG USE_CN_MIRROR=false
ARG CN_PYPI_INDEX_URL=https://mirrors.ustc.edu.cn/pypi/simple

WORKDIR /build

COPY pyproject.toml README.md ./
COPY nonebot_plugin_media_parser ./nonebot_plugin_media_parser

# 先构建 wheel，确保模板等包资源在 Docker 中也经过正式安装路径验证
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        pip wheel --index-url "$CN_PYPI_INDEX_URL" --no-deps --wheel-dir /wheels .; \
    else \
        pip wheel --no-deps --wheel-dir /wheels .; \
    fi


# 基于 Python 3.11 镜像
FROM python:3.11-slim

ARG USE_CN_MIRROR=false
ARG CN_APT_MIRROR=mirrors.ustc.edu.cn
ARG CN_PYPI_INDEX_URL=https://mirrors.ustc.edu.cn/pypi/simple
ARG CN_PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright

# 安装系统依赖（Playwright/Chromium 需要）
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        sed -i "s|deb.debian.org|$CN_APT_MIRROR|g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
    # Playwright 依赖
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libdbus-1-3 \
    libxkbcommon0 \
    libatspi2.0-0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libgbm1 \
    libasound2 \
    libpango-1.0-0 \
    libcairo2 \
    # 字体支持
    fonts-noto-cjk \
    fonts-noto-color-emoji \
    # FFmpeg（用于视频转 GIF）
    ffmpeg \
    # 清理缓存
    && rm -rf /var/lib/apt/lists/*

# 安装构建阶段生成的正式 wheel 及其运行依赖
COPY --from=builder /wheels /wheels
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        pip install --index-url "$CN_PYPI_INDEX_URL" --no-cache-dir /wheels/*.whl; \
    else \
        pip install --no-cache-dir /wheels/*.whl; \
    fi \
    && rm -rf /wheels

# 与 nonebot-plugin-htmlrender 0.7+ 的默认存储目录保持一致，避免运行时重复下载
ENV PLAYWRIGHT_BROWSERS_PATH=/root/.local/share/nonebot2/nonebot_plugin_htmlrender

# 通过当前 Python 解释器调用，避免 console script 未进入 PATH
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        PLAYWRIGHT_DOWNLOAD_HOST="$CN_PLAYWRIGHT_DOWNLOAD_HOST" \
            python -m playwright install --with-deps chromium; \
    else \
        python -m playwright install --with-deps chromium; \
    fi \
    && rm -rf /var/lib/apt/lists/*

# 运行目录只保留机器人入口，插件从 site-packages 加载
WORKDIR /app
COPY bot.py .

# 暴露端口
EXPOSE 8080

# 启动命令
CMD ["python", "bot.py"]
