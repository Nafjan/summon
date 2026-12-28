"""Git worktree isolation, EOL hygiene, diff inspection, and safe GC."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

from summon_core.proc import run_flags
from summon_core.store import Store


def _git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **run_flags(),
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def git_head(cwd: Path) -> str:
    return _git(["rev-parse", "HEAD"], cwd).stdout.strip()


def git_root(cwd: Path) -> Path:
    return Path(_git(["rev-parse", "--show-toplevel"], cwd).stdout.strip()).resolve()


def is_clean(cwd: Path) -> bool:
    return _git(["status", "--porcelain"], cwd).stdout.strip() == ""


def changed_files(cwd: Path, base_sha: str) -> list[str]:
    out = _git(["diff", "--name-only", f"{base_sha}..HEAD"], cwd).stdout.splitlines()
    return sorted(line.strip() for line in out if line.strip())


def _short_id(label: str) -> str:
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:8]
    safe = "".join(ch for ch in label if ch.isalnum() or ch in "-_")[:12] or "lane"
    return f"{safe}-{digest}"


def _detect_case_collisions(repo_root: Path, base_sha: str) -> list[str]:
    files = _git(["ls-tree", "-r", "--name-only", base_sha], repo_root).stdout.splitlines()
    seen: dict[str, str] = {}
    hits: list[str] = []
    for f in files:
        key = f.lower()
        if key in seen and seen[key] != f:
            hits.append(f"{seen[key]} <> {f}")
        seen[key] = f
    return hits


def create_worktree(
    repo_cwd: Path,
    state_root: Path,
    label: str,
    *,
    base_ref: str = "HEAD",
) -> tuple[Path, str, str]:
    """Create an isolated writer worktree under <state_root>/w/<short-id>.

    Returns (worktree_path, branch_name, base_sha). Sets core.autocrlf=false
    only inside the worktree's checkout config.
    """
    root = git_root(repo_cwd)
    base_sha = _git(["rev-parse", base_ref], root).stdout.strip()
    collisions = _detect_case_collisions(root, base_sha)
    if collisions:
        raise ValueError(f"case collisions in base tree: {', '.join(collisions[:3])}")

    wt_base = (state_root.resolve() / "w").resolve()
    wt_base.mkdir(parents=True, exist_ok=True)
    short = _short_id(label)
    wt_path = (wt_base / short).resolve()
    if wt_base not in wt_path.parents:
        raise ValueError(f"worktree path escapes root: {wt_path}")
    branch = f"summon/{short}"
    _git(["worktree", "add", "-b", branch, str(wt_path), base_sha], root)
    _git(["config", "--worktree", "core.autocrlf", "false"], wt_path, check=False)
    return wt_path, branch, base_sha


def commit_all(wt_path: Path, message: str) -> str:
    """Commit tracked/untracked changes inside a writer worktree; return HEAD SHA."""
    if not is_clean(wt_path):
        _git(["add", "-A"], wt_path)
        _git(["commit", "-m", message, "--no-verify"], wt_path)
    return git_head(wt_path)


def list_worktrees(repo_cwd: Path) -> list[dict[str, Any]]:
    raw = _git(["worktree", "list", "--porcelain"], repo_cwd).stdout
    items: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v.strip() if v else True
    if cur:
        items.append(cur)
    return items


def gc_worktrees(
    repo_cwd: Path,
    store: Store,
    state_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, list[str]]:
    """Remove only clean, unleased, finished worktrees created under <state_root>/w/."""
    wt_base = (state_root.resolve() / "w").resolve()
    active_resources = {
        str(r["resource"]) for r in store.query("SELECT resource FROM lease")
    }
    removed: list[str] = []
    skipped: list[str] = []
    for item in list_worktrees(repo_cwd):
        raw_path = str(item.get("worktree", ""))
        if not raw_path:
            continue
        p = Path(raw_path).resolve()
        if wt_base not in p.parents:
            continue
        if f"worktree:{p}" in active_resources or not p.exists():
            skipped.append(str(p))
            continue
        if not is_clean(p):
            skipped.append(str(p))
            continue
        if not dry_run:
            _git(["worktree", "remove", str(p)], repo_cwd)
            branch = item.get("branch", "")
            if isinstance(branch, str) and branch.startswith("refs/heads/summon/"):
                _git(["branch", "-d", branch.removeprefix("refs/heads/")], repo_cwd, check=False)
        removed.append(str(p))
    if not dry_run:
        _git(["worktree", "prune"], repo_cwd, check=False)
    return {"removed": removed, "skipped": skipped}
