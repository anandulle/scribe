"""The page fetcher: only public addresses, safe redirects, size cap."""

import socket
from unittest.mock import MagicMock, patch

import pytest

from scribe.sources import extract


def _resolves_to(ip):
    return lambda host, port, proto=0: [(socket.AF_INET, 1, 6, "", (ip, 0))]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x.org/a", "http://", "javascript:alert(1)"])
def test_non_http_urls_rejected(url):
    assert not extract.is_public_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"])
def test_private_addresses_rejected(ip):
    with patch("scribe.sources.extract.socket.getaddrinfo", side_effect=_resolves_to(ip)):
        assert not extract.is_public_url("https://looks-public.example")


def test_public_address_allowed():
    with patch("scribe.sources.extract.socket.getaddrinfo", side_effect=_resolves_to("93.184.216.34")):
        assert extract.is_public_url("https://example.org/paper")


def _response(status=200, headers=None, body=b"", redirect=False):
    r = MagicMock(status_code=status, headers=headers or {}, is_redirect=redirect)
    r.__enter__.return_value = r
    r.iter_content.return_value = [body]
    return r


def test_redirect_to_private_address_is_not_followed():
    hop = _response(301, {"Location": "http://127.0.0.1:11434/api/tags"}, redirect=True)
    public = {"example.org"}

    def fake_public(url):
        return any(h in url for h in public)

    with patch.object(extract, "is_public_url", side_effect=fake_public), \
            patch("scribe.sources.extract.requests.get", return_value=hop) as get:
        assert extract._download("https://example.org/a") is None
    assert get.call_count == 1                    # the private hop was never requested


def test_oversized_download_skipped(monkeypatch):
    monkeypatch.setattr(extract, "_MAX_BYTES", 10)
    big = _response(body=b"x" * 11)
    with patch.object(extract, "is_public_url", return_value=True), \
            patch("scribe.sources.extract.requests.get", return_value=big):
        assert extract._download("https://example.org/a") is None


def test_batch_keeps_order_and_survives_errors():
    def fake_one(url):
        if url == "bad":
            raise RuntimeError("boom")
        return {"url": url, "title": "", "content": "c", "extraction_success": True}

    with patch.object(extract, "_extract_one", side_effect=fake_one):
        out = extract.extract_batch(["a", "bad", "b"])
    assert [r["url"] for r in out] == ["a", "bad", "b"]
    assert [r["extraction_success"] for r in out] == [True, False, True]
