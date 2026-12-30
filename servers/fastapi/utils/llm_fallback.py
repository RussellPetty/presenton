"""Fallback chain for every LLM call.

The configured provider (LLM=google today) stays the primary. When a call to it
fails (spend cap, credits, outage, timeout), the same request is retried on:

  1. the LLM proxy, claude-code/claude-haiku-5-5
  2. the LLM proxy, codex/gpt-6.1-sol
  3. Fireworks, DeepSeek V4.1 Flash

After a primary failure the primary is skipped for LLM_FALLBACK_PRIMARY_COOLDOWN_SECONDS
(default 120) so every slide in a deck doesn't wait on a dead key first.

Env:
  LLM_PROXY_URL, LLM_PROXY_API_KEY   OpenAI-compatible proxy (steps 1-2)
  LLM_PROXY_FALLBACK_MODELS          comma list, overrides the two proxy models
  FIREWORKS_FALLBACK_API_KEY         Fireworks key (step 3)
  FIREWORKS_FALLBACK_MODEL           overrides the Fireworks model
  LLM_FALLBACK_DISABLED=1            kill switch: primary only

Call sites import get_client from here instead of llmai; the signature matches.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from llmai import get_client as _llmai_get_client
from llmai.shared import ClientConfig, OpenAIClientConfig

LOGGER = logging.getLogger(__name__)

DEFAULT_PROXY_MODELS = ("claude-code/claude-haiku-5-5", "codex/gpt-6.1-sol")
DEFAULT_FIREWORKS_MODEL = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-us"
FIREWORKS_BASE_URL = "https://api.fireworks.ai/inference/v1"

_primary_down_until = 0.0
_primary_lock = threading.Lock()


@dataclass
class _Target:
    label: str
    model: Optional[str]  # None = keep the caller's model (primary)
    config: ClientConfig
    client: Any = None

    def get(self) -> Any:
        if self.client is None:
            self.client = _llmai_get_client(config=self.config)
        return self.client


def _cooldown_seconds() -> float:
    try:
        return float(os.getenv("LLM_FALLBACK_PRIMARY_COOLDOWN_SECONDS", "120"))
    except ValueError:
        return 120.0


def _primary_is_cooling_down() -> bool:
    return time.monotonic() < _primary_down_until


def _mark_primary_down() -> None:
    global _primary_down_until
    with _primary_lock:
        _primary_down_until = time.monotonic() + _cooldown_seconds()


def _fallback_targets() -> list[_Target]:
    if os.getenv("LLM_FALLBACK_DISABLED") == "1":
        return []
    targets: list[_Target] = []

    proxy_url = (os.getenv("LLM_PROXY_URL") or "").rstrip("/")
    proxy_key = os.getenv("LLM_PROXY_API_KEY")
    if proxy_url and proxy_key:
        raw = os.getenv("LLM_PROXY_FALLBACK_MODELS")
        models = (
            [m.strip() for m in raw.split(",") if m.strip()]
            if raw
            else list(DEFAULT_PROXY_MODELS)
        )
        proxy_config = OpenAIClientConfig(base_url=proxy_url, api_key=proxy_key)
        for model in models:
            targets.append(_Target(f"proxy {model}", model, proxy_config))

    fireworks_key = os.getenv("FIREWORKS_FALLBACK_API_KEY")
    if fireworks_key:
        model = os.getenv("FIREWORKS_FALLBACK_MODEL") or DEFAULT_FIREWORKS_MODEL
        targets.append(
            _Target(
                f"fireworks {model}",
                model,
                OpenAIClientConfig(base_url=FIREWORKS_BASE_URL, api_key=fireworks_key),
            )
        )
    return targets


def _fallback_kwargs(kwargs: dict[str, Any], model: str) -> dict[str, Any]:
    out = dict(kwargs)
    out["model"] = model
    # extra_body is provider-specific (e.g. enable_thinking for custom LLMs).
    out.pop("extra_body", None)
    tools = out.get("tools")
    if tools:
        # Built-in provider tools (Google Search grounding) don't exist on
        # OpenAI-compatible endpoints; answer without them.
        from llmai import WebSearchTool

        kept = [t for t in tools if not isinstance(t, WebSearchTool)]
        if kept:
            out["tools"] = kept
        else:
            out.pop("tools", None)
    return out


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:300]}"


class FallbackClient:
    """Drop-in for an llmai client: same generate(**kwargs), with failover."""

    def __init__(self, primary: _Target, fallbacks: list[_Target]):
        self._primary = primary
        self._fallbacks = fallbacks

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary.get(), name)

    def _chain(self) -> list[_Target]:
        if _primary_is_cooling_down():
            return list(self._fallbacks)
        return [self._primary, *self._fallbacks]

    def _call_kwargs(self, target: _Target, kwargs: dict[str, Any]) -> dict[str, Any]:
        if target is self._primary:
            return kwargs
        return _fallback_kwargs(kwargs, target.model or kwargs.get("model", ""))

    def _on_failure(self, target: _Target, exc: BaseException, has_next: bool) -> None:
        if target is self._primary:
            _mark_primary_down()
        LOGGER.warning(
            "[llm-fallback] %s failed (%s)%s",
            target.label,
            _short(exc),
            "; trying next" if has_next else "; no fallbacks left",
        )

    def generate(self, **kwargs: Any) -> Any:
        if kwargs.get("stream"):
            return self._generate_stream(kwargs)
        chain = self._chain()
        first_error: Optional[BaseException] = None
        for i, target in enumerate(chain):
            try:
                result = target.get().generate(**self._call_kwargs(target, kwargs))
                if target is not self._primary:
                    LOGGER.warning("[llm-fallback] served by %s", target.label)
                return result
            except Exception as exc:  # noqa: BLE001 - any provider failure fails over
                first_error = first_error or exc
                self._on_failure(target, exc, i < len(chain) - 1)
        assert first_error is not None
        raise first_error

    def _generate_stream(self, kwargs: dict[str, Any]) -> Iterator[Any]:
        chain = self._chain()
        first_error: Optional[BaseException] = None
        for i, target in enumerate(chain):
            emitted = False
            try:
                for event in target.get().generate(**self._call_kwargs(target, kwargs)):
                    if not emitted and target is not self._primary:
                        LOGGER.warning("[llm-fallback] stream served by %s", target.label)
                    emitted = True
                    yield event
                return
            except Exception as exc:  # noqa: BLE001
                # Once events reached the caller we can't restart cleanly.
                if emitted:
                    raise
                first_error = first_error or exc
                self._on_failure(target, exc, i < len(chain) - 1)
        assert first_error is not None
        raise first_error


def get_client(*, config: ClientConfig, logger: Any = None) -> Any:
    primary = _Target("primary", None, config)
    if logger is not None:
        primary.client = _llmai_get_client(config=config, logger=logger)
    fallbacks = _fallback_targets()
    if not fallbacks:
        return primary.get()
    return FallbackClient(primary, fallbacks)
