#!/bin/sh
# Entrypoint do container: prepara o ambiente, roda opcionalmente uma vez e
# sobe o cron (que dispara o pipeline semanal), espelhando o log no stdout.
set -eu

CRON_LOG=/app/dados/logs/cron.log
ENV_FILE=/app/container_env.sh

mkdir -p /app/dados/logs /app/dados/xlsx /app/dados/csv
touch "$CRON_LOG"

# Lock do Chrome no perfil persistente (volume) deixado pelo container anterior.
rm -f /app/dados/chrome-profile/Singleton* 2>/dev/null || true

# Fuso: o compose pode sobrescrever o TZ da imagem.
if [ -n "${TZ:-}" ] && [ -f "/usr/share/zoneinfo/$TZ" ]; then
    ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime
    echo "$TZ" > /etc/timezone
fi

# O cron nao herda o ambiente do container: as variaveis vao para um arquivo que
# o run_pipeline.sh carrega. Aspas simples escapadas (senha com ' nao quebra o
# source) e modo 600, pois o arquivo contem a senha do banco.
umask 077
printenv | grep -E '^(PG_[A-Z0-9_]*|BASE_DIR|SITE_URL|ANO|PERIODICIDADE|HEADLESS|CANAL|CHROME_BINARY|CHROMEDRIVER_PATH|CHROME_PROFILE_DIR|TZ|RUN_ON_START|DRIVER_TIMEOUT)=' \
    | while IFS= read -r linha; do
        chave="${linha%%=*}"
        valor="${linha#*=}"
        valor_escapado=$(printf '%s' "$valor" | sed "s/'/'\\\\''/g")
        printf "export %s='%s'\n" "$chave" "$valor_escapado"
    done > "$ENV_FILE"

echo "[entrypoint] $(date '+%Y-%m-%d %H:%M:%S %Z') — container pronto."
echo "[entrypoint] Agendamento: toda segunda-feira 07:00 (${TZ:-UTC})."

# RUN_ON_START=true roda o pipeline uma vez agora (valida o deploy sem esperar
# segunda). A saida vai para o stdout (docker logs) e para o cron.log.
if [ "${RUN_ON_START:-false}" = "true" ]; then
    echo "[entrypoint] RUN_ON_START=true — executando pipeline agora..."
    /app/run_pipeline.sh 2>&1 | tee -a "$CRON_LOG"
fi

# cron daemoniza; tail -n 0 -F espelha so as linhas NOVAS do log no stdout
# (sem "-n 0" o tail reimprimiria o historico a cada restart).
cron
exec tail -n 0 -F "$CRON_LOG"
