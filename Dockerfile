# syntax=docker/dockerfile:1
# ============================================================
# hfbrasil-preco — imagem de execucao agendada (segunda 07:00 BRT)
#
# Dois estagios:
#   builder  instala as dependencias travadas (uv.lock) num venv em /opt/venv
#   runtime  base enxuta + Chromium/Xvfb/cron + apenas o venv pronto
# O uv e os caches de instalacao nao chegam a imagem final.
#
# Ordem das camadas: do mais estavel (apt, dependencias) ao mais volatil
# (codigo). Mudar so o codigo nao invalida apt nem a instalacao das deps.
# ============================================================
ARG PYTHON_IMAGE=python:3.12-slim-trixie
ARG UV_VERSION=0.11.21

# ── estagio 1: dependencias ──
FROM ${PYTHON_IMAGE} AS builder
ARG UV_VERSION
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy
RUN pip install "uv==${UV_VERSION}"

WORKDIR /build
# Dependencias: so reinstala quando uv.lock ou pyproject.toml mudam.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# Pacote do projeto (rapido: nao resolve nem baixa dependencias). A poda de
# diretorios tests/ dos wheels (pandas ~43 MB) nao afeta o runtime.
COPY hfbrasil_preco/ ./hfbrasil_preco/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable \
    && find /opt/venv -type d -name tests -prune -exec rm -rf {} +

# ── estagio 2: runtime ──
FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    TZ=America/Sao_Paulo \
    CHROME_BINARY=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    BASE_DIR=/app/dados

# Chromium headed sob Xvfb (headless e barrado pelo Cloudflare), cron para o
# agendamento, tzdata para o fuso e fontes para o Chromium renderizar. xauth e
# exigido pelo xvfb-run. --no-install-recommends mantem a imagem enxuta.
# Retry: o install e uma transacao unica; falha transitoria de mirror no build
# nao deve derrubar o deploy. As listas do apt nao ficam na imagem.
RUN set -eu; \
    for tentativa in 1 2 3; do \
        if apt-get update \
            && apt-get install -y --no-install-recommends --fix-missing \
                chromium chromium-driver cron tzdata xvfb xauth fonts-liberation; then \
            break; \
        fi; \
        if [ "$tentativa" -eq 3 ]; then \
            echo "ERRO: apt-get falhou nas 3 tentativas (veja a causa real acima)." >&2; \
            exit 1; \
        fi; \
        echo "apt-get falhou (tentativa $tentativa/3) — aguardando 15s..." >&2; \
        find /var/lib/apt/lists -maxdepth 1 -type f -delete; \
        sleep 15; \
    done; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime; \
    echo "${TZ}" > /etc/timezone; \
    apt-get clean; \
    find /var/lib/apt/lists -mindepth 1 -delete

WORKDIR /app

# Venv pronto do builder: sem uv e sem cache de pip na imagem final.
COPY --from=builder /opt/venv /opt/venv

COPY crontab /app/crontab
COPY run_pipeline.sh /app/run_pipeline.sh
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh /app/run_pipeline.sh \
    && crontab /app/crontab \
    && mkdir -p /app/dados/logs /app/dados/xlsx /app/dados/csv

ENTRYPOINT ["/entrypoint.sh"]
