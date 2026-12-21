"""Server message language (es2arc/i18n.py) and the Turkish catalog."""

import re

from es2arc import i18n
from es2arc.i18n import _
from es2arc.i18n_tr import TR

PLACEHOLDER = re.compile(r"\{(\w*)[^{}]*\}")


def test_default_is_english(monkeypatch):
    monkeypatch.delenv("ES2ARC_LANG", raising=False)
    key = next(iter(TR), None)
    if key:
        assert _(key) == key


def test_env_and_request_language(monkeypatch):
    TR["Hello {name}"] = "Merhaba {name}"
    try:
        monkeypatch.setenv("ES2ARC_LANG", "tr")
        assert _("Hello {name}", name="x") == "Merhaba x"
        with i18n.use_lang("en-US"):
            assert _("Hello {name}", name="x") == "Hello x"
        monkeypatch.setenv("ES2ARC_LANG", "en")
        with i18n.use_lang("tr-TR"):
            assert _("Hello {name}", name="x") == "Merhaba x"
        assert _("not in catalog") == "not in catalog"
    finally:
        del TR["Hello {name}"]


def test_catalog_placeholders_match():
    bad = {k: v for k, v in TR.items()
           if sorted(PLACEHOLDER.findall(k)) != sorted(PLACEHOLDER.findall(v))}
    assert not bad
