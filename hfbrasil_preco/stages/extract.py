"""Etapa de extracao: Selenium + Chrome baixa XLS do HF Brasil.

Para cada produto definido em Settings.produtos:
    1. Navega ate o formulario
    2. Seleciona produto, regiao, periodo, periodicidade
    3. Submete o formulario
    4. Aguarda download do XLS
    5. Move o arquivo para dados/xlsx/
"""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from typing import Any, cast

from selenium import webdriver
from selenium.common import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select
from selenium.webdriver.support.wait import WebDriverWait

from hfbrasil_preco.config import Settings
from hfbrasil_preco.context import RunContext, StageStatus
from hfbrasil_preco.errors import (
    DownloadError,
    DownloadTimeoutError,
    ExtractError,
    FormFillError,
)


def extrair(settings: Settings, ctx: RunContext) -> list[Path]:
    """Executa a extracao completa para todos os produtos configurados.

    Retorna lista de caminhos absolutos dos arquivos XLS baixados.
    """
    ctx.iniciar_etapa("extract")
    settings.xlsx_dir.mkdir(parents=True, exist_ok=True)

    if settings.dry_run:
        ctx.logger.info("[dry-run] Extracao simulado — nenhum download sera realizado")
        ctx.finalizar_etapa("extract", StageStatus.SKIPPED)
        return []

    # driver em sentinela None: se a inicialização falhar (Xvfb/Chrome no
    # container), a `finally` abaixo não tenta `driver.quit()` sobre None e a
    # mensagem real da falha não é mascarada por um segundo erro.
    driver: WebDriver | None = None
    try:
        driver = _init_driver(settings)
    except Exception as exc:
        ctx.finalizar_etapa("extract", StageStatus.FAILED)
        raise ExtractError(f"Falha ao inicializar o driver Chrome (verifique "
                           f"chromium/chromedriver e Xvfb no ambiente): {exc}") from exc
    downloads: list[Path] = []
    falhados: list[str] = []

    try:
        for produto_nome, produto_valor in settings.produtos.items():
            # Devolve tambem o driver vigente: em retry ele e recriado
            # (sessao morta/travada nao se recupera na mesma sessao).
            arquivo, driver = _extrair_produto_com_retry(
                driver, settings, ctx, produto_nome, produto_valor
            )
            if arquivo:
                downloads.append(arquivo)
            else:
                falhados.append(produto_nome)

        # Gate de completude: produto configurado sem download reprova a
        # pipeline. Sem isso, uma falha parcial terminaria "bem" (exit 0)
        # e o dado daquele produto congelaria sem alerta (P1).
        if falhados:
            ctx.finalizar_etapa("extract", StageStatus.FAILED)
            raise ExtractError(
                f"{len(falhados)} produto(s) sem download apos "
                f"{settings.max_tentativas} tentativas: {', '.join(falhados)}"
            )
    except Exception:
        ctx.finalizar_etapa("extract", StageStatus.FAILED)
        raise
    else:
        ctx.finalizar_etapa("extract", StageStatus.PASSED)
        return downloads
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                # Best-effort: driver morto (Chrome travado/crash sob Xvfb)
                # levanta no quit(); sem este guard, o erro mascararia o
                # resultado real da extracao.
                pass


# ── helpers internos ──


def _init_driver(settings: Settings) -> WebDriver:
    """Configura o Chrome para extracao, com contorno do Cloudflare.

    O site exige managed challenge Cloudflare (`cf-mitigated: challenge`):
    Chrome vanilla — mesmo headed, sob Xvfb — nao passa (ficou "Just a
    moment..." para sempre, verificado em producao 2026-11-10). O
    undetected-chromedriver remove os rastros de automacao e o challenge se
    resolve; em dev local (Windows) a pipeline roda 100% com ele.

    Duas rotas, pela mesma ordem:
      1. undetected-chromedriver (se o pacote estiver importavel):
         - dev local: uc baixa o driver compativel (version_main do registro)
         - container: driver_executable_path = chromedriver do apt (versao
           casada com o chromium, ex.: 156.0.8078.79), sem download em runtime
      2. Selenium puro + patch anti-detecção via CDP (fallback):
         remove as flags de automacao que o Cloudflare checa (navigator.
         webdriver, chrome.runtime, plugins, languages, permissions, WebGL
         vendor), replica o essencial do uc. Usado se o uc falhar de subir.

    Import de undetected_chromedriver e lazy de proposito: o modulo de config
    chama load_dotenv() no import, o que injetaria o .env em os.environ e
    faria variaveis PG_* vencerem o --env. Importando so quando a extracao
    roda, o Settings.load(--env) ja foi construido e nao e afetado.
    """
    chrome_options = _montar_options(settings)

    if settings.chromedriver_path:
        # Container: tenta uc com o chromedriver do apt (casado), cai para
        # Selenium puro + patch CDP se o uc não estiver instalado/falhar.
        driver = _uc_container(chrome_options, settings)
        if driver is None:
            driver = _selenium_puro(chrome_options, settings)
    else:
        # Dev local: uc baixa o driver compatível; fallback Selenium puro.
        driver = _uc_local(chrome_options, settings)
        if driver is None:
            driver = _selenium_puro(chrome_options, settings)
    _configurar_diretorio_download(driver, settings)
    return driver


def _montar_options(settings: Settings) -> Any:
    """ChromeOptions comuns as duas rotas (args, prefs, perfil persistente)."""
    from selenium.webdriver import ChromeOptions
    chrome_options = ChromeOptions()
    # uc nao suporta oficialmente headless (challenge volta a falhar): no
    # container rode headed sob xvfb (HEADLESS=false no compose). --headless
    # permanece p/ dev local.
    if settings.headless:
        chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--window-size=1920,1080")
    if settings.chrome_binary:
        chrome_options.binary_location = settings.chrome_binary

    prefs = {
        "download.default_directory": str(settings.xlsx_dir.resolve()),
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": False,
    }
    chrome_options.add_experimental_option("prefs", prefs)

    if settings.chrome_profile_dir:
        # Perfil persistente: o cf_clearance do Cloudflare sobrevive entre as
        # execucoes semanais (cookie amarrado a IP+UA — ambos estaveis aqui).
        # Limpar singleton do container anterior (persiste no volume): sem
        # isso o Chrome acha que ja ha instancia ativa e nao inicia.
        _profile = Path(settings.chrome_profile_dir)
        _profile.mkdir(parents=True, exist_ok=True)
        for _lock in _profile.glob("Singleton*"):
            _lock.unlink(missing_ok=True)
        chrome_options.add_argument(f"--user-data-dir={settings.chrome_profile_dir}")
    return chrome_options


def _aplicar_driver_timeout(driver: WebDriver, settings: Settings) -> None:
    """Aplica driver_timeout ao executor HTTP do Selenium (best-effort).

    O timeout padrao do urllib3 (120s — teto que estourou no
    ReadTimeoutError de driver.get() em producao) e lido de
    _client_config.timeout a cada comando (RemoteConnection._request). Nenhuma rota aceita esse valor na
    construcao de forma estavel entre versoes: o uc.Chrome o ignora e o
    webdriver.Chrome atual nem o expoe na assinatura. Mutar o config ja
    construido funciona nas tres rotas; se uma versao futura mudar o
    atributo, seguimos com o padrao em vez de derrubar a extracao.
    """
    try:
        client_config = getattr(driver.command_executor, "_client_config", None)
        if client_config is not None:
            client_config.timeout = settings.driver_timeout
    except Exception:
        pass


def _configurar_diretorio_download(driver: WebDriver, settings: Settings) -> None:
    """Forca o Chrome a usar a pasta monitorada pelo pipeline via CDP."""
    destino = str(settings.xlsx_dir.resolve())
    try:
        driver.execute_cdp_cmd(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": destino},
        )
    except Exception:
        try:
            driver.execute_cdp_cmd(
                "Page.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": destino},
            )
        except Exception as exc:
            raise ExtractError(
                f"Nao foi possivel configurar a pasta de download do Chrome "
                f"({destino}): {exc}"
            ) from exc


def _uc_container(chrome_options: Any, settings: Settings) -> WebDriver | None:
    """uc com chromedriver do apt (container). None se indisponivel/falhar."""
    try:
        from undetected_chromedriver import Chrome as UCChrome
    except ImportError:
        return None
    try:
        driver = UCChrome(
            driver_executable_path=settings.chromedriver_path,
            options=chrome_options,
        )
        _aplicar_driver_timeout(driver, settings)
        return cast(WebDriver, driver)
    except Exception:
        return None


def _uc_local(chrome_options: Any, settings: Settings) -> WebDriver | None:
    """uc em dev local (baixa o driver compativel). None se falhar."""
    try:
        from undetected_chromedriver import Chrome as UCChrome
    except ImportError:
        return None
    try:
        kwargs: dict[str, Any] = {"options": chrome_options}
        versao_local = _major_do_chrome_local()
        if versao_local is not None:
            kwargs["version_main"] = versao_local
        driver = UCChrome(**kwargs)
        _aplicar_driver_timeout(driver, settings)
        return cast(WebDriver, driver)
    except Exception:
        return None


def _selenium_puro(chrome_options: Any, settings: Settings) -> WebDriver:
    """Selenium puro (chromedriver do apt ou auto) + patch anti-detecção CDP."""
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    service = Service(executable_path=settings.chromedriver_path)
    driver: WebDriver = webdriver.Chrome(service=service, options=chrome_options)
    _aplicar_driver_timeout(driver, settings)
    _patch_anti_detecao(driver)
    return driver


def _patch_anti_detecao(driver: WebDriver) -> None:
    """Remove as flags de automacao que o Cloudflare checa (fallback ao uc).

    Replica o essencial dos patches do undetected-chromedriver via CDP/JS:
    navigator.webdriver=false, chrome.runtime presente, plugins/languages/
    permissions/WebGL realistas, e PropertyDescriptor de webdriver nulo.
    Se o uc estiver disponivel esta funcao nem e chamada.
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": (
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                "window.chrome = window.chrome || {};"
                "window.chrome.runtime = window.chrome.runtime || {};"
                "window.navigator.plugins = window.navigator.plugins || [1,2,3,4,5];"
                "window.navigator.languages = window.navigator.languages || ['pt-BR','pt','en'];"
                "Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});"
                "Object.defineProperty(navigator, 'languages', {get: () => ['pt-BR','pt','en']});"
                "window.webkit = {persistStorage: () => {},}; if (window.chrome)"
                " { window.chrome.app = {isInstalled: false} };"
                "const g = WebGLRenderingContext.prototype;"
                "const origGet = g.getParameter; g.getParameter = function(p){"
                " if (p === 37445) return 'Google Inc. (NVIDIA)';"
                " if (p === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D)';"
                " return origGet.apply(this, arguments); };"
            )
        })
    except Exception:
        # CDP/JS pode falhar se a session ainda nao estiver pronta; o uc e a
        # rota principal — este e apenas fallback, entao falha aqui e silenciosa.
        pass


def _major_do_driver(caminho: str) -> int | None:
    """Deriva a versao major do chromedriver ('ChromeDriver 154.0...' -> 154).

    None se nao conseguir detectar (uc entao resolve sozinho).
    """
    try:
        saida = subprocess.run(
            [caminho, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        match = re.match(r"\S*\s+(\d+)\.", saida.stdout)
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def _major_do_chrome_local() -> int | None:
    """Versao major do Chrome instalado no host (dev local).

    Windows: registro HKCU\\Software\\Google\\Chrome\\BLBeacon (fonte que o
    proprio Chrome mantem para o updater). Retorna None se indisponivel
    (uc entao decide sozinho).
    """
    import sys

    if sys.platform != "win32":
        return None
    try:
        import winreg

        chave = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Google\Chrome\BLBeacon"
        )
        versao, _ = winreg.QueryValueEx(chave, "version")
        winreg.CloseKey(chave)
        match = re.match(r"(\d+)", str(versao))
        return int(match.group(1)) if match else None
    except OSError:
        return None


def _extrair_produto_com_retry(
    driver: WebDriver,
    settings: Settings,
    ctx: RunContext,
    produto_nome: str,
    produto_valor: int,
) -> tuple[Path | None, WebDriver]:
    """Tenta extrair um produto com retry e backoff.

    Retorna (arquivo, driver): a cada retry o driver e RECRIADO. As
    falhas cobertas incluem sessao morta (Chrome travado/crash sob Xvfb
    -> ReadTimeoutError/WebDriverException no chromedriver): repetir na
    mesma sessao so repete o erro — o retry antigo, que reusava o driver,
    nao recuperava o crash de 2026-12-14. O perfil do Chrome e persistente
    em disco, entao o cf_clearance sobrevive a recriacao.
    """
    for tentativa in range(1, settings.max_tentativas + 1):
        try:
            arquivo = _extrair_produto(driver, settings, ctx, produto_nome, produto_valor)
            return arquivo, driver
        except (FormFillError, DownloadError, DownloadTimeoutError,
                WebDriverException) as exc:
            ctx.logger.warning(
                "Tentativa %d/%d falhou para %s: %s",
                tentativa,
                settings.max_tentativas,
                produto_nome,
                exc,
            )
            if tentativa >= settings.max_tentativas:
                ctx.logger.error(
                    "Produto %s esgotou tentativas — pulando", produto_nome
                )
                return None, driver
            time.sleep(settings.backoff_s)
            driver = _recriar_driver(driver, settings)
    return None, driver


def _recriar_driver(driver: WebDriver, settings: Settings) -> WebDriver:
    """Encerra (best-effort) o driver atual e sobe um novo.

    quit() em driver morto levanta — ignorado de proposito. Falha ao subir
    o novo driver vira ExtractError, com a causa raiz preservada.
    """
    try:
        driver.quit()
    except Exception:
        pass
    try:
        return _init_driver(settings)
    except Exception as exc:
        raise ExtractError(
            f"Falha ao recriar o driver Chrome apos erro de extracao: {exc}"
        ) from exc


def _extrair_produto(
    driver: WebDriver,
    settings: Settings,
    ctx: RunContext,
    produto_nome: str,
    produto_valor: int,
) -> Path:
    """Extrai um unico produto: preenche formulario e baixa XLS."""
    ctx.logger.info("Extraindo: %s (radio value=%s)", produto_nome, produto_valor)

    try:
        driver.get(settings.site_url)
    except Exception as exc:
        # driver.get() nao passa pelo WebDriverWait: sem este wrap, um
        # ReadTimeoutError (urllib3) ou WebDriverException do chromedriver
        # escaparia do retry e abortaria a pipeline no primeiro produto.
        raise FormFillError(
            f"Falha ao carregar {settings.site_url} para {produto_nome}: {exc}"
        ) from exc
    wait: WebDriverWait[WebDriver] = WebDriverWait(driver, settings.postback_timeout)

    try:
        # 1. Selecionar radio do produto
        _selecionar_produto(driver, wait, produto_valor)

        # 2. Aguarda regioes carregarem e marca "Todos"
        _selecionar_todas_regioes(driver, wait)

        # 3. Definir ano inicial / final
        _definir_ano(driver, settings)

        # 4. Definir periodicidade
        _definir_periodicidade(driver, wait, settings)

        # 5. Submeter formulario (apenas exibe os resultados na pagina)
        _clicar_filtrar(driver, wait)

        # 6. Clicar em "Exportar para Excel" (dispara o download do XLS)
        # Tirar a foto ANTES do clique: com rede/cache rapidos, o arquivo pode
        # terminar antes de _aguardar_download iniciar e seria confundido com
        # um XLS antigo.
        estado_download = _estado_download(settings)
        _clicar_exportar(driver, wait)

    except TimeoutException as exc:
        raise FormFillError(
            f"Timeout ao preencher form para {produto_nome}: {exc}"
        ) from exc

    # 7. Aguardar download
    arquivo = _aguardar_download(settings, ctx, produto_nome, estado_download)
    ctx.logger.info("Download concluido: %s", arquivo)
    return arquivo


def _selecionar_produto(driver: WebDriver, wait: WebDriverWait[WebDriver], valor: int) -> None:
    """Clica no radio do produto."""
    radio = wait.until(
        EC.element_to_be_clickable(
            (By.CSS_SELECTOR, f"input[name='produto'][value='{valor}']")
        )
    )
    radio.click()


def _selecionar_todas_regioes(driver: WebDriver, wait: WebDriverWait[WebDriver]) -> None:
    """Aguarda o carregamento das regioes (AJAX) e marca 'Todos'.

    A div #frm-check-regiao passa por 'Selecione um produto' -> 'Carregando...'
    -> lista de checkboxes (postback apos selecionar o produto). Esperar so o
    texto mudar nao basta: 'Carregando...' ja satisfaz essa condicao e o form
    e preenchido cedo demais. Aguardamos os checkboxes de regiao REAIS
    aparecerem (>= 2) e o texto nao estar mais 'Carregando...'.
    """
    def _regioes_carregadas(d: WebDriver) -> bool:
        try:
            div = d.find_element(By.ID, "frm-check-regiao")
            if "Carregando" in div.text:
                return False
            checkboxes = div.find_elements(By.CSS_SELECTOR, "input[type=checkbox]")
            return len(checkboxes) >= 2
        except (NoSuchElementException, StaleElementReferenceException):
            return False

    wait.until(_regioes_carregadas)
    # Marca "Todos" (mini-checkbox)
    todos = driver.find_element(By.CSS_SELECTOR, "input[name='todos_regiao']")
    if not todos.is_selected():
        todos.click()


def _definir_ano(driver: WebDriver, settings: Settings) -> None:
    """Seleciona ano_inicial e ano_final nos dropdowns."""
    Select(
        driver.find_element(By.ID, "imagenet-txt-formulario-ano-inicial")
    ).select_by_value(str(settings.ano))
    Select(
        driver.find_element(By.ID, "imagenet-txt-formulario-ano-final")
    ).select_by_value(str(settings.ano))


def _definir_periodicidade(
    driver: WebDriver, wait: WebDriverWait[WebDriver], settings: Settings
) -> None:
    """Seleciona o radio de periodicidade (diario/mensal/anual)."""
    valor = settings.periodicidade.lower()
    radio = wait.until(
        EC.element_to_be_clickable(
            (By.CSS_SELECTOR, f"input[name='periodicidade'][value='{valor}']")
        )
    )
    if not radio.is_selected():
        radio.click()


def _clicar_filtrar(driver: WebDriver, wait: WebDriverWait[WebDriver]) -> None:
    """Clica no botao 'Filtrar' e aguarda o inicio do download."""
    btn = wait.until(
        EC.element_to_be_clickable(
            (By.CSS_SELECTOR, "button.imagenet-btn-busca-preco")
        )
    )
    btn.click()


def _clicar_exportar(driver: WebDriver, wait: WebDriverWait[WebDriver]) -> None:
    """Clica em 'Exportar para Excel' — e este clique que baixa o XLS.

    O botao 'Filtrar' apenas renderiza os resultados na pagina; o arquivo de
    dados filtrados so e baixado ao clicar neste link (a.imagenet-exportar),
    que aponta para /br/estatistica/preco/exportar.aspx e aparece somente
    apos o filtro retornar resultados.
    """
    link = wait.until(
        EC.element_to_be_clickable(
            (By.CSS_SELECTOR, "a.imagenet-exportar")
        )
    )
    link.click()


def _aguardar_download(
    settings: Settings,
    ctx: RunContext,
    produto_nome: str,
    estado_inicial: dict[str, tuple[int, int]] | None = None,
) -> Path:
    """Monitora ate um XLS novo ou atualizado terminar de gravar.

    Detecta nomes novos e sobrescrita/atualizacao de nomes ja existentes.
    Aguarda tamanho estavel e o desaparecimento do marcador .crdownload.
    """
    xlsx_dir = settings.xlsx_dir.resolve()
    antes = estado_inicial if estado_inicial is not None else _estado_download(settings)
    candidato: Path | None = None
    tamanho_anterior = -1
    leituras_estaveis = 0

    fim = time.time() + settings.download_timeout
    while time.time() < fim:
        time.sleep(1)
        atuais = sorted(
            (p for ext in ("*.xlsx", "*.xls") for p in xlsx_dir.glob(ext)),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        alterados = [
            p for p in atuais
            if (p.stat().st_mtime_ns, p.stat().st_size) != antes.get(p.name)
            and p.stat().st_size > 0
        ]
        if not alterados:
            continue

        atual = alterados[0]
        tamanho = atual.stat().st_size
        if candidato == atual and tamanho == tamanho_anterior:
            leituras_estaveis += 1
        else:
            candidato = atual
            tamanho_anterior = tamanho
            leituras_estaveis = 0

        parcial = atual.with_name(atual.name + ".crdownload")
        if not parcial.exists() and leituras_estaveis >= 2:
            if tamanho < 1024:
                raise DownloadError(
                    f"Arquivo corrompido / muito pequeno: {atual.name} ({tamanho} bytes)"
                )
            return _renomear_arquivo(atual, settings, produto_nome)

    raise DownloadTimeoutError(
        f"Timeout de {settings.download_timeout}s aguardando XLS "
        f"para produto '{produto_nome}' em {xlsx_dir}"
    )


def _estado_download(settings: Settings) -> dict[str, tuple[int, int]]:
    """Retorna (mtime_ns, tamanho) por nome antes de iniciar um download."""
    estado: dict[str, tuple[int, int]] = {}
    for padrao in ("*.xlsx", "*.xls"):
        for path in settings.xlsx_dir.glob(padrao):
            try:
                stat = path.stat()
                estado[path.name] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                # Arquivo sendo removido/substituido durante a leitura.
                continue
    return estado


def _renomear_arquivo(
    arquivo: Path, settings: Settings, produto_nome: str
) -> Path:
    """Renomeia o XLS baixado para um nome padrao (com retry no Windows)."""
    novo_nome = settings.xlsx_dir / f"{produto_nome}_{settings.ano}.xlsx"
    if arquivo.resolve() == novo_nome.resolve():
        return novo_nome.resolve()
    for tentativa in range(5):
        try:
            if novo_nome.exists():
                novo_nome.unlink()
            arquivo.rename(novo_nome)
            return novo_nome.resolve()
        except PermissionError:
            if tentativa < 4:
                time.sleep(2)
                continue
            raise
    # Nunca deve chegar aqui (ou retorna ou raise no ultimo ciclo)
    raise RuntimeError(f"Nao foi possivel renomear {arquivo.name} para {novo_nome.name} apos 5 tentativas")
