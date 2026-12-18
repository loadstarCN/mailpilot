"""在 Linux 部署机上运行经验证的 Git 候选版本。保留原 systemd 工作目录。"""

import re
import subprocess
import sys
from pathlib import Path


def run(directory: Path, *args: str) -> None:
    subprocess.run(args, cwd=directory, check=True, stdin=subprocess.DEVNULL)


def revision(root: Path, ref: str) -> str:
    return subprocess.check_output(["git", "rev-parse", ref], cwd=root, text=True).strip()


def deploy(root: Path, candidate: Path, sha: str) -> None:
    if (
        not re.fullmatch("[0-9a-f]{40}", sha)
        or candidate.parent != root / ".releases"
        or not candidate.name.startswith(sha + ".")
        or revision(root, "FETCH_HEAD") != sha
    ):
        raise ValueError("候选目录或版本与最新提交不符")
    previous = revision(root, "HEAD")
    phase = "prepare"
    print(f"Previous={previous} candidate={candidate}", flush=True)
    try:
        run(root, "git", "diff", "--quiet", "HEAD", "--")
        run(root, "git", "merge-base", "--is-ancestor", previous, sha)
        # mktemp 创建的目录只允许部署账号进入。服务账号也要能读取新虚拟环境。
        candidate.chmod(0o755)
        (candidate / ".env").symlink_to(root / ".env")
        python = str(candidate / "venv/bin/python")
        run(candidate, str(root / "venv/bin/python"), "-m", "venv", "venv")
        run(
            candidate,
            python,
            "-m",
            "pip",
            "install",
            "--no-input",
            "-q",
            "-c",
            "requirements.lock",
            "-e",
            ".",
        )
        run(candidate, python, "-m", "pip", "check")
        phase = "preflight"
        run(candidate, python, "-m", "app.maintenance", "check")
        run(root, "git", "fetch", "--no-tags", "origin", "main")
        if revision(root, "FETCH_HEAD") != sha or revision(root, "HEAD") != previous:
            print("Release superseded before service stop", flush=True)
            return
        run(root, "git", "diff", "--quiet", "HEAD", "--")
        # 与快进合并使用同一工作树和索引。仅演练检出，不覆盖本地文件。
        run(root, "git", "read-tree", "--dry-run", "-m", "-u", previous, sha)
        phase = "stop"
        run(root, "systemctl", "stop", "mailpilot")
        phase = "migrate"
        run(candidate, python, "-m", "alembic", "upgrade", "head")
        run(candidate, python, "-m", "alembic", "check")
        run(candidate, python, "-m", "app.maintenance", "check")
        phase = "switch"
        run(root, "git", "merge", "--ff-only", sha)
        if revision(root, "HEAD") != sha:
            raise RuntimeError("工作目录与候选提交不一致")
        # 先创建新链接，再保存原目录或原链接。失败时两套依赖仍可单独定位。
        new_link = candidate / "next-venv"
        new_link.symlink_to(candidate / "venv", target_is_directory=True)
        live = root / "venv"
        live.rename(candidate / "previous-venv")
        new_link.rename(live)
        phase = "start"
        run(root, "systemctl", "start", "mailpilot")
        phase = "smoke"
        run(root, str(live / "bin/python"), "scripts/smoke.py")
        run(root, "systemctl", "is-active", "--quiet", "mailpilot")
        print(f"Deployed {sha}", flush=True)
    except Exception:
        print(
            f"Release failed phase={phase} previous={previous} target={sha} candidate={candidate}",
            file=sys.stderr,
            flush=True,
        )
        # 邮件可能已投递。禁止自动回滚数据、重新启动旧 Worker 或重复发信。
        if phase in {"start", "smoke"}:
            run(root, "systemctl", "stop", "mailpilot")
        raise


if __name__ == "__main__":
    deploy(Path.cwd().resolve(), Path(__file__).resolve().parents[1], sys.argv[1])
