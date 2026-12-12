"""Tests for .agent/tools/bus.py (v0.20 §2.2 multi-agent bus)."""
import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".agent" / "tools"))

import bus  # noqa: E402
from _cli import CliError  # noqa: E402


class MultiAgentBusTest(unittest.TestCase):
    def _ns(self, agent_root: Path, **kwargs):
        defaults = {"agent_root": str(agent_root), "format": "json"}
        defaults.update(kwargs)
        return bus.argparse.Namespace(**defaults)

    def test_privacy_whitelist_and_payload_ref_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = Path(tmp) / ".agent"
            payload_src = Path(tmp) / "result.json"
            payload_src.write_text(
                json.dumps({"summary": "ok", "token": "sk-supersecretkey1234567890"}),
                encoding="utf-8",
            )
            # result without payload must fail
            with self.assertRaises(CliError):
                bus.cmd_post(
                    self._ns(agent_root, kind="result", subject="plan:p1:sg_1", sender="a1", payload=None, correlates_with=None, ttl=None)
                )

            res = bus.cmd_post(
                self._ns(
                    agent_root,
                    kind="result",
                    subject="plan:p1:sg_1",
                    sender="a1",
                    payload=f"@{payload_src}",
                    correlates_with="m_000",
                    ttl=600,
                )
            )
            msg = res["message"]
            self.assertTrue(set(msg.keys()).issubset(bus.BUS_MESSAGE_FIELDS))
            self.assertNotIn("payload", msg)
            self.assertIn("payload_ref", msg)

            artifact = Path(tmp) / msg["payload_ref"]
            self.assertTrue(artifact.is_file())
            text = artifact.read_text(encoding="utf-8")
            self.assertNotIn("sk-supersecretkey1234567890", text)
            self.assertIn("_REDACTED", text)

    def test_announce_and_inbox_cursor_advancement(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = Path(tmp) / ".agent"
            bus.cmd_announce(self._ns(agent_root, agent="claude:host_a", role="lead", capabilities=["plan"]))
            bus.cmd_announce(self._ns(agent_root, agent="codex:host_b", role="worker", capabilities=["test"]))
            bus.cmd_post(
                self._ns(agent_root, kind="notice", subject="ci:green", sender="codex:host_b", payload=None, correlates_with=None, ttl=None)
            )

            peek = bus.cmd_inbox(self._ns(agent_root, agent="claude:host_a", peek=True, include_self=False, kind=None, limit=50))
            self.assertEqual(len(peek["messages"]), 2)

            read1 = bus.cmd_inbox(self._ns(agent_root, agent="claude:host_a", peek=False, include_self=False, kind=None, limit=50))
            self.assertEqual(len(read1["messages"]), 2)

            read2 = bus.cmd_inbox(self._ns(agent_root, agent="claude:host_a", peek=False, include_self=False, kind=None, limit=50))
            self.assertEqual(len(read2["messages"]), 0)

    def test_atomic_claim_fence_and_heartbeat_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = Path(tmp) / ".agent"
            c1 = bus.cmd_claim(
                self._ns(
                    agent_root,
                    subject="plan:p1:sg_1",
                    agent="agent_a",
                    ttl=1800,
                    source_ref="v0.20.1",
                    expected_base_sha="7e09800",
                )
            )["claim"]

            # Double pick must fail with conflict
            with self.assertRaises(CliError) as ctx:
                bus.cmd_claim(
                    self._ns(agent_root, subject="plan:p1:sg_1", agent="agent_b", ttl=1800, source_ref=None, expected_base_sha=None)
                )
            self.assertEqual(ctx.exception.type, "conflict")

            # Wrong release fence must fail
            with self.assertRaises(CliError):
                bus.cmd_release(
                    self._ns(agent_root, claim_id=c1["claim_id"], agent="agent_a", expected_granted_at="1999-01-01T00:00:00Z", steal=False, reason=None)
                )

            # Wrong holder without --steal must fail
            with self.assertRaises(CliError):
                bus.cmd_release(
                    self._ns(agent_root, claim_id=c1["claim_id"], agent="agent_b", expected_granted_at=None, steal=False, reason=None)
                )

            # Backdate last_heartbeat_at by 4 minutes (> 180s) and run gc
            claims_path = agent_root / "bus" / "claims.jsonl"
            stale = dict(c1)
            stale["last_heartbeat_at"] = bus._iso(bus._now_dt() - datetime.timedelta(seconds=240))
            claims_path.write_text(json.dumps(stale) + "\n", encoding="utf-8")

            gc_res = bus.cmd_gc(self._ns(agent_root, heartbeat_ttl=180, compact=True))
            self.assertEqual(gc_res["expired_claims"], [c1["claim_id"]])

            # Now agent_b can claim the subject
            c2 = bus.cmd_claim(
                self._ns(agent_root, subject="plan:p1:sg_1", agent="agent_b", ttl=1800, source_ref=None, expected_base_sha=None)
            )["claim"]
            self.assertEqual(c2["holder"], "agent_b")

            # Clean release with exact granted_at fence
            rel = bus.cmd_release(
                self._ns(agent_root, claim_id=c2["claim_id"], agent="agent_b", expected_granted_at=c2["granted_at"], steal=False, reason="done")
            )["claim"]
            self.assertEqual(rel["status"], "released")

    def test_advisory_lock_conflict_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = Path(tmp) / ".agent"
            bus.cmd_lock(self._ns(agent_root, resource="package.json", agent="a1", ttl=300, release=False, force=False))
            with self.assertRaises(CliError):
                bus.cmd_lock(self._ns(agent_root, resource="package.json", agent="a2", ttl=300, release=False, force=False))
            bus.cmd_lock(self._ns(agent_root, resource="package.json", agent="a1", ttl=300, release=True, force=False))
            l2 = bus.cmd_lock(self._ns(agent_root, resource="package.json", agent="a2", ttl=300, release=False, force=False))
            self.assertEqual(l2["lock"]["holder"], "a2")


if __name__ == "__main__":
    unittest.main()
