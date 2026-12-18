"""Structured progress events shared by the CLI and isolated download workers."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

EVENT_PREFIX = "TRAXX_EVENT "
EventHandler = Callable[[dict], None]
_handler: ContextVar[EventHandler | None] = ContextVar("traxx_event_handler", default=None)


def emit(event_type: str, **fields) -> bool:
    handler = _handler.get()
    if handler is None:
        return False
    handler(dict(type=event_type, **fields))
    return True


def has_handler() -> bool:
    return _handler.get() is not None


@contextmanager
def event_handler(handler: EventHandler) -> Iterator[None]:
    token = _handler.set(handler)
    try:
        yield
    finally:
        _handler.reset(token)


def write_event(event: dict) -> None:
    # ASCII JSON keeps worker pipes independent of the Windows console codepage.
    print(EVENT_PREFIX + json.dumps(event, ensure_ascii=True), flush=True)


def parse_event(line: str) -> dict | None:
    if not line.startswith(EVENT_PREFIX):
        return None
    try:
        value = json.loads(line[len(EVENT_PREFIX):])
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("type"), str) else None
