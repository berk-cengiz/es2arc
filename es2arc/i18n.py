"""Message language (English / Turkish) for server-side text: API errors, job logs, CLI output.

Source strings are English; Turkish translations live in `i18n_tr.TR`, keyed by the English
template. Placeholders use `str.format` names and are filled after translation:

    _("Day {day} is not complete yet", day=d)

Language, first match wins:
1. the current web request (`X-ES2ARC-Lang` header sent by the UI), see `use_lang`;
2. the `ES2ARC_LANG` environment variable (`en` or `tr`) — workers, scheduler, CLI;
3. English.

Job logs and errors stored in the catalog are written in the language of the process that wrote
them (the worker's `ES2ARC_LANG`).
"""

from __future__ import annotations

import contextvars
import os
from contextlib import contextmanager
from typing import Iterator

LANGS = ("en", "tr")
_request_lang: contextvars.ContextVar[str | None] = contextvars.ContextVar("es2arc_lang", default=None)


def normalize(value: str | None) -> str | None:
    """'tr', 'tr-TR', 'TR_tr' -> 'tr'; unknown or empty -> None."""
    if not value:
        return None
    code = value.strip().lower().replace("_", "-").split("-")[0]
    return code if code in LANGS else None


def current_lang() -> str:
    return _request_lang.get() or normalize(os.environ.get("ES2ARC_LANG")) or "en"


def set_request_lang(value: str | None) -> contextvars.Token:
    return _request_lang.set(normalize(value))


@contextmanager
def use_lang(value: str | None) -> Iterator[None]:
    token = set_request_lang(value)
    try:
        yield
    finally:
        _request_lang.reset(token)


def _(text: str, /, **params: object) -> str:
    """Translate `text` to the current language and fill its `{name}` placeholders."""
    if current_lang() == "tr":
        from .i18n_tr import TR
        text = TR.get(text, text)
    return text.format(**params) if params else text


def stored(text: str, /, **params: object) -> str:
    """Like `_`, but always in the server language (`ES2ARC_LANG`), ignoring the web request.

    For text written to the catalog (job logs), so one job's log stays in one language even when
    a user with another UI language acts on it."""
    with use_lang(None):
        return _(text, **params)
