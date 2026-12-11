"""Unit tests for the HuggingFace cross-encoder adapter."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from primer.cross_encoder.huggingface import HuggingFaceCrossEncoder
from primer.model.except_ import BadRequestError, ConfigError, ProviderError
from primer.model.provider import (
    CrossEncoderModel,
    CrossEncoderProvider,
    CrossEncoderProviderType,
    HuggingFaceCrossEncoderConfig,
    Limits,
)


def _make_provider(
    *,
    token: str | None = None,
    models: list[str] | None = None,
    max_concurrency: int = 4,
    max_pair_length: int | None = None,
) -> CrossEncoderProvider:
    return CrossEncoderProvider(
        id="hf-ce",
        provider=CrossEncoderProviderType.HUGGINGFACE,
        models=[
            CrossEncoderModel(name=name, max_pair_length=max_pair_length)
            for name in (models or ["BAAI/bge-reranker-v2-m3"])
        ],
        config=HuggingFaceCrossEncoderConfig(
            token=SecretStr(token) if token else None,
        ),
        limits=Limits(max_concurrency=max_concurrency),
    )


class TestConstructor:
    def test_accepts_valid_config(self) -> None:
        provider = _make_provider()
        adapter = HuggingFaceCrossEncoder(provider)
        assert adapter._models == {}

    def test_rejects_wrong_provider_type(self) -> None:
        provider = _make_provider()
        # Force a non-HUGGINGFACE provider value to assert the guard.
        object.__setattr__(provider, "provider", "cohere")  # type: ignore[arg-type]
        with pytest.raises(ConfigError, match="HUGGINGFACE"):
            HuggingFaceCrossEncoder(provider)

    def test_initialises_rate_limiter_and_max_concurrency(self) -> None:
        provider = _make_provider(max_concurrency=3)
        adapter = HuggingFaceCrossEncoder(provider)
        assert adapter._rate_limiter is not None
        assert adapter._max_concurrency == 3
        assert adapter._rate_limit_key == "cross_encoder:hf-ce"

    def test_logs_init_with_structured_context(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="primer.cross_encoder.huggingface")
        provider = _make_provider(models=["a", "b"], max_concurrency=2)
        HuggingFaceCrossEncoder(provider)
        records = [
            r for r in caplog.records
            if "HuggingFace cross-encoder initialized" in r.message
        ]
        assert len(records) == 1
        record = records[0]
        assert record.provider_id == "hf-ce"  # type: ignore[attr-defined]
        assert record.models == ["a", "b"]  # type: ignore[attr-defined]
        assert record.max_concurrency == 2  # type: ignore[attr-defined]


class TestListModels:
    @pytest.mark.asyncio
    async def test_returns_registered_model_names(self) -> None:
        provider = _make_provider(models=["m1", "m2", "m3"])
        adapter = HuggingFaceCrossEncoder(provider)
        names = list(await adapter.list_models())
        assert names == ["m1", "m2", "m3"]


class TestScore:
    @pytest.mark.asyncio
    async def test_empty_documents_short_circuits(self) -> None:
        provider = _make_provider()
        adapter = HuggingFaceCrossEncoder(provider)
        # No model is loaded (zero docs ⇒ zero pairs ⇒ no predict call).
        with patch(
            "primer.cross_encoder.huggingface.STCrossEncoder"
        ) as mock_st:
            scores = await adapter.score(
                model="BAAI/bge-reranker-v2-m3",
                query="q",
                documents=[],
            )
        assert scores == []
        mock_st.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_batch_size_raises(self) -> None:
        provider = _make_provider()
        adapter = HuggingFaceCrossEncoder(provider)
        with pytest.raises(BadRequestError, match="batch_size"):
            await adapter.score(
                model="BAAI/bge-reranker-v2-m3",
                query="q",
                documents=["a"],
                batch_size=0,
            )

    @pytest.mark.asyncio
    async def test_unknown_model_raises_config_error(self) -> None:
        provider = _make_provider(models=["only-known"])
        adapter = HuggingFaceCrossEncoder(provider)
        with pytest.raises(ConfigError, match="not registered"):
            await adapter.score(
                model="never-heard-of",
                query="q",
                documents=["d"],
            )

    @pytest.mark.asyncio
    async def test_lazy_loads_then_caches_model(self) -> None:
        """First call loads; second call reuses the cached instance."""
        provider = _make_provider(models=["m1"])
        adapter = HuggingFaceCrossEncoder(provider)

        fake_model = MagicMock()
        fake_model.predict.return_value = [0.7, 0.3]

        with patch(
            "primer.cross_encoder.huggingface.STCrossEncoder",
            return_value=fake_model,
        ) as mock_st:
            await adapter.score(model="m1", query="q", documents=["a", "b"])
            await adapter.score(model="m1", query="q", documents=["c", "d"])

        # Constructor was called exactly once.
        assert mock_st.call_count == 1
        # predict was called twice (once per score call).
        assert fake_model.predict.call_count == 2

    @pytest.mark.asyncio
    async def test_returns_one_score_per_doc_in_input_order(self) -> None:
        provider = _make_provider(models=["m1"])
        adapter = HuggingFaceCrossEncoder(provider)

        fake_model = MagicMock()
        fake_model.predict.return_value = [0.9, 0.1, 0.5]

        with patch(
            "primer.cross_encoder.huggingface.STCrossEncoder",
            return_value=fake_model,
        ):
            scores = await adapter.score(
                model="m1",
                query="capital of france",
                documents=["paris", "berlin", "lyon"],
                batch_size=8,
            )

        assert scores == [0.9, 0.1, 0.5]
        # Pairs were built from (query, doc) and batch_size was forwarded.
        call = fake_model.predict.call_args
        assert call.args[0] == [
            ("capital of france", "paris"),
            ("capital of france", "berlin"),
            ("capital of france", "lyon"),
        ]
        assert call.kwargs["batch_size"] == 8

    @pytest.mark.asyncio
    async def test_passes_max_pair_length_to_constructor(self) -> None:
        """When provider catalogue sets max_pair_length, we forward it as max_length."""
        provider = _make_provider(models=["m1"], max_pair_length=512)
        adapter = HuggingFaceCrossEncoder(provider)

        fake_model = MagicMock()
        fake_model.predict.return_value = [0.5]

        with patch(
            "primer.cross_encoder.huggingface.STCrossEncoder",
            return_value=fake_model,
        ) as mock_st:
            await adapter.score(model="m1", query="q", documents=["d"])

        # Constructor saw max_length=512.
        ctor_call = mock_st.call_args
        assert ctor_call.kwargs.get("max_length") == 512

    @pytest.mark.asyncio
    async def test_predict_size_mismatch_raises(self) -> None:
        provider = _make_provider(models=["m1"])
        adapter = HuggingFaceCrossEncoder(provider)

        # Predictor returns the WRONG number of scores (defensive guard).
        fake_model = MagicMock()
        fake_model.predict.return_value = [0.1]  # only one for two docs

        with patch(
            "primer.cross_encoder.huggingface.STCrossEncoder",
            return_value=fake_model,
        ):
            with pytest.raises(ProviderError, match="returned 1 scores for 2"):
                await adapter.score(
                    model="m1", query="q", documents=["a", "b"]
                )


class TestSharedLoad:
    """KN-19h: concurrent cold searches load the model once; an empty token means anonymous."""

    @pytest.mark.asyncio
    async def test_concurrent_cold_scores_load_the_model_once(self) -> None:
        import time

        adapter = HuggingFaceCrossEncoder(_make_provider(models=["m1"]))
        fake_model = MagicMock()
        fake_model.predict.return_value = [0.5]
        calls = 0

        def slow_ctor(*args, **kwargs):
            nonlocal calls
            calls += 1
            time.sleep(0.3)  # long enough for the second score to arrive while the first load runs
            return fake_model

        with patch("primer.cross_encoder.huggingface.STCrossEncoder", side_effect=slow_ctor):
            first = asyncio.create_task(adapter.score(model="m1", query="q", documents=["a"]))
            second = asyncio.create_task(adapter.score(model="m1", query="q", documents=["b"]))
            assert await first == [0.5] and await second == [0.5]

        assert calls == 1

    @pytest.mark.asyncio
    async def test_a_failed_load_is_not_cached(self) -> None:
        adapter = HuggingFaceCrossEncoder(_make_provider(models=["m1"]))
        fake_model = MagicMock()
        fake_model.predict.return_value = [0.5]
        with patch("primer.cross_encoder.huggingface.STCrossEncoder", side_effect=[OSError("net down"), fake_model]):
            with pytest.raises(Exception, match="HuggingFace I/O failure"):
                await adapter.score(model="m1", query="q", documents=["a"])
            assert await adapter.score(model="m1", query="q", documents=["a"]) == [0.5]

    @pytest.mark.asyncio
    async def test_an_empty_token_is_sent_as_none(self) -> None:
        provider = _make_provider(models=["m1"])
        provider.config.token = SecretStr("")
        adapter = HuggingFaceCrossEncoder(provider)
        fake_model = MagicMock()
        fake_model.predict.return_value = [0.5]
        with patch("primer.cross_encoder.huggingface.STCrossEncoder", return_value=fake_model) as mock_st:
            await adapter.score(model="m1", query="q", documents=["a"])
        assert mock_st.call_args.kwargs["token"] is None

    @pytest.mark.asyncio
    async def test_a_real_token_is_forwarded(self) -> None:
        adapter = HuggingFaceCrossEncoder(_make_provider(models=["m1"], token="hf_abc"))
        fake_model = MagicMock()
        fake_model.predict.return_value = [0.5]
        with patch("primer.cross_encoder.huggingface.STCrossEncoder", return_value=fake_model) as mock_st:
            await adapter.score(model="m1", query="q", documents=["a"])
        assert mock_st.call_args.kwargs["token"] == "hf_abc"


class _ConcurrentPredictDetector:
    """Fake CrossEncoder that detects concurrent predict entry.

    predict records entry and exit and fails if it is re-entered while already
    running - the MPS crash signature (two threads inside predict on one model
    at once). It sleeps briefly inside predict so a second concurrent predict
    has a real window to slip into.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._in_predict = 0
        self.entries = 0
        self.max_concurrent = 0
        self.overlap = False

    def predict(self, pairs, **kwargs):
        with self._guard:
            self._in_predict += 1
            self.entries += 1
            self.max_concurrent = max(self.max_concurrent, self._in_predict)
            concurrent = self._in_predict
        if concurrent > 1:
            self.overlap = True
            with self._guard:
                self._in_predict -= 1
            raise RuntimeError(
                "predict re-entered while already running: concurrent scoring "
                "is not serialized on one model"
            )
        try:
            time.sleep(0.02)
            return [0.5] * len(pairs)
        finally:
            with self._guard:
                self._in_predict -= 1


async def test_concurrent_scores_serialize_predict_on_one_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent score() calls on the same model must not run predict at the
    same time: torch's MPS backend is not thread-safe and two predicts on one
    model SIGSEGV it (the owner's boot crash). The adapter serializes predict
    per loaded model, so the calls queue; every call still returns its scores.
    """
    provider = _make_provider(models=["m1"], max_concurrency=8)
    adapter = HuggingFaceCrossEncoder(provider)
    model = _ConcurrentPredictDetector()
    monkeypatch.setattr(
        "primer.cross_encoder.huggingface.STCrossEncoder",
        MagicMock(return_value=model),
    )

    async def one(i: int):
        return await adapter.score(model="m1", query="q", documents=[f"doc{i}"])

    results = await asyncio.gather(
        *(one(i) for i in range(6)), return_exceptions=True
    )

    assert model.max_concurrent == 1, (
        f"predict ran concurrently on one model: max_concurrent="
        f"{model.max_concurrent}, overlap={model.overlap}"
    )
    assert not model.overlap
    assert not any(isinstance(r, BaseException) for r in results), results
    assert len(results) == 6
    assert model.entries == 6
