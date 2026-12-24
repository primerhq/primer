"""Exception hierarchy: everything primer raises is a :class:`PrimerError` with optional ``code``, ``status_code`` and
``cause``.
"""

from __future__ import annotations

from primer.common.error_codes import safe_code


class PrimerError(Exception):
    """Root of the hierarchy; ``cause`` is also set as ``__cause__`` so tracebacks chain."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        # A provider's error code is arbitrary text: only an identifier survives (``safe_code``), so no sink sees the
        # rest.
        self.code = safe_code(code)
        self.status_code = status_code
        self.cause = cause
        if cause is not None:
            self.__cause__ = cause

    def __str__(self) -> str:
        prefix_parts: list[str] = []
        if self.status_code is not None:
            prefix_parts.append(str(self.status_code))
        if self.code is not None:
            prefix_parts.append(str(self.code))
        prefix = f"[{' '.join(prefix_parts)}] " if prefix_parts else ""
        return f"{prefix}{self.message}"


class ConfigError(PrimerError):
    """Programmer or setup error — invalid configuration or arguments."""


class ContextOverflowUnrecoverable(ConfigError):
    """The prompt does not fit the model's context window and compaction cannot make it fit.

    Raised by the executor when a turn was rejected as a context overflow and recovery cannot help, for one
    of three reasons. The forced compaction found nothing it could shrink (the fixed part of the prompt, the
    system prompt plus the tool schemas, or the input the model has not answered, already fills the window):
    replaying the byte-identical prompt would fail the same way. Or the replay after a compaction was rejected
    too. Or, decided before any compaction, the agent's own ``max_output_tokens`` is not below the model's
    context window, so no history, however short, fits beside that cap (``forced_compaction`` and
    ``replay_attempted`` are both false then). A rejection whose own numbers show that the cap does not fit is
    classified an output-cap error and never gets here: it stays the provider's own rejection
    (a plain ``BadRequestError``, problem type ``/errors/bad-request``, when the adapter raised it).
    ``code`` is ``context_overflow_unrecoverable``. ``__cause__`` is the provider's rejection.
    """

    CODE = "context_overflow_unrecoverable"

    def __init__(
        self,
        message: str,
        *,
        cause: BaseException | None = None,
        forced_compaction: bool = False,
        replay_attempted: bool = False,
        persisted_rounds: int = 0,
        summarised_rounds: int = 0,
    ) -> None:
        super().__init__(message, code=self.CODE, cause=cause)
        self.forced_compaction = forced_compaction
        self.replay_attempted = replay_attempted
        self.persisted_rounds = persisted_rounds
        self.summarised_rounds = summarised_rounds

    @property
    def ended_detail_code(self) -> str:
        """The terminal detail the session records when this ends the turn."""
        return self.CODE

    @property
    def problem_extensions(self) -> dict[str, object]:
        """How far recovery got, for the error record and problem details; persisted and summarised rounds do not run
        again.
        """
        return {
            "forced_compaction": self.forced_compaction,
            "replay_attempted": self.replay_attempted,
            "persisted_rounds": self.persisted_rounds,
            "summarised_rounds": self.summarised_rounds,
        }


class SummariserOverflow(ContextOverflowUnrecoverable):
    """The compaction's OWN summariser call was rejected as too large, and its input could not be reduced to fit.

    The summariser is a model call like any other and is sent the head the compaction replaces; a head
    over the model's window makes that call overflow. The compaction first retries once, text only, with
    the input reduced (tool results left out, then a bounded rolling fold, then single units cut); this is
    what is raised when that is not possible or the retry overflows too. It names the summariser so it is
    not read as the turn's own prompt not fitting. A :class:`ContextOverflowUnrecoverable`, so the same
    problem type maps it and a handler that catches that catches this; ``code`` and ``ended_detail`` are
    ``summariser_overflow``.
    """

    CODE = "summariser_overflow"

    @property
    def problem_extensions(self) -> dict[str, object]:
        """``code`` names the overflow (the problem type is shared); recovery fields only when a turn's forced
        compaction ran.
        """
        extensions: dict[str, object] = {"code": self.code}
        if self.forced_compaction:
            extensions.update(super().problem_extensions)
        return extensions


class ModelNotFoundError(ConfigError):
    """Requested model isn't in the adapter's declared models list."""


class UnsupportedContentError(PrimerError):
    """The adapter cannot send this Part type to its provider (e.g. audio to Anthropic chat)."""


class ValidationError(PrimerError):
    """Well-formed but semantically invalid (422); a request that cannot be parsed is :class:`BadRequestError` (400)."""


class DimensionMismatchError(ValidationError):
    """The embedder's dimension differs from the collection's (422), raised BEFORE embedding so no work is wasted."""

    def __init__(
        self,
        message: str,
        *,
        embedder_dim: int,
        collection_dim: int,
        collection_id: str,
        code: str | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=422,
            cause=cause,
        )
        self.embedder_dim = embedder_dim
        self.collection_dim = collection_dim
        self.collection_id = collection_id


class SecretNotUsableError(ValidationError):
    """A credential field names a secret the writer may not use (422 ``/errors/secret-not-usable``); the message never
    holds a value.
    """


class ProviderError(PrimerError):
    """The upstream provider returned an error; adapters map SDK exceptions to a subclass by status."""


class AuthenticationError(ProviderError):
    """Provider rejected credentials (401-style)."""


class RateLimitError(ProviderError):
    """Provider rejected the request for rate-limit reasons (429-style)."""


class BadRequestError(ProviderError):
    """Provider rejected the request as malformed or invalid (400-style)."""


class ToolsetUnreachableError(BadRequestError):
    """An MCP toolset create whose http endpoint is unreachable (400 ``/errors/toolset-unreachable``): the console
    offers "Create anyway".
    """


class ServerError(ProviderError):
    """Provider encountered an internal error (5xx)."""


class ProviderTimeoutError(ProviderError):
    """No stream event within ``Limits.request_timeout_seconds``: the turn fails and frees its concurrency slot."""


class NetworkError(PrimerError):
    """No response at all: connection refused, DNS failure, timeout."""


class WorkspaceUnreachableError(PrimerError):
    """The workspace exists but its files cannot be read now (503). A reader must NOT take this for an empty log
    (:class:`NotFoundError` is "no log yet").
    """

    #: A turn this ends records it on the session row: its error record may not be writable, being in the workspace.
    ended_detail_code = "workspace_unreachable"


class NotFoundError(PrimerError):
    """No such entity: raised by ``Storage.update`` / ``delete``; ``Storage.get`` returns ``None``. An unknown model
    name is :class:`ModelNotFoundError`.
    """


class AgentNotSeededError(NotFoundError):
    """The reserved primer agent is not seeded yet: expected until the setup wizard adds a model profile, so pollers do
    not back off.
    """


class AccessDeniedError(PrimerError):
    """A readable row, but too low a level (403); no level at all is a :class:`NotFoundError`. ``code`` tells it from
    other 403s.
    """

    @property
    def problem_extensions(self) -> dict[str, object]:
        """The machine-readable code, so a client can tell it from the guards' 403s."""
        return {"code": "access_denied"}


class ConflictError(PrimerError):
    """A storage conflict: ``create`` of an existing id, or an optimistic-concurrency mismatch."""


class RowDecodeError(PrimerError):
    """A stored row no longer decodes into its model (500). The message NEVER holds the stored values (credentials);
    pydantic's error is on ``cause``.

    ``patch_if`` does not raise this: there the bad document is the caller's own patch.
    """


class AuthRequiredError(PrimerError):
    """OAuth consent is needed (a rejected credential is :class:`AuthenticationError`).

    Catch it before any ``except PrimerError`` so the URL reaches the user; ``state`` goes back to
    ``McpToolsetProvider.complete_oauth`` with the code.
    """

    def __init__(
        self,
        message: str,
        *,
        auth_url: str,
        state: str,
        code: str | None = None,
        status_code: int | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message, code=code, status_code=status_code, cause=cause)
        self.auth_url = auth_url
        self.state = state


class TransientError(PrimerError):
    """A retryable failure (network blip, 5xx): the worker pool backs off and re-enqueues the session."""


class TokenCounterUnavailable(PrimerError):
    """A token counter cannot count now; never a turn failure, as ``count_prompt_tokens`` turns it into a labelled
    estimate.

    Counters raise this rather than return a heuristic (which would be labelled native). Only ``transient`` failures are
    negative-cached.
    """

    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message, cause=cause)
        self.transient = transient


class LeaseLostError(PrimerError):
    """Internal: the lease was lost, so the worker discards the turn's output. Never reaches REST."""


class TurnConflictError(PrimerError):
    """Internal: another worker advanced the session (turn-number conflict); handled like :class:`LeaseLostError`."""


class ListenConnectionLost(PrimerError, ConnectionError):
    """A LISTEN connection dropped: raised once the received notifications are delivered, so the consumer re-subscribes.

    It is also a ``ConnectionError``, so catch it FIRST by name to tell it from a failed connect.
    """


class SubprocessTimeoutError(PrimerError):
    """A git or init command passed ``subprocess_timeout_seconds``; it got SIGTERM first (so git removes
    ``index.lock``), SIGKILL only if ignored.
    """
