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


def test_publish_release_reads_the_committed_notes_path() -> None:
    job = _load()["jobs"]["publish-release"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert ".github/release-notes/" in script


def test_the_workflows_and_the_dockerfile_name_the_same_wiki_branch() -> None:
    """A workflow's env does not reach ``docker build``, so the Dockerfile names the branch itself."""
    workflows = ROOT / ".github" / "workflows"
    refs = {
        name: yaml.safe_load((workflows / name).read_text(encoding="utf-8"))["env"]["PRIMER_WIKI_REF"]
        for name in ("ci.yml", "e2e.yml", "release.yml")
    }
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    refs["Dockerfile"] = next(
        line.partition("=")[2] for line in dockerfile if line.startswith("ARG PRIMER_WIKI_REF=")
    )
    assert len(set(refs.values())) == 1, refs


def test_the_release_notes_readme_and_1_0_0_file_exist() -> None:
    notes_dir = ROOT / ".github" / "release-notes"
    assert (notes_dir / "README.md").is_file()
    assert (notes_dir / "v1.0.0.md").is_file()
