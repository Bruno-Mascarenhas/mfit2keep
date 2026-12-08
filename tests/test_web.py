"""O painel local: isolamento, e nenhum segredo de volta para o navegador."""

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import keyring
import pytest

from mfit2keep import config, keep_auth, secrets_store, web
from mfit2keep.config import ConfigError
from mfit2keep.models import Exercise, Workout
from mfit2keep.render import RenderOptions, RepsMode, TitleStyle, note_title, watch_reps
from mfit2keep.sources.mfit import MfitSource
from mfit2keep.sources.mfit_api import MfitError


@pytest.fixture
def painel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str]]:
    """Sobe o servidor numa porta livre e devolve (url_base, token)."""
    monkeypatch.setenv("MFIT2KEEP_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("MFIT2KEEP_STATE_DIR", str(tmp_path / "estado"))
    store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, u: store.get((s, u)))
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: store.__setitem__((s, u), p))
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: store.pop((s, u), None))

    servidor, url = web.build_server(0)
    base, token = url.split("/?t=")
    thread = threading.Thread(target=servidor.serve_forever, daemon=True)
    thread.start()
    try:
        yield base, token
    finally:
        servidor.shutdown()
        servidor.server_close()
        thread.join(timeout=5)


def pedir(
    base: str, rota: str, token: str | None = None, corpo: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    dados = None if corpo is None else json.dumps(corpo).encode("utf-8")
    requisicao = urllib.request.Request(base + rota, data=dados)
    requisicao.add_header("Content-Type", "application/json")
    if token is not None:
        requisicao.add_header("X-Token", token)
    try:
        with urllib.request.urlopen(requisicao, timeout=10) as resposta:
            return resposta.status, json.loads(resposta.read())
    except urllib.error.HTTPError as erro:
        # O HTTPError também é a resposta, com o socket aberto dentro.
        with erro:
            return erro.code, json.loads(erro.read())


def test_serves_the_page_without_a_token(painel: tuple[str, str]) -> None:
    base, _ = painel

    with urllib.request.urlopen(base + "/", timeout=10) as resposta:
        corpo = resposta.read().decode("utf-8")

    # A página em si não é segredo — o que ela faz é que exige token.
    assert resposta.status == 200
    assert "mfit2keep" in corpo


def test_api_refuses_without_token(painel: tuple[str, str]) -> None:
    base, _ = painel

    status, corpo = pedir(base, "/api/estado")

    assert status == 403
    assert "Token" in corpo["erro"]


def test_api_refuses_with_the_wrong_token(painel: tuple[str, str]) -> None:
    base, _ = painel

    status, _ = pedir(base, "/api/estado", token="chute")

    assert status == 403


def test_write_action_refuses_without_token(painel: tuple[str, str]) -> None:
    base, _ = painel

    status, _ = pedir(base, "/api/config", corpo={"mfit_email": "invasor@x.com"})

    assert status == 403


def test_state_never_returns_the_secrets(painel: tuple[str, str]) -> None:
    base, token = painel
    pedir(
        base,
        "/api/config",
        token,
        {"mfit_email": "eu@x.com", "mfit_password": "minha-senha", "google_email": "eu@gmail.com"},
    )

    status, estado = pedir(base, "/api/estado", token)

    assert status == 200
    # A tela mostra "tem senha", nunca a senha.
    assert "minha-senha" not in json.dumps(estado)
    assert estado["tem_senha"] is True
    assert estado["mfit_email"] == "eu@x.com"


def test_saving_writes_the_env_file(painel: tuple[str, str], tmp_path: Path) -> None:
    base, token = painel

    status, _ = pedir(
        base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "segredo"}
    )

    assert status == 200
    conteudo = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MFIT_EMAIL=eu@x.com" in conteudo


def test_saving_without_password_keeps_the_previous_one(
    painel: tuple[str, str], tmp_path: Path
) -> None:
    base, token = painel
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "segredo"})

    # Campo de senha em branco significa "não mexer", não "apagar".
    pedir(base, "/api/config", token, {"mfit_email": "outro@x.com"})

    conteudo = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MFIT_PASSWORD=segredo" in conteudo
    assert "MFIT_EMAIL=outro@x.com" in conteudo


def test_empty_save_is_reported(painel: tuple[str, str]) -> None:
    base, token = painel

    status, corpo = pedir(base, "/api/config", token, {})

    assert status == 400
    assert "Nada para salvar" in corpo["erro"]


def test_expected_error_becomes_a_message_not_a_crash(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel

    def explode(_payload: dict[str, Any]) -> dict[str, Any]:
        raise ConfigError("faltou alguma coisa")

    monkeypatch.setitem(web.ACTIONS, "/api/proteger", explode)

    status, corpo = pedir(base, "/api/proteger", token, {})

    assert status == 400
    assert corpo["erro"] == "faltou alguma coisa"


def test_unknown_route_is_not_found(painel: tuple[str, str]) -> None:
    base, token = painel

    status, _ = pedir(base, "/api/inexistente", token, {})

    assert status == 404


def test_static_files_are_served(painel: tuple[str, str]) -> None:
    base, _ = painel

    with urllib.request.urlopen(base + "/static/app.js", timeout=10) as resposta:
        assert resposta.status == 200
        assert "text/javascript" in resposta.headers["Content-Type"]


def test_directory_traversal_is_blocked(painel: tuple[str, str]) -> None:
    base, _ = painel

    status, _ = pedir(base, "/static/../../../etc/passwd")

    assert status == 404


def test_each_run_gets_a_different_token() -> None:
    primeiro, url_a = web.build_server(0)
    segundo, url_b = web.build_server(0)
    try:
        assert url_a.split("?t=")[1] != url_b.split("?t=")[1]
    finally:
        primeiro.server_close()
        segundo.server_close()


def test_server_binds_only_to_loopback() -> None:
    servidor, _ = web.build_server(0)
    try:
        # Escutar em 0.0.0.0 exporia a senha para a rede local.
        assert servidor.server_address[0] == "127.0.0.1"
    finally:
        servidor.server_close()


def test_frontend_files_exist() -> None:
    diretorio = web.frontend_dir()

    assert (diretorio / "index.html").is_file()
    assert (diretorio / "app.js").is_file()
    assert (diretorio / "style.css").is_file()


def test_state_queries_the_keyring_only_once(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    chamadas = 0
    original = keep_auth.stored_backend

    def contando(settings: Any) -> Any:
        nonlocal chamadas
        chamadas += 1
        return original(settings)

    monkeypatch.setattr(keep_auth, "stored_backend", contando)

    web.read_state()

    # A tela recarrega o estado depois de cada ação; cada consulta bate no keyring.
    assert chamadas == 1


def test_exception_group_from_the_task_group_becomes_a_message(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel

    def explode(_payload: dict[str, Any]) -> dict[str, Any]:
        # Os dias vêm de um TaskGroup: o erro chega sempre embrulhado.
        raise ExceptionGroup("dias", [MfitError("token expirou")])

    monkeypatch.setitem(web.ACTIONS, "/api/sync", explode)

    status, corpo = pedir(base, "/api/sync", token, {})

    assert status == 400
    assert corpo["erro"] == "token expirou"


def test_listing_routines_without_step_one_says_what_to_do(painel: tuple[str, str]) -> None:
    base, token = painel

    status, corpo = pedir(base, "/api/rotinas", token, {})

    assert status == 400
    assert "passo 1" in corpo["erro"]


def test_sync_without_the_keep_token_fails_before_touching_the_network(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "segredo"})

    async def nunca(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("não deveria ter buscado os treinos na rede")

    monkeypatch.setattr(MfitSource, "fetch_workouts", nunca)

    status, corpo = pedir(base, "/api/sync", token, {"routine_id": "1"})

    assert status == 400
    assert "passo 2" in corpo["erro"]


def test_changing_the_password_keeps_it_protected(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel
    monkeypatch.setattr(secrets_store, "cipher_available", lambda: True)
    monkeypatch.setattr(secrets_store, "encrypt", lambda _chave, valor: f"cifrado:{valor}")
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "velha"})
    pedir(base, "/api/proteger", token, {})

    _, corpo = pedir(base, "/api/config", token, {"mfit_password": "nova"})

    # Gravar em texto puro invalida o cifrado; sem recifrar, trocar a senha
    # desprotegeria o .env sem o usuário perceber.
    assert corpo["senha_cifrada"] is True
    assert "protegida" in corpo["mensagem"]


def test_changing_the_password_warns_when_it_cannot_reprotect(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel
    monkeypatch.setattr(secrets_store, "cipher_available", lambda: True)
    monkeypatch.setattr(secrets_store, "encrypt", lambda _chave, valor: f"cifrado:{valor}")
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "velha"})
    pedir(base, "/api/proteger", token, {})

    monkeypatch.setattr(secrets_store, "cipher_available", lambda: False)
    _, corpo = pedir(base, "/api/config", token, {"mfit_password": "nova"})

    assert corpo["senha_cifrada"] is False
    assert "texto puro" in corpo["mensagem"]


def test_the_anonymous_window_step_does_not_offer_a_normal_link() -> None:
    pagina = (web.frontend_dir() / "index.html").read_text(encoding="utf-8")

    # Um link abriria aba normal — o contrário do que o passo manda fazer.
    assert 'href="https://accounts.google.com/EmbeddedSetup"' not in pagina
    assert "endereco-google" in pagina


def test_the_tab_has_an_icon(painel: tuple[str, str]) -> None:
    base, _ = painel

    with urllib.request.urlopen(base + "/static/favicon.svg", timeout=10) as resposta:
        assert resposta.status == 200
        assert resposta.headers["Content-Type"] == "image/svg+xml"

    pagina = (web.frontend_dir() / "index.html").read_text(encoding="utf-8")
    # Sem o link, o navegador mostra o globo genérico na aba.
    assert 'rel="icon"' in pagina


def test_the_screen_offers_the_note_format_options() -> None:
    pagina = (web.frontend_dir() / "index.html").read_text(encoding="utf-8")

    # Sem os dois seletores, o passo 4 só sabe criar nota no formato padrão.
    assert 'id="styles"' in pagina
    assert 'id="reps"' in pagina
    # A dica é o que explica a escolha para quem nunca viu a CLI, e o
    # aria-describedby é o que a entrega para o leitor de tela.
    assert pagina.count('role="tooltip"') == 2
    assert pagina.count('aria-describedby="dica-styles"') == 2
    assert pagina.count('aria-describedby="dica-reps"') == 2


def test_the_live_example_on_the_screen_matches_what_render_produces() -> None:
    """O exemplo ao vivo é escrito em JS, mas quem manda no formato é o render.

    Sem esta amarra, mudar o render deixaria a tela prometendo uma linha que
    as notas não têm — e ninguém perceberia até abrir o relógio.
    """
    app_js = (web.frontend_dir() / "app.js").read_text(encoding="utf-8")
    treino = Workout(id="1", name="Peito e Tríceps", letter="A")
    supino = Exercise(name="Supino", reps="3 a 4x de 12 a 15")

    for style in TitleStyle:
        esperado = note_title(treino, RenderOptions(style=style))
        assert f'{style.value}: "{esperado}"' in app_js

    for mode in RepsMode:
        assert f'{mode.value}: "Supino — {watch_reps(supino, mode)}"' in app_js


def _um_treino(*_args: object, **_kwargs: object) -> list[Workout]:
    return [
        Workout(
            id="1",
            name="Peito e Tríceps",
            letter="A",
            exercises=[Exercise(name="Supino Reto", reps="3 a 4x de 12 a 15")],
        )
    ]


def _sincronizar(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **opcoes: str
) -> dict[str, str]:
    """Sincroniza uma rotina de mentira no destino local e devolve a nota."""
    base, token = painel
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "segredo"})

    async def treinos(*args: object, **kwargs: object) -> list[Workout]:
        return _um_treino(*args, **kwargs)

    monkeypatch.setattr(MfitSource, "fetch_workouts", treinos)
    # O destino local grava em ./notas; sem isto, a suíte sujaria o repositório.
    monkeypatch.chdir(tmp_path)

    status, corpo = pedir(
        base, "/api/sync", token, {"routine_id": "1", "destino": "local", **opcoes}
    )

    assert status == 200
    nota: dict[str, str] = corpo["notas"][0]
    return nota


def test_sync_uses_the_options_chosen_on_the_screen(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    nota = _sincronizar(painel, monkeypatch, tmp_path, styles="musculos", reps="min")

    assert nota["titulo"] == "🐦💪 A — Peito e Tríceps"
    assert "3x12" in Path(nota["onde"]).read_text(encoding="utf-8")


def test_sync_without_options_keeps_the_default_format(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    nota = _sincronizar(painel, monkeypatch, tmp_path)

    assert nota["titulo"] == "🏋️ A — Peito e Tríceps"
    assert "3 a 4x de 12 a 15" in Path(nota["onde"]).read_text(encoding="utf-8")


def test_sync_refuses_an_option_that_is_not_in_the_menu(painel: tuple[str, str]) -> None:
    base, token = painel

    status, corpo = pedir(
        base, "/api/sync", token, {"routine_id": "1", "destino": "local", "styles": "arco-iris"}
    )

    # A rota é HTTP: o valor não pode vir de fora do menu só porque o <select> é nosso.
    assert status == 400
    assert "arco-iris" in corpo["erro"]
    assert "musculos" in corpo["erro"]


def test_config_rejects_newline_injection(painel: tuple[str, str], tmp_path: Path) -> None:
    base, token = painel

    status, corpo = pedir(
        base,
        "/api/config",
        token,
        {"mfit_email": "eu@x.com", "mfit_password": "ok\nMFIT_TOKEN=injetado"},
    )

    assert status == 400
    assert "quebra de linha" in corpo["erro"]
    assert not (tmp_path / ".env").exists()


def test_config_round_trips_special_characters_in_password(painel: tuple[str, str]) -> None:
    base, token = painel
    senha = 's#nha "forte" ${USER}'

    status, _ = pedir(
        base,
        "/api/config",
        token,
        {"mfit_email": "eu@x.com", "mfit_password": senha},
    )

    assert status == 200
    assert config.load_settings().password == senha


def test_changing_encrypted_password_never_writes_plaintext(
    painel: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, token = painel
    monkeypatch.setattr(secrets_store, "cipher_available", lambda: True)
    monkeypatch.setattr(secrets_store, "encrypt", lambda _chave, valor: f"cifrado:{valor}")
    pedir(base, "/api/config", token, {"mfit_email": "eu@x.com", "mfit_password": "velha"})
    pedir(base, "/api/proteger", token, {})

    gravacoes: list[list[str]] = []
    original = config.replace_env_vars

    def espionar(linhas: list[str]) -> Path:
        gravacoes.append(list(linhas))
        return original(linhas)

    monkeypatch.setattr(web, "replace_env_vars", espionar)

    status, corpo = pedir(base, "/api/config", token, {"mfit_password": "nova"})

    assert status == 200
    assert corpo["senha_cifrada"] is True
    assert all("MFIT_PASSWORD=" not in linha for lote in gravacoes for linha in lote)


@pytest.mark.parametrize("raw_body", ["[]", "null", "123"])
def test_non_object_json_body_returns_400(painel: tuple[str, str], raw_body: str) -> None:
    base, token = painel
    req = urllib.request.Request(
        base + "/api/config",
        data=raw_body.encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Token": token},
    )

    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(req, timeout=10)

    assert info.value.code == 400
    info.value.close()


def test_oversized_body_is_rejected_with_413(painel: tuple[str, str]) -> None:
    base, token = painel
    grande = json.dumps({"mfit_email": "a" * (web.MAX_BODY_BYTES + 100)}).encode("utf-8")
    req = urllib.request.Request(
        base + "/api/config",
        data=grande,
        headers={"Content-Type": "application/json", "X-Token": token},
    )

    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(req, timeout=10)

    assert info.value.code == 413
    assert json.loads(info.value.read())["erro"] == "Corpo grande demais."
    info.value.close()


def test_negative_content_length_returns_400(painel: tuple[str, str]) -> None:
    base, token = painel
    req = urllib.request.Request(
        base + "/api/config",
        data=b'{"mfit_email":"eu@x.com"}',
        headers={"Content-Type": "application/json", "X-Token": token, "Content-Length": "-1"},
    )

    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(req, timeout=10)

    assert info.value.code == 400
    assert json.loads(info.value.read())["erro"] == "Corpo inválido."
    info.value.close()


def test_foreign_host_header_is_blocked_against_dns_rebinding(painel: tuple[str, str]) -> None:
    base, token = painel
    req = urllib.request.Request(
        base + "/api/estado",
        headers={"X-Token": token, "Host": "evil.example:8080"},
    )

    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(req, timeout=10)

    assert info.value.code == 403
    info.value.close()


def test_responses_carry_security_headers(painel: tuple[str, str]) -> None:
    base, _ = painel

    with urllib.request.urlopen(base + "/", timeout=10) as resposta:
        assert resposta.headers["X-Content-Type-Options"] == "nosniff"
        assert resposta.headers["Referrer-Policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in resposta.headers["Content-Security-Policy"]


def test_sync_refuses_invalid_destination(painel: tuple[str, str]) -> None:
    base, token = painel

    status, corpo = pedir(base, "/api/sync", token, {"routine_id": "1", "destino": "desconhecido"})

    assert status == 400
    assert "desconhecido" in corpo["erro"]
