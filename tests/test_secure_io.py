import asyncio
import concurrent.futures
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from mfit2keep import secure_io
from mfit2keep.secure_io import (
    ensure_private_dir,
    exclusive_lock,
    is_world_readable,
    read_secret_json,
    write_secret,
    write_secret_json,
)


@pytest.fixture(autouse=True)
def permissive_umask() -> Iterator[None]:
    """umask 0 é o pior caso: sem ele o teste de modo passaria por sorte."""
    if not secure_io.POSIX:
        yield
        return
    previous = os.umask(0)
    yield
    os.umask(previous)


@pytest.mark.skipif(not secure_io.POSIX, reason="modo de arquivo é conceito POSIX")
def test_secret_file_is_never_world_readable(tmp_path: Path) -> None:
    path = tmp_path / "token.json"

    write_secret(path, "aas_et/SECRETO")

    # O arquivo tem que nascer 0600 — write_text + chmod deixaria uma janela 0666.
    assert path.stat().st_mode & 0o777 == 0o600
    assert not is_world_readable(path)


@pytest.mark.skipif(not secure_io.POSIX, reason="modo de arquivo é conceito POSIX")
def test_parent_directory_is_private(tmp_path: Path) -> None:
    path = tmp_path / "estado" / "token.json"

    write_secret(path, "segredo")

    assert path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(not secure_io.POSIX, reason="modo de arquivo é conceito POSIX")
def test_existing_loose_directory_is_tightened(tmp_path: Path) -> None:
    loose = tmp_path / "estado"
    loose.mkdir(mode=0o755)

    ensure_private_dir(loose)

    assert loose.stat().st_mode & 0o077 == 0


def test_content_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "token.json"

    write_secret_json(path, {"token": "aas_et/abc", "device_id": "dead"})

    assert read_secret_json(path) == {"token": "aas_et/abc", "device_id": "dead"}


def test_overwrite_replaces_the_content(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    write_secret(path, "primeiro")

    write_secret(path, "segundo")

    assert path.read_text(encoding="utf-8") == "segundo"


@pytest.mark.skipif(not secure_io.POSIX, reason="modo de arquivo é conceito POSIX")
def test_overwrite_keeps_the_restricted_mode(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    write_secret(path, "primeiro")

    write_secret(path, "segundo")

    assert path.stat().st_mode & 0o777 == 0o600


def test_no_temporary_file_is_left_behind(tmp_path: Path) -> None:
    write_secret(tmp_path / "token.json", "segredo")

    assert [p.name for p in tmp_path.iterdir()] == ["token.json"]


def test_missing_file_reads_as_none(tmp_path: Path) -> None:
    assert read_secret_json(tmp_path / "nao-existe.json") is None


def test_corrupted_file_reads_as_none(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    path.write_text("{isso nao e json", encoding="utf-8")

    assert read_secret_json(path) is None


def test_non_object_json_reads_as_none(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    assert read_secret_json(path) is None


def test_write_is_atomic_on_failure(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    write_secret(path, "conteudo bom")

    class Explosivo:
        def __str__(self) -> str:
            raise RuntimeError("falha no meio da escrita")

    with pytest.raises(TypeError):
        write_secret(path, Explosivo())  # type: ignore[arg-type]

    # O arquivo anterior continua íntegro e nenhum .tmp sobra.
    assert path.read_text(encoding="utf-8") == "conteudo bom"
    assert [p.name for p in tmp_path.iterdir()] == ["token.json"]


async def test_lock_serializes_two_processes(tmp_path: Path) -> None:
    """A trava é entre processos — subprocesso de verdade, não thread."""
    alvo = tmp_path / "estado.json"
    script = tmp_path / "escreve.py"
    script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "from mfit2keep.secure_io import exclusive_lock\n"
        "alvo = Path(sys.argv[1])\n"
        "with exclusive_lock(alvo):\n"
        "    atual = alvo.read_text() if alvo.exists() else ''\n"
        "    time.sleep(0.2)\n"
        "    alvo.write_text(atual + sys.argv[2])\n",
        encoding="utf-8",
    )

    processos = [
        await asyncio.create_subprocess_exec(sys.executable, str(script), str(alvo), letra)
        for letra in ("a", "b")
    ]
    for processo in processos:
        assert await processo.wait() == 0

    # Sem a trava, o segundo leria antes do primeiro gravar e sobrescreveria.
    assert sorted(alvo.read_text(encoding="utf-8")) == ["a", "b"]


def test_lock_is_reentrant_across_calls(tmp_path: Path) -> None:
    alvo = tmp_path / "estado.json"

    with exclusive_lock(alvo):
        pass
    with exclusive_lock(alvo):
        pass  # travar de novo depois de soltar tem que funcionar


@pytest.mark.skipif(not secure_io.POSIX, reason="modo POSIX não existe no Windows")
def test_posix_reports_world_readable(tmp_path: Path) -> None:
    frouxo = tmp_path / "frouxo.json"
    frouxo.write_text("{}", encoding="utf-8")
    frouxo.chmod(0o644)

    assert is_world_readable(frouxo)


@pytest.mark.skipif(secure_io.POSIX, reason="só o Windows não inspeciona ACL")
def test_windows_does_not_claim_to_know_the_acl(tmp_path: Path) -> None:
    alvo = tmp_path / "token.json"
    write_secret(alvo, "segredo")

    # Responder False sem olhar a ACL seria dar garantia não verificada;
    # o contrato é justamente não afirmar nada ali.
    assert is_world_readable(alvo) is False


def test_concurrent_writes_in_same_process_never_collide(tmp_path: Path) -> None:
    alvo = tmp_path / "token.json"

    def gravar(indice: int) -> None:
        write_secret(alvo, f"valor-{indice}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(gravar, i) for i in range(40)]
        for future in futures:
            future.result()

    assert alvo.read_text(encoding="utf-8").startswith("valor-")
    assert [p.name for p in tmp_path.iterdir()] == ["token.json"]


def test_exclusive_lock_does_not_unlock_if_locking_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alvo = tmp_path / "estado.json"
    unlocked = False

    def fail_lock(_descriptor: int) -> None:
        raise OSError("deadlock")

    def track_unlock(_descriptor: int) -> None:
        nonlocal unlocked
        unlocked = True

    monkeypatch.setattr(secure_io, "_lock", fail_lock)
    monkeypatch.setattr(secure_io, "_unlock", track_unlock)

    with pytest.raises(OSError, match="deadlock"), exclusive_lock(alvo):
        pass

    assert not unlocked


def test_replace_with_retry_recovers_from_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp = tmp_path / ".tmp"
    alvo = tmp_path / "token.json"
    tmp.write_text("novo", encoding="utf-8")
    alvo.write_text("antigo", encoding="utf-8")

    real_replace = os.replace
    tentativas = 0

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal tentativas
        tentativas += 1
        if tentativas <= 2:
            raise PermissionError("WinError 5")
        real_replace(src, dst)

    monkeypatch.setattr(secure_io, "_WIN_REPLACE_DELAY", 0.0)
    monkeypatch.setattr(os, "replace", flaky_replace)

    secure_io._replace_with_retry(tmp, alvo)

    assert tentativas == 3
    assert alvo.read_text(encoding="utf-8") == "novo"


def test_replace_with_retry_propagates_persistent_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp = tmp_path / ".tmp"
    alvo = tmp_path / "token.json"
    tmp.write_text("novo", encoding="utf-8")

    def always_denied(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise PermissionError("WinError 5")

    monkeypatch.setattr(secure_io, "_WIN_REPLACE_DELAY", 0.0)
    monkeypatch.setattr(os, "replace", always_denied)

    with pytest.raises(PermissionError, match="WinError 5"):
        secure_io._replace_with_retry(tmp, alvo)
