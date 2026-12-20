"""Adapter-side durable JSON-line requests; no execution capability is implied."""

from .journal import JournalConflict, RequestJournal
from .protocol import Dispatcher, Method, ProtocolError, serve

__all__ = ["Dispatcher", "JournalConflict", "Method", "ProtocolError", "RequestJournal", "serve"]
