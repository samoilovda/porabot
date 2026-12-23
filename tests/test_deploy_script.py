"""deploy/autodeploy.sh, run for real against throwaway git repos with stubbed
docker/curl/backup commands: only a tested commit goes live, and a deploy that
fails at any step leaves the server on the commit and image that were live."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "autodeploy.sh"


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


def _checks(conclusion: str | None, name: str = "test") -> str:
    status = "completed" if conclusion else "in_progress"
    run = {"name": name, "status": status, "conclusion": conclusion, "app": {"slug": "github-actions"}}
    return json.dumps({"check_runs": [run]})


class Server:
    """origin/main has a new commit; the live checkout is on the old one."""

    def __init__(self, tmp: Path) -> None:
        self.origin, self.base, self.project, stubs = (tmp / n for n in ("origin", "base", "bots", "stubs"))
        for folder in (self.origin, self.base, self.project / "src", stubs):
            folder.mkdir(parents=True)
        self.live = self.project / "src" / "porabot"
        _git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "scripts").mkdir()
        _executable(self.origin / "scripts" / "backup.sh", 'exit "${BACKUP_EXIT:-0}"')
        _executable(self.origin / "scripts" / "verify_backup.sh", "exit 0")
        _git(self.origin, "add", ".")
        _git(self.origin, "commit", "-qm", "old")
        self.old = _git(self.origin, "rev-parse", "HEAD")
        _git(tmp, "clone", "-q", str(self.origin), str(self.live))
        _git(tmp, "clone", "-q", str(self.origin), str(self.base / "repo"))
        _git(self.origin, "commit", "-qm", "new", "--allow-empty")
        self.new = _git(self.origin, "rev-parse", "HEAD")

        self.ups = tmp / "ups.log"
        latest = tmp / "latest"
        latest.write_text("old-image")
        # `compose up` logs "<live commit> <image behind :latest>".
        _executable(
            stubs / "docker",
            f"""case "$1" in
  build) exit "${{BUILD_EXIT:-0}}" ;;
  tag) [ "${{3##*:}}" = latest ] && echo "${{2##*:}}" > '{latest}'; exit 0 ;;
  compose)
    echo "$(git -C '{self.live}' rev-parse HEAD) $(cat '{latest}')" >> '{self.ups}'
    [ "$(cat '{latest}')" = prev ] || exit "${{UP_EXIT:-0}}" ;;
  inspect)
    [ "$(cat '{latest}')" = prev ] && {{ echo "running healthy"; exit 0; }}
    echo "running ${{HEALTH:-healthy}}" ;;
esac""",
        )
        _executable(stubs / "curl", 'case "$*" in *check-runs*) echo "$CHECKS" ;; *) exit "${PUBLIC_EXIT:-0}" ;; esac')
        _executable(stubs / "sleep", "exit 0")
        self.path = f"{stubs}:{os.environ['PATH']}"

    def run(self, *args: str, **env: str) -> int:
        env = {
            **os.environ, "PATH": self.path, "CHECKS": _checks("success"),
            "PORABOT_AUTODEPLOY_BASE": str(self.base), "PORABOT_ORCHESTRATOR": str(self.project), **env,
        }
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True).returncode

    @property
    def head(self) -> str:
        return _git(self.live, "rev-parse", "HEAD")

    @property
    def started(self) -> list[str]:
        return self.ups.read_text().splitlines() if self.ups.exists() else []

    def state(self, name: str) -> str | None:
        file = self.base / "state" / name
        return file.read_text().strip() if file.exists() else None


@pytest.fixture
def server(tmp_path) -> Server:
    return Server(tmp_path)


def test_tested_commit_goes_live(server) -> None:
    assert server.run() == 0
    assert server.head == server.new
    assert server.started == [f"{server.new} {server.new}"]
    assert (server.state("deployed"), server.state("failed")) == (server.new, None)


def test_nothing_happens_when_main_is_already_live(server) -> None:
    server.run()
    assert server.run() == 0
    assert len(server.started) == 1


@pytest.mark.parametrize("checks", [_checks(None), '{"check_runs": []}', _checks("success", name="deploy")])
def test_waits_until_the_test_job_has_passed(server, checks) -> None:
    assert server.run(CHECKS=checks) == 0
    assert (server.head, server.started, server.state("failed")) == (server.old, [], None)
    assert server.run() == 0
    assert server.head == server.new


@pytest.mark.parametrize("mode", [(), ("--force",)])
def test_red_commit_is_never_deployed(server, mode) -> None:
    assert server.run(*mode, CHECKS=_checks("failure")) != 0
    assert (server.head, server.started, server.state("failed")) == (server.old, [], server.new)


@pytest.mark.parametrize("broken", [{"BUILD_EXIT": "1"}, {"BACKUP_EXIT": "1"}])
def test_failure_before_the_switch_does_not_touch_the_bot(server, broken) -> None:
    assert server.run(**broken) != 0
    assert (server.head, server.started, server.state("failed")) == (server.old, [], server.new)


@pytest.mark.parametrize("broken", [{"UP_EXIT": "1"}, {"HEALTH": "unhealthy"}, {"PUBLIC_EXIT": "1"}])
def test_failure_after_the_switch_restores_the_previous_code(server, broken) -> None:
    assert server.run(**broken) != 0
    assert server.head == server.old
    assert server.started == [f"{server.new} {server.new}", f"{server.old} prev"]
    assert server.state("failed") == server.new


def test_failed_commit_is_retried_only_by_force(server) -> None:
    server.run(HEALTH="unhealthy")
    assert server.run() == 0
    assert server.head == server.old
    assert server.run("--force") == 0
    assert server.head == server.new


def test_rollback_is_not_undone_by_the_timer(server) -> None:
    server.run()
    assert server.run("--rollback") == 0
    assert server.head == server.old
    assert server.run() == 0
    assert server.head == server.old
