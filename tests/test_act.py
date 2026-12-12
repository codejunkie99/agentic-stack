"""Tests for .agent/act/act.py (v0.20 §2.8 background autonomous actions)."""
import datetime
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".agent" / "tools"))
sys.path.insert(0, str(ROOT / ".agent" / "act"))

import act  # noqa: E402
from _cli import CliError  # noqa: E402


class BackgroundActionsTest(unittest.TestCase):
    def _setup_agent(self, tmp: str, policy_text: str | None = None) -> Path:
        agent_root = Path(tmp) / ".agent"
        (agent_root / "act" / "proposals").mkdir(parents=True)
        (agent_root / "loops").mkdir(parents=True)
        shutil.copy2(ROOT / ".agent" / "loops" / "daily-triage.json", agent_root / "loops" / "daily-triage.json")
        if policy_text is None:
            shutil.copy2(ROOT / ".agent" / "act" / "policies.yaml", agent_root / "act" / "policies.yaml")
        else:
            (agent_root / "act" / "policies.yaml").write_text(policy_text, encoding="utf-8")
        return agent_root

    def _ns(self, agent_root: Path, **kwargs):
        defaults = {"agent_root": str(agent_root), "format": "json"}
        defaults.update(kwargs)
        return act.argparse.Namespace(**defaults)

    def test_simulate_is_pure_dry_run_and_run_once_never_edits_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = self._setup_agent(tmp)
            target_file = Path(tmp) / "skills" / "propose_skill_rewrite" / "SKILL.md"
            target_file.parent.mkdir(parents=True)
            target_file.write_text("original content\n", encoding="utf-8")

            sim = act.cmd_simulate(self._ns(agent_root, action_id="propose_skill_rewrite", target=None))
            self.assertTrue(sim["dry_run"])
            self.assertEqual(list((agent_root / "act" / "proposals").glob("*.json")), [])

            res = act.cmd_run_once(
                self._ns(
                    agent_root,
                    action="propose_skill_rewrite",
                    target="skills/propose_skill_rewrite/SKILL.md",
                    patch_file=None,
                    rationale="Failed 4x in 14d",
                    evidence=["memory/episodic/2026-08-01.jsonl#L88"],
                )
            )
            prop = res["proposal"]
            self.assertEqual(prop["status"], "pending")
            self.assertEqual(target_file.read_text(encoding="utf-8"), "original content\n")
            self.assertTrue(Path(res["episodic_record"]).is_file())
            if act.bus_mod is not None:
                self.assertTrue((agent_root / "bus" / "messages.jsonl").is_file())

    def test_l1_autonomy_gate_rejects_l2_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = self._setup_agent(
                tmp,
                policy_text=(
                    "allowed_actions:\n"
                    "  - id: bad_mutator\n"
                    "    loop: mutating-loop\n"
                    "    ttl: 1d\n"
                ),
            )
            (agent_root / "loops" / "mutating-loop.json").write_text(
                json.dumps({"autonomy": "L2"}), encoding="utf-8"
            )
            with self.assertRaises(CliError) as ctx:
                act.cmd_simulate(self._ns(agent_root, action_id="bad_mutator", target=None))
            self.assertEqual(ctx.exception.type, "permission")

    def test_daily_quota_and_digest_bound_approval_and_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = self._setup_agent(
                tmp,
                policy_text=(
                    "allowed_actions:\n"
                    "  - id: capped_action\n"
                    "    loop: daily-triage\n"
                    "    ttl: 7d\n"
                    "    budget: { max_runs_per_day: 2 }\n"
                ),
            )
            r1 = act.cmd_run_once(
                self._ns(agent_root, action="capped_action", target=None, patch_file=None, rationale=None, evidence=None)
            )["proposal"]
            r2 = act.cmd_run_once(
                self._ns(agent_root, action="capped_action", target=None, patch_file=None, rationale=None, evidence=None)
            )["proposal"]

            with self.assertRaises(CliError) as ctx:
                act.cmd_run_once(
                    self._ns(agent_root, action="capped_action", target=None, patch_file=None, rationale=None, evidence=None)
                )
            self.assertEqual(ctx.exception.type, "rate_limit")

            # Tamper check / wrong expected sha fails
            with self.assertRaises(CliError):
                act.cmd_approve(
                    self._ns(agent_root, proposal_id=r1["proposal_id"], actor="human", expected_sha256="0" * 64, apply=False, no_apply=True)
                )

            app = act.cmd_approve(
                self._ns(agent_root, proposal_id=r1["proposal_id"], actor="human", expected_sha256=r1["patch_sha256"], apply=False, no_apply=True)
            )
            self.assertEqual(app["proposal"]["status"], "approved")
            self.assertTrue(Path(app["dream_candidate"]).is_file())

            rej = act.cmd_reject(
                self._ns(agent_root, proposal_id=r2["proposal_id"], actor="human", reason="not needed")
            )
            self.assertEqual(rej["proposal"]["status"], "rejected")
            self.assertTrue(Path(rej["dream_candidate"]).is_file())

    def test_ttl_auto_expires_pending_proposals(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = self._setup_agent(tmp)
            prop = act.cmd_run_once(
                self._ns(agent_root, action="rerun_failed_tests", target=None, patch_file=None, rationale=None, evidence=None)
            )["proposal"]
            pfile = agent_root / "act" / "proposals" / f"{prop['proposal_id']}.json"
            data = json.loads(pfile.read_text(encoding="utf-8"))
            data["expires_at"] = act._iso(act._now_dt() - datetime.timedelta(seconds=60))
            pfile.write_text(json.dumps(data), encoding="utf-8")

            listed = act.cmd_list_proposals(self._ns(agent_root, status="expired"))
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["proposals"][0]["decision_reason"], "expired")

            with self.assertRaises(CliError):
                act.cmd_approve(
                    self._ns(agent_root, proposal_id=prop["proposal_id"], actor="human", expected_sha256=None, apply=False, no_apply=True)
                )

    def test_rejects_proposal_id_and_diff_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_root = self._setup_agent(tmp)
            with self.assertRaises(CliError) as ctx:
                act.cmd_approve(
                    self._ns(agent_root, proposal_id="../../escape", actor="human", expected_sha256=None, apply=False, no_apply=True)
                )
            self.assertEqual(ctx.exception.type, "invalid_args")

            prop = act.cmd_run_once(
                self._ns(agent_root, action="rerun_failed_tests", target=None, patch_file=None, rationale=None, evidence=None)
            )["proposal"]
            pfile = agent_root / "act" / "proposals" / f"{prop['proposal_id']}.json"
            data = json.loads(pfile.read_text(encoding="utf-8"))
            outside = Path(tmp) / "outside.patch"
            outside.write_text("bad", encoding="utf-8")
            data["diff_path"] = str(outside)
            pfile.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(CliError) as ctx2:
                act.cmd_approve(
                    self._ns(agent_root, proposal_id=prop["proposal_id"], actor="human", expected_sha256=None, apply=False, no_apply=True)
                )
            self.assertEqual(ctx2.exception.type, "permission")


if __name__ == "__main__":
    unittest.main()
