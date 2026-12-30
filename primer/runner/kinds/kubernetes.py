"""Kubernetes workspaces over :class:`KubernetesWorkspaceBackend`: connection, foreign-name rule, policy, make, resolve,
remove and reach.

The cluster is the one the owner named (through ``kubectl port-forward``) or the one the runner runs in, never the
default kubeconfig or ``KUBECONFIG``. Silence is ``KindUnavailable``; an answer is a ``ConfigError`` (cut to 500
characters, env values blanked), and the report never holds a server address.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

import aiohttp

from primer.common.log import REDACTED
from primer.model.except_ import ConfigError, NotFoundError, WorkspaceUnreachableError
from primer.model.runner import CreateResult
from primer.model.workspace import (
    K8sConnectionInCluster,
    K8sConnectionKubeconfig,
    K8sReachabilityInCluster,
    K8sReachabilityPortForward,
    KubernetesTemplateConfig,
    KubernetesWorkspaceConfig,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.runner.policy_kubernetes import check_kubernetes_template
from primer.runner.settings import KubernetesPolicy, RunnerSettings
from primer.workspace.base_backend import close_shielded
from primer.workspace.k8s.backend import KubernetesWorkspaceBackend
from primer.workspace.k8s.naming import k8s_object_name

if TYPE_CHECKING:
    from primer.model.runner import CreateParams
    from primer.runner.workspaces import WorkspaceRecord

log = logging.getLogger(__name__)

_SWITCHED_OFF = "Switched off by the owner of this machine (kubernetes.enabled)"
_NO_KUBECTL = "kubectl is not installed on this machine"
_NOT_INSTALLED = "The Kubernetes library is not installed on this machine (pip install 'primer-ai[runner]')"
_SILENT = "The Kubernetes cluster does not answer"
_BAD_KUBECONFIG = "The kubeconfig cannot be used (kubernetes.kubeconfig, kubernetes.context)"
_NOT_REMOVED = "The workspace could not be removed completely"
_NOT_SET_UP = "Kubernetes is not set up on this machine (kubernetes.namespace)"
_ASK_SECONDS = 5.0
#: A volume is released only after its pod has ended (30 s grace by default); primer waits 120 s for a destroy.
_GONE_SECONDS = 60.0
_POLL_SECONDS = 1.0
#: An id no workspace has: "not found" proves the cluster answers and the account may read the namespace.
_PROBE_ID = "runner-check"
_MAX_ANSWER_CHARS = 500
#: Shorter values are not blanked: replacing them would garble the message and they are no secret.
_MIN_BLANKED = 4


def _backend_config(policy: KubernetesPolicy) -> KubernetesWorkspaceConfig:
    if policy.kubeconfig is None:
        connection, reachability = K8sConnectionInCluster(), K8sReachabilityInCluster()
    else:
        connection = K8sConnectionKubeconfig(path=policy.kubeconfig, context=policy.context)
        reachability = K8sReachabilityPortForward()
    return KubernetesWorkspaceConfig(
        connection=connection,
        namespace=policy.namespace,
        reachability=reachability,
        image_pull_secrets=list(policy.image_pull_secrets),
        default_deny_egress=policy.default_deny_egress,
    )


def _answer_of(exc: BaseException, secrets: Iterable[str]) -> str:
    """The API server's status and message, never headers; env values blanked (an admission rule may echo them)."""
    try:
        message = str(json.loads(exc.body)["message"])
    except (AttributeError, TypeError, ValueError, KeyError):
        message = ""
    for value in sorted(secrets, key=len, reverse=True):
        if len(value) >= _MIN_BLANKED:
            message = message.replace(value, REDACTED)
    said = f"{exc.status} {exc.reason}" + (f": {message}" if message else "")
    return f"The cluster answered {said}"[:_MAX_ANSWER_CHARS]


def _why_unusable(exc: BaseException, namespace: str) -> str:
    """The kind of failure only, so no address, token or command line reaches the report."""
    from kubernetes_asyncio.config.config_exception import ConfigException

    if isinstance(exc, ConfigException):  # a credential plugin that fails during a call
        return _BAD_KUBECONFIG
    status = getattr(exc, "status", None)
    if status == 401:
        return "The cluster did not accept this machine's credentials (kubernetes.kubeconfig)"
    if status == 403:
        return f"The cluster does not let this machine's account work in namespace {namespace} (kubernetes.namespace)"
    if status:
        return f"The cluster answered {status} about namespace {namespace}"
    if status == 0 or isinstance(exc, aiohttp.ClientError | TimeoutError):
        return _SILENT
    return f"The cluster cannot be used ({type(exc).__name__})"


class KubernetesKindDriver:
    """The Kubernetes kind: one backend over one cluster connection, opened once under one lock and kept."""

    def __init__(
        self,
        settings: RunnerSettings,
        *,
        backend_factory: Callable[[KubernetesWorkspaceConfig], KubernetesWorkspaceBackend] = KubernetesWorkspaceBackend,
        ask_seconds: float = _ASK_SECONDS,
        gone_seconds: float = _GONE_SECONDS,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        self._settings = settings
        self._factory = backend_factory
        self._ask_seconds = ask_seconds
        self._gone_seconds = gone_seconds
        self._poll_seconds = poll_seconds
        self._backend: KubernetesWorkspaceBackend | None = None
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        return "KubernetesKindDriver()"

    @property
    def _policy(self) -> KubernetesPolicy:
        return self._settings.kubernetes

    # -- the cluster connection -----------------------------------------------------

    async def open_engine(self) -> None:
        """Open the connection before anything is written, so a machine that cannot reach pods makes nothing."""
        if self._policy.kubeconfig is not None and shutil.which("kubectl") is None:
            raise KindUnavailable(_NO_KUBECTL)
        await self._get_backend()

    async def _get_backend(self) -> KubernetesWorkspaceBackend:
        async with self._lock:
            if self._backend is None:
                if not self._policy.namespace:  # switched off and emptied: an old workspace cannot be reached
                    raise KindUnavailable(_NOT_SET_UP)
                try:
                    import kubernetes_asyncio  # noqa: F401 -- the backend imports it only when it connects
                except ImportError as exc:
                    raise KindUnavailable(_NOT_INSTALLED) from exc
                self._backend = self._factory(_backend_config(self._policy))
            try:
                await self._backend.initialize()
            except Exception as exc:
                self._raise_or_reraise(exc)
                raise
            return self._backend

    async def aclose(self) -> None:
        backend, self._backend = self._backend, None
        if backend is not None:
            await close_shielded(backend, what="runner Kubernetes backend on close")

    def _raise_or_reraise(self, exc: BaseException, *, secrets: Iterable[str] = ()) -> None:
        """No answer -> ``KindUnavailable``, an answer -> ``ConfigError``, else re-raised."""
        from kubernetes_asyncio.client.exceptions import ApiException
        from kubernetes_asyncio.config.config_exception import ConfigException

        if isinstance(exc, ConfigException):
            raise KindUnavailable(_BAD_KUBECONFIG) from exc
        if isinstance(exc, aiohttp.ClientConnectionError | TimeoutError):
            raise KindUnavailable(_SILENT) from exc
        if isinstance(exc, WorkspaceUnreachableError):
            if not isinstance(exc.__cause__, ApiException):     # the pod does not run or answer
                raise ConfigError(str(exc)) from exc
            exc = exc.__cause__
        if isinstance(exc, ApiException):
            if not exc.status:  # a TLS failure: the client's words may name the server
                raise KindUnavailable(_SILENT) from exc
            raise ConfigError(_answer_of(exc, secrets)) from exc
        raise exc

    # -- the kind's operations ------------------------------------------------------

    def check_policy(
        self, params: CreateParams, *, existing: int
    ) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
        return check_kubernetes_template(self._settings, params, existing=existing)

    def check_switch(self) -> None:
        if not self._policy.enabled:
            raise PolicyRefusal("kubernetes.enabled", _SWITCHED_OFF)

    async def place(self) -> str:
        """The API server the client picked (also when no context is set) and the namespace."""
        backend = await self._get_backend()
        return f"{backend.api_server} namespace {self._policy.namespace}"

    async def check_foreign(self, workspace_id: str) -> None:
        """Refuse an object of this name before writing: a create would adopt some and a destroy delete them."""
        backend = await self._get_backend()
        try:
            found = await backend.object_in_cluster(workspace_id)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if found is not None:
            raise PolicyRefusal(
                "workspace_id",
                f"the name {k8s_object_name(workspace_id)} is already taken in namespace {self._policy.namespace} by "
                f"something this runner did not make ({found})",
            )

    async def resolve(self, workspace_id: str, record: WorkspaceRecord) -> object | None:
        """The live workspace of a known id, or None when the StatefulSet is gone (leftovers cleared, never its
        volume).
        """
        backend = await self._get_backend()
        try:
            ws = await backend.get(workspace_id, template=self._record_template(record))
            if ws is None:
                await backend.clear_for_recreate(workspace_id)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        return ws

    async def create(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        backend = await self._get_backend()
        env = dict(params.env)
        # One backend serves every workspace, so the per-call subprocess deadline rides in the env.
        env["PRIMER_SUBPROCESS_TIMEOUT_SECONDS"] = f"{params.subprocess_timeout_seconds:g}"
        try:
            await backend.create(
                checked,
                overrides=WorkspaceTemplateOverrides(env=env, resources=sizes),
                workspace_id=workspace_id,
            )
        except Exception as exc:
            self._raise_or_reraise(exc, secrets=params.env.values())
            raise
        return CreateResult(instance_id=workspace_id, workspace_root=checked.backend.workdir)

    async def confirm_gone(self, workspace_id: str) -> bool:
        """Whether the cluster confirms every object gone, waiting a while (a volume outlasts its pod)."""
        if self._backend is None:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._gone_seconds
        while await self._backend.object_in_cluster(workspace_id) is not None:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self._poll_seconds)
        return True

    async def destroy(self, workspace_id: str) -> None:
        """Remove every object, volume included; returns only once confirmed gone, else raises and keeps the record."""
        backend = await self._get_backend()
        try:
            try:
                await backend.destroy(workspace_id)
            except NotFoundError:
                pass  # counts as gone
            gone = await self.confirm_gone(workspace_id)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if not gone:
            raise ConfigError(_NOT_REMOVED)

    async def runtime(self, workspace_id: str, record: WorkspaceRecord, env: dict[str, str]) -> tuple[str, str]:
        """The runtime URL and token for a known id, on this machine. Neither is ever logged."""
        backend = await self._get_backend()
        try:
            ws = await backend.get(workspace_id, template=self._record_template(record))
            if ws is None:
                raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
            url = await backend.runtime_url(ws)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        token = ws.runtime_meta.token.get_secret_value()
        if not token:
            raise NotFoundError(f"workspace {workspace_id!r} has no runtime token on this machine")
        return url, token

    async def available(self) -> str | None:
        """``None`` when the cluster lets this account read the namespace, else why; bounded (asked every minute)."""
        if not self._policy.enabled:
            return _SWITCHED_OFF
        if self._policy.kubeconfig is not None and shutil.which("kubectl") is None:
            return _NO_KUBECTL
        try:
            async with asyncio.timeout(self._ask_seconds):
                backend = await self._get_backend()
                await backend.object_in_cluster(_PROBE_ID)
        except KindUnavailable as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 -- every failure is a reason, never a raised error
            # A refusal while connecting arrives as a ConfigError: what the cluster said is its cause.
            cause = exc.__cause__ if isinstance(exc, ConfigError) and exc.__cause__ is not None else exc
            log.debug("the cluster check failed: %s", type(cause).__name__)
            return _why_unusable(cause, self._policy.namespace)[:300]
        return None

    # -- helpers ----------------------------------------------------------------------

    def _record_template(self, record: WorkspaceRecord) -> WorkspaceTemplate:
        """The template ``backend.get`` re-attaches with: the folders the workspace was made with. The image is not
        read on re-attach."""
        return WorkspaceTemplate(
            id=f"record-{record.id}",
            provider_id="remote",
            description="",
            state_path=record.state_path,
            tmp_path=record.tmp_path,
            backend=KubernetesTemplateConfig(image="recorded", workdir=record.workdir),
        )


__all__ = ["KubernetesKindDriver"]
