"""Starting the GUI pulls the latest version first."""

from __future__ import annotations

import shutil
import subprocess

import pytest

import core.updater as updater

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@example.invalid")
    _git(origin, "config", "user.name", "t")
    (origin / "requirements.txt").write_text("numpy\n")
    (origin / "a.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "one")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    monkeypatch.setattr(updater, "ROOT", clone)
    return origin, clone


def test_nothing_new_leaves_the_program_as_it_is(checkout):
    result = updater.pull_latest()
    assert not result.updated and "up to date" in result.message


def test_a_new_commit_is_pulled_and_setup_runs_only_when_packages_changed(checkout):
    origin, clone = checkout
    (origin / "a.py").write_text("x = 2\n")
    _git(origin, "commit", "-qam", "code only")
    result = updater.pull_latest()
    assert result.updated and (clone / "a.py").read_text() == "x = 2\n"
    assert not updater.setup_needed(result)

    (origin / "requirements.txt").write_text("numpy\nscipy\n")
    _git(origin, "commit", "-qam", "packages")
    assert updater.setup_needed(updater.pull_latest())


def test_a_zip_download_is_not_touched(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "ROOT", tmp_path)
    result = updater.pull_latest()
    assert not result.updated and "not a git checkout" in result.message


def test_local_edits_skip_the_update_instead_of_failing(checkout):
    origin, clone = checkout
    (origin / "a.py").write_text("x = 3\n")
    _git(origin, "commit", "-qam", "upstream")
    (clone / "a.py").write_text("x = 99\n")
    result = updater.pull_latest()
    assert not result.updated and result.message.startswith("update skipped")
