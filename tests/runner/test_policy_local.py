"""The machine's policy on a local workspace template (spec 5.8)."""

from __future__ import annotations

from pathlib import Path

import pytest

from primer.model.runner import CreateParams
from primer.model.workspace import (
    ContainerTemplateConfig,
    LocalTemplateConfig,
    ResourceLimits,
    WorkspaceTemplate,
)
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable, PolicyRefusal
from primer.runner.policy_local import FIELD_RULES, check_local_template
from primer.runner.settings import LocalPolicy, RunnerSettings


def _settings(tmp_path: Path, **local: bool) -> RunnerSettings:
    return RunnerSettings(primer_url="https://primer.example.com", root=tmp_path, local=LocalPolicy(**local))


def _params(backend: object | None = None, **template: object) -> CreateParams:
    return CreateParams(
        workspace_id="ws-1",
        template=WorkspaceTemplate(
            id="t-1", provider_id="remote-1", description="test",
            backend=backend or LocalTemplateConfig(), **template,
        ),
    )


def _check(tmp_path: Path, params: CreateParams | None = None, *, existing: int = 0, sandboxed: bool = True, **local):
    return check_local_template(
        _settings(tmp_path, **local), params or _params(), root=tmp_path, existing=existing, sandboxed=sandboxed
    )


def test_every_field_of_a_local_template_has_a_rule() -> None:
    assert set(FIELD_RULES) == set(LocalTemplateConfig.model_fields)


def test_the_checked_copy_says_where_the_workspace_goes(tmp_path: Path) -> None:
    params = _params()

    checked, sizes = _check(tmp_path, params)

    assert checked.backend.workdir == str(tmp_path / "ws-1")
    assert checked.backend.privileged is False
    assert sizes.cpu_cores is None and sizes.memory_bytes is None
    assert not hasattr(params.template.backend, "workdir")


@pytest.mark.parametrize(
    ("local", "params", "kwargs", "setting"),
    [
        ({"enabled": False}, None, {}, "local.enabled"),
        ({}, None, {"existing": 20}, "max_workspaces"),
        ({}, _params(LocalTemplateConfig(privileged=True)), {}, "local.allow_privileged"),
        ({}, None, {"sandboxed": False}, "local.allow_privileged"),
        ({"allow_privileged": True}, None, {"sandboxed": False}, "local.allow_privileged"),
    ],
)
def test_a_refusal_names_the_setting(tmp_path: Path, local: dict, params, kwargs: dict, setting: str) -> None:
    with pytest.raises(PolicyRefusal) as refused:
        _check(tmp_path, params, **kwargs, **local)

    assert refused.value.setting == setting
    assert f"({setting})" in str(refused.value)


def test_a_privileged_template_needs_the_owners_yes_and_no_sandbox(tmp_path: Path) -> None:
    params = _params(LocalTemplateConfig(privileged=True))

    checked, _ = _check(tmp_path, params, sandboxed=False, allow_privileged=True)

    assert checked.backend.privileged is True


@pytest.mark.parametrize("size", [{"cpu_cores": 1}, {"memory_bytes": 1024**3}])
def test_a_size_is_refused(tmp_path: Path, size: dict) -> None:
    for params in (_params(resources=ResourceLimits(**size)), _params()):
        if params.template.resources.cpu_cores is None and params.template.resources.memory_bytes is None:
            params = params.model_copy(update={"resources": ResourceLimits(**size)})
        with pytest.raises(PolicyRefusal, match="local workspace"):
            _check(tmp_path, params)


@pytest.mark.parametrize("name", ["state_path", "tmp_path"])
@pytest.mark.parametrize("value", [".", "./", 'a"b', "a\\b"])
def test_a_path_the_sandbox_cannot_keep_is_refused(tmp_path: Path, name: str, value: str) -> None:
    """Absolute and ``..`` paths never get this far: the template model refuses them."""
    with pytest.raises(PolicyRefusal, match=name):
        _check(tmp_path, _params(**{name: value}))


def test_a_template_of_another_kind_is_not_served(tmp_path: Path) -> None:
    with pytest.raises(KindUnavailable, match=NOT_SUPPORTED):
        _check(tmp_path, _params(ContainerTemplateConfig()))
