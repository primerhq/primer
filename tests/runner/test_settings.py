"""``load_settings`` reads the machine's own ``runner.yaml`` and refuses everything it cannot honour.

The file is the machine owner's contract (spec 5.8): primer can see its effects but cannot change it, so a bad file
must fail at start with one plain ValueError that names the file and the key, never a pydantic dump.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from primer.runner.settings import (
    ContainerPolicy,
    KubernetesPolicy,
    LocalPolicy,
    RunnerSettings,
    load_settings,
)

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


def test_a_fresh_interpreter_imports_the_package_without_unix_only_modules() -> None:
    """The runner may run where fcntl, pty and termios do not exist (Windows); importing the package must not
    pull them in. A fresh interpreter, with those modules blocked, imports both modules (asyncio already imported,
    as the check demands)."""
    script = (
        "import sys, asyncio\n"
        "for name in ('fcntl', 'pty', 'termios'):\n"
        "    sys.modules[name] = None\n"
        "import primer.runner.settings  # noqa: F401\n"
        "import primer.runner.policy  # noqa: F401\n"
        "print('ok')\n"
    )
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, cwd=str(repo_root),
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout