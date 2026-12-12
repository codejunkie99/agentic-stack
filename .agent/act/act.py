"""Scheduler and proposal store for v0.20 §2.8 background autonomous actions.

Implements docs/specs/v0.20-agentic-turn.md §2.8:
  - Reads .agent/act/policies.yaml (L1 report-only loop contracts, budgets, disallowed paths)
  - Never edits source files directly; writes proposals to .agent/act/proposals/<id>.json + .patch
  - Emits episodic records on run-once and dream-cycle candidates on approve/reject
  - Auto-expires pending proposals past their TTL with decision_reason="expired"
  - Uses OS file locking and rolling daily quota caps for safe cron execution
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOOLS_DIR = os.path.join(BASE, "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from _cli import CliError, add_format_arg, redact, run as cli_run  # noqa: E402

try:
    import bus as bus_mod  # type: ignore
except ImportError:
    bus_mod = None

_TTL_RE = re.compile(r"^(\d+)([smhd])$")
_DEFAULT_ALLOWED_WRITES = [".agent/act/proposals", ".agent/memory/episodic"]


def _now_dt() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: str) -> datetime.datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _parse_ttl_seconds(ttl: str) -> int:
    m = _TTL_RE.match(str(ttl).strip())
    if not m:
        raise CliError("invalid_args", f"invalid ttl {ttl!r}; expected e.g. '7d', '24h', '3600s'")
    val, unit = int(m.group(1)), m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return val * mult


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _os_file_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if lock_path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _parse_scalar(val: str):
    v = val.strip()
    if not v:
        return ""
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False
    if v.isdigit():
        return int(v)
    if v.startswith("{") and v.endswith("}"):
        inner = v[1:-1].strip()
        if not inner:
            return {}
        obj = {}
        for part in inner.split(","):
            k, _, raw_v = part.partition(":")
            obj[k.strip()] = _parse_scalar(raw_v)
        return obj
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(x) for x in inner.split(",")]
    return v


def _strip_yaml_comment(line: str) -> str:
    in_quote = None
    for idx, ch in enumerate(line):
        if ch in ("'", '"'):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _parse_yaml_subset(text: str) -> dict:
    """Parse policies.yaml without external dependencies (falls back from PyYAML)."""
    try:
        import yaml  # type: ignore
        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    lines = []
    for raw in text.splitlines():
        cleaned = _strip_yaml_comment(raw).rstrip()
        if cleaned.strip():
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            lines.append((indent, cleaned.strip()))

    def parse_block(idx: int, min_indent: int):
        if idx >= len(lines):
            return {}, idx
        if lines[idx][1].startswith("- "):
            arr = []
            while idx < len(lines) and lines[idx][0] >= min_indent and lines[idx][1].startswith("- "):
                item_indent = lines[idx][0]
                rest = lines[idx][1][2:].strip()
                idx += 1
                if ":" in rest and not rest.startswith("{"):
                    k, _, v = rest.partition(":")
                    obj = {k.strip(): _parse_scalar(v) if v.strip() else None}
                    while idx < len(lines) and lines[idx][0] > item_indent:
                        sub_k, _, sub_v = lines[idx][1].partition(":")
                        if sub_v.strip():
                            obj[sub_k.strip()] = _parse_scalar(sub_v)
                            idx += 1
                        else:
                            sub_val, idx = parse_block(idx + 1, lines[idx][0] + 1)
                            obj[sub_k.strip()] = sub_val
                    arr.append(obj)
                else:
                    arr.append(_parse_scalar(rest))
            return arr, idx

        obj = {}
        while idx < len(lines) and lines[idx][0] >= min_indent:
            cur_indent, content = lines[idx]
            if content.startswith("- "):
                break
            k, _, v = content.partition(":")
            key = k.strip()
            idx += 1
            if v.strip():
                obj[key] = _parse_scalar(v)
            else:
                val, idx = parse_block(idx, cur_indent + 1)
                obj[key] = val
        return obj, idx

    parsed, _ = parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def _act_dir(agent_root: str) -> Path:
    return Path(agent_root) / "act"


def _load_policies(agent_root: str) -> dict:
    path = _act_dir(agent_root) / "policies.yaml"
    if not path.is_file():
        raise CliError("not_found", f"policies file not found: {path}")
    return _parse_yaml_subset(path.read_text(encoding="utf-8"))


def _validate_l1_loop(agent_root: str, loop_name: str) -> dict:
    loop_path = Path(agent_root) / "loops" / f"{loop_name}.json"
    if not loop_path.is_file():
        return {"loop": loop_name, "contract_found": False, "autonomy": "L1"}
    try:
        contract = json.loads(loop_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError("invalid_args", f"invalid loop contract {loop_path}: {exc}")
    autonomy = contract.get("autonomy")
    if autonomy != "L1":
        raise CliError(
            "permission",
            f"action loop {loop_name!r} has autonomy={autonomy!r}; §2.8 requires L1 report-only",
        )
    return {"loop": loop_name, "contract_found": True, "autonomy": autonomy}


def _select_action(policies: dict, action_id: str | None) -> dict:
    actions = policies.get("allowed_actions") or []
    if not actions:
        raise CliError("invalid_args", "policies.yaml has no allowed_actions")
    if action_id is None:
        return actions[0]
    for act in actions:
        if act.get("id") == action_id:
            return act
    raise CliError("not_found", f"action {action_id!r} not allowed in policies.yaml")


def _count_recent_runs(runs_path: Path, action_id: str, now: datetime.datetime) -> int:
    if not runs_path.is_file():
        return 0
    cutoff = now - datetime.timedelta(hours=24)
    count = 0
    for line in runs_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("action_id") != action_id:
            continue
        ts = row.get("ts")
        if ts and _parse_iso(ts) >= cutoff:
            count += 1
    return count


def _emit_episodic(agent_root: str, event: dict) -> Path:
    now = _now_dt()
    ep_dir = Path(agent_root) / "memory" / "episodic"
    ep_dir.mkdir(parents=True, exist_ok=True)
    ep_path = ep_dir / f"{now.strftime('%Y-%m-%d')}.jsonl"
    record = {"ts": _iso(now), **event}
    with ep_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return ep_path


def _emit_dream_candidate(agent_root: str, proposal: dict, outcome: str, reason: str) -> Path:
    cand_dir = Path(agent_root) / "memory" / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    cid = hashlib.md5(f"{proposal['proposal_id']}:{outcome}".encode("utf-8")).hexdigest()[:12]
    cand_path = cand_dir / f"{cid}.json"
    claim = (
        f"Proposal {proposal['proposal_id']} ({proposal['action_id']} on {proposal['target']}) "
        f"{outcome}: {reason}"
    )
    payload = {
        "id": cid,
        "claim": redact(claim),
        "conditions": [proposal["action_id"], outcome, "act-proposal"],
        "rationale": redact(reason),
        "source": f"act:{proposal['proposal_id']}",
        "created_at": _iso(_now_dt()),
        "status": "staged",
    }
    _atomic_write_json(cand_path, payload)
    return cand_path


def _emit_bus_notice(agent_root: str, subject: str) -> None:
    if bus_mod is None:
        return
    try:
        bus_mod._append_message(agent_root, sender="act:scheduler", kind="notice", subject=subject)
    except Exception:
        pass


def _expire_stale_proposals(agent_root: str, now: datetime.datetime) -> list[str]:
    prop_dir = _act_dir(agent_root) / "proposals"
    if not prop_dir.is_dir():
        return []
    expired: list[str] = []
    for pfile in sorted(prop_dir.glob("*.json")):
        try:
            prop = json.loads(pfile.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if prop.get("status") != "pending":
            continue
        exp = prop.get("expires_at")
        if exp and _parse_iso(exp) <= now:
            prop["status"] = "expired"
            prop["decided_at"] = _iso(now)
            prop["decision_reason"] = "expired"
            _atomic_write_json(pfile, prop)
            expired.append(prop["proposal_id"])
    return expired


def _load_proposal(agent_root: str, proposal_id: str) -> tuple[Path, dict]:
    if not re.match(r"^[a-zA-Z0-9._-]+$", str(proposal_id)) or ".." in str(proposal_id):
        raise CliError("invalid_args", f"invalid proposal_id: {proposal_id!r}")
    pfile = _act_dir(agent_root) / "proposals" / f"{proposal_id}.json"
    if not pfile.is_file():
        raise CliError("not_found", f"proposal {proposal_id!r} not found")
    try:
        return pfile, json.loads(pfile.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError("io", f"cannot read proposal {proposal_id!r}: {exc}")


def cmd_simulate(ns) -> dict:
    agent_root = ns.agent_root or BASE
    policies = _load_policies(agent_root)
    action = _select_action(policies, ns.action_id)
    loop_info = _validate_l1_loop(agent_root, action.get("loop", ""))
    budget = action.get("budget") or {}
    runs_path = _act_dir(agent_root) / "runs.jsonl"
    used_today = _count_recent_runs(runs_path, action["id"], _now_dt())
    max_per_day = budget.get("max_runs_per_day")
    quota_ok = max_per_day is None or used_today < int(max_per_day)

    target = ns.target or f"skills/{action['id']}/SKILL.md"
    preview_patch = (
        f"--- a/{target}\n"
        f"+++ b/{target}\n"
        f"@@ -1 +1 @@\n"
        f"# Proposed by act.py action={action['id']} (dry-run)\n"
    )
    return {
        "dry_run": True,
        "action": action,
        "loop_check": loop_info,
        "quota": {"used_24h": used_today, "max_runs_per_day": max_per_day, "allowed": quota_ok},
        "allowed_write_roots": _DEFAULT_ALLOWED_WRITES,
        "would_create_proposal": {
            "action_id": action["id"],
            "target": target,
            "status": "pending",
            "ttl": action.get("ttl", "7d"),
            "patch_preview": preview_patch,
        },
    }


def cmd_run_once(ns) -> dict:
    agent_root = ns.agent_root or BASE
    act_root = _act_dir(agent_root)
    policies = _load_policies(agent_root)
    action = _select_action(policies, ns.action)
    loop_info = _validate_l1_loop(agent_root, action.get("loop", ""))
    now = _now_dt()

    with _os_file_lock(act_root / ".act.lock"):
        expired_ids = _expire_stale_proposals(agent_root, now)
        runs_path = act_root / "runs.jsonl"
        budget = action.get("budget") or {}
        max_per_day = budget.get("max_runs_per_day")
        used_today = _count_recent_runs(runs_path, action["id"], now)
        if max_per_day is not None and used_today >= int(max_per_day):
            raise CliError(
                "rate_limit",
                f"daily quota exceeded for {action['id']}: {used_today}/{max_per_day}",
            )

        prop_id = f"prop_{now.strftime('%Y_%m_%d')}_{uuid.uuid4().hex[:8]}"
        ttl_str = str(action.get("ttl", "7d"))
        ttl_sec = _parse_ttl_seconds(ttl_str)
        target = ns.target or f"skills/{action['id']}/SKILL.md"

        prop_dir = act_root / "proposals"
        prop_dir.mkdir(parents=True, exist_ok=True)
        patch_file = prop_dir / f"{prop_id}.patch"

        if ns.patch_file:
            src = Path(ns.patch_file)
            if not src.is_file():
                raise CliError("not_found", f"patch file not found: {src}")
            patch_text = redact(src.read_text(encoding="utf-8", errors="replace"))
        else:
            patch_text = (
                f"--- a/{target}\n"
                f"+++ b/{target}\n"
                f"@@ -1 +1 @@\n"
                f"# Proposal {prop_id} from {action['id']}\n"
            )
        patch_bytes = patch_text.encode("utf-8")
        patch_file.write_bytes(patch_bytes)

        try:
            diff_rel = patch_file.relative_to(Path(agent_root).parent).as_posix()
        except ValueError:
            diff_rel = patch_file.as_posix()

        proposal = {
            "proposal_id": prop_id,
            "action_id": action["id"],
            "target": target,
            "diff_path": diff_rel,
            "patch_sha256": _sha256_bytes(patch_bytes),
            "rationale": redact(ns.rationale or f"Scheduled run for {action['id']} ({loop_info['autonomy']})"),
            "supporting_evidence": list(ns.evidence or []),
            "status": "pending",
            "ttl": ttl_str,
            "created_at": _iso(now),
            "expires_at": _iso(now + datetime.timedelta(seconds=ttl_sec)),
        }
        _atomic_write_json(prop_dir / f"{prop_id}.json", proposal)

        with runs_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _iso(now), "action_id": action["id"], "proposal_id": prop_id}) + "\n")
            f.flush()
            os.fsync(f.fileno())

    ep_path = _emit_episodic(
        agent_root,
        {"kind": "act_run", "action_id": action["id"], "proposal_id": prop_id, "autonomy": loop_info["autonomy"]},
    )
    _emit_bus_notice(agent_root, f"act:proposal:{prop_id}")
    return {
        "proposal": proposal,
        "expired_on_sweep": expired_ids,
        "episodic_record": str(ep_path),
    }


def cmd_list_proposals(ns) -> dict:
    agent_root = ns.agent_root or BASE
    now = _now_dt()
    with _os_file_lock(_act_dir(agent_root) / ".act.lock"):
        _expire_stale_proposals(agent_root, now)
        prop_dir = _act_dir(agent_root) / "proposals"
        items: list[dict] = []
        if prop_dir.is_dir():
            for pfile in sorted(prop_dir.glob("*.json")):
                try:
                    prop = json.loads(pfile.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if ns.status and prop.get("status") != ns.status:
                    continue
                items.append(prop)
    return {"proposals": items, "count": len(items)}


def cmd_approve(ns) -> dict:
    agent_root = ns.agent_root or BASE
    now = _now_dt()
    with _os_file_lock(_act_dir(agent_root) / ".act.lock"):
        _expire_stale_proposals(agent_root, now)
        pfile, prop = _load_proposal(agent_root, ns.proposal_id)
        if prop.get("status") != "pending":
            raise CliError("conflict", f"proposal {ns.proposal_id!r} is {prop.get('status')}, cannot approve")

        proposals_dir = (_act_dir(agent_root) / "proposals").resolve()
        patch_path = Path(prop["diff_path"])
        if not patch_path.is_absolute():
            patch_path = Path(agent_root).parent / patch_path
        patch_path = patch_path.resolve()
        if not patch_path.is_relative_to(proposals_dir):
            raise CliError("permission", f"proposal diff_path escapes proposals directory: {prop['diff_path']}")
        if not patch_path.is_file():
            raise CliError("not_found", f"proposal patch missing: {patch_path}")

        actual_sha = _sha256_bytes(patch_path.read_bytes())
        if prop.get("patch_sha256") and actual_sha != prop["patch_sha256"]:
            raise CliError("conflict", "proposal patch digest mismatch on disk; refusing approval")
        if ns.expected_sha256 and actual_sha != ns.expected_sha256.lower():
            raise CliError("conflict", f"expected_sha256 mismatch: got {actual_sha}")

        applied = False
        project_root = Path(agent_root).parent
        should_apply = (not ns.no_apply) and (ns.apply or (project_root / ".git").exists())
        if should_apply:
            chk = subprocess.run(
                ["git", "-C", str(project_root), "apply", "--check", str(patch_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if chk.returncode != 0:
                raise CliError("conflict", f"git apply --check failed: {chk.stderr.strip()}")
            app = subprocess.run(
                ["git", "-C", str(project_root), "apply", str(patch_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if app.returncode != 0:
                raise CliError("io", f"git apply failed: {app.stderr.strip()}")
            applied = True

        prop["status"] = "approved"
        prop["decided_at"] = _iso(now)
        prop["approved_by"] = ns.actor
        prop["applied"] = applied
        _atomic_write_json(pfile, prop)

    cand_path = _emit_dream_candidate(agent_root, prop, "approved", f"approved by {ns.actor}")
    _emit_bus_notice(agent_root, f"act:approved:{ns.proposal_id}")
    return {"proposal": prop, "dream_candidate": str(cand_path)}


def cmd_reject(ns) -> dict:
    agent_root = ns.agent_root or BASE
    now = _now_dt()
    reason = ns.reason.strip()
    if not reason:
        raise CliError("invalid_args", "--reason must not be empty")
    with _os_file_lock(_act_dir(agent_root) / ".act.lock"):
        _expire_stale_proposals(agent_root, now)
        pfile, prop = _load_proposal(agent_root, ns.proposal_id)
        if prop.get("status") != "pending":
            raise CliError("conflict", f"proposal {ns.proposal_id!r} is {prop.get('status')}, cannot reject")
        prop["status"] = "rejected"
        prop["decided_at"] = _iso(now)
        prop["rejected_by"] = ns.actor
        prop["decision_reason"] = redact(reason)
        _atomic_write_json(pfile, prop)

    cand_path = _emit_dream_candidate(agent_root, prop, "rejected", reason)
    _emit_bus_notice(agent_root, f"act:rejected:{ns.proposal_id}")
    return {"proposal": prop, "dream_candidate": str(cand_path)}


def _human(data: dict) -> str:
    if "proposals" in data:
        lines = [f"{p['proposal_id']} [{p['status']}] {p['action_id']} -> {p['target']}" for p in data["proposals"]]
        return "\n".join(lines) or "(no proposals)"
    return json.dumps(data, indent=2, sort_keys=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="v0.20 §2.8 background autonomous actions (.agent/act/)")
    p.add_argument("--agent-root", help="override .agent directory path")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run-once", help="execute one bounded L1 action and write a proposal")
    p_run.add_argument("--action")
    p_run.add_argument("--target")
    p_run.add_argument("--patch-file")
    p_run.add_argument("--rationale")
    p_run.add_argument("--evidence", nargs="*")
    add_format_arg(p_run)
    p_run.set_defaults(fn=cmd_run_once)

    p_lst = sub.add_parser("list-proposals", help="list stored proposals (auto-expiring stale TTLs)")
    p_lst.add_argument("--status", choices=["pending", "approved", "rejected", "expired"])
    add_format_arg(p_lst)
    p_lst.set_defaults(fn=cmd_list_proposals)

    p_app = sub.add_parser("approve", help="human-approve a pending proposal")
    p_app.add_argument("proposal_id")
    p_app.add_argument("--actor", default="human")
    p_app.add_argument("--expected-sha256")
    p_app.add_argument("--apply", action="store_true")
    p_app.add_argument("--no-apply", action="store_true")
    add_format_arg(p_app)
    p_app.set_defaults(fn=cmd_approve)

    p_rej = sub.add_parser("reject", help="reject a pending proposal with rationale")
    p_rej.add_argument("proposal_id")
    p_rej.add_argument("--reason", required=True)
    p_rej.add_argument("--actor", default="human")
    add_format_arg(p_rej)
    p_rej.set_defaults(fn=cmd_reject)

    p_sim = sub.add_parser("simulate", help="dry run: print what action would do without writing")
    p_sim.add_argument("action_id")
    p_sim.add_argument("--target")
    add_format_arg(p_sim)
    p_sim.set_defaults(fn=cmd_simulate)

    return p


def main(argv=None) -> int:
    ns = build_parser().parse_args(argv)
    return cli_run(ns, ns.fn, _human)


if __name__ == "__main__":
    raise SystemExit(main())
