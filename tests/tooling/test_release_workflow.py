"""The release workflow creates the GitHub Release itself, after PyPI and the images.

python-semantic-release (the ``release`` job's ``psr`` step) tags and version-bumps only; it must
never create the GitHub Release object (``vcs_release: false``), since that would publish the
release page before PyPI and the images actually exist. A separate ``publish-release`` job does
that instead, once ``publish-pypi`` and ``publish-images`` have both finished, reading
``.github/release-notes/<tag>.md`` when a maintainer committed one for the tag and falling back to
GitHub's auto-generated notes otherwise. This is a static check of the workflow text: no workflow
runs here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _psr_step(workflow: dict) -> dict:
    release_job = workflow["jobs"]["release"]
    step = next(s for s in release_job["steps"] if s.get("id") == "psr")
    return step


def test_psr_never_creates_the_github_release() -> None:
    step = _psr_step(_load())
    assert step["with"]["vcs_release"] is False


def test_psr_never_writes_a_changelog() -> None:
    # There is no CHANGELOG.md in the repo; without this input the action would
    # create one from scratch with the whole commit history on the next release.
    step = _psr_step(_load())
    assert step["with"]["changelog"] == "false"


def test_there_is_no_vcs_release_dispatch_input() -> None:
    inputs = _load()[True]["workflow_dispatch"]["inputs"]
    assert "vcs_release" not in inputs


def test_publish_release_job_waits_on_pypi_and_images() -> None:
    job = _load()["jobs"]["publish-release"]
    needs = job["needs"]
    assert "publish-pypi" in needs
    assert "publish-images" in needs
    condition = job["if"]
    assert "always()" in condition
    assert "needs.publish-images.result == 'success'" in condition


def test_every_image_variant_is_built_before_the_tag_exists() -> None:
    """``publish-images`` runs after the tag and the PyPI upload: a variant that only it builds breaks a release half-way."""
    jobs = _load()["jobs"]
    scripts = [step.get("run", "") for name in jobs["release"]["needs"] for step in jobs[name]["steps"]]
    tried = " ".join(" ".join(scripts).replace('"', "").split())
    published = [
        step["with"]["build-args"].strip()
        for step in jobs["publish-images"]["steps"]
        if "build-args" in step.get("with", {})
    ]
    assert len(published) == 2
    assert [args for args in published if f"--build-arg {args} " not in f"{tried} "] == []


def test_publish_release_reads_the_committed_notes_path() -> None:
    job = _load()["jobs"]["publish-release"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert ".github/release-notes/" in script


def test_the_release_notes_readme_and_1_0_0_file_exist() -> None:
    notes_dir = ROOT / ".github" / "release-notes"
    assert (notes_dir / "README.md").is_file()
    assert (notes_dir / "v1.0.0.md").is_file()


def _position(job: dict, predicate) -> int:
    return next(i for i, step in enumerate(job["steps"]) if predicate(step))


@pytest.mark.parametrize("job_name", ["test", "publish-pypi"])
def test_the_console_is_built_before_the_package(job_name: str) -> None:
    """``publish-pypi`` uploads what it builds. ``test`` builds the same before the tag exists, so that a release that
    cannot be packaged stops while there is nothing to repair."""
    job = _load()["jobs"][job_name]
    console = _position(job, lambda s: s.get("working-directory") == "web" and "pnpm build" in s.get("run", ""))
    package = _position(job, lambda s: "uv build" in s.get("run", ""))
    assert console < package
    assert "pnpm install --frozen-lockfile" in job["steps"][console]["run"]
    assert _position(job, lambda s: s.get("run") == "corepack enable") < console


@pytest.mark.parametrize("job_name", ["test", "publish-pypi"])
def test_the_release_builds_the_console_with_the_node_the_console_tests_use(job_name: str) -> None:
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))

    def node(job: dict) -> list:
        return [s["with"]["node-version"] for s in job["steps"] if "setup-node" in s.get("uses", "")]

    assert node(_load()["jobs"][job_name]) == node(ci["jobs"]["web-console"]) != []
