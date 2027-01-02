"""Git worktree isolation, pre-checkout EOL hygiene, detached temp trees, and safe GC."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

from summon_core.proc import run_flags
from summon_core.store import Store, ensure_private_dir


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


def dirty_status_checked(cwd: Path) -> tuple[bool, list[str]]:
    """Return (known, lines) for `git status --porcelain` so failure never looks clean."""
    if not cwd.exists():
        return False, []
    proc = _git(["status", "--porcelain"], cwd, check=False)
    if proc.returncode != 0:
        return False, []
    return True, [ln for ln in proc.stdout.splitlines() if ln.strip()]


def dirty_status(cwd: Path) -> list[str]:
    """Return non-empty `git status --porcelain` lines, or [] if clean/unavailable."""
    _, lines = dirty_status_checked(cwd)
    return lines


def changed_files(cwd: Path, base_sha: str) -> list[str]:
    out = _git(["diff", "-z", "--name-only", f"{base_sha}..HEAD"], cwd).stdout
    return sorted(p for p in out.split("\0") if p)


def diff_stat(cwd: Path, base_sha: str, head_sha: str) -> dict[str, Any] | None:
    """Compact git diff --numstat summary between two commits."""
    proc = _git(["diff", "--numstat", base_sha, head_sha], cwd, check=False)
    if proc.returncode != 0:
        return None
    ins = 0
    dels = 0
    paths: list[str] = []
    for ln in proc.stdout.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        if add_s.isdigit():
            ins += int(add_s)
        if del_s.isdigit():
            dels += int(del_s)
        if path:
            paths.append(path)
    if not paths:
        return None
    return {"files": len(paths), "ins": ins, "del": dels, "paths": paths[:8]}


def _short_id(label: str) -> str:
    digest = hashlib.sha256(f"{label}:{uuid.uuid4().hex[:8]}".encode("utf-8")).hexdigest()[:8]
    safe = "".join(ch for ch in label if ch.isalnum() or ch in "-_")[:12] or "lane"
    return f"{safe}-{digest}"


def _detect_case_collisions(repo_root: Path, base_sha: str) -> list[str]:
    raw = _git(["ls-tree", "-r", "-z", "--name-only", base_sha], repo_root).stdout
    seen: dict[str, str] = {}
    hits: list[str] = []
    for f in raw.split("\0"):
        if not f:
            continue
        key = f.casefold()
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
    detached: bool = False,
) -> tuple[Path, str | None, str]:
    """Create isolated worktree under <state_root>/w/<short-id> with pre-checkout EOL hygiene."""
    root = git_root(repo_cwd)
    base_sha = _git(["rev-parse", base_ref], root).stdout.strip()
    collisions = _detect_case_collisions(root, base_sha)
    if collisions:
        raise ValueError(f"case collisions in base tree: {', '.join(collisions[:3])}")

    wt_base = (state_root.resolve() / "w").resolve()
    ensure_private_dir(wt_base)
    short = _short_id(label)
    wt_path = (wt_base / short).resolve()
    if wt_base not in wt_path.parents:
        raise ValueError(f"worktree path escapes root: {wt_path}")

    if detached:
        _git(["-c", "core.autocrlf=false", "worktree", "add", "--detach", str(wt_path), base_sha], root)
        return wt_path, None, base_sha
    branch = f"summon/{short}"
    _git(["-c", "core.autocrlf=false", "worktree", "add", "-b", branch, str(wt_path), base_sha], root)
    return wt_path, branch, base_sha


def remove_worktree(repo_cwd: Path, wt_path: Path, *, force: bool = False) -> None:
    """Safely remove a temporary/detached worktree and prune metadata."""
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(wt_path))
    _git(args, repo_cwd, check=False)
    if force and wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    _git(["worktree", "prune"], repo_cwd, check=False)


def commit_all(wt_path: Path, message: str) -> str:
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
    """Remove only clean, unleased worktrees not owned by active/queued/unknown tasks."""
    wt_base = (state_root.resolve() / "w").resolve()
    active_resources = {str(r["resource"]) for r in store.query("SELECT resource FROM lease")}
    live_heads = {
        str(r["head"]) for r in store.query(
            "SELECT head FROM task WHERE head IS NOT NULL AND state IN ('queued','running','held','unknown','ready')"
        )
    }
    live_worktrees = {
        str(Path(r["worktree"]).resolve()) for r in store.query(
            "SELECT worktree FROM task WHERE worktree IS NOT NULL AND state IN ('queued','running','held','unknown','ready')"
        )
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
        if f"worktree:{p}" in active_resources or str(p) in live_worktrees or not p.exists():
            skipped.append(str(p))
            continue
        if item.get("HEAD") in live_heads or not is_clean(p):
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
