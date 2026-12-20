"""Talking to the AI model: clients, health check, auto-start, unload."""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from scribe.processing import llm


def _resp(data):
    r = MagicMock()
    r.json.return_value = data
    return r


def test_default_model_is_qwen():
    from scribe.config import get_llm_config

    assert llm.DEFAULT_MODEL == "qwen3:8b"
    assert get_llm_config({})["model"] == "qwen3:8b"


def test_release_llm_unloads_only_scribes_model():
    client = MagicMock()
    client.__enter__.return_value = client
    client.get.return_value = _resp({"models": [{"name": "qwen3:8b"}, {"name": "other:7b"}]})
    with patch("scribe.processing.llm.httpx.Client", return_value=client):
        assert llm.release_llm({"provider": "ollama", "model": "qwen3:8b"}) is True
    assert client.post.call_args.kwargs["json"] == {"model": "qwen3:8b", "keep_alive": 0}
    assert client.post.call_count == 1
    assert llm.release_llm({"provider": "anthropic", "model": "x"}) is False


def test_release_llm_called_after_run(tmp_path, monkeypatch):
    from scribe import pipeline

    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"topic: T\ndb_path: {tmp_path}/s.db\n")
    released = []
    monkeypatch.setattr(pipeline, "release_llm", lambda c: released.append(c))
    with patch("scribe.pipeline._run_topics", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            pipeline.run_all(str(cfg))
    assert len(released) == 1


def test_check_llm_starts_ollama_when_down(monkeypatch):
    calls = []

    def fake_check(base, model):
        calls.append(base)
        if len(calls) == 1:
            raise RuntimeError("Ollama is not reachable at x.")

    monkeypatch.setattr(llm, "check_ollama", fake_check)
    monkeypatch.setattr(llm, "start_local_ollama", lambda base: True)
    llm.check_llm({"provider": "ollama", "base_url": "http://localhost:11434", "model": "m"})
    assert len(calls) == 2


def test_check_llm_fails_if_ollama_cannot_start(monkeypatch):
    monkeypatch.setattr(llm, "check_ollama", MagicMock(side_effect=RuntimeError("Ollama is not reachable")))
    monkeypatch.setattr(llm, "start_local_ollama", lambda base: False)
    with pytest.raises(RuntimeError, match="not reachable"):
        llm.check_llm({"provider": "ollama", "model": "m"})


def test_start_local_ollama_never_touches_remote_hosts():
    with patch("scribe.processing.llm.subprocess.run") as run:
        assert llm.start_local_ollama("http://10.0.0.2:11434") is False
    run.assert_not_called()


def test_hosted_provider_needs_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        llm.check_llm({"provider": "openai"})
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    llm.check_llm({"provider": "openai"})


def test_openai_client_parses_and_wraps_errors():
    c = llm.OpenAICompatibleClient(api_key="k")
    ok = _resp({"choices": [{"message": {"content": "<think>x</think> hi"}}]})
    with patch("scribe.processing.llm.httpx.post", return_value=ok):
        assert c.generate("p") == "hi"
    with patch("scribe.processing.llm.httpx.post", side_effect=httpx.ConnectError("no")):
        with pytest.raises(RuntimeError):
            c.generate("p")


def test_ollama_strips_think_blocks():
    c = llm.OllamaClient(model="qwen3:8b")
    answer = MagicMock(done_reason="stop", message=MagicMock(content="<think>hmm</think>{\"a\": 1}"))
    with patch.object(c, "_chat", return_value=answer):
        assert c.generate("p", system="s") == '{"a": 1}'


def test_openai_client_sends_extra_body_for_vllm_servers(monkeypatch):
    """vLLM + Qwen3: chat_template_kwargs must reach the server so thinking stays off."""
    monkeypatch.setenv("SCRIBE_TEST_KEY", "local")
    extra = {"chat_template_kwargs": {"enable_thinking": False}}
    c = llm.make_llm_client({"provider": "openai", "model": "m", "base_url": "http://127.0.0.1:8000/v1",
                             "api_key_env": "SCRIBE_TEST_KEY", "extra_body": extra})
    assert isinstance(c, llm.OpenAICompatibleClient)
    ok = _resp({"choices": [{"message": {"content": "hi"}}]})
    with patch("scribe.processing.llm.httpx.post", return_value=ok) as post:
        c.generate("p", system="s")
    body = post.call_args.kwargs["json"]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["model"] == "m" and body["messages"][0] == {"role": "system", "content": "s"}


def test_openai_client_without_extra_body_is_unchanged():
    c = llm.OpenAICompatibleClient(api_key="k")
    with patch("scribe.processing.llm.httpx.post",
               return_value=_resp({"choices": [{"message": {"content": "x"}}]})) as post:
        c.generate("p")
    assert set(post.call_args.kwargs["json"]) == {"model", "messages", "max_tokens"}