"""Destino Google Keep, via ``gkeepapi`` (não oficial).

A API oficial do Keep é Workspace-only, então conta pessoal só chega lá pelo
``gkeepapi`` autenticado com master token — veja :mod:`mfit2keep.keep_auth`.

Quatro particularidades moldam este arquivo:

* ``gkeepapi`` é síncrono (usa ``requests``), então tudo vai para uma thread com
  :func:`asyncio.to_thread` — o loop não pode bloquear.
* ``List.add()`` sem ``sort`` explícito embaralha a lista. A ordem dos
  exercícios importa, então replicamos o que o ``createList`` faz: um ``sort``
  inteiro decrescente por item.
* A ordem das *notas* na tela tem o mesmo problema, um nível acima: a
  ``gkeepapi`` sorteia o ``sortValue`` de cada nota nova, e a rotina sai
  embaralhada no celular e no relógio. Veja :func:`_order`.
* O Keep não guarda metadados nossos na nota, então o vínculo
  ``external_id -> id da nota`` fica num mapa local, em ``.state/``.
"""

import asyncio
import contextlib
import random
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Protocol

import gkeepapi
import requests
from gkeepapi.exception import (
    APIException,
    KeepException,
    LoginException,
    ResyncRequiredException,
)
from gkeepapi.node import List as KeepList

from mfit2keep.config import STATE_DIR, state_dir
from mfit2keep.destinations.base import (
    MARKER,
    Action,
    DestinationError,
    NoteDestination,
    NoteResult,
)
from mfit2keep.keep_auth import KeepAuthError, KeepCredentials
from mfit2keep.matching import CheckedState
from mfit2keep.models import ChecklistItem, ChecklistNote
from mfit2keep.secure_io import exclusive_lock, read_secret_json, write_secret_json

_DEFAULT_NOTE_MAP = STATE_DIR / "keep_notes.json"
_DEFAULT_STATE_CACHE = STATE_DIR / "keep_state.json"
NOTE_MAP = _DEFAULT_NOTE_MAP
STATE_CACHE = _DEFAULT_STATE_CACHE
NOTE_URL = "https://keep.google.com/#NOTE/{}"


class KeepError(DestinationError):
    """Falha ao comunicar com o Google Keep."""


def _note_map_path() -> Path:
    return NOTE_MAP if NOTE_MAP != _DEFAULT_NOTE_MAP else state_dir() / "keep_notes.json"


def _state_cache_path() -> Path:
    return STATE_CACHE if STATE_CACHE != _DEFAULT_STATE_CACHE else state_dir() / "keep_state.json"


#: Distância entre duas notas vizinhas na ordenação do Keep. É o passo que o
#: próprio Keep usa quando você arrasta uma nota na tela (2^20).
SORT_STEP = 1 << 20


class KeepClient(Protocol):
    """Só o que usamos do ``gkeepapi.Keep`` — permite injetar um fake nos testes."""

    def authenticate(
        self,
        email: str,
        master_token: str,
        state: dict[str, Any] | None = ...,
        sync: bool = ...,
        device_id: str | None = ...,
    ) -> None: ...

    def get(self, node_id: str) -> Any: ...

    def createList(
        self, title: str | None = ..., items: list[tuple[str, bool]] | None = ...
    ) -> Any: ...

    def sync(self, resync: bool = ...) -> None: ...

    def dump(self) -> dict[str, Any]: ...

    def findLabel(self, query: str, create: bool = ...) -> Any: ...

    def find(self, labels: list[Any] | None = ..., trashed: bool | None = ...) -> Any: ...

    def all(self) -> Any: ...


class KeepDestination(NoteDestination):
    """Cria/atualiza uma nota de checkboxes por treino.

    Ao atualizar, os itens que continuam existindo mantêm o estado marcado —
    sincronizar no meio do treino não apaga o que já foi feito.
    """

    def __init__(self, credentials: KeepCredentials, *, client: KeepClient | None = None) -> None:
        self._credentials = credentials
        self._client = client
        self._authenticated = client is not None
        self._note_ids: dict[str, str] = _load_note_map()
        self._forgotten: set[str] = set()

    # ------------------------------------------------------------------ auth

    async def _keep(self) -> KeepClient:
        if self._client is None:
            self._client = gkeepapi.Keep()
        client = self._client
        if not self._authenticated:
            await asyncio.to_thread(self._authenticate, client)
            self._authenticated = True
        return client

    def _authenticate(self, client: KeepClient) -> None:
        def _auth_or_resync() -> None:
            try:
                # O estado em cache evita rebaixar a conta inteira a cada execução.
                client.authenticate(
                    self._credentials.email,
                    self._credentials.master_token,
                    state=read_secret_json(_state_cache_path()),
                    device_id=self._credentials.device_id,
                )
            except ResyncRequiredException:
                # O cache envelheceu e o Keep recusa o delta a partir dele. Repetir o
                # `authenticate` sem `state` não adianta: sem `state` ele nem chama o
                # `restore`, e a versão velha continua na instância. Só o `resync`
                # zera essa versão. Ele descarta alterações locais, mas aqui ainda
                # não existe nenhuma — nada foi escrito antes de autenticar.
                client.sync(resync=True)

        _run_keep(_auth_or_resync)

    # ---------------------------------------------------------------- upsert

    async def upsert(self, note: ChecklistNote) -> NoteResult:
        return (await self.upsert_all([note]))[0]

    async def upsert_all(self, notes: list[ChecklistNote]) -> list[NoteResult]:
        applied = await self._in_thread(self._apply_all, notes)
        return [NoteResult(note.title, action, _url(node)) for note, action, node in applied]

    async def _in_thread[T, R](self, work: Callable[[KeepClient, T], R], argument: T) -> R:
        """Roda o trabalho e sobe o lote, tudo fora do loop de eventos.

        O ``gkeepapi`` é síncrono. O ``_flush`` vem sempre logo depois porque as
        URLs do resultado dependem do ``server_id`` que só existe após a subida.
        """
        keep = await self._keep()
        result = await asyncio.to_thread(work, keep, argument)
        await asyncio.to_thread(self._flush, keep)
        return result

    def _apply_all(
        self, keep: KeepClient, notes: list[ChecklistNote]
    ) -> list[tuple[ChecklistNote, Action, KeepList]]:
        applied = [(note, *self._apply(keep, note)) for note in notes]
        reordered = _order([node for _, _, node in applied], keep.all())
        # Nota que só mudou de lugar continua subindo para o Keep — dizer "sem
        # mudança" ali seria mentir sobre o que a execução fez. Quem já era
        # "criada" não vira "atualizada" por causa da posição.
        return [
            (note, Action.UPDATED if _moved(action, node, reordered) else action, node)
            for note, action, node in applied
        ]

    def _apply(self, keep: KeepClient, note: ChecklistNote) -> tuple[Action, KeepList]:
        wanted = [item.text for item in note.items]
        existing = self._find_existing(keep, note)

        if existing is None:
            created: KeepList = keep.createList(
                note.title, [(item.text, item.checked) for item in note.items]
            )
            self._mark(keep, created)
            if note.external_id:
                self._note_ids[note.external_id] = created.id
            return Action.CREATED, created

        self._mark(keep, existing)
        if (
            [item.text for item in existing.items] == wanted
            and existing.title == note.title
            and not any(
                item.checked and not cur.checked
                for item, cur in zip(note.items, existing.items, strict=True)
            )
        ):
            return Action.UNCHANGED, existing

        _rewrite_items(existing, note.title, note.items)
        return Action.UPDATED, existing

    @staticmethod
    def _mark(keep: KeepClient, node: KeepList) -> None:
        """Cola o label ``mfit2keep`` na nota.

        É o que autoriza `limpar` a apagá-la depois: sem o label, a nota é do
        usuário e o app não encosta nela.
        """
        label = keep.findLabel(MARKER, create=True)
        if label is not None and node.labels.get(label.id) is None:
            node.labels.add(label)

    def _find_existing(self, keep: KeepClient, note: ChecklistNote) -> KeepList | None:
        node_id = self._note_ids.get(note.external_id or "")
        if not node_id:
            return None

        node = keep.get(node_id)
        # Nota apagada ou arquivada na mão: esquecemos o vínculo e criamos outra.
        if node is None or node.trashed or node.deleted or node.archived:
            return None
        if not isinstance(node, KeepList):
            return None
        # O mapa é local e o id pode ser de OUTRA conta (usuário trocou o
        # GOOGLE_EMAIL). Sem o label, a nota não é nossa e não se reescreve.
        if node.labels.get(self._label_id(keep)) is None:
            return None
        return node

    def _label_id(self, keep: KeepClient) -> str | None:
        label = keep.findLabel(MARKER, create=True)
        return str(label.id) if label is not None else None

    # ----------------------------------------------------------------- purge

    async def purge(self, *, archive: bool = False) -> list[NoteResult]:
        return await self._in_thread(self._purge_sync, archive)

    def _purge_sync(self, keep: KeepClient, archive: bool) -> list[NoteResult]:
        label = keep.findLabel(MARKER)
        if label is None:
            return []

        results: list[NoteResult] = []
        # O filtro por label é a garantia: nota sem o label nunca entra na lista.
        for node in list(keep.find(labels=[label.id], trashed=False)):
            if archive and node.archived:
                continue
            if archive:
                node.archived = True
                action = Action.ARCHIVED
            else:
                node.trash()
                action = Action.TRASHED
            # Vale para os dois casos: mantendo o vínculo, o próximo sync
            # atualizaria em silêncio uma nota que sumiu da vista do usuário.
            self._forget(node.id)
            results.append(NoteResult(node.title, action, _url(node)))
        return results

    def _forget(self, node_id: str) -> None:
        """Solta o vínculo para que um `sync` futuro crie uma nota nova."""
        for external_id, mapped in list(self._note_ids.items()):
            if mapped == node_id:
                del self._note_ids[external_id]
                # Registrado à parte para que a fusão com o disco não o traga de volta.
                self._forgotten.add(external_id)

    def _flush(self, client: KeepClient) -> None:
        # O sync vem primeiro: se ele falhar, o mapa não pode registrar um
        # vínculo para uma nota que nunca chegou ao Keep.
        _run_keep(client.sync)

        # O mapa é insubstituível — perdê-lo faz a execução seguinte criar
        # notas duplicadas. O cache de estado tem centenas de KB e é o que
        # estoura primeiro com disco cheio, então vai depois e é best-effort:
        # ele se regenera sozinho no próximo authenticate.
        try:
            self._persist_note_map()
        except OSError as error:
            raise KeepError(f"Não foi possível salvar o mapa de notas: {error}") from error
        with contextlib.suppress(OSError):
            write_secret_json(_state_cache_path(), client.dump())

    def _persist_note_map(self) -> None:
        """Funde com o que estiver em disco, sob trava entre processos.

        Duas execuções simultâneas (duas rotinas, ou um cron disparado duas
        vezes) sobrescreveriam o mapa uma da outra, e os vínculos perdidos
        virariam notas duplicadas no Keep.
        """
        note_map = _note_map_path()
        with exclusive_lock(note_map):
            merged = _load_note_map()
            merged.update(self._note_ids)
            for external_id in self._forgotten:
                merged.pop(external_id, None)
            write_secret_json(note_map, merged)
            self._note_ids = merged
            # Só depois de gravar: falha de escrita não pode perder o registro
            # de que estas notas foram removidas.
            self._forgotten.clear()


def _run_keep(operation: Callable[[], None]) -> None:
    try:
        operation()
    except LoginException as error:
        raise KeepAuthError(
            "O Google recusou o login no Keep. Refaça `mfit2keep keep-login` "
            "(ou o passo 2 no painel)."
        ) from error
    except (KeepException, APIException, requests.RequestException) as error:
        raise KeepError(f"Falha ao conectar ao Google Keep: {error}") from error


def _moved(action: Action, node: KeepList, reordered: set[str]) -> bool:
    """A nota não mudou de conteúdo, mas mudou de lugar na tela."""
    return action is Action.UNCHANGED and str(node.id) in reordered


def _order(nodes: list[KeepList], account: Iterable[Any]) -> set[str]:
    """Enfileira as notas na ordem dos dias — A, B, C… — na tela do Keep.

    O Keep guarda a posição de cada nota num ``sortValue``, **maior em cima**:
    é o número que ele reescreve quando você arrasta a nota na tela. A
    ``gkeepapi`` **sorteia** esse valor em toda nota nova, e é isso que faz o
    lote sair embaralhado no celular e no relógio.

    Aqui ele passa a ser explícito e decrescente, do primeiro dia para o
    último. Nada é reescrito quando já está na ordem certa — nota limpa não
    vira upload.

    Espaçar as datas de edição, para cobrir quem ordena por "data de
    modificação", foi tentado e não funciona: o servidor do Keep carimba o
    ``userEdited`` dele por cima do que a gente manda, e as cinco notas voltam
    do sync com o mesmo horário. O ``sortValue`` é o único lugar onde a ordem
    fica de pé.

    Devolve os ids das notas que mudaram de lugar, para o resultado dizer a
    verdade sobre o que subiu.
    """
    if not nodes:
        return set()

    top = _anchor(nodes, account)
    reordered: set[str] = set()
    for position, node in enumerate(nodes):
        if node.sort != (wanted := top - position * SORT_STEP):
            node.sort = wanted
            reordered.add(str(node.id))
    return reordered


def _anchor(nodes: list[KeepList], account: Iterable[Any]) -> int:
    """De onde o bloco desce: acima das outras notas, como toda nota nova.

    O valor sorteado pela ``gkeepapi`` cai em qualquer altura da conta — a
    ficha do dia pode nascer no meio das listas de mercado, e uma nota alheia
    pode cair entre o treino A e o B. Subir o bloco inteiro resolve os dois de
    uma vez, e é o que o próprio Keep faz com qualquer nota recém-criada.

    Quando o bloco já está lá em cima, ele fica exatamente onde está: só assim
    a sincronização seguinte não tem nada a reescrever.
    """
    ours = {node.id for node in nodes}
    highest = max(
        (node.sort for node in account if node.id not in ours and _in_the_list(node)),
        default=0,
    )
    top = max(node.sort for node in nodes)
    lowest = top - (len(nodes) - 1) * SORT_STEP
    return top if lowest > highest else highest + len(nodes) * SORT_STEP


def _in_the_list(node: Any) -> bool:
    """Nota arquivada, apagada ou na lixeira não disputa espaço na tela."""
    return not node.archived and not node.trashed and not node.deleted


def _rewrite_items(node: KeepList, title: str, wanted: list[ChecklistItem]) -> None:
    """Reescreve a lista preservando o que já estava marcado.

    O casamento é por :func:`item_key` (o nome do exercício), não pela linha
    inteira: renumerar a ficha ou mudar a carga não pode zerar o que o usuário
    já marcou no relógio.

    O ``sort`` decrescente e explícito é o que garante a ordem: sem ele o
    ``add()`` usa um valor aleatório e a lista sai embaralhada.
    """
    before = CheckedState([(item.text, item.checked) for item in node.items])

    for item in list(node.items):
        item.delete()

    sort = random.randint(1000000000, 9999999999)
    for item in wanted:
        was_checked = before.take(item.text)
        node.add(item.text, item.checked or was_checked, sort)
        sort -= KeepList.SORT_DELTA

    node.title = title


def _url(node: Any) -> str | None:
    server_id = getattr(node, "server_id", None)
    if server_id:
        return NOTE_URL.format(server_id)
    node_id = getattr(node, "id", None)
    return str(node_id) if node_id else None


def _load_note_map() -> dict[str, str]:
    loaded = read_secret_json(_note_map_path()) or {}
    return {str(external_id): str(note_id) for external_id, note_id in loaded.items()}
