"""Testes para _extrair_produto_com_retry / _extrair_produto (extract.py).

Regressao do crash de 2026-12-14: o ReadTimeoutError de driver.get()
escapava do retry (o get ficava fora do try) e o retry reusava o mesmo
driver morto. Agora: get() vira FormFillError e cada retry recria o driver.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

import hfbrasil_preco.stages.extract as extract_mod
from hfbrasil_preco.config import Settings
from hfbrasil_preco.context import RunContext
from hfbrasil_preco.errors import FormFillError


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(base_dir=tmp_path, backoff_s=0.0, max_tentativas=3)


class _FakeDriver:
    def __init__(self, nome: str) -> None:
        self.nome = nome
        self.quit_chamado = False

    def quit(self) -> None:
        self.quit_chamado = True


def test_retry_recria_driver(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    antigo = _FakeDriver("antigo")
    novo = _FakeDriver("novo")
    usados: list[Any] = []
    respostas: list[Any] = [FormFillError("boom"), Path("ALFACE_2026.xlsx")]

    def fake_extrair_produto(
        driver: Any, settings_: Settings, ctx: RunContext, nome: str, valor: int
    ) -> Path:
        usados.append(driver)
        resposta = respostas.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return cast(Path, resposta)

    monkeypatch.setattr(extract_mod, "_extrair_produto", fake_extrair_produto)
    monkeypatch.setattr(extract_mod, "_init_driver", lambda settings_: novo)

    arquivo, driver = extract_mod._extrair_produto_com_retry(
        cast(Any, antigo), settings, RunContext(), "ALFACE", 12
    )

    assert arquivo == Path("ALFACE_2026.xlsx")
    assert driver is cast(Any, novo)
    assert usados == [antigo, novo]
    assert antigo.quit_chamado is True


def test_retry_esgotado_retorna_none(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings.max_tentativas = 2
    antigo = _FakeDriver("antigo")
    novo = _FakeDriver("novo")

    def fake_extrair_produto(
        driver: Any, settings_: Settings, ctx: RunContext, nome: str, valor: int
    ) -> Path:
        raise FormFillError("sempre falha")

    monkeypatch.setattr(extract_mod, "_extrair_produto", fake_extrair_produto)
    monkeypatch.setattr(extract_mod, "_init_driver", lambda settings_: novo)

    arquivo, driver = extract_mod._extrair_produto_com_retry(
        cast(Any, antigo), settings, RunContext(), "ALFACE", 12
    )

    assert arquivo is None
    # Recriado apos a 1a falha; a 2a esgota as tentativas.
    assert driver is cast(Any, novo)
    assert antigo.quit_chamado is True


class _DriverQueTrava:
    def get(self, url: str) -> None:
        raise RuntimeError("Read timed out")


def test_driver_get_timeout_vira_formfill(settings: Settings) -> None:
    with pytest.raises(FormFillError) as excinfo:
        extract_mod._extrair_produto(
            cast(Any, _DriverQueTrava()), settings, RunContext(), "ALFACE", 12
        )
    assert isinstance(excinfo.value.__cause__, RuntimeError)
