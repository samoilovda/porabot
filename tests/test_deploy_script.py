"""The deploy job's shell script, run for real against a throwaway git repo
with stubbed docker/backup commands: a deploy that fails at any step must
leave the server checkout on the commit that is actually live, because the
next deploy takes that checkout as its rollback point."""

import os
import re
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yml"


def _deploy_script(project: Path, orchestrator: Path) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    body = re.search(r"^ {10}script: \|\n((?: {12}.*\n|\s*\n)+)", text, re.MULTILINE).group(1)
    script = "\n".join(line[12:] for line in body.splitlines())
    script = script.replace("${{ secrets.PROJECT_PATH }}", str(project))
    script = script.replace("${{ secrets.ORCHESTRATOR_PATH }}", str(orchestrator))
    assert "${{" not in script
    return script


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


@pytest.fixture
def server(tmp_path):
    """origin/main has a new commit; the server checkout is on the old one."""
    origin, project, orchestrator, stubs = (tmp_path / n for n in ("origin", "project", "orchestrator", "stubs"))
    for folder in (origin, orchestrator, stubs):
        folder.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "scripts").mkdir()
    _executable(origin / "scripts" / "backup.sh", 'exit "${BACKUP_EXIT:-0}"')
    _executable(origin / "scripts" / "verify_backup.sh", "exit 0")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "old")
    old = _git(origin, "rev-parse", "HEAD")
    _git(tmp_path, "clone", "-q", str(origin), str(project))
    _git(origin, "commit", "-qm", "new", "--allow-empty")
    new = _git(origin, "rev-parse", "HEAD")

    log = tmp_path / "compose.log"
    # `docker compose up` logs the commit it was started on; the new one may be told to fail.
    _executable(
        stubs / "docker",
        f"""if [ "$1" = compose ]; then
  sha="$(git -C '{project}' rev-parse HEAD)"
  echo "$sha" >> '{log}'
  [ "$sha" = "$DEPLOY_SHA" ] && exit "${{UP_EXIT:-0}}"
  exit 0
fi
echo "${{HEALTH:-healthy}}\"""",
    )
    _executable(stubs / "sleep", "exit 0")

    def deploy(**env: str) -> tuple[int, str, list[str]]:
        result = subprocess.run(
            ["bash", "-c", _deploy_script(project, orchestrator)],
            env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "DEPLOY_SHA": new, **env},
            capture_output=True, text=True,
        )
        started = log.read_text().split() if log.exists() else []
        return result.returncode, _git(project, "rev-parse", "HEAD"), started

    return deploy, old, new


def test_successful_deploy_stays_on_the_new_commit(server) -> None:
    deploy, _old, new = server
    assert deploy() == (0, new, [new])


def test_failed_backup_returns_the_checkout_without_touching_the_container(server) -> None:
    deploy, old, _new = server
    code, head, started = deploy(BACKUP_EXIT="1")
    assert code != 0
    assert head == old
    assert started == []


def test_failed_build_returns_the_checkout_and_restarts_the_previous_code(server) -> None:
    deploy, old, new = server
    code, head, started = deploy(UP_EXIT="1")
    assert code != 0
    assert head == old
    assert started == [new, old]


def test_unhealthy_container_is_rolled_back(server) -> None:
    deploy, old, new = server
    code, head, started = deploy(HEALTH="unhealthy")
    assert code != 0
    assert head == old
    assert started == [new, old]


def test_the_action_does_not_rewrite_the_script() -> None:
    """script_stop inserts an exit check after every line, which used to end
    the rollback on its first line."""
    assert not re.search(r"^\s*script_stop:", WORKFLOW.read_text(encoding="utf-8"), re.MULTILINE)
