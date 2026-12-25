"""HuggingFace embedder adapter -- wraps sentence-transformers locally. The first primer adapter that is not API-shaped
(no SDK client, no HTTP). Models load lazily on first :meth:`embed` call and are cached process-wide per (model name,
token).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from collections.abc import Iterable
from typing import Any

from sentence_transformers import SentenceTransformer

from primer.int.coordinator import RateLimiter
from primer.int.embedder import Embedder
from primer.model.chat import (
    AudioPart,
    DocumentPart,
    ImagePart,
    VideoPart,
)
from primer.model.embedding import (
    EmbedResponse,
    Embedding,
    EmbeddingPart,
    ExtendedEmbeddingConfig,
    ExtendedEmbeddingMetadata,
    ExtendedEmbeddingPart,
    PerTokenVectors,
    TextPart,
    TokensPart,
)
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    ConfigError,
    PrimerError,
    ModelNotFoundError,
    NetworkError,
    ProviderError,
    UnsupportedContentError,
)
from primer.model.provider import (
    EmbeddingProvider,
    EmbeddingProviderType,
    HuggingFaceConfig,
)


logger = logging.getLogger(__name__)


# Pure helpers


def _part_to_text(part: EmbeddingPart) -> str:
    """Translate one universal :class:`EmbeddingPart` into a plain string for the model encoder. Text-only -- every
    other modality raises.
    """
    if isinstance(part, TextPart):
        return part.text
    if isinstance(part, ImagePart):
        raise UnsupportedContentError(
            "HuggingFace text embedder is text-only; got image"
        )
    if isinstance(part, ExtendedEmbeddingPart):
        ext = part.extended
        if isinstance(ext, TokensPart):
            raise UnsupportedContentError(
                "pre-tokenised input not supported; pass text"
            )
        type_name = type(ext).__name__
        if "Audio" in type_name:
            raise UnsupportedContentError("audio not supported by text embedder")
        if "Video" in type_name:
            raise UnsupportedContentError("video not supported by text embedder")
        if "Document" in type_name:
            raise UnsupportedContentError(
                "document not supported by text embedder; pre-extract text"
            )
        raise UnsupportedContentError(  # pragma: no cover
            f"unsupported extended type {type_name}"
        )
    raise UnsupportedContentError(  # pragma: no cover
        f"unexpected part type {type(part).__name__}"
    )


def _encode_sync(
    model, texts: list[str], output_value: str, prompt: str | None = None,
):
    """Sync wrapper around SentenceTransformer.encode -- runs in asyncio.to_thread.

    ``normalize_embeddings`` is True so the vectors land on the unit hypersphere: every vector store we ship (LanceDB,
    pgvector) ranks by cosine similarity, which is only well-defined after L2 normalisation. ``prompt`` is the
    model-family instruction prepended to each text (see ``primer.embedder._prompts``); asymmetric-retrieval models need
    different prompts on queries vs documents.
    """
    if prompt:
        texts = [prompt + t for t in texts]
    # torch (and its MPS backend) is not thread-safe: two encodes of the SAME model on two threads at once SIGSEGV the
    # MPS kernels. _run_load creates this lock at load time; taking it HERE - inside the worker thread, never across an
    # await - makes embeds queue.
    lock = getattr(model, "_primer_encode_lock", None)
    if lock is None:  # defensive: a model that bypassed _run_load
        lock = threading.Lock()
        model._primer_encode_lock = lock
    with lock:
        return model.encode(
            texts,
            output_value=output_value,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )


# Model-family prompt mapping is shared with the OpenAI embedder so both adapters apply the same prefix discipline. See
# ``primer.embedder._prompts``.
from primer.embedder._prompts import (
    resolve_prompts_for_model as _resolve_prompts_for_model,
    select_prompt as _select_prompt_shared,
)


def _select_prompt(
    *, task_type: str | None, model_name: str, raw: dict
) -> str | None:
    """Pick the prompt prefix for this call (delegates to the shared module). Signature kept stable for existing tests
    importing this symbol.
    """
    return _select_prompt_shared(
        task_type=task_type, model_name=model_name, raw=raw,
    )


def _translate_response(
    model: str,
    arrays: Any,
    output_value: str,
    output_dimensions: int | None,
) -> EmbedResponse:
    """Translate the encoder's numpy output into a universal :class:`EmbedResponse`."""
    embeddings: list[Embedding] = []
    for i, arr in enumerate(arrays):
        if output_value == "token_embeddings":
            vectors_2d = arr.tolist()
            extended = ExtendedEmbeddingMetadata(
                per_token_vectors=PerTokenVectors(vectors=vectors_2d)
            )
            mean_vec = arr.mean(axis=0).tolist()
            if output_dimensions is not None:
                mean_vec = mean_vec[:output_dimensions]
            embeddings.append(Embedding(index=i, vector=mean_vec, extended=extended))
        else:
            vec = arr.tolist()
            if output_dimensions is not None:
                vec = vec[:output_dimensions]
            embeddings.append(Embedding(index=i, vector=vec, extended=None))
    return EmbedResponse(model=model, embeddings=embeddings, usage=None)


def _classify_hf_exception(exc: Exception) -> PrimerError:
    """Inline classifier -- sentence-transformers / huggingface_hub share no common base exception class, so we
    string-match on common error patterns plus check OSError for I/O.
    """
    msg = str(exc)
    type_name = type(exc).__name__
    if (
        "401" in msg
        or "GatedRepoError" in type_name
        or "authentication" in msg.lower()
    ):
        return AuthenticationError(
            "HuggingFace Hub authentication failed",
            cause=exc,
        )
    if "404" in msg or "RepositoryNotFoundError" in type_name:
        return BadRequestError(
            f"HuggingFace model not found: {msg}",
            cause=exc,
        )
    if isinstance(exc, OSError):
        return NetworkError(
            f"HuggingFace I/O failure: {type_name}",
            cause=exc,
        )
    return ProviderError(str(exc), cause=exc)


# Process-wide model cache: provider rows are per-connection objects, but the loaded model is per (model name, token): a
# per-row cache re-paid the ~90MB load on every bootstrap (PR #835). _cache_lock guards only the synchronous dict ops,
# never across an await. Concurrent loads dedup through _pending_loads.


_model_cache: dict[tuple[str, str | None], SentenceTransformer] = {}
_model_refs: dict[tuple[str, str | None], int] = {}
_pending_loads: dict[
    tuple[str, str | None], asyncio.Task[SentenceTransformer]
] = {}
_pending_waiters: dict[tuple[str, str | None], int] = {}
_cache_lock = threading.Lock()


def _release_loaded_keys(loaded_keys: set[tuple[str, str | None]]) -> None:
    """Decrement reference counts for ``loaded_keys`` and evict unreferenced models."""
    with _cache_lock:
        if not loaded_keys:
            return
        keys = list(loaded_keys)
        loaded_keys.clear()
        for key in keys:
            remaining = _model_refs.get(key, 0) - 1
            if remaining <= 0:
                _model_refs.pop(key, None)
                if _pending_waiters.get(key, 0) <= 0:
                    _model_cache.pop(key, None)
            else:
                _model_refs[key] = remaining


def _clear_model_cache() -> None:
    """Test seam: drop every cached model and in-flight load. The unit tests patch ``SentenceTransformer`` per test, so
    a stale cache entry would shadow the patch.
    """
    with _cache_lock:
        _model_cache.clear()
        _model_refs.clear()
        _pending_loads.clear()
        _pending_waiters.clear()


async def _run_load(
    key: tuple[str, str | None], name: str, token: str | None
) -> SentenceTransformer:
    try:
        model = await asyncio.to_thread(SentenceTransformer, name, token=token)
    except BaseException:
        with _cache_lock:
            _pending_loads.pop(key, None)
        raise
    # Serialize encode per loaded model: the lock lives on the model, created once at load time.
    model._primer_encode_lock = threading.Lock()
    with _cache_lock:
        _pending_loads.pop(key, None)
        if _pending_waiters.get(key, 0) > 0 or _model_refs.get(key, 0) > 0:
            _model_cache[key] = model
    return model


async def _load_shared_model(
    name: str, token: str | None
) -> SentenceTransformer:
    """Load ``name`` exactly once per (name, token) per process. Returns the cached model when a previous load finished;
    concurrent loads of the same key share one loader task, shielded so one caller's cancellation cannot cancel
    siblings.
    """
    key = (name, token)
    with _cache_lock:
        model = _model_cache.get(key)
        if model is not None:
            return model
        task = _pending_loads.get(key)
        if task is None:
            task = asyncio.create_task(_run_load(key, name, token))
            task.add_done_callback(
                lambda t: None if t.cancelled() else t.exception()
            )
            _pending_loads[key] = task
        _pending_waiters[key] = _pending_waiters.get(key, 0) + 1
    try:
        return await asyncio.shield(task)
    finally:
        with _cache_lock:
            remaining = _pending_waiters.get(key, 0) - 1
            if remaining <= 0:
                _pending_waiters.pop(key, None)
                if key not in _pending_loads and _model_refs.get(key, 0) <= 0:
                    _model_cache.pop(key, None)
            else:
                _pending_waiters[key] = remaining


class HuggingFaceEmbedder(Embedder):
    """Local embedding adapter via sentence-transformers."""

    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        if provider.provider != EmbeddingProviderType.HUGGINGFACE:
            raise ConfigError(
                f"HuggingFaceEmbedder requires provider type HUGGINGFACE; "
                f"got {provider.provider}"
            )
        if not isinstance(provider.config, HuggingFaceConfig):
            raise ConfigError(
                "HuggingFaceEmbedder requires HuggingFaceConfig in provider.config"
            )
        self._provider = provider
        self._config: HuggingFaceConfig = provider.config
        self._models: dict[str, SentenceTransformer] = {}
        self._loaded_keys: set[tuple[str, str | None]] = set()
        self._closed: bool = False
        self._finalizer = weakref.finalize(
            self, _release_loaded_keys, self._loaded_keys
        )
        if rate_limiter is None:
            from primer.coordinator.in_memory import InMemoryRateLimiter
            rate_limiter = InMemoryRateLimiter()
        self._rate_limiter = rate_limiter
        self._rate_limit_key = f"embedder:{provider.id}"
        self._max_concurrency = provider.limits.max_concurrency
        # connect_timeout_seconds is intentionally NOT honoured: this is a LOCAL, in-process encode with no network to
        # bound; an asyncio.timeout wrapper would not cancel the running thread.

        logger.info(
            "HuggingFace embedder initialized",
            extra={
                "provider_id": provider.id,
                "models": [m.name for m in provider.models],
                "max_concurrency": provider.limits.max_concurrency,
            },
        )

    async def list_models(self) -> Iterable[str]:
        return [m.name for m in self._provider.models]

    async def _get_model(self, name: str) -> SentenceTransformer:
        """The process-wide cached model for ``(name, token)``, loading it on first use. Concurrent loads share one
        loader task.
        """
        # The token is optional (a public model needs none): no token and an empty one both mean "anonymous".
        token_value = self._config.token.get_secret_value() if self._config.token is not None else ""
        token = token_value or None
        key = (name, token)
        with _cache_lock:
            if not self._closed and key in self._loaded_keys:
                cached = _model_cache.get(key)
                if cached is not None:
                    self._models[name] = cached
                    return cached
        model = await _load_shared_model(name, token)
        with _cache_lock:
            if self._closed:
                if key not in _pending_loads and _pending_waiters.get(key, 0) <= 0 and _model_refs.get(key, 0) <= 0:
                    _model_cache.pop(key, None)
                return model
            if key not in self._loaded_keys:
                self._loaded_keys.add(key)
                _model_refs[key] = _model_refs.get(key, 0) + 1
            _model_cache[key] = model
            self._models[name] = model
        return model

    async def aclose(self) -> None:
        with _cache_lock:
            self._closed = True
            self._models.clear()
        _release_loaded_keys(self._loaded_keys)
        self._finalizer.detach()

    async def embed(  # type: ignore[override]
        self,
        *,
        model: str,
        inputs: list[EmbeddingPart],
        output_dimensions: int | None = None,
        config: ExtendedEmbeddingConfig | None = None,
    ) -> EmbedResponse:
        allowed = {m.name for m in self._provider.models}
        if model not in allowed:
            raise ModelNotFoundError(
                f"model {model!r} is not configured for provider "
                f"{self._provider.id!r}; configured models: {sorted(allowed)}"
            )

        # Map all inputs to text BEFORE acquiring the semaphore -- fast-fail without holding a permit.
        texts = [_part_to_text(p) for p in inputs]

        raw = (config.raw or {}) if config is not None else {}
        output_value = (
            "token_embeddings"
            if raw.get("output_value") == "token_embeddings"
            else "sentence_embedding"
        )
        task_type = config.task_type if config is not None else None
        prompt = _select_prompt(task_type=task_type, model_name=model, raw=raw)

        logger.info(
            "HuggingFace embed starting",
            extra={
                "provider_id": self._provider.id,
                "model": model,
                "input_count": len(inputs),
                "output_dimensions": output_dimensions,
                "output_value": output_value,
                "task_type": task_type,
                "prompt_applied": bool(prompt),
            },
        )

        async with await self._rate_limiter.acquire(
            self._rate_limit_key, max_concurrency=self._max_concurrency,
        ):
            st_model = await self._get_model(model)
            try:
                arrays = await asyncio.to_thread(
                    _encode_sync, st_model, texts, output_value, prompt
                )
            except Exception as exc:
                err = _classify_hf_exception(exc)
                logger.error(
                    "HuggingFace embed failed",
                    extra={
                        "provider_id": self._provider.id,
                        "model": model,
                        "exception": type(exc).__name__,
                    },
                )
                raise err from exc

        return _translate_response(model, arrays, output_value, output_dimensions)
