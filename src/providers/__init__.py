"""Modular LLM provider registry.

Centralizes chat model and embedding creation so that ``core.py``,
``delegate.py``, ``deep_think.py``, and RAG code all use the same
dispatch logic.  Adding a new provider means adding a module under
``src/providers/`` and registering it here.

Usage::

    from src.providers import create_chat_model, create_embeddings

    llm = create_chat_model("openai", model="gpt-4.1-mini", api_key="sk-...")
    emb = create_embeddings("ollama", model="nomic-embed-text")
"""

from __future__ import annotations

import importlib
import threading
import time
from typing import TYPE_CHECKING, Any

from src.providers.defaults import (
    BASE_URLS,
    CHAT_MODELS,
    EMBEDDING_MODELS,
    PROVIDER_TYPES,
)

if TYPE_CHECKING:
    from src.config import ModelConfig, ProviderConfig

# Re-export for convenience
__all__ = [
    "PROVIDER_TYPES",
    "CHAT_MODELS",
    "EMBEDDING_MODELS",
    "BASE_URLS",
    "RetryableChatModel",
    "create_chat_model",
    "create_chat_model_from_configs",
    "create_embeddings",
    "create_embeddings_from_config",
    "get_default_model",
    "get_default_embedding_model",
    "get_default_base_url",
    "is_chat_available",
    "is_embeddings_available",
]

# ── Provider module map ──────────────────────────────────────────────

_MODULES: dict[str, str] = {
    "openai": "src.providers.openai",
    "ollama": "src.providers.ollama",
    "anthropic": "src.providers.anthropic",
    "google": "src.providers.google",
}

_provider_cache: dict[str, Any] = {}
_provider_cache_lock = threading.Lock()


def _load_provider(provider_type: str) -> Any:
    """Import and return a provider module by type name.

    Raises:
        ValueError: If *provider_type* is not a known provider type.
    """
    with _provider_cache_lock:
        if provider_type in _provider_cache:
            return _provider_cache[provider_type]
        module_path = _MODULES.get(provider_type)
        if module_path is None:
            supported = ", ".join(sorted(PROVIDER_TYPES))
            raise ValueError(f"Unknown provider type: '{provider_type}'. Supported: {supported}")
        module = importlib.import_module(module_path)
        _provider_cache[provider_type] = module
        return module


# ── Retryable chat model wrapper ─────────────────────────────────────


class RetryableChatModel:
    """Wrap a LangChain chat model with HTTP-aware retry logic.

    Retries on transient server errors (502, 503) with exponential backoff.
    Does **not** retry on permanent errors (500, 400, 401, 403, 404).

    Attributes:
        _MAX_RETRIES: Maximum number of total attempts (default 3).
        _BASE_DELAY: Initial backoff delay in seconds (doubles each retry).
    """

    _MAX_RETRIES: int = 3
    _BASE_DELAY: float = 1.0

    def __init__(self, llm: Any) -> None:
        """Wrap an existing LangChain chat model instance.

        Args:
            llm: A LangChain ``BaseChatModel`` instance.
        """
        self._llm = llm

    def __getattr__(self, name: str) -> Any:
        """Delegate attribute access to the wrapped LLM."""
        return getattr(self._llm, name)

    @staticmethod
    def _should_retry(exception: Exception) -> bool:
        """Determine whether an exception represents a transient error.

        Retryable: 503 Service Unavailable, 502 Bad Gateway
        Not retryable: 500 Internal Server Error (and other 4xx/5xx codes)

        Args:
            exception: The exception raised by the underlying LLM.

        Returns:
            ``True`` if the error is transient and worth retrying.
        """
        error_str = str(exception).lower()
        # 502 Bad Gateway / 503 Service Unavailable — transient infrastructure issues
        if "502" in error_str or "503" in error_str:
            return True
        if "bad gateway" in error_str or "service unavailable" in error_str:
            return True
        return False

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        """Invoke the wrapped LLM with retry on transient failures.

        Args:
            *args: Positional arguments forwarded to the underlying ``invoke``.
            **kwargs: Keyword arguments forwarded to the underlying ``invoke``.

        Returns:
            The LLM response returned by the underlying model.

        Raises:
            The last exception if all retry attempts are exhausted or the
            error is not retryable.
        """
        last_exception: Exception | None = None
        for attempt in range(self._MAX_RETRIES):
            try:
                return self._llm.invoke(*args, **kwargs)
            except Exception as exc:
                last_exception = exc
                if not self._should_retry(exc) or attempt >= self._MAX_RETRIES - 1:
                    raise
                delay = self._BASE_DELAY * (2**attempt)
                time.sleep(delay)

        # Should be unreachable — raise last known exception as safety net
        if last_exception is not None:
            raise last_exception
        raise RuntimeError("RetryableChatModel.invoke: unexpected retry exhaustion")

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        """Async version of :meth:`invoke` with retry on transient failures.

        Args:
            *args: Positional arguments forwarded to ``ainvoke``.
            **kwargs: Keyword arguments forwarded to ``ainvoke``.

        Returns:
            The LLM response returned by the underlying model.

        Raises:
            The last exception if all retry attempts are exhausted or the
            error is not retryable.
        """
        import asyncio

        last_exception: Exception | None = None
        for attempt in range(self._MAX_RETRIES):
            try:
                return await self._llm.ainvoke(*args, **kwargs)
            except Exception as exc:
                last_exception = exc
                if not self._should_retry(exc) or attempt >= self._MAX_RETRIES - 1:
                    raise
                delay = self._BASE_DELAY * (2**attempt)
                await asyncio.sleep(delay)

        # Should be unreachable — raise last known exception as safety net
        if last_exception is not None:
            raise last_exception
        raise RuntimeError("RetryableChatModel.ainvoke: unexpected retry exhaustion")


# ── Public helpers ───────────────────────────────────────────────────


def get_default_model(provider_type: str) -> str:
    """Return the default chat model for *provider_type*."""
    return CHAT_MODELS.get(provider_type, CHAT_MODELS["openai"])


def get_default_embedding_model(provider_type: str) -> str | None:
    """Return the default embedding model (``None`` if not supported)."""
    return EMBEDDING_MODELS.get(provider_type)


def get_default_base_url(provider_type: str) -> str | None:
    """Return the default base URL (``None`` = use SDK default)."""
    return BASE_URLS.get(provider_type)


def is_chat_available(provider_type: str) -> bool:
    """Check whether the required packages for chat are installed."""
    try:
        mod = _load_provider(provider_type)
        return bool(getattr(mod, "CHAT_AVAILABLE", False))
    except ValueError:
        return False


def is_embeddings_available(provider_type: str) -> bool:
    """Check whether the required packages for embeddings are installed."""
    try:
        mod = _load_provider(provider_type)
        return bool(getattr(mod, "EMBEDDINGS_AVAILABLE", False))
    except ValueError:
        return False


# ── Chat model creation ──────────────────────────────────────────────


def create_chat_model(
    provider_type: str,
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    temperature: float = 0.5,
    num_ctx: int | None = None,
    max_tokens: int | None = None,
    **kwargs: Any,
) -> Any:
    """Create a chat model for *provider_type*.

    This is the **low-level** factory — pass explicit parameters.
    For the higher-level variant that takes separate provider and model
    configs, use :func:`create_chat_model_from_configs`.

    Args:
        provider_type: One of ``PROVIDER_TYPES``.
        model: Model name (``None`` → provider default).
        api_key: API key (``None`` → env-var fallback).
        base_url: Custom endpoint.
        temperature: Sampling temperature.
        num_ctx: Context window size (Ollama only).
        max_tokens: Max output tokens (``None`` → API default).
        **kwargs: Extra arguments forwarded to the provider module.

    Returns:
        A LangChain chat-model instance.

    Raises:
        ValueError: If *provider_type* is unknown.
        ImportError: If the required LangChain package is missing.
    """
    mod = _load_provider(provider_type)
    kw: dict[str, Any] = {"model": model, "temperature": temperature, **kwargs}
    if api_key is not None:
        kw["api_key"] = api_key
    if base_url is not None:
        kw["base_url"] = base_url
    if num_ctx is not None and provider_type == "ollama":
        kw["num_ctx"] = num_ctx
    if max_tokens is not None:
        # Each provider uses a different kwarg name for output token limits
        if provider_type == "ollama":
            kw["num_predict"] = max_tokens
        elif provider_type == "google":
            kw["max_output_tokens"] = max_tokens
        else:  # openai, anthropic
            kw["max_tokens"] = max_tokens
    return mod.create_chat_model(**kw)


def create_chat_model_from_configs(
    provider_config: ProviderConfig,
    model_config: ModelConfig,
    *,
    streaming: bool = False,
) -> Any:
    """Create a chat model from separate provider and model configs.

    This is the **new** factory that takes connection info from
    ``provider_config`` and model settings from ``model_config``.

    Args:
        provider_config: Connection info (type, base_url, api_key).
        model_config: Model settings (model, temperature, context_window, max_tokens).
        streaming: Enable token-level streaming callbacks (for API mode).

    Returns:
        A LangChain chat-model instance.
    """
    return create_chat_model(
        provider_config.type,
        model=model_config.model,
        api_key=provider_config.api_key,
        base_url=provider_config.get_base_url(),
        temperature=(
            model_config.temperature
            if model_config.temperature is not None
            else model_config.DEFAULT_TEMPERATURE
        ),
        num_ctx=(
            (model_config.context_window or model_config.DEFAULT_CONTEXT_WINDOW)
            if provider_config.type == "ollama"
            else None
        ),
        max_tokens=model_config.max_tokens,
        streaming=streaming,
    )


# ── Embeddings creation ──────────────────────────────────────────────


def create_embeddings(
    provider_type: str,
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    **kwargs: Any,
) -> Any:
    """Create an embeddings instance for *provider_type*.

    Args:
        provider_type: One of ``PROVIDER_TYPES``.
        model: Embedding model name (``None`` → provider default).
        api_key: API key.
        base_url: Custom endpoint (used by Ollama and OpenAI-compatible).
        **kwargs: Extra arguments forwarded to the provider module.

    Returns:
        A LangChain embeddings instance.

    Raises:
        ValueError: If *provider_type* is unknown.
        ImportError: If the required LangChain package is missing.
        NotImplementedError: If the provider has no embedding support.
    """
    mod = _load_provider(provider_type)
    kw: dict[str, Any] = {"model": model, **kwargs}
    if api_key is not None:
        kw["api_key"] = api_key
    if base_url is not None:
        kw["base_url"] = base_url
    return mod.create_embeddings(**kw)


def create_embeddings_from_config(
    provider_type: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[Any, str]:
    """Create an embeddings instance from resolved embedding config.

    This is the **high-level** factory for embeddings, parallel to
    :func:`create_chat_model_from_configs` for chat models.  Accepts the
    fields returned by ``Config.resolve_embedding_config()``.

    Returns:
        A ``(embeddings_instance, tag)`` tuple.  The *tag* is a
        human-readable string like ``"ollama/nomic-embed-text"`` suitable
        for logging and vector-store metadata.

    Raises:
        ValueError: If *provider_type* is unknown.
        ImportError: If the required LangChain package is missing.
        NotImplementedError: If the provider has no embedding support.
    """
    fn = create_embeddings(
        provider_type,
        model=model,
        base_url=base_url,
        api_key=api_key,
    )
    resolved_model = model or get_default_embedding_model(provider_type) or "unknown"
    tag = f"{provider_type}/{resolved_model}"
    return fn, tag
