from typing import Any

import pytest

from mfit2keep.sources.mfit_parser import day_letter, parse_routine, parse_session
from tests.conftest import exercise, group, serie


def test_day_letter_maps_dia_tipo_to_alphabet() -> None:
    assert day_letter(1) == "A"
    assert day_letter(5) == "E"
    assert day_letter(26) == "Z"


@pytest.mark.parametrize("value", [0, 27, None, "", "abc", True, False])
def test_day_letter_rejects_out_of_range(value: object) -> None:
    assert day_letter(value) is None


def test_parse_session_reads_names_reps_and_rest(session_bicep: dict[str, Any]) -> None:
    workout = parse_session(session_bicep)

    assert workout.name == "Bíceps/Triceps"
    assert [e.name for e in workout.exercises] == [
        "Triceps Coice na Polia",
        "Rosca Scott com Halteres",
        "Esteira Caminhada",
    ]
    assert workout.exercises[0].reps == "3x12 a 15"
    assert workout.exercises[0].rest == "45s"


def test_cardio_without_interval_has_no_rest(session_bicep: dict[str, Any]) -> None:
    cardio = parse_session(session_bicep).exercises[-1]

    # intervalText "0" significa "sem intervalo" — não pode virar "0s" na nota.
    assert cardio.rest is None
    assert cardio.reps == "40"


def test_muscle_group_comes_from_the_exercise_group() -> None:
    supino = exercise("Supino Reto") | {
        "exerciseGroup": {"id": 1, "nome": "Peitoral", "alias": "exercise_group_chest"},
        "exerciseCategory": {"id": 1, "name": "weightlifting"},
    }
    session = {"id": 1, "nome": "X", "exercs": [group(supino)]}

    assert parse_session(session).exercises[0].muscle_group == "Peitoral"


def test_aerobic_category_names_the_group_when_it_is_missing() -> None:
    # Sem o grupo, é a categoria que revela o exercício cujas "repetições"
    # são minutos.
    esteira = exercise("Esteira Caminhada") | {"exerciseCategory": {"name": "aerobic"}}
    session = {"id": 1, "nome": "X", "exercs": [group(esteira)]}

    assert parse_session(session).exercises[0].muscle_group == "Aeróbio"


def test_exercise_without_any_classification_has_no_group(session_bicep: dict[str, Any]) -> None:
    assert all(e.muscle_group is None for e in parse_session(session_bicep).exercises)


def test_load_zero_is_dropped(session_bicep: dict[str, Any]) -> None:
    assert all(e.load is None for e in parse_session(session_bicep).exercises)


def test_load_with_value_gets_unit() -> None:
    session = {"id": 1, "nome": "X", "exercs": [group(exercise("Supino", serie(carga="20")))]}

    assert parse_session(session).exercises[0].load == "20kg"


def test_combined_series_share_a_group() -> None:
    session = {
        "id": 1,
        "nome": "Bi-set",
        "exercs": [
            group(exercise("Rosca Direta"), exercise("Tríceps Testa")),
            group(exercise("Agachamento"), order=1),
        ],
    }

    first, second, third = parse_session(session).exercises
    assert first.group == second.group is not None
    assert third.group is None


def test_exercises_follow_group_order() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [
            group(exercise("Terceiro"), order=2),
            group(exercise("Primeiro"), order=0),
            group(exercise("Segundo"), order=1),
        ],
    }

    assert [e.name for e in parse_session(session).exercises] == [
        "Primeiro",
        "Segundo",
        "Terceiro",
    ]


def test_repeated_series_are_deduplicated() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [group(exercise("Supino", serie(), serie(), serie()))],
    }

    # Três séries idênticas viram um texto só, não "3x12 / 3x12 / 3x12".
    assert parse_session(session).exercises[0].reps == "3x12 a 15"


def test_distinct_series_are_joined() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [group(exercise("Supino", serie(repeticao="12"), serie(repeticao="10")))],
    }

    assert parse_session(session).exercises[0].reps == "12 / 10"


def test_parse_routine_uses_day_metadata(
    routine: dict[str, Any], session_bicep: dict[str, Any]
) -> None:
    sessions = {
        "156902750": session_bicep,
        "156902751": {"id": 156902751, "nome": "Costa", "exercs": [group(exercise("Remada"))]},
    }

    workouts = parse_routine(routine, sessions)

    assert [w.title for w in workouts] == ["A — Bíceps/Triceps", "B — Costa"]


def test_parse_routine_skips_days_without_session(routine: dict[str, Any]) -> None:
    workouts = parse_routine(routine, {"156902750": {"id": 1, "nome": "X", "exercs": []}})

    assert len(workouts) == 1


def test_exercise_without_name_gets_placeholder() -> None:
    anonymous = exercise("") | {"name": None}
    session = {"id": 1, "nome": "X", "exercs": [group(anonymous)]}

    assert parse_session(session).exercises[0].name == "Exercício sem nome"


def test_series_columns_stay_aligned() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [
            group(
                exercise(
                    "Supino",
                    serie(repeticao="12", carga="20", intervalText="60"),
                    serie(repeticao="10", carga="30", intervalText="60"),
                )
            )
        ],
    }

    supino = parse_session(session).exercises[0]

    assert supino.reps == "12 / 10"
    assert supino.load == "20kg / 30kg"
    # Coluna constante encolhe: mostrar "60s" uma vez não é ambíguo.
    assert supino.rest == "60s"


def test_missing_value_in_a_varying_column_keeps_its_slot() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [
            group(
                exercise(
                    "Supino",
                    serie(repeticao="12", carga="0"),
                    serie(repeticao="10", carga="30"),
                )
            )
        ],
    }

    supino = parse_session(session).exercises[0]

    # Sem o "—", a carga "30kg" pareceria valer para a primeira série.
    assert supino.reps == "12 / 10"
    assert supino.load == "— / 30kg"


def test_identical_series_collapse_to_one_row() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [group(exercise("Supino", serie(), serie(), serie()))],
    }

    supino = parse_session(session).exercises[0]

    assert supino.reps == "3x12 a 15"
    assert supino.rest == "45s"


def test_null_day_type_does_not_break_the_sort() -> None:
    # A API já mandou diaTipo nulo; comparar None com int derrubaria o sync.
    routine = {"workouts": [{"id": 1, "diaTipo": None}, {"id": 2, "diaTipo": 1}]}
    sessions = {"1": {"id": 1, "nome": "Sem dia"}, "2": {"id": 2, "nome": "Dia A"}}

    workouts = parse_routine(routine, sessions)

    assert {w.name for w in workouts} == {"Sem dia", "Dia A"}


def test_valid_day_order_is_still_respected() -> None:
    routine = {"workouts": [{"id": 2, "diaTipo": 2}, {"id": 1, "diaTipo": 1}]}
    sessions = {"1": {"id": 1, "nome": "Primeiro"}, "2": {"id": 2, "nome": "Segundo"}}

    assert [w.name for w in parse_routine(routine, sessions)] == ["Primeiro", "Segundo"]


def test_non_numeric_interval_is_shown_instead_of_crashing() -> None:
    session = {
        "id": 1,
        "nome": "X",
        "exercs": [group(exercise("Supino", serie(intervalText="", intervalSeconds="1:30")))],
    }

    assert parse_session(session).exercises[0].rest == "1:30"


def test_line_break_in_the_name_is_flattened() -> None:
    # Quebra de linha cortaria o item do Markdown ao meio e viraria um item sem
    # checkbox no Keep — nos dois casos a marcação do usuário se perderia.
    anonymous = exercise("") | {"name": "Supino\nInclinado"}
    session = {"id": 1, "nome": "X", "exercs": [group(anonymous)]}

    assert parse_session(session).exercises[0].name == "Supino Inclinado"


@pytest.mark.parametrize(
    ("carga", "esperado"),
    [("0", None), ("0,0", None), ("0.00", None), ("1.2.3", "1.2.3"), ("12,5", "12,5kg")],
)
def test_load_handles_comma_zeros_and_non_numeric_values(carga: str, esperado: str | None) -> None:
    session = {"id": 1, "nome": "X", "exercs": [group(exercise("Supino", serie(carga=carga)))]}

    assert parse_session(session).exercises[0].load == esperado


def test_parse_session_falls_back_to_session_day_type() -> None:
    workout = parse_session({"id": 1, "nome": "Peito", "diaTipo": 3}, day={"id": 1})

    assert workout.letter == "C"
