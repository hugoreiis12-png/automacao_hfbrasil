"""Testes de regressao para _executar_etapa em orchestrator.py.

Cobre o bug de 2026-12-14: o handler generico reconstruia a excecao com
type(exc)(str(exc)), o que quebra para classes cujo __init__ exige mais
argumentos (urllib3.exceptions.RequestError(url, message)) — o TypeError
secundario mascarava a falha real na auditoria/log.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hfbrasil_preco import audit as audit_mod
from hfbrasil_preco import orchestrator
from hfbrasil_preco.config import Settings
from hfbrasil_preco.context import RunContext


class _ErroExigente(Exception):
    """Excecao cujo __init__ exige 2 argumentos (como RequestError do urllib3)."""

    def __init__(self, url: str, message: str) -> None:
        super().__init__(message)
        self.url = url


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(base_dir=tmp_path)


def test_erro_inesperado_nao_e_mascarado(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    capturado: dict[str, Any] = {}

    def fake_registrar(
        ctx: RunContext, settings_: Settings, etapa: str, status: str, **kwargs: Any
    ) -> None:
        capturado.update(kwargs)
        capturado["etapa"] = etapa
        capturado["status"] = status

    monkeypatch.setattr(audit_mod, "registrar", fake_registrar)

    original = _ErroExigente("http://localhost:1234", "Read timed out")

    def fn() -> None:
        raise original

    ctx = RunContext()
    assert orchestrator._executar_etapa("extract", fn, settings, ctx) is False
    assert capturado["etapa"] == "extract"
    assert capturado["status"] == "failed"
    assert capturado["erro"] is original
    assert capturado["erro"].url == "http://localhost:1234"
    assert str(capturado["erro"]) == "Read timed out"


def test_etapa_ok_retorna_true(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    capturado: dict[str, Any] = {}

    def fake_registrar(
        ctx: RunContext, settings_: Settings, etapa: str, status: str, **kwargs: Any
    ) -> None:
        capturado["etapa"] = etapa
        capturado["status"] = status

    monkeypatch.setattr(audit_mod, "registrar", fake_registrar)

    assert orchestrator._executar_etapa("extract", lambda: None, settings, RunContext()) is True
    assert capturado["etapa"] == "extract"
    assert capturado["status"] == "passed"
