#!/bin/sh
# Job do pipeline: carrega o ambiente do container e roda o hfbrasil-preco com
# Chrome headed sob Xvfb (headless e barrado pelo Cloudflare). Usado pelo cron
# semanal e pelo RUN_ON_START; a saida vai para o cron.log.
set -u

if ! . /app/container_env.sh; then
    echo "[run] ERRO: nao foi possivel carregar /app/container_env.sh"
    exit 1
fi
cd /app

echo "[run] $(date '+%Y-%m-%d %H:%M:%S %Z') — inicio"
xvfb-run -a hfbrasil-preco
status=$?
echo "[run] $(date '+%Y-%m-%d %H:%M:%S %Z') — fim (exit=$status)"
exit "$status"
