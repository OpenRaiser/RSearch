"""Regression tests for proposal decisions and Flower's project-scoped inspection policy."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import rsearch_gov as gov


class GovernanceTransitions(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / "project with space"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ))
        for key in ("RSEARCH_ROLE", "RSEARCH_RUN", "RSEARCH_DIR"):
            os.environ.pop(key, None)
        gov.init_rules(self.root)

    def managed(self, role="flower", root=None):
        root = root or self.root
        return patch.dict(os.environ, RSEARCH_ROLE=role, RSEARCH_RUN=gov.run_id(root), RSEARCH_DIR=str(root))

    def propose(self, target="worker"):
        return gov.propose(self.root, target, "Release resources", "Timestamps for the next handoff.")["id"]

    def apply(self, pid, target="worker", **kwargs):
        return gov.apply_rule(self.root, target, proposal_id=pid, summary="handoff", **(kwargs or {"append": "New clause."}))

    def snapshot(self):
        return {p.name: p.read_bytes() for p in Path(gov.rules_dir(self.root)).iterdir() if not p.name.startswith(".")}

    def guard(self, tool, **args):
        return gov.flower_guard(self.root, {"hook_event_name": "PreToolUse", "cwd": str(self.root),
                                           "tool_name": tool, "tool_input": args})

    def test_refused_apply_never_publishes(self):
        pid = self.propose()
        before = self.snapshot()
        for bad, target in (("P-999", "worker"), ("P-wrong", "worker"), ("", "worker"), (pid, "advisor")):
            with self.subTest(pid=bad, target=target), self.assertRaises(gov.GovError):
                self.apply(bad, target)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(gov.gov_status(self.root)["open_proposals"], [pid])

    def test_only_all_proposed_targets_make_a_proposal_verifiable(self):
        pid = self.propose("both")
        self.apply(pid, "advisor")
        p, = gov.list_proposals(self.root, "open")
        self.assertEqual(p["applied_targets"], "advisor")
        before = self.snapshot()
        for refused in (lambda: self.apply(pid, "advisor"), lambda: self.apply(pid, "flower"),
                        lambda: gov.reject_proposal(self.root, pid, "stale decision"),
                        lambda: gov.verify_proposal(self.root, pid, "effective", "one sample")):
            with self.assertRaises(gov.GovError):
                refused()
        self.assertEqual(before, self.snapshot())
        self.apply(pid, "worker")
        p, = gov.list_proposals(self.root, "applied")
        self.assertEqual((p["applied_targets"], p["applied_version"]), ("advisor,worker", "v2,v3"))
        with self.managed():
            gov.verify_proposal(self.root, pid, "effective", "B->D: 2 min")
        with self.assertRaises(gov.GovError):
            gov.reject_proposal(self.root, pid, "stale")
        with self.assertRaises(gov.GovError):
            self.apply(pid)
        self.assertEqual(gov.list_proposals(self.root, "verified")[0]["id"], pid)

    def test_competing_decisions_have_one_winner(self):
        pid = self.propose()
        barrier = threading.Barrier(2)

        def decide(f):
            barrier.wait(timeout=5)
            try:
                f()
                return True
            except gov.GovError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(decide, (lambda: self.apply(pid), lambda: gov.reject_proposal(self.root, pid, "defer"))))
        self.assertEqual(sum(outcomes), 1)
        status = gov.list_proposals(self.root)[0]["status"]
        self.assertEqual(gov.read_rule_version(self.root)["version"], {"applied": 2, "rejected": 1}[status])

    def test_only_main_initializes_and_managed_writes_are_local(self):
        pid = self.propose()
        self.apply(pid)
        before = self.snapshot()
        for role in ("worker", "worker-infer", "advisor", "flower"):
            with self.managed(role), self.assertRaises(gov.GovError):
                gov.init_rules(self.root, force=True)
        other = self.root.parent / "other"
        other.mkdir()
        with self.managed(root=other):
            for refused in (lambda: self.propose(), lambda: gov.record_ack(self.root, "flower"),
                            lambda: gov.verify_proposal(self.root, pid, "effective", "wrong project")):
                with self.assertRaises(gov.GovError):
                    refused()
        with self.managed(), patch.dict(os.environ, RSEARCH_RUN="old"), self.assertRaises(gov.GovError):
            self.propose()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(len(gov.list_proposals(self.root)), 1)

    def test_literal_queries_and_evidence_are_distinct_from_shell_syntax(self):
        run = str(BIN / "rsearch-run")
        cli = str(BIN / "rsearch-gov")
        root = str(self.root)
        for argv in ([run, root, "--status", "--json"], [str(BIN / "rsearch-search"), "candidates", root, "--batch", "B-1"],
                     [str(BIN / "wf-trace"), root], [cli, "propose", root, "--target", "worker", "--title", "apply",
                      "--body", "It's feedback: verify B->D"],
                     [cli, "verify", root, "P-001", "--verdict", "effective", "--evidence", "B->D improved"]):
            self.guard("Bash", command=shlex.join(argv))
        self.guard("Bash", command='nvidia-smi && ps aux | grep "python"')
        for cmd in (shlex.join([run, root, "--stop"]), "unregistered-receipt-helper --status",
                    "ps > " + shlex.quote(str(self.root / "sample.txt"))):
            with self.subTest(cmd=cmd), self.assertRaises(gov.GovError):
                self.guard("Bash", command=cmd)

    def test_platform_queries_are_exact_read_only_registrations(self):
        query = ["/opt/platform/bin/queue", "status", "--json"]
        path = Path(gov.rules_dir(self.root)) / "flower-queries.json"
        with self.assertRaises(gov.GovError):
            self.guard("Bash", command=shlex.join(query))
        path.write_text(json.dumps([query]), encoding="utf-8")
        self.guard("Bash", command=shlex.join(query))
        with self.assertRaises(gov.GovError):
            self.guard("Bash", command=shlex.join(query + ["--extra"]))

    def test_journals_and_drafts_are_not_decision_records(self):
        pdir = Path(gov.proposals_dir(self.root))
        for tool in ("Write", "Edit"):
            self.guard(tool, file_path=str(self.root / ".rsearch" / "FLOWER.md"))
            self.guard(tool, file_path=str(pdir / "drafts" / "timeline.md"))
            with self.assertRaises(gov.GovError):
                self.guard(tool, file_path=str(pdir / "P-001.md"))
        (self.root / "OKR.md").touch()  # legacy brief points at the root journal
        self.guard("Write", file_path=str(self.root / "FLOWER.md"))
        with self.assertRaises(gov.GovError):
            self.guard("Write", file_path=str(self.root / "OKR.md"))

    def test_forced_reset_keeps_revision_ids_and_history(self):
        pid = self.propose()
        self.apply(pid)  # v2
        self.assertEqual(gov.init_rules(self.root, force=True)["version"], 3)
        self.assertEqual(self.apply(None)["version"], 4)
        self.assertEqual(gov.list_proposals(self.root)[0]["applied_version"], "v2")
        history = (Path(gov.rules_dir(self.root)) / "changelog.md").read_text()
        self.assertIn(f"`worker` [{pid}]", history)
        self.assertIn("reset rules to templates", history)

    def test_decisions_preserve_full_evidence_and_reject_oversized_imports(self):
        source = self.root / "evidence.md"
        end = "END-OF-EVIDENCE"
        limit = 4 << 20
        source.write_text("x" * (limit - len(end)) + end, encoding="utf-8")
        pid = gov.propose(self.root, "worker", "timings", gov._read_input(source))["id"]
        gov.reject_proposal(self.root, pid, "duplicate")
        self.assertIn(end, Path(gov.proposal_path(self.root, pid)).read_text())
        with source.open("a") as f:
            f.write("!")
        with self.assertRaisesRegex(gov.GovError, "4 MiB"):
            gov._read_input(source)

    def test_failed_publications_and_verifications_roll_back(self):
        pid = self.propose()
        path = Path(gov.proposal_path(self.root, pid))
        replace = os.replace

        def fail_destination(target):
            def replace_unless_target(src, dst):
                if Path(dst) == target:
                    raise OSError("simulated unavailable destination")
                return replace(src, dst)
            return patch.object(gov.os, "replace", side_effect=replace_unless_target)

        before = self.snapshot(), path.read_bytes()
        with fail_destination(Path(gov.version_path(self.root))), self.assertRaises(OSError):
            self.apply(pid)
        self.assertEqual((self.snapshot(), path.read_bytes()), before)
        self.apply(pid)
        before = self.snapshot(), path.read_bytes()
        with fail_destination(path), self.assertRaises(OSError):
            gov.verify_proposal(self.root, pid, "effective", "timed handoff")
        self.assertEqual((self.snapshot(), path.read_bytes()), before)
        gov.verify_proposal(self.root, pid, "effective", "timed handoff")
        self.assertEqual(path.read_text().count("timed handoff"), 1)

    def test_invalid_listed_identity_and_empty_amendment_are_not_actionable(self):
        pid = self.propose()
        pdir = Path(gov.proposals_dir(self.root))
        copied = (pdir / f"{pid}.md").read_bytes()
        for name in ("P-1.md", "P-002.md"):
            (pdir / name).write_bytes(copied)
        self.assertEqual([p["id"] for p in gov.list_proposals(self.root, "open")], [pid])
        self.assertEqual([p["id"] for p in gov.list_proposals(self.root, "invalid")], ["P-002"])
        with self.assertRaises(gov.GovError):
            self.apply("P-002")
        with self.assertRaises(gov.GovError):
            self.apply(pid, append="  \n ")
        self.assertEqual(gov.read_rule_version(self.root)["version"], 1)

    def test_governed_destinations_use_plain_directories_and_roles(self):
        pdir = Path(gov.proposals_dir(self.root))
        moved = self.root / "old proposals"
        pdir.rename(moved)
        pdir.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(gov.GovError):
            self.propose()
        self.assertEqual(list(moved.glob("P-*.md")), [])
        with self.assertRaises(gov.GovError):
            gov.ack_path(self.root, "worker-not/a-role")


if __name__ == "__main__":
    unittest.main()
