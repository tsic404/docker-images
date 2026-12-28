# billion-context 服务镜像
#
# 上游镜像直接在 node:24-slim 上用 npm 全局安装 billion-context，没有任何
# 需要在构建上下文里准备的源码或产物，因此不设 fetcher 阶段，运行阶段与
# 上游保持一致，便于每周的上游漂移检查比对。
# node:24-slim 内置 node:sqlite，Node 版本过低会导致服务启动失败。
FROM node:24-slim

ARG VERSION=0.1.219

# 全局安装不缓存，避免把 npm 缓存留在镜像里
RUN npm install -g --no-audit --no-fund "billion-context@${VERSION}" \
    && rm -rf /root/.npm

# 上游默认关闭容器内自更新，保证镜像版本与 VERSION 一致
ENV ACP_AUTO_UPDATE=0

# 不带 /bili/<url> 前缀的路径式请求（/v1/messages 等）转发到这里，
# 客户端 baseURL 直接填代理地址即可；换上游用 -e ACP_UPSTREAM=...
ENV ACP_UPSTREAM=https://api.anthropic.com

EXPOSE 8787

# 配置、数据、缓存、日志目录，沿用上游的持久化约定
VOLUME ["/root/.config/billion-context", "/root/.local/share/billion-context", "/root/.cache/billion-context", "/root/.local/state/billion-context"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD node -e "fetch('http://127.0.0.1:8787/__bili/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["bili", "--host", "0.0.0.0", "--port", "8787"]
