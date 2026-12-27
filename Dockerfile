FROM python:3.11-slim AS builder

ARG USE_CN_MIRROR=false
ARG CN_PYPI_INDEX_URL=https://mirrors.ustc.edu.cn/pypi/simple

WORKDIR /build

COPY pyproject.toml README.md LICENSE ./
COPY nonebot_plugin_media_parser ./nonebot_plugin_media_parser

# 先构建 wheel，确保模板等包资源在 Docker 中也经过正式安装路径验证
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        pip wheel --index-url "$CN_PYPI_INDEX_URL" --no-deps --wheel-dir /wheels .; \
    else \
        pip wheel --no-deps --wheel-dir /wheels .; \
    fi


# 基于 Python 3.11 镜像
FROM python:3.11-slim
LABEL org.opencontainers.image.licenses="LicenseRef-MITNC-1.1"

ARG USE_CN_MIRROR=false
ARG CN_APT_MIRROR=mirrors.ustc.edu.cn
ARG CN_PYPI_INDEX_URL=https://mirrors.ustc.edu.cn/pypi/simple
ARG CN_PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright

# 安装系统字体与 FFmpeg（Chromium 运行时系统依赖由下方 playwright install --with-deps 按 Debian 版本自动安装）
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
        sed -i "s|deb.debian.org|$CN_APT_MIRROR|g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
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
