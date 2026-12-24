"""``load_settings`` reads the machine's own ``runner.yaml`` and refuses everything it cannot honour.

The file is the machine owner's contract (spec 5.8): primer can see its effects but cannot change it, so a bad file
must fail at start with one plain ValueError that names the file and the key, never a pydantic dump.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from primer.runner import policy
from primer.runner.settings import (
    ContainerPolicy,
    KubernetesPolicy,
    LocalPolicy,
    RunnerSettings,
    load_settings,
)
from primer.workspace.local import confine

#: The start of an absolute path on this system: "/", or a drive such as "C:/" on Windows.
_TOP = Path(Path.cwd().anchor).as_posix()

EXAMPLE = """\
primer_url: https://primer.example.com
root: ~/.primer-runner/workspaces
max_workspaces: 20
local: {enabled: true, allow_privileged: false}
container: {enabled: true, allowed_mounts: [], allowed_images: null, max_cpu_cores: 4, max_memory_gb: 8}
kubernetes: {enabled: false}
"""


def _write(folder: Path, text: str, name: str = "runner.yaml") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    return path


def test_the_example_of_spec_5_8_loads_with_those_values(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE)
    settings = load_settings(tmp_path)

    assert settings.primer_url == "https://primer.example.com"
    assert settings.root == Path.home() / ".primer-runner" / "workspaces"
    assert settings.max_workspaces == 20
    assert settings.ca_file is None
    assert settings.local == LocalPolicy(enabled=True, allow_privileged=False)
    assert settings.container == ContainerPolicy(
        enabled=True, allowed_mounts=[], allowed_images=None, max_cpu_cores=4, max_memory_gb=8,
    )
    assert settings.kubernetes == KubernetesPolicy(enabled=False)


def test_kubernetes_defaults_off_and_the_policies_default_locally(tmp_path: Path) -> None:
    _write(tmp_path, f"primer_url: https://primer.example.com\nroot: {_TOP}srv/ws\n")
    settings = load_settings(tmp_path)
    assert settings.kubernetes.enabled is False
    assert settings.local.enabled is True
    assert settings.container.enabled is True
    assert settings.max_workspaces == 20


def test_a_missing_file_raises_one_value_error_naming_the_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path / "nowhere")
    message = str(excinfo.value)
    assert "runner.yaml" in message
    assert "not found" in message.lower() or "missing" in message.lower()


def test_bad_yaml_raises_one_value_error_naming_the_file(tmp_path: Path) -> None:
    _write(tmp_path, "primer_url: [unclosed\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "runner.yaml" in str(excinfo.value)


def test_a_file_that_is_not_a_mapping_raises_naming_the_file(tmp_path: Path) -> None:
    _write(tmp_path, "- a\n- b\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "runner.yaml" in str(excinfo.value)
    assert "mapping" in str(excinfo.value)


def test_an_unknown_key_raises_naming_the_file_and_the_key(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE + "colour: blue\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "runner.yaml" in message
    assert "colour" in message


def test_an_unknown_key_in_a_policy_raises_naming_the_file_and_the_key(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE.replace("enabled: false}", "enabled: false, sneaky: 1}"))
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "runner.yaml" in message
    assert "sneaky" in message


def test_a_bad_value_raises_naming_the_file_and_the_key(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE.replace("max_workspaces: 20", "max_workspaces: 0"))
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "runner.yaml" in message
    assert "max_workspaces" in message


def test_a_max_cpu_cores_of_zero_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE.replace("max_cpu_cores: 4", "max_cpu_cores: 0"))
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "max_cpu_cores" in str(excinfo.value)


def test_the_error_text_is_plain_words_and_not_a_pydantic_dump(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE + "colour: blue\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "pydantic" not in message.lower()
    assert "ValidationError" not in message
    assert "input_value" not in message


def test_tilde_expands_in_root_ca_file_and_allowed_mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))  # the home on Windows
    _write(
        tmp_path,
        "primer_url: http://localhost:9000\n"
        "root: ~/ws\n"
        "ca_file: ~/ca.pem\n"
        f"container: {{enabled: true, allowed_mounts: ['~/data', '{_TOP}etc']}}\n",
    )
    settings = load_settings(tmp_path)
    assert settings.root == fake_home / "ws"
    assert settings.ca_file == fake_home / "ca.pem"
    assert settings.container.allowed_mounts == [str(fake_home / "data"), str(Path(_TOP, "etc"))]


def test_primer_url_must_be_https_or_loopback_http(tmp_path: Path) -> None:
    _write(tmp_path, f"primer_url: http://primer.example.com\nroot: {_TOP}srv/ws\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "primer_url" in str(excinfo.value)

    _write(tmp_path, f"primer_url: ftp://primer.example.com\nroot: {_TOP}srv/ws\n")
    with pytest.raises(ValueError):
        load_settings(tmp_path)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.9.9.9", "[::1]"])
def test_loopback_http_is_accepted(tmp_path: Path, host: str) -> None:
    _write(tmp_path, f"primer_url: http://{host}:9000\nroot: {_TOP}srv/ws\n")
    settings = load_settings(tmp_path)
    assert settings.primer_url.startswith("http://")


@pytest.mark.parametrize("key", ["root", "ca_file"])
def test_a_relative_root_or_ca_file_is_refused(tmp_path: Path, key: str) -> None:
    """"." and relatives mean the folder the program was started in, which is "/" for many services: a relative
    root would allow the whole disk, so the value must be absolute after "~" is expanded."""
    base = f"primer_url: https://x.example.com\nroot: {_TOP}srv/ws\n"
    if key == "root":
        _write(tmp_path, base.replace(f"root: {_TOP}srv/ws", "root: ."))
    else:
        _write(tmp_path, base + f"{key}: relative.pem\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert key in message
    assert "absolute" in message


def test_a_relative_allowed_mount_is_refused(tmp_path: Path) -> None:
    _write(
        tmp_path,
        f"primer_url: https://x.example.com\nroot: {_TOP}srv/ws\n"
        "container: {enabled: true, allowed_mounts: ['relative/dir']}\n",
    )
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "allowed_mounts" in message
    assert "absolute" in message


@pytest.mark.parametrize("value", [".inf", ".nan", "-.inf", "1e400"])
def test_an_infinite_or_nan_size_cap_is_refused(tmp_path: Path, value: str) -> None:
    """inf would pass gt=0 and then break the size calculation; .nan would pass every comparison."""
    _write(
        tmp_path,
        f"primer_url: https://x.example.com\nroot: {_TOP}srv/ws\n"
        f"container: {{enabled: true, max_cpu_cores: {value}}}\n",
    )
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "max_cpu_cores" in str(excinfo.value)

    _write(
        tmp_path,
        f"primer_url: https://x.example.com\nroot: {_TOP}srv/ws\n"
        f"container: {{enabled: true, max_memory_gb: {value}}}\n",
    )
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "max_memory_gb" in str(excinfo.value)


def test_a_url_without_a_host_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, f"primer_url: https://\nroot: {_TOP}srv/ws\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "primer_url" in str(excinfo.value)


def test_an_unknown_key_reads_is_not_a_known_setting(tmp_path: Path) -> None:
    _write(tmp_path, EXAMPLE + "colour: blue\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "colour" in message
    assert "is not a known setting" in message
    assert "Extra inputs" not in message


def test_the_settings_model_refuses_unknown_keys() -> None:
    with pytest.raises(Exception):
        RunnerSettings(
            primer_url="https://x.example.com", root=Path("/srv"), colour="blue",  # type: ignore[call-arg]
        )


#: A fresh interpreter's run: asyncio is loaded already (it needs fcntl on Unix), and so is what primer depends on,
#: by importing the modules once as they are. Then primer is forgotten, what Windows lacks is taken away, and the
#: machine program's modules are imported again.
_IMPORTS_AS_ON_WINDOWS = """
import asyncio, importlib, os, signal, sys

MODULES = [f"primer.runner.{name}" for name in ("settings", "policy", "workspaces", "kinds.local", "cli", "control")]
for name in MODULES:
    importlib.import_module(name)
for name in [name for name in sys.modules if name.split(".")[0] in ("primer", "primer_runtime")]:
    del sys.modules[name]
for name in ("fcntl", "pty", "termios", "tty", "resource", "pwd", "grp"):
    sys.modules[name] = None
for module, names in (
    (os, "O_NOFOLLOW O_DIRECTORY O_NOCTTY getuid geteuid getgid setsid killpg getpgid"),
    (signal, "SIGKILL SIGHUP SIGALRM"),
):
    for name in names.split():
        if hasattr(module, name):
            delattr(module, name)
for name in MODULES:
    importlib.import_module(name)
assert "primer.api.app" not in sys.modules, "the machine program loads the server"
print("ok")
"""


def test_a_fresh_interpreter_imports_the_package_without_unix_only_modules() -> None:
    """The machine program runs where Unix-only modules and names do not exist (Windows), so importing it must not
    need them. It must not load the server either."""
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", _IMPORTS_AS_ON_WINDOWS], capture_output=True, text=True, cwd=str(repo_root),
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout

_K8S_BASE = f"primer_url: https://x.example.com\nroot: {_TOP}srv/ws\n"


def test_a_kubernetes_section_loads_with_its_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))  # the home on Windows
    _write(
        tmp_path,
        _K8S_BASE
        + "kubernetes: {enabled: true, kubeconfig: ~/kc, context: kind-x, namespace: ws, image_pull_secrets: [reg],"
        " default_deny_egress: true, allowed_images: [a:1], max_cpu_cores: 2, max_memory_gb: 4,"
        " max_disk_gb: 20, allow_cluster_options: true}\n",
    )
    assert load_settings(tmp_path).kubernetes == KubernetesPolicy(
        enabled=True, kubeconfig=str(fake_home / "kc"), context="kind-x", namespace="ws", image_pull_secrets=["reg"],
        default_deny_egress=True, allowed_images=["a:1"], max_cpu_cores=2, max_memory_gb=4,
        max_disk_gb=20, allow_cluster_options=True,
    )


@pytest.mark.parametrize("value", ["0", "-1", "'abc'", "true", "1e400"], ids=["zero", "negative", "text", "bool", "inf"])
def test_a_max_disk_gb_that_is_not_a_positive_number_is_refused(tmp_path: Path, value: str) -> None:
    _write(tmp_path, _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, max_disk_gb: {value}}}\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes" in str(excinfo.value)


@pytest.mark.parametrize("value", ["0", "-1", "'abc'", "true", "1e400"], ids=["zero", "negative", "text", "bool", "inf"])
def test_a_max_disk_gb_that_is_not_a_positive_number_is_refused(tmp_path: Path, value: str) -> None:
    _write(tmp_path, _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, max_disk_gb: {value}}}\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes" in str(excinfo.value)


@pytest.mark.parametrize("value", ["kc", "./kc", "''", "5"], ids=["name", "dot", "empty", "number"])
def test_a_kubeconfig_that_is_not_an_absolute_path_is_refused(tmp_path: Path, value: str) -> None:
    _write(tmp_path, _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {value}}}\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes.kubeconfig" in str(excinfo.value)


def test_without_a_kubeconfig_the_default_one_is_never_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside a cluster the owner must name the file: ``KUBECONFIG`` and ``~/.kube/config`` are not a fall back."""
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "ambient"))
    _write(tmp_path, _K8S_BASE + "kubernetes: {enabled: true, namespace: ws}\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes.kubeconfig" in str(excinfo.value)

    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")  # inside a cluster: the pod's own account
    assert load_settings(tmp_path).kubernetes.kubeconfig is None


@pytest.mark.parametrize("namespace", ["", "namespace: '', "], ids=["missing", "empty"])
def test_an_enabled_kind_needs_a_namespace(tmp_path: Path, namespace: str) -> None:
    _write(tmp_path, _K8S_BASE + f"kubernetes: {{enabled: true, {namespace}kubeconfig: {_TOP}k}}\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes.namespace" in str(excinfo.value)


def test_a_switched_off_kind_needs_neither(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    _write(tmp_path, _K8S_BASE + "kubernetes: {enabled: false}\n")
    assert load_settings(tmp_path).kubernetes == KubernetesPolicy()


def test_a_kubernetes_section_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, _K8S_BASE + "kubernetes: true\n")
    with pytest.raises(ValueError) as excinfo:
        load_settings(tmp_path)
    assert "kubernetes must be a mapping" in str(excinfo.value)


@pytest.mark.parametrize("root", ["{folder}", "{above}", "{link}", "{above}/../{above_name}/runner"])
def test_a_root_that_is_the_runners_folder_or_holds_it_is_refused(tmp_path: Path, root: str) -> None:
    above = tmp_path / "home"
    folder = above / "runner"
    folder.mkdir(parents=True)
    (tmp_path / "link").symlink_to(folder)
    root = root.format(folder=folder, above=above, above_name=above.name, link=tmp_path / "link")
    _write(folder, f"primer_url: https://primer.example.com\nroot: {root}\n")

    with pytest.raises(ValueError, match=r"^runner\.yaml: root must not be the runner's own folder"):
        load_settings(folder)


def test_a_root_spelled_in_another_case_is_the_same_folder(tmp_path: Path) -> None:
    folder = tmp_path / "runner"
    folder.mkdir()
    other = tmp_path / "RUNNER"
    if not other.exists():
        pytest.skip("this file system tells the two spellings apart")
    _write(folder, f"primer_url: https://primer.example.com\nroot: {other}\n")

    with pytest.raises(ValueError, match=r"^runner\.yaml: root must not be"):
        load_settings(folder)


@pytest.mark.parametrize("root", ["{folder}/workspaces", "{above}/workspaces", "{above}/runner-workspaces"])
def test_a_root_inside_the_runners_folder_or_beside_it_is_taken(tmp_path: Path, root: str) -> None:
    folder = tmp_path / "home" / "runner"
    folder.mkdir(parents=True)
    root = root.format(folder=folder, above=folder.parent)
    _write(folder, f"primer_url: https://primer.example.com\nroot: {root}\n")

    assert load_settings(folder).root == Path(root)


#: The rule about where a kubeconfig lies is for systems with a sandbox.
_PLACE_CHECKED = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no sandbox: no rule about the place")


def test_on_windows_a_kubeconfig_may_lie_outside_the_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A local workspace there has no sandbox and reads the home as well, so no place keeps the file from it."""
    monkeypatch.setattr(policy, "WINDOWS", True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    kubeconfig = str(tmp_path / "etc" / "kc")
    _write(tmp_path / "runner", _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {kubeconfig}}}\n")

    assert load_settings(tmp_path / "runner").kubernetes.kubeconfig == kubeconfig


@_PLACE_CHECKED
@pytest.mark.parametrize("where", ["outside the home", "a link in the home that leads out"])
def test_a_kubeconfig_local_workspaces_could_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    home, outside = tmp_path / "home", tmp_path / "etc"
    home.mkdir()
    outside.mkdir()
    (outside / "kc").write_text("made-up")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # the home on Windows
    kubeconfig = outside / "kc"
    if where != "outside the home":
        kubeconfig = home / "kc"
        kubeconfig.symlink_to(outside / "kc")
    _write(tmp_path / "runner", _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {kubeconfig}}}\n")

    with pytest.raises(ValueError, match=r"^runner\.yaml: kubernetes\.kubeconfig .*local\.enabled"):
        load_settings(tmp_path / "runner")


@_PLACE_CHECKED
@pytest.mark.parametrize("unclosable", ["", "usr"], ids=["the top", "a system folder"])
def test_a_home_the_sandbox_leaves_open_holds_no_kubeconfig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unclosable: str
) -> None:
    monkeypatch.setattr(confine, "_account_home", lambda: None)
    for name in ("HOME", "USERPROFILE"):  # Windows reads the second
        monkeypatch.setenv(name, f"{_TOP}{unclosable}")
    kubeconfig = f"{_TOP}usr/kc" if unclosable else (tmp_path / "etc" / "kc").as_posix()
    _write(tmp_path / "runner", _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {kubeconfig}}}\n")

    with pytest.raises(ValueError, match=r"^runner\.yaml: kubernetes\.kubeconfig .*local\.enabled"):
        load_settings(tmp_path / "runner")


@_PLACE_CHECKED
def test_the_accounts_home_holds_a_kubeconfig_when_home_is_another_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path.resolve() / "account"
    monkeypatch.setattr(confine, "_account_home", lambda: account)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "own"))
    kubeconfig = (account / "kc").as_posix()
    _write(tmp_path / "runner", _K8S_BASE + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {kubeconfig}}}\n")

    assert load_settings(tmp_path / "runner").kubernetes.kubeconfig == kubeconfig


@pytest.mark.parametrize("where, local_on", [("home", True), ("runner", True), ("etc", False)])
def test_where_a_kubeconfig_may_be(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, local_on: bool) -> None:
    for name in ("HOME", "USERPROFILE"):  # Windows reads the second
        monkeypatch.setenv(name, str(tmp_path / "home"))
    (tmp_path / where).mkdir()
    local = "" if local_on else "local: {enabled: false}\n"
    kubeconfig = tmp_path / where / "kc"
    _write(
        tmp_path / "runner",
        _K8S_BASE + local + f"kubernetes: {{enabled: true, namespace: ws, kubeconfig: {kubeconfig}}}\n",
    )

    assert load_settings(tmp_path / "runner").kubernetes.kubeconfig == str(kubeconfig)
