# ============================================================
# hfbrasil-preco — imagem de execucao agendada (segunda 07:00 BRT)
# Base: Python 3.12 slim (Debian trixie — suite FIXADA no FROM: a tag
# flutuante "slim" ja pulou de bookworm p/ trixie uma vez; fixar evita
# quebra surpresa de base/pacote num rebuild qualquer)
# Chromium + chromium-driver (apt) para Selenium Headed sob Xvfb
# (headless e detectado pelo Cloudflare e reprova o challenge)
# cron para o agendamento semanal
# ============================================================
FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=America/Sao_Paulo \
    CHROME_BINARY=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    BASE_DIR=/app/dados

# Chromium para Selenium headed + cron para agendamento + tzdata p/ o fuso.
# xvfb + xauth = display virtual: rodamos o Chrome HEADED sob Xvfb (headless
# e detectado pelo Cloudflare e faz o challenge voltar a falhar). xauth e
# recommend do xvfb e NAO vem com --no-install-recommends — explicito aqui,
# o xvfb-run requer (verificado em producao 2026-11-09).
# fonts p/ o Chromium renderizar paginas sob o display virtual.
# Retry no apt (3 tentativas): o install e uma transacao unica
# (chromium+chromium-driver casados na mesma versao) e falha transitoria
# de mirror/DNS/FETCH no build (exit 100) nao deve derrubar o deploy.
# Limpa listas entre tentativas (lista parcial corrompe a proxima). Se
# falhar nas 3, aborta com mensagem clara (o motivo real do apt fica nas
# linhas ACIMA desta no log do build).
RUN set -eu; \
    apt_ok=0; \
    for i in 1 2 3; do \
        find /var/lib/apt/lists -maxdepth 1 -type f -delete; \
        if apt-get update \
            && apt-get install -y --no-install-recommends --fix-missing \
                chromium \
                chromium-driver \
                cron \
                tzdata \
                xvfb \
                xauth \
                fonts-liberation; then \
            apt_ok=1; break; \
        fi; \
        echo "apt-get falhou (tentativa $i/3) — aguardando 15s para tentar de novo..." >&2; \
        sleep 15; \
    done; \
    if [ "$apt_ok" != "1" ]; then \
        echo "ERRO: apt-get falhou nas 3 tentativas. Veja as linhas acima para a causa real (DNS/mirror sem rede, pacote ausente, etc.)." >&2; \
        exit 1; \
    fi; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && find /var/lib/apt/lists -maxdepth 1 -type f -delete

WORKDIR /app

# Codigo + dependencias. Copiar o pacote ANTES do pip install: o setuptools
# (packages.find) precisa das fontes presentes para resolver hfbrasil_preco.
COPY pyproject.toml ./
COPY hfbrasil_preco/ ./hfbrasil_preco/
RUN pip install --no-cache-dir .

# Crontab (formato de 5 campos, sem coluna de usuario): toda segunda 07:00.
# O horario segue o TZ do container (definido acima / sobrescrito no entrypoint).
COPY crontab /app/crontab
RUN crontab /app/crontab

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh \
    && mkdir -p /app/dados/logs /app/dados/xlsx /app/dados/csv

ENTRYPOINT ["/entrypoint.sh"]
