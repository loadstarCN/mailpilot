"""隔离演练发布顺序与失败路径。所有外部命令均由内存记录器替代。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import deploy


def test_migration_cli_finds_guards_outside_repo(tmp_path):
    # 独立入口不会像 python -m 自动把仓库根目录加入导入路径。heads 不连接数据库。
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        item for item in sys.path if item and Path(item).resolve() != root
    )
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(root / "alembic.ini"), "heads"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "(head)" in result.stdout


@pytest.fixture
def staged(tmp_path, monkeypatch):
    sha = "a" * 40
    candidate = tmp_path / ".releases" / (sha + ".local")
    (candidate / "venv/bin").mkdir(parents=True)
    (tmp_path / "venv/bin").mkdir(parents=True)
    (tmp_path / ".env").write_text("test-only")
    old = tmp_path / "venv" / "original"
    old.touch()
    state = {"HEAD": "b" * 40, "FETCH_HEAD": sha}
    calls = []

    def run(directory, *args):
        calls.append(args)
        if args[:2] == ("git", "merge"):
            state["HEAD"] = sha
        if state.get("newer") and args[:2] == ("git", "fetch"):
            state["FETCH_HEAD"] = "c" * 40
        if state.get("fail") and state["fail"] in " ".join(args):
            raise RuntimeError("simulated")

    monkeypatch.setattr(deploy, "run", run)
    monkeypatch.setattr(deploy, "revision", lambda root, ref: state[ref])
    return tmp_path, candidate, sha, calls, state


def test_deploy_only_switches_after_validation(staged):
    root, candidate, sha, calls, state = staged
    deploy.deploy(root, candidate, sha)
    ordered = [" ".join(args) for args in calls]

    def index(part):
        return next(i for i, cmd in enumerate(ordered) if part in cmd)

    assert index("pip check") < index("maintenance check") < index("systemctl stop")
    assert index("systemctl stop") < index("alembic upgrade") < index("git merge --ff-only")
    assert index("git merge --ff-only") < index("systemctl start") < index("scripts/smoke.py")
    assert (candidate / "previous-venv" / "original").is_file()
    assert (root / "venv").resolve() == candidate / "venv"
    assert (candidate / ".env").resolve() == root / ".env"
    assert state["HEAD"] == sha


@pytest.mark.parametrize(
    ("failure", "stopped"),
    [
        ("pip install", False),
        ("app.maintenance check", False),
        ("alembic upgrade", True),
        ("alembic check", True),
    ],
)
def test_candidate_failure_leaves_live_code_and_venv(staged, failure, stopped, capsys):
    root, candidate, sha, calls, state = staged
    state["fail"] = failure
    with pytest.raises(RuntimeError, match="simulated"):
        deploy.deploy(root, candidate, sha)
    assert (root / "venv" / "original").is_file() and state["HEAD"] != sha
    assert (("systemctl", "stop", "mailpilot") in calls) == stopped
    assert ("systemctl", "start", "mailpilot") not in calls
    assert sha in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["systemctl start", "scripts/smoke.py"])
def test_unhealthy_new_service_stops_without_restoring_data(staged, failure):
    root, candidate, sha, calls, state = staged
    state["fail"] = failure
    with pytest.raises(RuntimeError, match="simulated"):
        deploy.deploy(root, candidate, sha)
    assert calls[-1] == ("systemctl", "stop", "mailpilot")
    assert state["HEAD"] == sha and (candidate / "previous-venv" / "original").is_file()
    assert all("downgrade" not in args for args in calls)


def test_superseded_candidate_never_stops_service(staged):
    root, candidate, sha, calls, state = staged
    state["newer"] = True
    deploy.deploy(root, candidate, sha)
    assert state["HEAD"] != sha and (root / "venv" / "original").is_file()
    assert all(cmd[0] != "systemctl" for cmd in calls)


@pytest.mark.parametrize("conflict", ["file", "directory"])
def test_untracked_path_during_deploy(tmp_path, monkeypatch, capsys, conflict):
    root = tmp_path.resolve()
    assert not (root / ".git").exists()
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Review")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "review@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def git(*args, stdin=None):
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True, input=stdin
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "core.hooksPath", str(root / "empty-hooks"))
    (root / "readme.txt").write_text("old")
    git("add", "readme.txt")
    old = git("commit-tree", git("write-tree"), "-m", "synthetic base")
    git("update-ref", "refs/heads/main", old)
    blob = git("hash-object", "-w", "--stdin", stdin="new module")
    tree = git(
        "mktree", stdin=git("ls-tree", old) + "\n" + "100644 blob " + blob + "\tnew_module.py\n"
    )
    sha = git("commit-tree", tree, "-p", old, "-m", "synthetic candidate")
    (root / ".git" / "FETCH_HEAD").write_text(sha + "\n", encoding="ascii")
    if conflict == "file":
        (root / "new_module.py").write_text("locally created and untracked")
    else:
        (root / "new_module.py").mkdir()
        (root / "new_module.py/note").write_text("local")
    (root / ".env").write_text("demo")
    (root / "venv/bin").mkdir(parents=True)
    candidate = root / ".releases" / (sha + ".local")
    candidate.mkdir(parents=True)
    calls = []

    def run(directory, *args):
        calls.append(args)
        if args[0] == "git" and args[1] != "fetch":
            git(*args[1:])

    monkeypatch.setattr(deploy, "run", run)
    with pytest.raises(subprocess.CalledProcessError) as exc:
        deploy.deploy(root, candidate, sha)
    captured = capsys.readouterr()
    assert "phase=preflight" in captured.err
    assert "new_module.py" in exc.value.stderr
    assert git("rev-parse", "HEAD") == old
    assert not any(cmd[0] == "systemctl" or "alembic" in cmd for cmd in calls)
    assert calls[-1][:3] == ("git", "read-tree", "--dry-run")
    assert (root / "new_module.py").exists()
