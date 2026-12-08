"""Como a CLI traduz erro em mensagem — e o que ela nunca pode esconder."""

import asyncio
import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from mfit2keep import cli, secrets_store
from mfit2keep.cli import _fail, _run, app
from mfit2keep.config import ConfigError
from mfit2keep.interchange import workouts_to_dict
from mfit2keep.models import Exercise, Workout
from mfit2keep.sources.mfit_api import MfitError


async def _raise(error: BaseException) -> None:
    raise error


async def _in_task_group(*errors: BaseException) -> None:
    """Reproduz o TaskGroup que busca os dias do treino em paralelo."""
    async with asyncio.TaskGroup() as group:
        for error in errors:
            group.create_task(_raise(error))


def test_expected_error_becomes_a_clean_exit() -> None:
    with pytest.raises(typer.Exit) as info:
        _run(_raise(MfitError("credencial inválida")))

    assert info.value.exit_code == 1


def test_expected_error_inside_a_task_group_is_unwrapped() -> None:
    # Sem desembrulhar, o usuário veria um traceback de ExceptionGroup.
    with pytest.raises(typer.Exit):
        _run(_in_task_group(MfitError("dia 2 não existe")))


def test_several_expected_errors_still_exit_cleanly() -> None:
    with pytest.raises(typer.Exit):
        _run(_in_task_group(MfitError("dia 2"), ConfigError("falta MFIT_EMAIL")))


def test_unexpected_error_is_never_swallowed() -> None:
    # Um KeyError é bug no parser: esconder atrás da mensagem amigável do MFIT
    # deixaria o usuário sem traceback e sem saber que existe defeito.
    with pytest.raises(BaseExceptionGroup) as info:
        _run(_in_task_group(MfitError("dia 2 não existe"), KeyError("nome")))

    assert info.group_contains(KeyError)


def test_keyboard_interrupt_is_never_swallowed() -> None:
    # O asyncio.run repropaga o Ctrl+C puro, sem embrulhar em grupo — o que
    # importa é que ele não vire "saída limpa" por causa do erro previsto ao lado.
    with pytest.raises(KeyboardInterrupt):
        _run(_in_task_group(MfitError("dia 2 não existe"), KeyboardInterrupt()))


def test_lone_unexpected_error_propagates() -> None:
    with pytest.raises(ZeroDivisionError):
        _run(_raise(ZeroDivisionError("bug")))


def test_fail_escapes_rich_markup_brackets() -> None:
    with pytest.raises(typer.Exit) as info:
        _fail(ConfigError("erro com [/] e [bold]"))

    assert info.value.exit_code == 1


def test_preview_prints_exercise_with_brackets_without_markup_error(tmp_path: Path) -> None:
    arquivo = tmp_path / "treinos.json"
    arquivo.write_text(
        json.dumps(
            workouts_to_dict(
                [
                    Workout(
                        id="1",
                        name="Treino [A] [/]",
                        exercises=[Exercise(name="Supino [drop-set] [/]", reps="3x10")],
                    )
                ]
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["preview", "--fonte", "arquivo", "--arquivo", str(arquivo)])

    assert result.exit_code == 0
    assert "[drop-set] [/]" in result.output


def test_secrets_protect_handles_config_error_on_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("MFIT_PASSWORD=segredo\n", encoding="utf-8")
    monkeypatch.setenv("MFIT2KEEP_ENV_FILE", str(env))
    monkeypatch.setattr(secrets_store, "cipher_available", lambda: True)
    monkeypatch.setattr(secrets_store, "encrypt", lambda _k, _v: "blob")
    monkeypatch.setattr(
        cli,
        "replace_env_vars",
        lambda _lines: (_ for _ in ()).throw(ConfigError("sobra em texto puro [/]")),
    )

    result = CliRunner().invoke(app, ["segredos", "proteger", "--escrever"])

    assert result.exit_code == 1
    assert "sobra em texto puro [/]" in result.output


def test_export_handles_os_error_cleanly(tmp_path: Path) -> None:
    arquivo_treino = tmp_path / "treinos.json"
    arquivo_treino.write_text(
        json.dumps(workouts_to_dict([Workout(id="1", name="Peito", exercises=[])])),
        encoding="utf-8",
    )
    pai_arquivo = tmp_path / "arquivo"
    pai_arquivo.write_text("bloqueio", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "exportar",
            "--fonte",
            "arquivo",
            "--arquivo",
            str(arquivo_treino),
            "--saida",
            str(pai_arquivo / "saida.json"),
        ],
    )

    assert result.exit_code == 1
