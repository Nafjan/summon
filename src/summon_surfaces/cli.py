"""Thin CLI surface: 6 core verbs + setup/accounts/guide/mcp outer commands."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from summon_core import __version__
from summon_core.contract import default_state_root, dispatch_verb, open_store
from summon_setup.accounts import add_account, check_accounts, format_reauth_command, load_accounts
from summon_setup.advisor import advise
from summon_setup.canary import run_cli_canary
from summon_setup.detect import discover_environment
from summon_setup.doctor import run_doctor
from summon_setup.installer import install_cli
from summon_setup.skill_install import install_pointer_skill
from summon_surfaces.guide import get_guide
from summon_surfaces.mcp_server import serve_stdio
from summon_surfaces.status_ro import serve_readonly


def _watch_task(state_root: Path, task_id: int) -> int:
    with open_store(state_root, read_only=True) as st:
        att = st.query_one("SELECT id, ended FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(task_id),))
    if not att:
        print(f"no attempt log for t-{task_id}")
        return 1
    log_path = state_root / "logs" / f"attempt-{att['id']}.log"
    pos = 0
    try:
        while True:
            if log_path.exists():
                with log_path.open("rb") as fh:
                    fh.seek(pos)
                    data = fh.read()
                    if data:
                        sys.stdout.write(data.decode("utf-8", errors="replace"))
                        sys.stdout.flush()
                        pos += len(data)
            with open_store(state_root, read_only=True) as st:
                cur = st.query_one("SELECT ended FROM attempt WHERE id = ?", (int(att["id"]),))
            if cur and cur["ended"] is not None:
                if log_path.exists():
                    with log_path.open("rb") as fh:
                        fh.seek(pos)
                        rest = fh.read()
                        if rest:
                            sys.stdout.write(rest.decode("utf-8", errors="replace"))
                            sys.stdout.flush()
                return 0
            time.sleep(0.25)
    except KeyboardInterrupt:
        return 0


def _read_prompt(prompt: str | None, prompt_file: str | None, use_stdin: bool) -> str:
    if use_stdin or prompt == "-":
        return sys.stdin.read()
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    return prompt or ""


def _emit(payload: dict[str, Any], as_json: bool, *, full: bool = False, brief: bool = False) -> int:
    if as_json:
        if brief:
            compact_p = {k: v for k, v in payload.items() if v is not None}
            print(json.dumps(compact_p, separators=(",", ":")))
        else:
            print(json.dumps(payload))
    elif full and payload.get("checkpoint"):
        print(payload["checkpoint"])
    elif full and payload.get("output"):
        print(payload["output"])
    elif payload.get("verb") == "status" and isinstance(payload.get("lines"), list):
        print("\n".join(payload["lines"]))
        if isinstance(payload.get("tasks"), list) and payload["tasks"]:
            for t in payload["tasks"]:
                acts = ",".join(t.get("next_actions") or [])
                print(f"  {t['id']} [{t['phase']}] mode={t.get('steer_mode','none')} elig={t.get('eligible_accounts','-')} dirty={t.get('dirty_files',0)} next=[{acts}]")
        if isinstance(payload.get("events"), list) and payload["events"]:
            for e in payload["events"]:
                print(f"  ev#{e['seq']} {e['kind']} {json.dumps(e.get('data') or {})[:100]}")
    else:
        print(payload.get("summary") or ("ok" if payload.get("ok") else "error"))
        if payload.get("verb") == "status" and isinstance(payload.get("events"), list) and payload["events"]:
            for e in payload["events"]:
                print(f"  ev#{e['seq']} {e['kind']} {json.dumps(e.get('data') or {})[:100]}")
    if not as_json and isinstance(payload.get("warnings"), list):
        for w in payload["warnings"]:
            print(f"! {w}")
    return 0 if payload.get("ok", True) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="summon", description="Lightweight cross-vendor AI dispatcher & fleet kernel.")
    p.add_argument("--version", action="version", version=f"summon {__version__}")
    sub = p.add_subparsers(dest="cmd")

    pr = sub.add_parser("run", help="Run one agent task or parallel queued wave (--all)")
    pr.add_argument("prompt", nargs="?", default="")
    pr.add_argument("--prompt-file")
    pr.add_argument("--stdin", action="store_true")
    pr.add_argument("--cwd", default=".")
    pr.add_argument("--write", action="store_true")
    pr.add_argument("--check")
    pr.add_argument("--red-first", action="store_true")
    pr.add_argument("--cli")
    pr.add_argument("--account")
    pr.add_argument("--model")
    pr.add_argument("--effort")
    pr.add_argument("--exact-model", action="store_true")
    pr.add_argument("--role", default="maker")
    pr.add_argument("--not-vendor")
    pr.add_argument("--not-vendor-of", type=int)
    pr.add_argument("--after", type=int, action="append")
    pr.add_argument("--parent", type=int)
    pr.add_argument("--resumable", action="store_true")
    pr.add_argument("--live-steer", action="store_true")
    pr.add_argument("--resume-ref")
    pr.add_argument("--due-min", type=float)
    pr.add_argument("--all", action="store_true")
    pr.add_argument("--max", type=int, default=4)
    pr.add_argument("--full", action="store_true")
    pr.add_argument("--json", action="store_true")

    pt = sub.add_parser("task", help="Add, import, list, stop, cancel, assign, hold, reply, accept, reconcile, due")
    pt.add_argument("action", choices=["add", "import", "list", "ack", "requeue", "stop", "cancel", "assign", "hold", "release", "reply", "accept", "reconcile", "due"], nargs="?", default="list")
    pt.add_argument("title", nargs="?")
    pt.add_argument("--prompt", default="")
    pt.add_argument("--prompt-file")
    pt.add_argument("--cwd", default=".")
    pt.add_argument("--write", action="store_true")
    pt.add_argument("--check")
    pt.add_argument("--cli")
    pt.add_argument("--account")
    pt.add_argument("--model")
    pt.add_argument("--effort")
    pt.add_argument("--role", default="maker")
    pt.add_argument("--not-vendor")
    pt.add_argument("--not-vendor-of", type=int)
    pt.add_argument("--after", type=int, action="append")
    pt.add_argument("--parent", type=int)
    pt.add_argument("--priority", type=int, default=0)
    pt.add_argument("--resumable", action="store_true")
    pt.add_argument("--live-steer", action="store_true")
    pt.add_argument("--resume")
    pt.add_argument("--fresh", action="store_true")
    pt.add_argument("--reason")
    pt.add_argument("--quota-brake", action="store_true")
    pt.add_argument("--substitute")
    pt.add_argument("--until-min", type=float)
    pt.add_argument("--owner")
    pt.add_argument("--approve-once", action="store_true")
    pt.add_argument("--requeue", action="store_true")
    pt.add_argument("--cancel", action="store_true")
    pt.add_argument("--due-min", type=float)
    pt.add_argument("--json", action="store_true")

    ps = sub.add_parser("send", help="Send a <=500 char order (use --now to steer live)")
    ps.add_argument("recipient", type=int)
    ps.add_argument("body")
    ps.add_argument("--sender", default="operator")
    ps.add_argument("--now", action="store_true")
    ps.add_argument("--cwd", default=".")
    ps.add_argument("--json", action="store_true")

    pg = sub.add_parser("gate", help="Run check, merge-gate, fault bisect, or inspect claim")
    pg.add_argument("task", type=int, nargs="?")
    pg.add_argument("--check")
    pg.add_argument("--merge", action="store_true")
    pg.add_argument("--target", default="main")
    pg.add_argument("--require-review", action="store_true")
    pg.add_argument("--fault")
    pg.add_argument("--good")
    pg.add_argument("--claim-id", type=int)
    pg.add_argument("--cwd", default=".")
    pg.add_argument("--json", action="store_true")

    pc = sub.add_parser("capacity", help="Show RAM, accounts, WIP, cost/verified, SQLite safety")
    pc.add_argument("--cwd", default=".")
    pc.add_argument("--json", action="store_true")

    pst = sub.add_parser("status", help="Exception-first cockpit, cursor diff, checkpoint, or live watch")
    pst.add_argument("--show", type=int)
    pst.add_argument("--events", type=int)
    pst.add_argument("--since", type=int)
    pst.add_argument("--watch", type=int)
    pst.add_argument("--full", action="store_true")
    pst.add_argument("--serve-ro", action="store_true")
    pst.add_argument("--conversations", action="store_true")
    pst.add_argument("--brief", action="store_true")
    pst.add_argument("--bind", default="127.0.0.1:8787")
    pst.add_argument("--cwd", default=".")
    pst.add_argument("--json", action="store_true")

    psu = sub.add_parser("setup", help="Discovery, consent-gated CLI/skill install, canary, advisor")
    psu.add_argument("--dry-run", action="store_true")
    psu.add_argument("--doctor", action="store_true")
    psu.add_argument("--probe-quota", action="store_true")
    psu.add_argument("--canary")
    psu.add_argument("--account")
    psu.add_argument("--model")
    psu.add_argument("--effort")
    psu.add_argument("--install")
    psu.add_argument("--install-skill", choices=["agents", "claude", "codex", "cursor", "agy", "all"])
    psu.add_argument("--apply", action="store_true")
    psu.add_argument("--yes", action="store_true")
    psu.add_argument("--advise", action="store_true")
    psu.add_argument("--workload", default="coding")
    psu.add_argument("--budget", type=float)
    psu.add_argument("--cwd", default=".")
    psu.add_argument("--json", action="store_true")

    pa = sub.add_parser("accounts", help="Manage isolated multi-account registry")
    pa.add_argument("action", choices=["list", "add", "check", "reauth"], nargs="?", default="list")
    pa.add_argument("alias", nargs="?")
    pa.add_argument("--cli")
    pa.add_argument("--home")
    pa.add_argument("--slots", type=int, default=2)
    pa.add_argument("--probe-quota", action="store_true")
    pa.add_argument("--json", action="store_true")

    pgu = sub.add_parser("guide", help="Load a short topic card on demand")
    pgu.add_argument("topic", nargs="?")
    pgu.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Run ultra-lean stdio MCP server")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0
    if args.cmd == "mcp":
        return serve_stdio()

    if args.cmd == "guide":
        res = get_guide(args.topic)
        if args.json:
            print(json.dumps(res))
        elif "content" in res:
            print(res["content"])
        elif "topics" in res:
            for k, v in res["topics"].items():
                print(f"{k}: {v}")
        else:
            print(res.get("summary", ""))
        return 0 if res.get("ok") else 1

    if args.cmd == "setup":
        if args.doctor:
            out = run_doctor(default_state_root(Path(args.cwd)))
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                print(out["summary"])
                for f in out["findings"]:
                    print(f"  [{f['sev']}] {f['kind']}: {f['detail']}")
            return 0 if out["ok"] else 1
        if args.canary:
            acct_home = None
            if args.account:
                accts = load_accounts()
                if args.account not in accts:
                    print(f"unknown account alias: {args.account!r}", file=sys.stderr)
                    return 2
                acct_home = accts[args.account].get("home")
            out = run_cli_canary(args.canary, account_home=acct_home, model=args.model, effort=args.effort, apply=bool(args.apply))
            print(json.dumps(out, indent=2) if args.json else str(out.get("summary") or out))
            return 0 if out.get("ok") else 1
        if args.install:
            out = install_cli(args.install, apply=bool(args.apply), yes=bool(args.yes))
            print(json.dumps(out, indent=2) if args.json else str(out.get("summary") or out.get("command_display") or out))
            return 0 if out.get("ok") else 1
        if args.install_skill:
            out = install_pointer_skill(args.install_skill, apply=bool(args.apply))
            print(json.dumps(out, indent=2) if args.json else out["summary"])
            return 0 if out.get("ok") else 1
        if args.advise:
            db = default_state_root(Path(args.cwd)) / "summon.db"
            out = advise(workload=args.workload, budget_usd=args.budget, store_path=db)
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                for w in out["warnings"]:
                    print(f"! {w}")
                for opt in out["options"]:
                    print(f"- {opt['id']}: {opt['summary']} ({opt['confidence']})")
            return 0
        rep = discover_environment(probe_quota=bool(args.probe_quota))
        if args.json:
            print(json.dumps(rep))
        else:
            found = [
                f"{c['id']}({c['default_model']})" if c.get("default_model") else c["id"]
                for c in rep["clis"] if c["found"]
            ]
            print(f"Machine: {rep['machine']['os']} {rep['machine']['cpus']}c · RAM {rep['machine']['memory']['free_mb']}MB free")
            print(f"SQLite:  {rep['sqlite']['version']} (wal_reset_safe={rep['sqlite']['wal_reset_safe']})")
            print(f"CLIs:    {', '.join(found) or 'none'}  (0 model calls, 0 credits)")
            print(f"Hint:    {rep['advisor_note']}")
        return 0

    if args.cmd == "accounts":
        if args.action == "reauth":
            if not args.alias:
                print("accounts reauth requires ALIAS", file=sys.stderr)
                return 2
            out = format_reauth_command(args.alias)
            print(json.dumps(out, indent=2) if args.json else out["summary"])
            return 0 if out.get("ok") else 1
        if args.action == "add":
            if not args.alias or not args.cli:
                print("accounts add requires ALIAS and --cli", file=sys.stderr)
                return 2
            entry = add_account(args.alias, args.cli, args.home, slots=args.slots, dispatch_cwd=Path.cwd())
            print(json.dumps(entry) if args.json else f"added {entry['alias']} ({entry['cli']}, isolation={entry['isolation_level']})")
            return 0
        rows = check_accounts(probe_quota=bool(args.probe_quota))
        if args.json:
            print(json.dumps({"accounts": rows}))
        else:
            if not rows:
                print("no registered accounts (use: summon accounts add <alias> --cli <cli> --home <dir>)")
            for r in rows:
                dm = f" default={r['cli_default_model']}" if r.get("cli_default_model") else ""
                print(f"{r['alias']} ({r['cli']}) auth={r['auth_status']} isolation={r.get('isolation_level', 'unknown')}{dm}")
                for w in r.get("model_warnings") or []:
                    print(f"  ! {w}")
        return 0

    if args.cmd == "status" and args.watch is not None:
        return _watch_task(default_state_root(Path(args.cwd)), int(args.watch))

    if args.cmd == "status" and args.serve_ro:
        host, _, port_s = args.bind.rpartition(":")
        serve_readonly(
            default_state_root(Path(args.cwd)), host or "127.0.0.1", int(port_s or 8787),
            show_conversations=bool(args.conversations),
        )
        return 0

    payload = vars(args).copy()
    cmd = payload.pop("cmd")
    as_json = bool(payload.pop("json", False))
    brief = bool(payload.pop("brief", False))
    payload.pop("conversations", None)
    full = bool(payload.get("full", False))
    if cmd in ("run", "task"):
        payload["prompt"] = _read_prompt(payload.get("prompt"), payload.pop("prompt_file", None), bool(payload.pop("stdin", False)))
    res = dispatch_verb(cmd, payload)
    return _emit(res, as_json, full=full, brief=brief)


if __name__ == "__main__":
    raise SystemExit(main())
