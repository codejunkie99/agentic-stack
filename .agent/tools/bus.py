"""Host-agent CLI for the v0.20 multi-agent bus (.agent/bus/).

Implements docs/specs/v0.20-agentic-turn.md §2.2:
  - Append-only messages.jsonl with strict field whitelist (no inline payload)
  - Append-only claims.jsonl with OS-locked atomic claim/release + TTL/heartbeat expiry
  - Advisory locks in .agent/bus/locks/<resource>.lock
  - Per-agent unread cursors in .agent/bus/inbox/<agent_id>/cursor.json
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import uuid

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.abspath(os.path.join(BASE, ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _cli import CliError, add_format_arg, redact, run as cli_run  # noqa: E402

try:
    from harness_manager.loops.storage import whitelist_fields  # type: ignore
except ImportError:  # standalone .agent/ installation without harness_manager
    def whitelist_fields(payload: dict, allowed: set[str] | frozenset[str]) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("event payload must be an object")
        return {key: payload[key] for key in allowed if key in payload}


BUS_KINDS = frozenset({"claim", "release", "request", "result", "notice", "heartbeat"})
BUS_MESSAGE_FIELDS = frozenset({
    "msg_id",
    "ts",
    "from",
    "kind",
    "subject",
    "payload_ref",
    "correlates_with",
    "ttl_seconds",
})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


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


def _safe_name(raw: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", raw.strip()).strip("._")
    if not cleaned:
        raise CliError("invalid_args", f"invalid identifier: {raw!r}")
    return cleaned[:120]


def _bus_dir(agent_root: str) -> Path:
    return Path(agent_root) / "bus"


def _ensure_bus_layout(agent_root: str) -> Path:
    root = _bus_dir(agent_root)
    (root / "locks").mkdir(parents=True, exist_ok=True)
    (root / "inbox").mkdir(parents=True, exist_ok=True)
    return root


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


def _new_id(prefix: str) -> str:
    stamp = _now_dt().strftime("%Y_%m_%d")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def _append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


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


def _write_payload_artifact(agent_root: str, msg_id: str, payload_arg: str) -> str:
    """Materialize --payload @file.json (or inline JSON) as a payload_ref file."""
    if payload_arg.startswith("@"):
        src = Path(payload_arg[1:])
        if not src.is_file():
            raise CliError("not_found", f"payload file not found: {src}")
        raw = src.read_text(encoding="utf-8", errors="replace")
    else:
        raw = payload_arg

    redacted = redact(raw)
    results_dir = Path(agent_root) / "working" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    target = results_dir / f"{msg_id}.json"
    try:
        parsed = json.loads(redacted)
        _atomic_write_json(target, parsed if isinstance(parsed, dict) else {"value": parsed})
    except json.JSONDecodeError:
        _atomic_write_json(target, {"text": redacted})

    try:
        return target.relative_to(Path(agent_root).parent).as_posix()
    except ValueError:
        return target.as_posix()


def _append_message(
    agent_root: str,
    *,
    sender: str,
    kind: str,
    subject: str,
    payload_ref: str | None = None,
    correlates_with: str | None = None,
    ttl_seconds: int | None = None,
    msg_id: str | None = None,
) -> dict:
    if kind not in BUS_KINDS:
        raise CliError("invalid_args", f"invalid kind {kind!r}; expected one of {sorted(BUS_KINDS)}")
    mid = msg_id or _new_id("m")
    raw = {
        "msg_id": mid,
        "ts": _iso(_now_dt()),
        "from": sender,
        "kind": kind,
        "subject": subject,
    }
    if payload_ref:
        raw["payload_ref"] = payload_ref
    if correlates_with:
        raw["correlates_with"] = correlates_with
    if ttl_seconds is not None:
        raw["ttl_seconds"] = int(ttl_seconds)

    msg = whitelist_fields(raw, BUS_MESSAGE_FIELDS)
    bus = _ensure_bus_layout(agent_root)
    with _os_file_lock(bus / ".messages.lock"):
        _append_jsonl(bus / "messages.jsonl", msg)
    return msg


def _latest_claims(claims_path: Path) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for row in _read_jsonl(claims_path):
        cid = row.get("claim_id")
        if cid:
            latest[cid] = row
    return latest


def _is_claim_expired(claim: dict, now: datetime.datetime, heartbeat_ttl: int | None = None) -> bool:
    if claim.get("status") != "active":
        return False
    exp = claim.get("expires_at")
    if exp and _parse_iso(exp) <= now:
        return True
    if heartbeat_ttl is not None and heartbeat_ttl > 0:
        hb = claim.get("last_heartbeat_at") or claim.get("granted_at")
        if hb and (_parse_iso(hb) + datetime.timedelta(seconds=heartbeat_ttl)) <= now:
            return True
    return False


def cmd_announce(ns) -> dict:
    agent_root = ns.agent_root or BASE
    agent_id = ns.agent.strip()
    if not agent_id:
        raise CliError("invalid_args", "--agent must not be empty")
    bus = _ensure_bus_layout(agent_root)
    inbox_dir = bus / "inbox" / _safe_name(agent_id)
    inbox_dir.mkdir(parents=True, exist_ok=True)
    cursor_path = inbox_dir / "cursor.json"
    if not cursor_path.exists():
        _atomic_write_json(cursor_path, {"agent_id": agent_id, "seen_count": 0, "updated_at": _iso(_now_dt())})

    mid = _new_id("m")
    payload_obj = {
        "agent_id": agent_id,
        "role": ns.role,
        "capabilities": ns.capabilities or [],
        "announced_at": _iso(_now_dt()),
    }
    results_dir = Path(agent_root) / "working" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    target = results_dir / f"{mid}.json"
    _atomic_write_json(target, payload_obj)
    try:
        pref = target.relative_to(Path(agent_root).parent).as_posix()
    except ValueError:
        pref = target.as_posix()

    msg = _append_message(
        agent_root,
        sender=agent_id,
        kind="notice",
        subject=f"agent:announce:{agent_id}",
        payload_ref=pref,
        msg_id=mid,
    )
    return {"agent_id": agent_id, "inbox_dir": str(inbox_dir), "message": msg}


def cmd_post(ns) -> dict:
    agent_root = ns.agent_root or BASE
    kind = ns.kind
    subject = ns.subject.strip()
    if not subject:
        raise CliError("invalid_args", "--subject must not be empty")
    if kind == "result" and not ns.payload:
        raise CliError("invalid_args", "kind='result' requires --payload (@file.json); inline results are forbidden")
    if ns.ttl is not None and ns.ttl <= 0:
        raise CliError("invalid_args", "--ttl must be positive")

    mid = _new_id("m")
    payload_ref = _write_payload_artifact(agent_root, mid, ns.payload) if ns.payload else None

    bus = _ensure_bus_layout(agent_root)
    refreshed_claims: list[str] = []
    if kind == "heartbeat":
        now_str = _iso(_now_dt())
        with _os_file_lock(bus / ".claims.lock"):
            claims_path = bus / "claims.jsonl"
            latest = _latest_claims(claims_path)
            for cid, c in latest.items():
                if c.get("status") != "active":
                    continue
                if c.get("holder") == ns.sender and (c.get("subject") == subject or cid == subject):
                    updated = dict(c)
                    updated["last_heartbeat_at"] = now_str
                    _append_jsonl(claims_path, updated)
                    refreshed_claims.append(cid)

    msg = _append_message(
        agent_root,
        sender=ns.sender,
        kind=kind,
        subject=subject,
        payload_ref=payload_ref,
        correlates_with=ns.correlates_with,
        ttl_seconds=ns.ttl,
        msg_id=mid,
    )
    out = {"message": msg}
    if refreshed_claims:
        out["refreshed_claims"] = refreshed_claims
    return out


def cmd_listen(ns) -> dict:
    agent_root = ns.agent_root or BASE
    bus = _ensure_bus_layout(agent_root)
    msgs = _read_jsonl(bus / "messages.jsonl")
    since_dt = _parse_iso(ns.since) if ns.since else None
    out: list[dict] = []
    for m in msgs:
        if ns.agent and m.get("from") != ns.agent:
            continue
        if ns.kind and m.get("kind") != ns.kind:
            continue
        if ns.subject and m.get("subject") != ns.subject:
            continue
        if since_dt and m.get("ts") and _parse_iso(m["ts"]) < since_dt:
            continue
        out.append(m)
    if ns.limit and ns.limit > 0:
        out = out[-ns.limit:]
    return {"messages": out, "count": len(out)}


def cmd_claim(ns) -> dict:
    agent_root = ns.agent_root or BASE
    subject = ns.subject.strip()
    if not subject:
        raise CliError("invalid_args", "subject must not be empty")
    if ns.ttl <= 0:
        raise CliError("invalid_args", "--ttl must be positive")
    if ns.expected_base_sha and not _SHA_RE.match(ns.expected_base_sha):
        raise CliError("invalid_args", "--expected-base-sha must be a 7-40 char hex SHA")
    if ns.source_ref is not None and not ns.source_ref.strip():
        raise CliError("invalid_args", "--source-ref must not be empty when provided")

    bus = _ensure_bus_layout(agent_root)
    now = _now_dt()
    now_str = _iso(now)
    exp_str = _iso(now + datetime.timedelta(seconds=ns.ttl))
    claims_path = bus / "claims.jsonl"

    with _os_file_lock(bus / ".claims.lock"):
        latest = _latest_claims(claims_path)
        for cid, existing in latest.items():
            if existing.get("subject") != subject or existing.get("status") != "active":
                continue
            if _is_claim_expired(existing, now):
                expired_row = dict(existing)
                expired_row["status"] = "expired"
                expired_row["expired_at"] = now_str
                _append_jsonl(claims_path, expired_row)
                continue
            raise CliError(
                "conflict",
                f"subject {subject!r} already claimed by {existing.get('holder')} (claim_id={cid})",
                detail={"claim_id": cid, "holder": existing.get("holder"), "expires_at": existing.get("expires_at")},
            )

        claim_id = _new_id("c")
        claim = {
            "claim_id": claim_id,
            "subject": subject,
            "holder": ns.agent,
            "granted_at": now_str,
            "last_heartbeat_at": now_str,
            "expires_at": exp_str,
            "ttl_seconds": int(ns.ttl),
            "status": "active",
        }
        if ns.source_ref:
            claim["source_ref"] = ns.source_ref.strip()
        if ns.expected_base_sha:
            claim["expected_base_sha"] = ns.expected_base_sha.lower()
        _append_jsonl(claims_path, claim)

    msg = _append_message(
        agent_root,
        sender=ns.agent,
        kind="claim",
        subject=subject,
        ttl_seconds=ns.ttl,
    )
    return {"claim": claim, "message": msg}


def cmd_release(ns) -> dict:
    agent_root = ns.agent_root or BASE
    bus = _ensure_bus_layout(agent_root)
    claims_path = bus / "claims.jsonl"
    now_str = _iso(_now_dt())

    with _os_file_lock(bus / ".claims.lock"):
        latest = _latest_claims(claims_path)
        existing = latest.get(ns.claim_id)
        if not existing:
            raise CliError("not_found", f"claim {ns.claim_id!r} not found")
        if existing.get("status") != "active":
            raise CliError(
                "conflict",
                f"claim {ns.claim_id!r} is not active (status={existing.get('status')})",
            )
        if ns.expected_granted_at and existing.get("granted_at") != ns.expected_granted_at:
            raise CliError(
                "conflict",
                f"release fence mismatch: expected granted_at={ns.expected_granted_at}, got {existing.get('granted_at')}",
            )
        if existing.get("holder") != ns.agent and not ns.steal:
            raise CliError(
                "permission",
                f"claim {ns.claim_id!r} is held by {existing.get('holder')}; pass --steal for authorized takeover",
            )

        updated = dict(existing)
        updated["status"] = "stolen" if (ns.steal and existing.get("holder") != ns.agent) else "released"
        updated["released_at"] = now_str
        updated["released_by"] = ns.agent
        if ns.reason:
            updated["reason"] = ns.reason
        _append_jsonl(claims_path, updated)

    msg = _append_message(
        agent_root,
        sender=ns.agent,
        kind="release",
        subject=existing["subject"],
    )
    return {"claim": updated, "message": msg}


def cmd_lock(ns) -> dict:
    agent_root = ns.agent_root or BASE
    if ns.ttl <= 0:
        raise CliError("invalid_args", "--ttl must be positive")
    bus = _ensure_bus_layout(agent_root)
    safe_res = _safe_name(ns.resource)
    lock_file = bus / "locks" / f"{safe_res}.lock"
    meta_lock = bus / "locks" / f".{safe_res}.mutex"
    now = _now_dt()
    now_str = _iso(now)

    with _os_file_lock(meta_lock):
        current = None
        if lock_file.is_file():
            try:
                current = json.loads(lock_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                current = None

        if ns.release:
            if not current:
                raise CliError("not_found", f"lock {ns.resource!r} is not held")
            if current.get("holder") != ns.agent and not ns.force:
                raise CliError(
                    "permission",
                    f"lock {ns.resource!r} is held by {current.get('holder')}",
                )
            lock_file.unlink(missing_ok=True)
            return {"resource": ns.resource, "released": True, "holder": ns.agent}

        if current and current.get("expires_at") and _parse_iso(current["expires_at"]) > now:
            if current.get("holder") != ns.agent:
                raise CliError(
                    "conflict",
                    f"resource {ns.resource!r} locked by {current.get('holder')} until {current.get('expires_at')}",
                    detail=current,
                )

        record = {
            "resource": ns.resource,
            "holder": ns.agent,
            "pid": os.getpid(),
            "ts": now_str,
            "expires_at": _iso(now + datetime.timedelta(seconds=ns.ttl)),
        }
        _atomic_write_json(lock_file, record)
        return {"lock": record}


def cmd_inbox(ns) -> dict:
    agent_root = ns.agent_root or BASE
    bus = _ensure_bus_layout(agent_root)
    safe_agent = _safe_name(ns.agent)
    cursor_path = bus / "inbox" / safe_agent / "cursor.json"
    seen = 0
    if cursor_path.is_file():
        try:
            seen = int(json.loads(cursor_path.read_text(encoding="utf-8")).get("seen_count", 0))
        except (OSError, json.JSONDecodeError, ValueError):
            seen = 0

    all_msgs = _read_jsonl(bus / "messages.jsonl")
    if seen > len(all_msgs):
        seen = 0
    unread = all_msgs[seen:]
    filtered = [
        m for m in unread
        if (ns.include_self or m.get("from") != ns.agent)
        and (not ns.kind or m.get("kind") == ns.kind)
    ]
    if ns.limit and ns.limit > 0:
        filtered = filtered[:ns.limit]

    if not ns.peek and len(all_msgs) > seen:
        _atomic_write_json(
            cursor_path,
            {"agent_id": ns.agent, "seen_count": len(all_msgs), "updated_at": _iso(_now_dt())},
        )
    return {"agent": ns.agent, "messages": filtered, "unread_total": len(unread), "peek": bool(ns.peek)}


def cmd_status(ns) -> dict:
    agent_root = ns.agent_root or BASE
    bus = _ensure_bus_layout(agent_root)
    now = _now_dt()
    latest = _latest_claims(bus / "claims.jsonl")
    active_claims = [
        c for c in latest.values()
        if c.get("status") == "active" and not _is_claim_expired(c, now)
    ]
    active_locks = []
    for lf in sorted((bus / "locks").glob("*.lock")):
        if lf.name.startswith("."):
            continue
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("expires_at") and _parse_iso(data["expires_at"]) > now:
            active_locks.append(data)
    messages = _read_jsonl(bus / "messages.jsonl")[-20:]
    return {
        "active_claims": active_claims,
        "active_locks": active_locks,
        "recent_messages": messages,
    }


def cmd_gc(ns) -> dict:
    agent_root = ns.agent_root or BASE
    bus = _ensure_bus_layout(agent_root)
    now = _now_dt()
    now_str = _iso(now)
    claims_path = bus / "claims.jsonl"
    expired_claims: list[str] = []

    with _os_file_lock(bus / ".claims.lock"):
        latest = _latest_claims(claims_path)
        for cid, c in list(latest.items()):
            if _is_claim_expired(c, now, heartbeat_ttl=ns.heartbeat_ttl):
                updated = dict(c)
                updated["status"] = "expired"
                updated["expired_at"] = now_str
                _append_jsonl(claims_path, updated)
                latest[cid] = updated
                expired_claims.append(cid)

        if ns.compact and claims_path.is_file():
            fd, tmp_name = tempfile.mkstemp(prefix=".claims.", dir=str(bus))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    for row in latest.values():
                        f.write(json.dumps(row, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, claims_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    expired_locks: list[str] = []
    for lf in sorted((bus / "locks").glob("*.lock")):
        if lf.name.startswith("."):
            continue
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("expires_at") and _parse_iso(data["expires_at"]) <= now:
            lf.unlink(missing_ok=True)
            expired_locks.append(data.get("resource", lf.name))

    for cid in expired_claims:
        _append_message(
            agent_root,
            sender="bus:gc",
            kind="notice",
            subject=f"claim:expired:{cid}",
        )

    return {
        "expired_claims": expired_claims,
        "expired_locks": expired_locks,
        "compacted": bool(ns.compact),
    }


def _human(data: dict) -> str:
    if "messages" in data:
        lines = [f"[{m.get('ts','')}] {m.get('kind')} {m.get('from')} -> {m.get('subject')}" for m in data["messages"]]
        return "\n".join(lines) or "(no messages)"
    if "active_claims" in data:
        return (
            f"active_claims={len(data['active_claims'])} "
            f"active_locks={len(data['active_locks'])} "
            f"recent_messages={len(data['recent_messages'])}"
        )
    return json.dumps(data, indent=2, sort_keys=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="v0.20 multi-agent bus CLI (.agent/bus/)")
    p.add_argument("--agent-root", help="override .agent directory path (default: repo .agent)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ann = sub.add_parser("announce", help="announce an agent and initialize its inbox")
    p_ann.add_argument("--agent", required=True)
    p_ann.add_argument("--role", default="worker")
    p_ann.add_argument("--capabilities", nargs="*")
    add_format_arg(p_ann)
    p_ann.set_defaults(fn=cmd_announce)

    p_post = sub.add_parser("post", help="post a whitelisted metadata message")
    p_post.add_argument("--kind", required=True, choices=sorted(BUS_KINDS))
    p_post.add_argument("--subject", required=True)
    p_post.add_argument("--from", dest="sender", default="agent:local")
    p_post.add_argument("--payload", help="@path/to/file.json or JSON string")
    p_post.add_argument("--correlates-with", dest="correlates_with")
    p_post.add_argument("--ttl", type=int)
    add_format_arg(p_post)
    p_post.set_defaults(fn=cmd_post)

    p_lis = sub.add_parser("listen", help="query or tail messages.jsonl")
    p_lis.add_argument("--agent")
    p_lis.add_argument("--kind", choices=sorted(BUS_KINDS))
    p_lis.add_argument("--subject")
    p_lis.add_argument("--since")
    p_lis.add_argument("--limit", type=int, default=50)
    add_format_arg(p_lis)
    p_lis.set_defaults(fn=cmd_listen)

    p_clm = sub.add_parser("claim", help="atomically claim a subject with TTL")
    p_clm.add_argument("subject")
    p_clm.add_argument("--agent", default="agent:local")
    p_clm.add_argument("--ttl", type=int, default=1800)
    p_clm.add_argument("--source-ref")
    p_clm.add_argument("--expected-base-sha")
    add_format_arg(p_clm)
    p_clm.set_defaults(fn=cmd_claim)

    p_rel = sub.add_parser("release", help="release or steal an active claim")
    p_rel.add_argument("claim_id")
    p_rel.add_argument("--agent", default="agent:local")
    p_rel.add_argument("--expected-granted-at")
    p_rel.add_argument("--steal", action="store_true")
    p_rel.add_argument("--reason")
    add_format_arg(p_rel)
    p_rel.set_defaults(fn=cmd_release)

    p_lck = sub.add_parser("lock", help="acquire or release an advisory resource lock")
    p_lck.add_argument("resource")
    p_lck.add_argument("--agent", default="agent:local")
    p_lck.add_argument("--ttl", type=int, default=300)
    p_lck.add_argument("--release", action="store_true")
    p_lck.add_argument("--force", action="store_true")
    add_format_arg(p_lck)
    p_lck.set_defaults(fn=cmd_lock)

    p_ibx = sub.add_parser("inbox", help="read unread messages for an agent")
    p_ibx.add_argument("--agent", required=True)
    p_ibx.add_argument("--peek", action="store_true")
    p_ibx.add_argument("--include-self", action="store_true")
    p_ibx.add_argument("--kind", choices=sorted(BUS_KINDS))
    p_ibx.add_argument("--limit", type=int, default=50)
    add_format_arg(p_ibx)
    p_ibx.set_defaults(fn=cmd_inbox)

    p_sta = sub.add_parser("status", help="show active claims, locks, and last 20 messages")
    add_format_arg(p_sta)
    p_sta.set_defaults(fn=cmd_status)

    p_gc = sub.add_parser("gc", help="expire stale claims/locks and optionally compact")
    p_gc.add_argument("--heartbeat-ttl", type=int, default=180)
    p_gc.add_argument("--compact", action="store_true")
    add_format_arg(p_gc)
    p_gc.set_defaults(fn=cmd_gc)

    return p


def main(argv=None) -> int:
    ns = build_parser().parse_args(argv)
    return cli_run(ns, ns.fn, _human)


if __name__ == "__main__":
    raise SystemExit(main())
