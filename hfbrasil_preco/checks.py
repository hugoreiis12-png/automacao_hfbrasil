"""Verificacoes pre-voo: site acessivel, diretorios viaveis.

Antes de iniciar o pipeline, garante que:
    1. O site HF Brasil esta respondendo (se habilitado)
    2. Os diretorios de saida existem ou podem ser criados
"""

from __future__ import annotations

from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from hfbrasil_preco.config import Settings
from hfbrasil_preco.context import RunContext, StageStatus
from hfbrasil_preco.errors import DirectoryError, SiteAccessError


def verificar(settings: Settings, ctx: RunContext) -> bool:
    """Executa todas as verificacoes pre-voo.

    Returns:
        True se todas passaram.

    Raises:
        SiteAccessError: site inacessivel (sem resposta / erro de rede).
        DirectoryError: diretorio nao pode ser criado/acessado.
    """
    ctx.iniciar_etapa("checks")
    ctx.logger.info("Iniciando verificacoes pre-voo")

    try:
        if settings.verificar_site and not settings.dry_run:
            _verificar_site(settings, ctx)

        _verificar_diretorios(settings, ctx)

        ctx.finalizar_etapa("checks", StageStatus.PASSED)
        ctx.logger.info("Todas as verificacoes pre-voo passaram")
        return True
    except Exception:
        ctx.finalizar_etapa("checks", StageStatus.FAILED)
        raise


def _verificar_site(settings: Settings, ctx: RunContext) -> None:
    """Verifica se o site HF Brasil responde.

    Desde 11/2026 o site esta atras de Cloudflare com managed challenge:
    qualquer cliente sem JS (incluindo este urllib) recebe 403 com
    'cf-mitigated: challenge'. Nao e indisponibilidade — e protecao anti-bot
    que o Chrome resolve sozinho. Resposta 403 de Cloudflare portanto
    significa 'site no ar' e NAO deve abortar a pipeline; continuamos com
    warning (o teste real de acessibilidade e o propio Selenium). Falha
    apenas se NAO houver resposta do servidor (rede/DNS/timeout).
    """
    ctx.logger.info("Verificando site: %s", settings.site_url)

    req = Request(
        settings.site_url,
        headers={"User-Agent": "Mozilla/5.0 (compativel; hfbrasil-preco/0.1)"},
    )

    try:
        with urlopen(req, timeout=10) as resp:
            status = resp.status
            servidor = (resp.headers.get("Server") or "").lower()
            if status != 200:
                _avaliar_resposta(status, servidor, ctx, settings)
                return
            ctx.logger.info("  Site OK (HTTP %d)", status)
    except HTTPError as exc:
        servidor = (exc.headers.get("Server") if exc.headers else "") or ""
        _avaliar_resposta(exc.code, servidor.lower(), ctx, settings)
    except (URLError, OSError) as exc:
        motivo = getattr(exc, "reason", None) or exc
        raise SiteAccessError(
            f"Nao foi possivel acessar {settings.site_url}: {motivo}"
        ) from exc


def _avaliar_resposta(
    status: int, servidor: str, ctx: RunContext, settings: Settings
) -> None:
    """Classifica uma resposta HTTP do site em OK-tolerante ou falha.

    403/503 de Cloudflare = challenge anti-bot (site no ar) -> warning e
    segue. Outros erros HTTP -> SiteAccessError.
    """
    protegido_cf = servidor == "cloudflare" and status in (403, 503)
    if protegido_cf:
        ctx.logger.warning(
            "  Site atras de Cloudflare com challenge anti-bot (HTTP %d) — "
            "prosseguindo; o Selenium resolvera o desafio. Falha real so se "
            "a extracao/timeout. Site: %s",
            status,
            settings.site_url,
        )
        return
    raise SiteAccessError(
        f"Site retornou HTTP {status} (esperado 200): {settings.site_url}"
    )


def _verificar_diretorios(settings: Settings, ctx: RunContext) -> None:
    """Verifica/cria os diretorios de saida da pipeline."""
    diretorios: list[tuple[str, Path]] = [
        ("xlsx", settings.xlsx_dir),
        ("csv", settings.csv_dir),
        ("logs", settings.logs_dir),
    ]

    for nome, path in diretorios:
        try:
            path.mkdir(parents=True, exist_ok=True)
            # Testa escrita
            teste = path / ".hf_check"
            teste.write_text("")
            teste.unlink()
            ctx.logger.info("  Diretorio %s: %s (OK)", nome, path)
        except OSError as exc:
            raise DirectoryError(
                f"Diretorio '{nome}' em {path} nao pode ser criado/acessado: {exc}"
            ) from exc
