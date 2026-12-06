"""Web-search fallback boundaries (Phase F).

Reproduces the observed Windows chain — Gemini manager unavailable, ddgs
raising ``No results found.`` (ddgs >= 9 raises instead of returning ``[]``),
instant-answer empty — and pins the remaining fallback contracts: no
fabricated results, accurate terminal failure, malformed payloads skipped.
No network access: every tier is synthetic.
"""
from __future__ import annotations

import pytest

from actions import web_search as ws


class _NoResultsDDGS(Exception):
    """Mirrors ddgs >= 9: DDGS.text() raises when an engine returns nothing."""


def _failing_gemini(*_args, **_kwargs):
    raise RuntimeError("Gemini credentials or the shared quota domain "
                       "are temporarily unavailable.")


def _run(params):
    return ws.web_search(params)


def test_observed_chain_gemini_unavailable_ddgs_raises_then_instant_answer(
        monkeypatch, capsys):
    """The exact runtime chain: manager error, ddgs exception, IA fallback."""
    monkeypatch.setattr(ws, "_gemini_search", _failing_gemini)

    class RaisingDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            raise _NoResultsDDGS("No results found.")

    monkeypatch.setattr(ws, "_ddgs_import", lambda: RaisingDDGS)
    monkeypatch.setattr(ws, "_instant_answer", lambda q: f"IA: {q}")

    result = _run({"query": "how does artificial intelligence work",
                   "fresh": True})

    assert result == "IA: how does artificial intelligence work"
    out = capsys.readouterr().out
    assert "Gemini unavailable" in out
    assert "ddgs unavailable (No results found.)" in out


def test_all_fallbacks_genuinely_fail_returns_clear_failure_not_fabrication(
        monkeypatch, capsys):
    monkeypatch.setattr(ws, "_gemini_search", _failing_gemini)

    class RaisingDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            raise _NoResultsDDGS("No results found.")

    monkeypatch.setattr(ws, "_ddgs_import", lambda: RaisingDDGS)
    monkeypatch.setattr(ws, "_instant_answer", lambda _q: "")

    result = _run({"query": "zzz unanswerable query", "fresh": True})

    assert result.startswith("Search failed, sir.")
    assert "zzz unanswerable query" in result
    # Nothing invented: no sources block, no fake answer text.
    assert "Sources:" not in result


def test_transient_ddg_transport_error_still_reaches_instant_answer(
        monkeypatch):
    monkeypatch.setattr(ws, "_gemini_search", _failing_gemini)

    class TransportFailDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            raise ConnectionError("timed out")

    monkeypatch.setattr(ws, "_ddgs_import", lambda: TransportFailDDGS)
    monkeypatch.setattr(ws, "_instant_answer", lambda _q: "IA result")

    assert _run({"query": "weather tomorrow", "fresh": True}) == "IA result"


def test_primary_success_short_circuits_every_fallback(monkeypatch):
    called = {"ddg": 0, "ia": 0}
    monkeypatch.setattr(ws, "_gemini_search",
                        lambda *a, **k: "GEMINI ANSWER")

    def ddg(*_a, **_k):
        called["ddg"] += 1
        return []

    def ia(_q):
        called["ia"] += 1
        return ""

    monkeypatch.setattr(ws, "_ddg_search", ddg)
    monkeypatch.setattr(ws, "_instant_answer", ia)

    result = _run({"query": "primary wins", "fresh": True})
    assert result == "GEMINI ANSWER"
    assert called == {"ddg": 0, "ia": 0}


def test_ddgs_success_after_primary_failure_is_delivered(monkeypatch):
    monkeypatch.setattr(ws, "_gemini_search", _failing_gemini)

    class GoodDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            return [{"title": "AI explained", "body": "A summary.",
                     "href": "https://example.test/ai", "date": ""}]

    monkeypatch.setattr(ws, "_ddgs_import", lambda: GoodDDGS)
    monkeypatch.setattr(ws, "_instant_answer",
                        lambda _q: pytest.fail("IA must not run on success"))

    result = _run({"query": "how does ai work", "fresh": True})
    assert "AI explained" in result
    assert "https://example.test/ai" in result


def test_malformed_ddgs_items_are_skipped_not_crashing(monkeypatch):
    class MalformedDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            return [None, "junk", 42, {"title": "Keep me",
                                       "body": "b", "href": "u"},
                    {"title": "", "body": "", "href": ""}]

    monkeypatch.setattr(ws, "_ddgs_import", lambda: MalformedDDGS)
    results = ws._ddg_search("anything")
    assert [r["title"] for r in results] == ["Keep me", ""]


def test_empty_ddg_result_format_falls_through_to_tier_three(monkeypatch):
    """`[]` (older ddgs) and the ddgs>=9 raise both reach tier three."""
    class EmptyDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, _query, **_kwargs):
            return []

    monkeypatch.setattr(ws, "_ddgs_import", lambda: EmptyDDGS)
    monkeypatch.setattr(ws, "_gemini_search", _failing_gemini)
    monkeypatch.setattr(ws, "_instant_answer", lambda _q: "IA tier three")

    result = _run({"query": "no hits anywhere", "fresh": True})
    assert result == "IA tier three"
