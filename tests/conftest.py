"""Shared test setup: no test touches the network, Ollama, Mail or the real Gmail."""

import pytest


@pytest.fixture(autouse=True)
def _no_auto_queries(request, monkeypatch):
    """Fake LLM clients can't write searches (test_query_writer tests the real one)."""
    if not request.module.__name__.endswith("test_query_writer"):
        monkeypatch.setattr("scribe.sources.query_writer.write_queries", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _no_network_enrich(request, monkeypatch):
    """No OpenAlex impact lookups (test_enrich tests them with fakes)."""
    if not request.module.__name__.endswith("test_enrich"):
        monkeypatch.setattr("scribe.sources.enrich.enrich", lambda items, **k: items)


@pytest.fixture(autouse=True)
def _no_ollama(request, monkeypatch):
    """Never unload models or open the Ollama app (test_llm tests those functions)."""
    if request.module.__name__.endswith("test_llm"):
        return
    monkeypatch.setattr("scribe.processing.llm.start_local_ollama", lambda *a, **k: False)
    monkeypatch.setattr("scribe.pipeline.release_llm", lambda cfg: False)


@pytest.fixture(autouse=True)
def _no_real_email(monkeypatch):
    """A test that forgets to fake sending must fail, not email anyone."""
    def refuse(*a, **k):
        raise AssertionError("test tried to send real email")
    monkeypatch.setattr("scribe.delivery.deliver.smtplib.SMTP_SSL", refuse)
    monkeypatch.setattr("scribe.delivery.deliver.smtplib.SMTP", refuse)
