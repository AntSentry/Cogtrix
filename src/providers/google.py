"""Google Gemini LLM provider."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from src.logging_config import get_logger
from src.providers.defaults import CHAT_MODELS, EMBEDDING_MODELS

log = get_logger()


def _redact_url(url: str) -> str:
    """Redact sensitive information from a URL for safe logging.

    Strips the userinfo portion (username:password) and removes sensitive
    query parameters like 'token', 'api_key', 'key', 'api-key'.

    Args:
        url: The URL to redact.

    Returns:
        A redacted URL safe for logging.
    """
    if not url:
        return url

    try:
        parsed = urlparse(url)

        # Strip userinfo (username:password@)
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"

        # Remove sensitive query parameters
        query_params = parse_qs(parsed.query, keep_blank_values=True)
        sensitive_keys = {"token", "api_key", "api-key", "key", "apikey", "password", "passwd"}
        cleaned_params = {k: v for k, v in query_params.items() if k.lower() not in sensitive_keys}
        query = urlencode(cleaned_params, doseq=True) if cleaned_params else ""

        # Reconstruct the URL
        result = urlunparse(
            (parsed.scheme, netloc, parsed.path, parsed.params, query, parsed.fragment)
        )

        return result
    except Exception:
        # If parsing fails, return the original URL (shouldn't happen in practice)
        return url


# ── Lazy imports ─────────────────────────────────────────────────────

try:
    from langchain_google_genai import ChatGoogleGenerativeAI

    CHAT_AVAILABLE = True
except ImportError:
    ChatGoogleGenerativeAI = None  # type: ignore[misc, assignment]
    CHAT_AVAILABLE = False

try:
    from langchain_google_genai import GoogleGenerativeAIEmbeddings

    EMBEDDINGS_AVAILABLE = True
except ImportError:
    GoogleGenerativeAIEmbeddings = None  # type: ignore[misc, assignment]
    EMBEDDINGS_AVAILABLE = False


def create_chat_model(
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    temperature: float = 0,
    **kwargs: Any,
) -> Any:
    """Create a Google Gemini chat model.

    Args:
        model: Model name (default: gemini-2.5-flash).
        api_key: API key (``None`` → falls back to ``GOOGLE_API_KEY`` env var).
        base_url: Ignored — Google API does not support custom endpoints.
        temperature: Sampling temperature.
        **kwargs: Extra keyword arguments forwarded to
            ``ChatGoogleGenerativeAI``.

    Returns:
        ``ChatGoogleGenerativeAI`` instance.

    Raises:
        ImportError: If ``langchain-google-genai`` is not installed.
    """
    if not CHAT_AVAILABLE:
        raise ImportError(
            "langchain-google-genai not installed. Run: pip install langchain-google-genai"
        )

    if base_url:
        redacted = _redact_url(base_url)
        log.warning(
            "Google provider does not support custom base_url and will ignore '%s'. "
            "If you need a proxy or Vertex AI endpoint, configure GOOGLE_API_KEY to "
            "point to your instance or use the 'google' provider's transport= kwarg.",
            redacted,
        )

    llm_kwargs: dict[str, Any] = {
        "model": model or CHAT_MODELS["google"],
        "temperature": temperature,
        "max_retries": 3,
    }
    if api_key:
        llm_kwargs["google_api_key"] = api_key
    llm_kwargs.update(kwargs)
    return ChatGoogleGenerativeAI(**llm_kwargs)


def create_embeddings(
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    **kwargs: Any,
) -> Any:
    """Create Google Generative AI embeddings.

    Args:
        model: Embedding model name (default: text-embedding-004).
        api_key: API key.
        base_url: Ignored — Google API does not support custom endpoints.

    Returns:
        ``GoogleGenerativeAIEmbeddings`` instance.

    Raises:
        ImportError: If ``langchain-google-genai`` is not installed.
    """
    if not EMBEDDINGS_AVAILABLE:
        raise ImportError(
            "langchain-google-genai not installed. Run: pip install langchain-google-genai"
        )

    if base_url:
        redacted = _redact_url(base_url)
        log.warning(
            "Google provider does not support custom base_url and will ignore '%s'. "
            "If you need a proxy or Vertex AI endpoint, configure GOOGLE_API_KEY to "
            "point to your instance or use the 'google' provider's transport= kwarg.",
            redacted,
        )

    resolved_model = model or EMBEDDING_MODELS["google"]
    if not resolved_model.startswith("models/"):
        resolved_model = f"models/{resolved_model}"
    emb_kwargs: dict[str, Any] = {
        "model": resolved_model,
    }
    if api_key:
        emb_kwargs["google_api_key"] = api_key
    emb_kwargs.update(kwargs)
    return GoogleGenerativeAIEmbeddings(**emb_kwargs)
