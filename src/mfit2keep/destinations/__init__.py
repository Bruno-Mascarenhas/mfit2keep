"""Destinos disponíveis para as notas de treino."""

from mfit2keep.destinations.base import DestinationError, NoteDestination, NoteResult
from mfit2keep.destinations.local import LocalMarkdownDestination

__all__ = ["DestinationError", "LocalMarkdownDestination", "NoteDestination", "NoteResult"]
