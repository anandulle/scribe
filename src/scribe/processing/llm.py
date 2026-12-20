"""
llm.py — Talk to the AI model.

    make_llm_client(cfg)   → client with .generate(prompt, system) -> str
    check_llm(cfg)         make sure the model is usable (starts the Ollama app if needed)
    release_llm(cfg)       unload Scribe's model from memory after a run

Default: Ollama on this Mac (nothing leaves the laptop).  "openai" and
"anthropic" are optional hosted providers; their API key is read from the
environment only.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from typing import Protocol
from urllib.parse import urlparse

import httpx
import ollama

from scribe.processing.llm_utils import strip_think_blocks

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3:8b"
DEFAULT_BASE_URL = "http://localhost:11434"
_KEY_ENV = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


class LLMClient(Protocol):
    def generate(self, prompt: str, system: str | None = None) -> str: ...


def _messages(prompt: str, system: str | None) -> list[dict]:
    return ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}]


# ---------------------------------------------------------------------------
# Ollama (local)
# ---------------------------------------------------------------------------

class OllamaClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 timeout: float = 120, max_output_tokens: int = 800, num_ctx: int = 8192,
                 think: bool | None = None, keep_alive: str | None = None) -> None:
        self._model = model
        self._base_url = base_url
        self._max_output_tokens = max_output_tokens
        self._num_ctx = num_ctx
        self._think = think            # False = answer directly (reasoning models)
        self._keep_alive = keep_alive
        self._client = ollama.Client(host=base_url, timeout=timeout)

    def _chat(self, messages: list[dict]):
        kwargs: dict = {"messages": messages,
                        "options": {"num_predict": self._max_output_tokens, "num_ctx": self._num_ctx}}
        if self._think is not None:
            kwargs["think"] = self._think
        if self._keep_alive:
            kwargs["keep_alive"] = self._keep_alive
        try:
            return self._client.chat(model=self._model, **kwargs)
        except ollama.ResponseError as exc:
            if "think" in str(exc).lower() and "think" in kwargs:   # model has no think switch
                kwargs.pop("think")
                return self._client.chat(model=self._model, **kwargs)
            installed = self._installed_variant() if exc.status_code == 404 else None
            if installed:   # e.g. config says "qwen3" but "qwen3:8b" is installed
                logger.info("Using installed model %r for %r", installed, self._model)
                self._model = installed
                return self._client.chat(model=self._model, **kwargs)
            raise

    def _installed_variant(self) -> str | None:
        try:
            names = [m.model for m in self._client.list().models if m.model]
        except Exception:  # noqa: BLE001
            return None
        same = [n for n in names if n.split(":")[0] == self._model.split(":")[0] and n != self._model]
        return same[0] if same else None

    def generate(self, prompt: str, system: str | None = None) -> str:
        messages = _messages(prompt, system)
        try:
            response = self._chat(messages)
            content = response.message.content or ""
            if not content.strip() and getattr(response, "done_reason", "") == "length":
                # A reasoning model spent its whole budget thinking: retry with more room.
                logger.info("Empty answer (ran out of tokens) — retrying with more room.")
                saved, self._max_output_tokens = self._max_output_tokens, self._max_output_tokens * 4
                try:
                    content = self._chat(messages).message.content or ""
                finally:
                    self._max_output_tokens = saved
        except (ollama.RequestError, ollama.ResponseError) as exc:
            raise RuntimeError(f"Ollama error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Cannot reach Ollama at {self._base_url}: {exc}") from exc
        return strip_think_blocks(content).strip()


# ---------------------------------------------------------------------------
# Hosted providers (optional)
# ---------------------------------------------------------------------------

class OpenAICompatibleClient:
    """Any OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(self, base_url: str = "https://api.openai.com/v1", model: str = "gpt-4o-mini",
                 api_key: str = "", timeout: float = 120, max_output_tokens: int = 800,
                 extra_body: dict | None = None) -> None:
        self._url = (base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
        self._model, self._api_key = model, api_key
        self._timeout, self._max_output_tokens = timeout, max_output_tokens
        # Extra request fields for servers that take them, e.g. vLLM:
        # {"chat_template_kwargs": {"enable_thinking": False}} switches Qwen3's reasoning off.
        self._extra_body = dict(extra_body or {})

    def generate(self, prompt: str, system: str | None = None) -> str:
        try:
            resp = httpx.post(self._url, timeout=self._timeout,
                              headers={"Authorization": "Bearer " + self._api_key},
                              json={**self._extra_body, "model": self._model,
                                    "messages": _messages(prompt, system),
                                    "max_tokens": self._max_output_tokens})
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"] or ""
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAI-compatible request failed: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(f"Unexpected OpenAI-compatible response: {exc}") from exc
        return strip_think_blocks(content).strip()


class AnthropicClient:
    """The Anthropic Messages API."""

    def __init__(self, model: str = "claude-haiku-5-5", api_key: str = "", timeout: float = 120,
                 max_output_tokens: int = 800, base_url: str = "https://api.anthropic.com") -> None:
        self._url = (base_url or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
        self._model, self._api_key = model or "claude-haiku-5-5", api_key
        self._timeout, self._max_output_tokens = timeout, max_output_tokens

    def generate(self, prompt: str, system: str | None = None) -> str:
        body: dict = {"model": self._model, "max_tokens": self._max_output_tokens,
                      "messages": [{"role": "user", "content": prompt}]}
        if system:
            body["system"] = system
        try:
            resp = httpx.post(self._url, json=body, timeout=self._timeout,
                              headers={"x-api-key": self._api_key, "anthropic-version": "2023-06-01"})
            resp.raise_for_status()
            return resp.json()["content"][0]["text"] or ""
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Anthropic request failed: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(f"Unexpected Anthropic response: {exc}") from exc


def _api_key(llm_cfg: dict) -> str:
    provider = llm_cfg.get("provider", "ollama")
    env_name = llm_cfg.get("api_key_env") or _KEY_ENV.get(provider, "")
    key = os.environ.get(env_name, "") if env_name else ""
    if not key:
        raise RuntimeError(f"LLM provider {provider!r} needs an API key in ${env_name or 'API_KEY'}.")
    return key


def make_llm_client(llm_cfg: dict) -> LLMClient:
    """Build a client from ``config.get_llm_config``."""
    provider = llm_cfg.get("provider", "ollama")
    common = {"timeout": llm_cfg.get("timeout_seconds", 120),
              "max_output_tokens": llm_cfg.get("max_output_tokens", 800)}
    model, base_url = llm_cfg.get("model") or "", llm_cfg.get("base_url") or ""
    if provider == "ollama":
        return OllamaClient(base_url=base_url or DEFAULT_BASE_URL, model=model or DEFAULT_MODEL,
                            num_ctx=llm_cfg.get("num_ctx", 8192), think=llm_cfg.get("think"),
                            keep_alive=llm_cfg.get("keep_alive"), **common)
    if provider == "openai":
        return OpenAICompatibleClient(base_url=base_url, model=model or "gpt-4o-mini",
                                      api_key=_api_key(llm_cfg),
                                      extra_body=llm_cfg.get("extra_body"), **common)
    if provider == "anthropic":
        return AnthropicClient(model=model, api_key=_api_key(llm_cfg), base_url=base_url, **common)
    raise RuntimeError(f"Unknown LLM provider {provider!r}")


# ---------------------------------------------------------------------------
# Health check, auto-start and unload (Ollama)
# ---------------------------------------------------------------------------

def check_ollama(base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL) -> None:
    """Raise RuntimeError unless Ollama answers and *model* is installed."""
    try:
        names = [m.model for m in ollama.Client(host=base_url).list().models if m.model]
    except httpx.ConnectError as exc:
        raise RuntimeError(f"Ollama is not reachable at {base_url}. Is the Ollama app running?") from exc
    except (httpx.HTTPError, ollama.ResponseError) as exc:
        raise RuntimeError(f"Ollama health check failed: {exc}") from exc
    if model not in names and not any(n.split(":")[0] == model.split(":")[0] for n in names):
        raise RuntimeError(f"Model {model!r} is not installed in Ollama (installed: {names}).")


def _is_local(base_url: str) -> bool:
    return (urlparse(base_url).hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}


def start_local_ollama(base_url: str, wait_seconds: int = 60) -> bool:
    """Open the Ollama app in the background (macOS, local only); True once it answers."""
    if sys.platform != "darwin" or not _is_local(base_url):
        return False
    logger.info("Ollama is not running — starting the Ollama app")
    try:
        subprocess.run(["open", "-g", "-a", "Ollama"], check=True, timeout=30, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not start Ollama: %s", exc)
        return False
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            httpx.get(base_url.rstrip("/") + "/api/version", timeout=3).raise_for_status()
            return True
        except httpx.HTTPError:
            time.sleep(2)
    return False


def check_llm(llm_cfg: dict) -> None:
    """Raise RuntimeError unless the configured model can be used."""
    provider = llm_cfg.get("provider", "ollama")
    if provider in _KEY_ENV:
        _api_key(llm_cfg)
        return
    if provider != "ollama":
        raise RuntimeError(f"Unknown LLM provider {provider!r}")
    base, model = llm_cfg.get("base_url") or DEFAULT_BASE_URL, llm_cfg.get("model") or DEFAULT_MODEL
    try:
        check_ollama(base, model)
    except RuntimeError as exc:
        if "not reachable" not in str(exc) or not start_local_ollama(base):
            raise
        check_ollama(base, model)


def release_llm(llm_cfg: dict) -> bool:
    """Unload Scribe's Ollama model now (frees several GB). Other models stay. Never raises."""
    if (llm_cfg.get("provider") or "ollama") != "ollama":
        return False
    base = (llm_cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    model = llm_cfg.get("model") or DEFAULT_MODEL
    try:
        with httpx.Client(timeout=15) as client:
            loaded = [m.get("name") or m.get("model")
                      for m in client.get(f"{base}/api/ps").json().get("models") or []]
            mine = [n for n in loaded if n and (n == model or (":" not in model
                                                               and n.split(":")[0] == model))]
            for name in mine:
                client.post(f"{base}/api/generate", json={"model": name, "keep_alive": 0})
                logger.info("Unloaded %s from memory", name)
            return bool(mine)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not unload the model: %s", exc)
        return False
