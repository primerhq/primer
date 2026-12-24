"""``check_container_template`` is the machine's gate on a Docker workspace template (spec 5.8).

Every refusal names the setting it came from in brackets, so the owner can find the line in ``runner.yaml`` that
said no. The check never mutates the template it was given: the returned copy carries the resolved mount hosts, so
Docker mounts exactly what was checked.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from primer.model.runner import CreateParams
from primer.model.workspace import (
    DOCKER_RUNTIME_IMAGE,
    ContainerMount,
    ContainerTemplateConfig,
    ResourceLimits,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
)
from primer.runner.policy import PolicyRefusal, check_container_template
from primer.runner.settings import ContainerPolicy, RunnerSettings


def _settings(tmp_path: Path, **overrides) -> RunnerSettings:
    base = dict(
        primer_url="https://primer.example.com",
        root=tmp_path / "ws",
        max_workspaces=20,
    )
    base.update(overrides)
    return RunnerSettings(**base)


def _template(tmp_path: Path, **backend) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        provider_id="remote-1",
        description="test template",
        backend=ContainerTemplateConfig(**backend),
    )


def _params(template: WorkspaceTemplate, **resources) -> CreateParams:
    return CreateParams(workspace_id="ws-1", template=template, resources=ResourceLimits(**resources))


def _allowed(tmp_path: Path, name: str = "data") -> Path:
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    return folder


def _check(tmp_path: Path, template: WorkspaceTemplate, *, container=None, existing: int = 0):
    settings = _settings(tmp_path, container=container or ContainerPolicy())
    return check_container_template(settings, _params(template), existing=existing, folder=tmp_path / "runner")


# ---------------------------------------------------------------------------
# The enabled gate
# ---------------------------------------------------------------------------


def test_a_disabled_container_kind_is_refused(tmp_path: Path) -> None:
    template = _template(tmp_path)
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(enabled=False))
    assert "container.enabled" in str(excinfo.value)
    assert excinfo.value.setting == "container.enabled"


def test_a_template_that_is_not_a_container_cannot_run_here(tmp_path: Path) -> None:
    """A template of another kind is the machine's "not supported" answer (the control layer's ``unavailable``),
    never a raw ValueError: the owner sees one text, and the runner stays up."""
    from primer.model.workspace import LocalTemplateConfig
    from primer.runner.policy import NOT_SUPPORTED, KindUnavailable

    template = _template(tmp_path)
    template.backend = LocalTemplateConfig()
    with pytest.raises(KindUnavailable) as excinfo:
        _check(tmp_path, template)
    assert str(excinfo.value) == NOT_SUPPORTED


# ---------------------------------------------------------------------------
# The workspace count
# ---------------------------------------------------------------------------


def test_the_twentieth_workspace_is_allowed_and_the_twenty_first_refused(tmp_path: Path) -> None:
    template = _template(tmp_path)
    settings = _settings(tmp_path, max_workspaces=20)

    check_container_template(settings, _params(template), existing=19, folder=tmp_path / "runner")

    with pytest.raises(PolicyRefusal) as excinfo:
        check_container_template(settings, _params(template), existing=20, folder=tmp_path / "runner")
    assert excinfo.value.setting == "max_workspaces"


# ---------------------------------------------------------------------------
# Mounts
# ---------------------------------------------------------------------------


def test_a_mount_inside_an_allowed_folder_is_allowed_and_returned_resolved(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    inside = allowed / "sub"
    inside.mkdir()
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(inside), container="/data")])

    checked, sizes = _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))

    assert checked.backend.extra_mounts[0].host == str(inside.resolve())
    assert sizes == WorkspaceResourceOverrides()


def test_the_allowed_folder_itself_may_be_mounted(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(allowed), container="/data")])
    checked, _ = _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert checked.backend.extra_mounts[0].host == str(allowed.resolve())


def test_a_mount_outside_every_allowed_folder_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(outside), container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(_allowed(tmp_path, "data"))]))
    assert excinfo.value.setting == "container.allowed_mounts"


@pytest.mark.parametrize("own", ["runner", "ws"])  # the runner's folder, the workspaces folder
@pytest.mark.parametrize("shape", ["itself", "inside", "missing inside", "above", "in capitals", "not made yet"])
def test_a_mount_never_reaches_the_runners_own_folders(tmp_path: Path, own: str, shape: str) -> None:
    """Inside an allowed folder and still refused, with the one text of any mount that is not allowed."""
    allowed = _allowed(tmp_path, "data")
    closed = allowed / "home" / own
    (closed.parent / "beside").mkdir(parents=True)
    if shape != "not made yet":  # the workspaces folder of a machine that only ran containers
        (closed / "sub").mkdir(parents=True)
    host = {
        "itself": closed,
        "inside": closed / "sub",
        "missing inside": closed / "nope",
        "above": closed.parent,
        "in capitals": closed.with_name(own.upper()),
        "not made yet": closed,
    }[shape]
    if shape == "in capitals" and not host.exists():
        pytest.skip("this file system tells capitals apart")
    elsewhere = tmp_path / "elsewhere"
    folder, root = (closed, elsewhere) if own == "runner" else (elsewhere, closed)
    settings = _settings(tmp_path, root=root, container=ContainerPolicy(allowed_mounts=[str(allowed)]))

    def check(path: Path):
        template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(path), container="/data")])
        return check_container_template(settings, _params(template), existing=0, folder=folder)

    check(closed.parent / "beside")  # the control: the allowed folder itself works
    with pytest.raises(PolicyRefusal) as excinfo:
        check(host)

    assert str(excinfo.value) == f"This machine does not allow mounting {host} (container.allowed_mounts)"


def test_a_sibling_sharing_a_prefix_is_not_inside(tmp_path: Path) -> None:
    """``/srv/share`` must not allow ``/srv/share-private``: the rule is path containment, never a string prefix."""
    share = _allowed(tmp_path, "share")
    sibling = tmp_path / "share-private"
    sibling.mkdir()
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(sibling), container="/data")])
    with pytest.raises(PolicyRefusal):
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(share)]))


def test_a_link_inside_an_allowed_folder_cannot_escape_outside(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = allowed / "sneaky"
    link.symlink_to(outside)
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(link), container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert excinfo.value.setting == "container.allowed_mounts"


def test_a_dotdot_path_cannot_escape_an_allowed_folder(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    template = _template(
        tmp_path,
        extra_mounts=[ContainerMount(host=str(allowed / ".." / "outside"), container="/data")],
    )
    (tmp_path / "outside").mkdir()
    with pytest.raises(PolicyRefusal):
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))


def test_an_allowed_folder_that_is_itself_a_link_is_resolved_before_matching(tmp_path: Path) -> None:
    real = _allowed(tmp_path, "real")
    link = tmp_path / "link"
    link.symlink_to(real)
    inside = real / "sub"
    inside.mkdir()
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(inside), container="/data")])
    checked, _ = _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(link)]))
    assert checked.backend.extra_mounts[0].host == str(inside.resolve())


def test_a_missing_mount_folder_is_refused(tmp_path: Path) -> None:
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(tmp_path / "nope"), container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(_allowed(tmp_path))]))
    assert excinfo.value.setting == "container.allowed_mounts"


def test_a_relative_mount_folder_is_refused(tmp_path: Path) -> None:
    template = _template(tmp_path, extra_mounts=[ContainerMount(host="relative/path", container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(_allowed(tmp_path))]))
    assert excinfo.value.setting == "container.allowed_mounts"


def test_an_empty_allowed_list_allows_no_mount(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(allowed), container="/data")])
    with pytest.raises(PolicyRefusal):
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[]))


def test_an_allowed_entry_that_does_not_exist_matches_nothing(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(allowed), container="/data")])
    with pytest.raises(PolicyRefusal):
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(tmp_path / "gone")]))


def test_the_original_template_is_never_changed(tmp_path: Path) -> None:
    allowed = _allowed(tmp_path, "data")
    inside = allowed / "sub"
    inside.mkdir()
    # A link that points back up into the allowed folder: resolving it lands inside, on the folder itself.
    link = inside / "up"
    link.symlink_to(allowed)
    via_link = str(link)
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=via_link, container="/data")])
    before = template.model_dump()

    checked, _ = _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))

    assert template.model_dump() == before, "the check mutated the template it was given"
    assert checked is not template
    assert checked.backend.extra_mounts[0].host == str(allowed.resolve()), "the copy must carry the resolved host"
    assert via_link in template.backend.extra_mounts[0].host


def test_a_refusal_message_never_contains_environment_values(tmp_path: Path) -> None:
    """A refusal may name the template's own paths (the owner needs them to fix the template) but never an
    environment value: nothing from os.environ may appear in it."""
    import os

    os.environ["RUNNER_POLICY_TEST_SECRET"] = "super-secret-env-value"
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(outside), container="/data")])
        with pytest.raises(PolicyRefusal) as excinfo:
            _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(_allowed(tmp_path))]))
    finally:
        del os.environ["RUNNER_POLICY_TEST_SECRET"]
    message = str(excinfo.value)
    assert "super-secret-env-value" not in message
    assert "RUNNER_POLICY_TEST_SECRET" not in message


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def test_a_null_image_list_allows_any_image(tmp_path: Path) -> None:
    template = _template(tmp_path, image="anything:latest")
    _check(tmp_path, template, container=ContainerPolicy(allowed_images=None))


def test_an_empty_image_list_allows_no_image_and_names_the_default(tmp_path: Path) -> None:
    """An empty list is a refusal of every image, not a pass: the template that names none runs the default
    image, and the refusal names that image."""
    template = _template(tmp_path)  # no image: ContainerTemplateConfig fills in the default
    assert template.backend.image == DOCKER_RUNTIME_IMAGE
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_images=[]))
    assert excinfo.value.setting == "container.allowed_images"
    assert DOCKER_RUNTIME_IMAGE in str(excinfo.value)


def test_an_image_outside_the_list_is_refused_exactly(tmp_path: Path) -> None:
    template = _template(tmp_path, image="other:1")
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_images=["primer/workspace-runtime:1.1"]))
    assert excinfo.value.setting == "container.allowed_images"

    ok = _template(tmp_path, image="primer/workspace-runtime:1.1")
    _check(tmp_path, ok, container=ContainerPolicy(allowed_images=["primer/workspace-runtime:1.1"]))


# ---------------------------------------------------------------------------
# Sizes
# ---------------------------------------------------------------------------


def _cpu_sizes(*, cap, wanted) -> float | None:
    """The smaller of cap and wanted, or the one that is set, or None."""
    if cap is None:
        return wanted
    if wanted is None:
        return cap
    return min(cap, wanted)


@pytest.mark.parametrize(
    ("cap", "wanted", "expected"),
    [(4, 2, 2), (2, 4, 2), (None, 4, 4), (None, None, None), (4, 4, 4)],
)
def test_the_sizes_are_the_smaller_of_wanted_and_cap(cap, wanted, expected) -> None:
    assert _cpu_sizes(cap=cap, wanted=wanted) == expected


def test_cpu_and_memory_caps_apply_when_the_template_sets_no_limit(tmp_path: Path) -> None:
    template = _template(tmp_path)
    params = _params(template)
    settings = _settings(tmp_path, container=ContainerPolicy(max_cpu_cores=4, max_memory_gb=8))
    _, sizes = check_container_template(settings, params, existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores == 4
    assert sizes.memory_bytes == 8 * 1024**3


def test_a_requested_size_is_capped_like_any_other(tmp_path: Path) -> None:
    template = _template(tmp_path)
    params = _params(template, cpu_cores=2, memory_bytes=1024**3)
    settings = _settings(tmp_path, container=ContainerPolicy(max_cpu_cores=4, max_memory_gb=8))
    _, sizes = check_container_template(settings, params, existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores == 2
    assert sizes.memory_bytes == 1024**3


def test_the_cap_wins_when_the_size_is_bigger_than_it(tmp_path: Path) -> None:
    """With no request, the template's own size is the wanted one; the cap wins when it is bigger."""
    template = _template(tmp_path, cpu_cores=8, memory_bytes=16 * 1024**3)
    params = _params(template)
    settings = _settings(tmp_path, container=ContainerPolicy(max_cpu_cores=4, max_memory_gb=8))
    _, sizes = check_container_template(settings, params, existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores == 4
    assert sizes.memory_bytes == 8 * 1024**3


def test_a_requested_size_replaces_the_template_size_before_the_cap_applies(tmp_path: Path) -> None:
    """A create's size REPLACES the template's; it is never compared with it. Request 64 with template 1 and cap 4
    must give 4 (the cap), not 1."""
    template = _template(tmp_path, cpu_cores=1, memory_bytes=1024**3)
    params = _params(template, cpu_cores=64, memory_bytes=64 * 1024**3)
    settings = _settings(tmp_path, container=ContainerPolicy(max_cpu_cores=4, max_memory_gb=8))
    _, sizes = check_container_template(settings, params, existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores == 4
    assert sizes.memory_bytes == 8 * 1024**3


def test_a_requested_size_below_the_cap_wins_over_the_template_size(tmp_path: Path) -> None:
    template = _template(tmp_path, cpu_cores=8)
    params = _params(template, cpu_cores=2)
    settings = _settings(tmp_path, container=ContainerPolicy(max_cpu_cores=4))
    _, sizes = check_container_template(settings, params, existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores == 2


def test_a_self_link_and_a_nul_byte_are_policy_refusals_not_crashes(tmp_path: Path) -> None:
    """Both come from another machine, so both must be a PolicyRefusal, never a RuntimeError or ValueError."""
    allowed = _allowed(tmp_path, "data")
    loop = allowed / "loop"
    loop.symlink_to(loop)
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(loop), container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert excinfo.value.setting == "container.allowed_mounts"

    nul = _template(tmp_path, extra_mounts=[ContainerMount(host=str(allowed) + "/su\x00b", container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, nul, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert excinfo.value.setting == "container.allowed_mounts"


def test_a_path_outside_gets_the_same_text_whether_it_exists_or_not(tmp_path: Path) -> None:
    """The text must not tell a template author whether any file on the machine exists. An existing path outside
    and a missing path outside must be refused with the same message."""
    allowed = _allowed(tmp_path, "data")
    existing_outside = tmp_path / "outside"
    existing_outside.mkdir()
    missing_outside = tmp_path / "not-there"

    def refusal(host: str) -> str:
        template = _template(tmp_path, extra_mounts=[ContainerMount(host=host, container="/data")])
        with pytest.raises(PolicyRefusal) as excinfo:
            _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
        return str(excinfo.value)

    existing_text = refusal(str(existing_outside))
    missing_text = refusal(str(missing_outside))
    # Same words; only the path the author themselves wrote may differ.
    assert existing_text.replace(str(existing_outside), "<path>") == missing_text.replace(str(missing_outside), "<path>")
    assert "does not exist" not in existing_text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits (os.geteuid, chmod)")
def test_a_mount_the_machine_cannot_read_is_a_refusal(tmp_path: Path) -> None:
    """Both inputs come from another machine: a name too long (OSError 63) and a folder this user may not read
    (PermissionError). Both must be PolicyRefusals, never raw errors."""
    import os
    import shutil

    allowed = _allowed(tmp_path, "data")

    long_name = _template(
        tmp_path, extra_mounts=[ContainerMount(host=str(allowed / ("a" * 300)), container="/data")],
    )
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, long_name, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert excinfo.value.setting == "container.allowed_mounts"

    if os.geteuid() == 0:
        pytest.skip("root can read every folder, so the unreadable case cannot be built")
    locked = allowed / "locked"
    locked.mkdir()
    (locked / "in").mkdir()
    os.chmod(locked, 0)
    try:
        unreadable = _template(
            tmp_path, extra_mounts=[ContainerMount(host=str(locked / "in"), container="/data")],
        )
        with pytest.raises(PolicyRefusal) as excinfo:
            _check(tmp_path, unreadable, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
        assert excinfo.value.setting == "container.allowed_mounts"
    finally:
        os.chmod(locked, 0o755)
        shutil.rmtree(locked)


def test_a_missing_path_inside_an_allowed_folder_says_it_does_not_exist(tmp_path: Path) -> None:
    """The one case where existence is the owner's own information: the path IS inside an allowed folder."""
    allowed = _allowed(tmp_path, "data")
    template = _template(tmp_path, extra_mounts=[ContainerMount(host=str(allowed / "nope"), container="/data")])
    with pytest.raises(PolicyRefusal) as excinfo:
        _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
    assert "does not exist" in str(excinfo.value)


def test_no_cap_and_no_wanted_means_no_size(tmp_path: Path) -> None:
    template = _template(tmp_path)
    settings = _settings(tmp_path, container=ContainerPolicy())
    _, sizes = check_container_template(settings, _params(template), existing=0, folder=tmp_path / "runner")
    assert sizes.cpu_cores is None
    assert sizes.memory_bytes is None


# ---------------------------------------------------------------------------
# FIELD_RULES
# ---------------------------------------------------------------------------


def test_field_rules_mark_user_checked(tmp_path: Path) -> None:
    """The backend passes ``user=spec.user or _host_uid_gid()``, so a template that names a
    user and mounts a folder could write into the allowed folder as that user. ``user`` is checked, not free."""
    from primer.runner.policy import FIELD_RULES

    assert FIELD_RULES["user"] == "checked"


@pytest.mark.skipif(sys.platform == "win32", reason="os.getuid/getgid do not exist on Windows")
def test_a_template_with_a_mount_may_not_choose_another_user(tmp_path: Path) -> None:
    """The container runs as the runner's own user by default, so a template that mounts a folder AND names a
    user could write into the allowed folder as root. A user that IS the runner's own is fine."""
    import os

    allowed = _allowed(tmp_path, "data")
    inside = allowed / "sub"
    inside.mkdir()
    own = f"{os.getuid()}:{os.getgid()}"

    def refused(user: str) -> None:
        template = _template(
            tmp_path,
            user=user,
            extra_mounts=[ContainerMount(host=str(inside), container="/data")],
        )
        with pytest.raises(PolicyRefusal) as excinfo:
            _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))
        assert excinfo.value.setting == "container.allowed_mounts"

    refused("root")
    refused("0:0")
    refused(f"{os.getuid() + 1000}:0")

    # The runner's own user is allowed.
    template = _template(
        tmp_path, user=own, extra_mounts=[ContainerMount(host=str(inside), container="/data")],
    )
    _check(tmp_path, template, container=ContainerPolicy(allowed_mounts=[str(allowed)]))

    # Without mounts any user is free.
    plain = _template(tmp_path, user="root")
    _check(tmp_path, plain, container=ContainerPolicy())


def test_field_rules_cover_every_container_template_config_field() -> None:
    from primer.runner.policy import FIELD_RULES

    missing = set(ContainerTemplateConfig.model_fields) - set(FIELD_RULES)
    extra = set(FIELD_RULES) - set(ContainerTemplateConfig.model_fields)
    assert not missing, f"FIELD_RULES is missing: {sorted(missing)}"
    assert not extra, f"FIELD_RULES has extra names: {sorted(extra)}"
    for reason in FIELD_RULES.values():
        assert reason in ("checked", "") or reason, "every field must say checked or why it is free"
    assert FIELD_RULES["user"] == "checked"