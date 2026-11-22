"""Regression tests for okr-check (third version). Run: python3.12 -B tests/test_okr.py

Every test works in a fresh directory under $OKR_TEST_ROOT (default: a new mkdtemp). Nothing is deleted.
"""
import json, os, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(HERE, "..", "bin", "okr-check")
PY = os.environ.get("OKR_TEST_PY", sys.executable)
BASE = os.environ.get("OKR_TEST_ROOT") or tempfile.mkdtemp(prefix="okr-v3-tests-")
os.makedirs(BASE, exist_ok=True)

RULES = "\n## Rules\n- stall: 3\n- budget: 2h\n"
KR1 = "# OKR\n\n## Objective\nCount things.\n\n## KR1 files exist\n- check: `ls data | wc -l`\n- target: >= 3\n"
OKR = KR1 + RULES


class Case(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp(prefix=self._testMethodName[:40] + "-", dir=BASE)
        self.home = os.path.join(self.top, "home")
        self.root = os.path.join(self.top, "run")
        os.makedirs(os.path.join(self.root, "data"))

    def put(self, rel, text, base=None):
        p = os.path.join(base or self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def get(self, rel, base=None):
        with open(os.path.join(base or self.root, rel), encoding="utf-8") as f:
            return f.read()

    def run_(self, *args, role=None, stdin=None, home=None):
        e = dict(os.environ, RSEARCH_HOME=home or self.home)
        e.pop("RSEARCH_ROLE", None)
        if role:
            e["RSEARCH_ROLE"] = role
        p = subprocess.run([PY, "-B", BIN] + list(args), input=stdin, env=e, cwd=self.top,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=120)
        return p.returncode, p.stdout, p.stderr

    def check(self):
        return self.run_(self.root)

    def lock(self, *flags, role=None):
        return self.run_("lock", self.root, *flags, role=role)

    def stop(self, payload=None):
        code, out, err = self.run_("hook", "stop", "--dir", self.root, role="worker",
                                   stdin=json.dumps(payload or {"hook_event_name": "Stop"}))
        return code, err

    def status(self):
        return self.check()[1].strip().splitlines()[-1]

    def rh(self):
        runs = os.path.join(self.home, "runs")
        return os.path.join(runs, os.listdir(runs)[0])

    def state(self):
        with open(os.path.join(self.rh(), "state.json"), encoding="utf-8") as f:
            return json.load(f)

    def set_state(self, **kw):
        st = self.state()
        st.update(kw)
        with open(os.path.join(self.rh(), "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)

    def events(self):
        return self.get("events.log", self.rh())

    def draft(self, rel, text):
        self.put(rel, text, os.path.join(self.rh(), "draft"))

    def fill(self, n=3):
        for i in range(n):
            self.put("data/f%d" % i, "x")


class Parser(Case):
    def bad(self, text, needle, rules=RULES):
        self.put("OKR.md", text + rules)
        code, out, err = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("STALLED", out)
        self.assertIn(needle, out)
        code, out, err = self.lock()
        self.assertNotEqual(code, 0)
        self.assertIn("Nothing was locked", err)
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")) and os.path.exists(os.path.join(self.rh(), "current")))

    def test_empty_check_is_an_error(self):
        self.bad("## KR1 x\n- timeout: 5\n", "no check command")
        self.bad("## KR1 x\n- check: ``\n", "no check command")

    def test_zero_kr_is_an_error(self):
        self.bad("# OKR\n## Objective\nnothing\n", "no KR found")

    def test_bad_headings_are_errors(self):
        for h in ("## KR 1 x", "##KR1 x", "### KR1 x", "## KR1：x", "## KR1", "# KR2 y", "## kr1 x"):
            self.bad("%s\n- check: `true`\n\n## KR9 ok\n- check: `true`\n" % h, "bad KR heading")

    def test_subheading_does_not_cut_fields(self):
        self.put("OKR.md", "## KR1 x\n### Notes\ntext\n- check: `echo 2`\n- target: >= 3\n" + RULES)
        self.assertIn("| 2 | >= 3 | no |", self.check()[1])

    def test_code_fence_is_ignored(self):
        self.put("OKR.md", "## KR1 x\n- check: `true`\n\n```\n## KR2 example\n- check: `false`\n```\n" + RULES)
        code, out, _ = self.check()
        self.assertIn("STATUS: DONE", out)
        self.assertNotIn("KR2", out)

    def test_target_syntax(self):
        for t in ("80", "= 80", ">= 1e3", ">= 1,000", "about 5", ">= 5 or more"):
            self.bad("## KR1 x\n- check: `echo 99999`\n- target: %s\n" % t, "target")
        self.put("OKR.md", "## KR1 x\n- check: `echo 10`\n- target: ≥ 10\n" + RULES)
        self.assertIn("STATUS: DONE", self.check()[1])

    def test_field_names(self):
        self.bad("## KR1 x\n- checks: `true`\n", "unknown field")
        self.bad("## KR1 x\n- check: `true`\n- tagret: >= 1\n", "unknown field")
        self.bad("## KR1 x\n- check: `true`\n- check: `false`\n", "given twice")
        self.put("OKR.md", "﻿## KR1 x\r\n* Check: `echo 1`\r\n  - Target: >= 2\r\n" + RULES)
        self.assertIn("| 1 | >= 2 | no |", self.check()[1])
        self.put("OKR.md", "## KR1 x\nProse with a full-width colon works。A sentence with a colon: fine.\n- check: `true`\n" + RULES)
        self.assertIn("STATUS: DONE", self.check()[1])
        self.bad("## KR1 x\n- check: `echo 1`\ntagret: >= 80\n", "unknown field")
        self.put("OKR.md", "## KR1 x\n- check: `echo 1`\n- **target**: >= 80\n" + RULES)
        self.assertIn("| 1 | >= 80 | no |", self.check()[1])
        self.put("OKR.md", "## KR1 x\ncheck: `ls data_dir/* 2>/dev/null | wc -l`\n**target**: >= 80\n" + RULES)
        self.assertIn("| 0 | >= 80 | no |", self.check()[1])

    def test_duplicate_id(self):
        self.bad("## KR1 a\n- check: `true`\n## KR1 b\n- check: `true`\n", "appears 2 times")

    def test_rules(self):
        kr = "## KR1 a\n- check: `true`\n"
        self.bad(kr, "whole number", "\n## Rules\n- budget: 2h\n- stall: three\n")
        self.bad(kr, "budget", "\n## Rules\n- budget: 2 days\n")
        self.bad(kr, "unknown field", "\n## Rules\n- budget: 2h\n- stal: 3\n")
        for ok_rules in ("\n## Rules\n- stall: 3\n", ""):
            self.put("OKR.md", kr + ok_rules)
            code, out, _ = self.check()
            self.assertEqual(code, 0, out)
            self.assertIn("STATUS: DONE", out)
        self.bad(kr, "use 1 to 8", "\n## Rules\n- budget: 2h\n- stall: 9\n")
        self.bad(kr, "patience", "\n## Rules\n- budget: 2h\n- patience: soon\n")
        self.bad("## KR1 a\n- check: `true`\n- timeout: 1200\n## KR2 b\n- check: `true`\n- timeout: 400\n", "add up to 1600")

    def test_working_directory_script_is_refused(self):
        for cmd in ("python3.12 okr/kr.py", "./okr/kr.sh", 'bash "$PWD/okr/x.sh"', 'bash "$(pwd)/okr/x.sh"',
                    'bash "$RSEARCH_DIR/okr/x.sh"', "bash /abs/run/okr/x.sh"):
            self.bad("## KR1 a\n- check: `%s`\n" % cmd, "$OKR_DIR")

    def test_look_alike_names_are_not_skipped(self):
        self.put("OKR.md", "## KR1 files\n- check: `ls data | wc -l`\n- ｔａｒｇｅｔ: >= 3\n" + RULES)
        self.assertIn("| 0 | >= 3 | no |", self.check()[1])
        self.put("OKR.md", "## KR1 files\n- check: `ls data | wc -l`\n- tar\u200bget: >= 3\n" + RULES)
        self.assertIn("| 0 | >= 3 | no |", self.check()[1])
        self.bad("## KR1 x\n- check: `true`\n- Notes: this line has a colon\n", "unknown field")
        for h in ("## **KR2** unfinished", "## KR-2 x", "## KR.2 x", "> ## KR2 x", "## KR② x", "## `KR2` x"):
            self.bad("## KR1 done\n- check: `true`\n\n%s\n- check: `false`\n" % h, "bad KR heading")

    def test_other_list_marks_and_top_headings(self):
        kr = "## KR1 files\n- check: `ls data | wc -l`\n"
        for mark in ("1. ", "2) ", "• ", "> - ", "> "):
            self.put("OKR.md", kr + mark + "target: >= 3\n" + RULES)
            self.assertIn("| 0 | >= 3 | no |", self.check()[1], mark)
            self.put("OKR.md", kr + "\n## Rules\n- budget: 2h\n" + mark + "review: 2\n")
            self.assertIn("review 2 rounds", self.get("STATUS.md") if self.check() else "", mark)
        self.bad(kr + "- target: >= 3\n\n# Notes\n- closed: confirmed by hand\n", "outside its section")
        self.bad(kr + "- target: >= 3\n\n# Notes\n- wait: someone else\n", "outside its section")
        self.bad("## KR1 x\n- check: `true`\n", "whole number", "\n## Rules\n- budget: 2h\n- review: ²\n")
        self.bad("## KR1 x\n- check: `true`\n- timeout: ²\n", "timeout")

    def test_comments_and_fences(self):
        self.put("OKR.md", "## KR1 hard\n- check: `false`\n\n<!--\n- closed: commented out\n-->\n" + RULES)
        self.assertIn("STATUS: WORKING", self.check()[1])
        self.bad("## KR1 a\n- check: `true`\n<!-- open\n", "HTML comment is not closed")
        self.bad("## KR1 done\n- check: `true`\n\n```\n## KR2 unfinished\n- check: `false`\n", "code fence is not closed", "")

    def test_rule_headings_and_stray_fields(self):
        kr = "## KR1 x\n- check: `true`\n"
        for head in ("## Rules:", "## **规则**", "## Rules (stop conditions)", "## Rules"):
            self.put("OKR.md", kr + "\n%s\n- budget: 2h\n- review: 2\n" % head)
            self.assertIn("STATUS: REVIEW", self.check()[1], head)
        self.bad(kr, "outside its section", "\n## Rules & constraints\n- budget: 2h\n- review: 2\n")
        self.bad("# OKR\n- check: `true`\n\n" + kr, "outside its section")

    def test_table_escapes_pipes(self):
        self.put("OKR.md", "## KR1 a | b\n- check: `false`\n- wait: remote | eval\n" + RULES)
        row = [l for l in self.check()[1].splitlines() if l.startswith("| KR1")][0]
        self.assertEqual(row.replace("\\|", "").count("|"), 7, row)


class Values(Case):
    def value(self, cmd, target=">= 1"):
        self.put("OKR.md", "## KR1 x\n- check: `%s`\n%s" % (cmd, ("- target: %s\n" % target) if target else "") + RULES)
        out = self.check()[1]
        return [c.strip() for c in [l for l in out.splitlines() if l.startswith("| KR1")][0].split("|")][3:6]

    def test_exit_code_counts_with_a_target(self):
        self.assertEqual(self.value("echo 99; exit 3"), ["exit 3", ">= 1", "no"])

    def test_number_must_be_alone_on_the_last_line(self):
        self.assertEqual(self.value("echo 85")[0], "85")
        self.assertEqual(self.value("echo junk; echo ' 7.5 '")[0], "7.5")
        for cmd in ("echo '8 passed, 2 failed'", "echo 'mmu score: 76.2 (job eval-1001)'", "echo 1e3", "echo +5",
                    "echo 2,000,000", "echo 11; echo 'warning: cache miss'", "echo 'acc 0.65 (n=40)'", "true",
                    "echo nan", "echo inf", "echo 5."):
            self.assertEqual(self.value(cmd)[0], "no number", cmd)

    def test_stderr_does_not_change_the_value(self):
        self.assertEqual(self.value("echo 85; echo 'warning: 3 samples skipped' >&2")[0], "85")

    def test_pass_type(self):
        self.assertEqual(self.value("true", None), ["pass", "command exit code 0", "yes"])
        self.assertEqual(self.value("exit 7", None), ["exit 7", "command exit code 0", "no"])

    def test_timeout_kills_the_whole_group(self):
        self.put("OKR.md", "## KR1 x\n- check: `(sleep 30 &) ; sleep 30; echo 5`\n- target: >= 1\n- timeout: 1\n" + RULES)
        t = time.time()
        out = self.check()[1]
        self.assertLess(time.time() - t, 10)
        self.assertIn("| timeout |", out)

    def test_negative_and_float_targets(self):
        self.assertEqual(self.value("echo -3", "<= -2")[2], "yes")
        self.assertEqual(self.value("echo 0.71", "> 0.7")[2], "yes")

    def test_exit_code_of_the_command_line(self):
        self.put("OKR.md", OKR)
        code, out, _ = self.check()
        self.assertEqual(code, 0)
        self.assertIn("STATUS: WORKING", out)


class Gate(Case):
    def test_overlapping_locks_publish_one_version_for_the_same_draft(self):
        import runpy
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest.mock import patch

        self.put("OKR.md", OKR)
        self.assertEqual(self.lock()[0], 0)
        self.draft("OKR.md", OKR.replace(">= 3", ">= 4"))
        with patch.object(sys, "path", [os.path.dirname(BIN), *sys.path]):
            gate = runpy.run_path(BIN)
        enter = gate["Locked"].__enter__
        ready = Barrier(2, timeout=10)

        def enter_together(lock):
            ready.wait()  # Neither caller can publish until both have reached the lock.
            return enter(lock)

        with patch.dict(os.environ, RSEARCH_HOME=self.home), patch.object(gate["Locked"], "__enter__", enter_together):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(gate["lock"], [self.root, self.root])), [0, 0])
        self.assertEqual(self.get("current", self.rh()).strip(), "2")
        self.assertEqual(sorted(os.listdir(os.path.join(self.rh(), "gates"))), ["1", "2"])

    def test_worker_cannot_lock_or_accept(self):
        self.put("OKR.md", OKR)
        self.assertEqual(self.lock(role="worker")[0], 4)
        self.assertEqual(self.run_("accept", self.root, role="worker")[0], 4)
        self.assertFalse(os.path.exists(os.path.join(self.home, "runs")))

    def test_working_directory_edits_have_no_effect(self):
        self.put("okr/n.sh", "echo 0\n")
        self.put("OKR.md", KR1 + "\n## KR2 script\n- check: `bash \"$OKR_DIR/n.sh\"`\n- target: >= 1\n" + RULES)
        code, out, _ = self.lock()
        self.assertEqual(code, 0, out)
        self.assertIn("edit the goal in", out)
        self.put("OKR.md", OKR.replace(">= 3", ">= 0"))
        self.put("okr/n.sh", "echo 9\n")
        out = self.check()[1]
        self.assertIn("| 0 | >= 3 | no |", out)
        self.assertIn("| KR2 | script | 0 | >= 1 | no |", out)
        self.assertIn(">= 3", self.get("OKR.md"))
        self.assertIn("restored", self.events())
        self.assertIn("nothing changed", self.lock()[1])

    def test_relock_reads_the_draft(self):
        self.put("okr/n.sh", "echo 0\n")
        self.put("OKR.md", OKR)
        self.lock()
        self.draft("OKR.md", OKR.replace(">= 3", ">= 2"))
        code, out, err = self.lock()
        self.assertNotEqual(code, 0)
        self.assertIn("looser", err)
        self.assertNotIn("--force", err)
        self.draft("OKR.md", OKR.replace("## KR1 files exist", "## KR7 other"))
        self.assertIn("KR1 was removed", self.lock()[2])
        self.draft("OKR.md", OKR.replace("- target: >= 3", "- target: >= 3\n- wait: someone else"))
        self.assertIn("became a wait KR", self.lock()[2])
        self.draft("OKR.md", KR1.replace(">= 3", ">= 4") + "\n## KR2 more\n- check: `bash \"$OKR_DIR/m.sh\"`\n" + RULES)
        self.draft("okr/m.sh", "exit 1\n")
        self.draft("okr/n.sh", "echo 1\n")
        code, out, _ = self.run_("try", self.root)
        self.assertIn("Nothing was locked", out)
        self.assertIn("change: KR2 added", out)
        self.assertIn("| KR1 | files exist | 0 | >= 4 | no |", out)
        fixed = os.path.join(self.top, "fixed")
        for i in range(4):
            self.put("data/f%d" % i, "x", fixed)
        self.assertIn("| KR1 | files exist | 4 | >= 4 | yes |", self.run_("try", self.root, fixed)[1])
        self.assertEqual(sorted(os.listdir(fixed)), ["data"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.rh(), "gates"))), ["1"])
        code, out, _ = self.lock()
        self.assertEqual(code, 0, out)
        for needle in ("KR1 target >= 3 -> >= 4", "KR2 added", "okr/m.sh added", "okr/n.sh changed"):
            self.assertIn(needle, out)
        self.assertIn(">= 4", self.get("OKR.md"))
        self.assertNotIn("restored", self.events())
        self.draft("OKR.md", KR1.replace(">= 3", ">= 1") + RULES)
        code, out, _ = self.run_("try", self.root)
        self.assertIn("REFUSED by lock: KR1 target >= 4 -> >= 1 (looser)", out)
        self.assertEqual(self.lock("--force")[0], 0)
        self.assertEqual(sorted(os.listdir(os.path.join(self.rh(), "gates"))), ["1", "2", "3"])
        self.assertIn("FORCED", self.events())

    def test_a_lock_cannot_make_the_goal_easier_by_other_means(self):
        self.put("okr/v.sh", "echo 0\n")
        base = "## KR1 verify\n- check: `bash \"$OKR_DIR/v.sh\"`\n- target: >= 5\n\n## KR2 remote\n- check: `cat r.txt`\n- target: >= 80\n- wait: remote\n"
        rules = "\n## Rules\n- stall: 3\n- budget: 48h\n- review: 2\n- patience: 2h\n"
        self.put("OKR.md", base + rules)
        self.lock()
        self.draft("OKR.md", base.replace('bash "$OKR_DIR/v.sh"', "echo 99") + rules)
        code, out, err = self.lock(role="advisor")
        self.assertNotEqual(code, 0)
        self.assertIn("KR1 would be met at once", err)
        self.draft("OKR.md", base + rules)
        self.draft("okr/v.sh", "echo 99\n")
        self.assertIn("KR1 would be met at once", self.lock(role="advisor")[2])
        self.draft("okr/v.sh", 'case "$OKR_DIR" in */draft/okr) echo 0;; *) echo 99;; esac\n')
        self.assertIn("| 0 | >= 5 | no |", self.run_("try", self.root)[1])
        self.assertIn("KR1 would be met at once", self.lock(role="advisor")[2])
        self.assertIn("STATUS: WORKING", self.status())
        self.draft("okr/v.sh", "echo 0\n")
        for weaker in ("- review: 0", "- stall: 8", "- patience: 9h"):
            name = weaker.split(":")[0]
            lines = [l for l in rules.splitlines() if not l.startswith(name + ":")] + [weaker]
            self.draft("OKR.md", base + "\n".join(lines) + "\n")
            code, out, err = self.lock(role="advisor")
            self.assertNotEqual(code, 0, weaker)
            self.assertIn("only the owner can weaken", err, weaker)
        self.assertIn("only the owner can force", self.lock("--force", role="advisor")[2])
        self.draft("OKR.md", base + rules)
        self.assertIn("a new cycle starts after this one is DONE", self.lock("--new-cycle", role="advisor")[2])
        # Raising review or changing informational budget is not weakening and is allowed
        for allowed in ("- budget: 99h", "- review: 5"):
            name = allowed.split(":")[0]
            lines = [l for l in rules.splitlines() if not l.startswith(name + ":")] + [allowed]
            rules = "\n".join(lines) + "\n"
            self.draft("OKR.md", base + rules)
            code, out, err = self.lock(role="advisor")
            self.assertEqual(code, 0, (allowed, out, err))
        self.draft("OKR.md", base.replace(">= 5", "> 5") + rules)
        code, out, _ = self.lock(role="advisor")
        self.assertEqual(code, 0, out)
        self.assertIn("KR1 target >= 5 -> > 5", out)
        self.draft("OKR.md", base + rules)
        self.assertIn("looser", self.lock(role="advisor")[2])
        base = base.replace(">= 5", "> 5")
        self.draft("OKR.md", base.replace("- wait: remote\n", "") + rules)
        code, out, _ = self.lock(role="advisor")
        self.assertEqual(code, 0, out)
        self.assertIn("KR2 wait: remote -> none", out)
        self.draft("OKR.md", base.replace("- wait: remote\n", "") + rules + "\n## KR3 free\n- check: `true`\n")
        self.assertIn("KR3 already met before any work", self.lock(role="advisor")[1])

    def test_closed_kr_counts_as_resolved(self):
        text = KR1 + "\n## KR2 impossible\n- check: `false`\n"
        self.put("OKR.md", text + RULES)
        self.lock()
        self.fill()
        self.assertIn("STATUS: WORKING", self.status())
        self.draft("OKR.md", text + "- closed: negative result, see notes/kr2.md\n" + RULES)
        code, out, _ = self.lock()
        self.assertEqual(code, 0, out)
        out = self.check()[1]
        self.assertIn("STATUS: DONE", out)
        self.assertIn("closed: negative result", out)

    def test_note_when_already_met_at_lock(self):
        self.fill()
        self.put("OKR.md", OKR)
        self.assertIn("already met before any work", self.lock()[1])

    def test_unlocked_draft_is_announced(self):
        self.put("OKR.md", OKR)
        self.check()
        self.assertIn("Not locked", self.get("STATUS.md"))

    def test_score_is_read_only_and_uses_the_locked_checks(self):
        self.put("okr/n.sh", "ls data | wc -l\n")
        self.put("OKR.md", "## KR1 files\n- check: `bash \"$OKR_DIR/n.sh\"`\n- target: >= 3\n" + RULES)
        self.lock()
        self.put("okr/n.sh", "echo 99\n")
        before = (self.get("history.tsv", self.rh()), self.state()["number"], self.get("STATUS.md"))
        copy = os.path.join(self.top, "copy")
        for i in range(3):
            self.put("data/f%d" % i, "x", copy)
        code, out, _ = self.run_("score", self.root, copy, role="worker")
        self.assertEqual(code, 0)
        self.assertIn("| KR1 | files | 3 | >= 3 | yes |", out)
        self.assertIn("MET: 1/1", out)
        code, out, _ = self.run_("score", self.root, "-v", role="worker")
        self.assertIn("| KR1 | files | 0 | >= 3 | no |", out)
        self.assertIn("--- stdout (tail) ---", out)
        self.assertEqual(before, (self.get("history.tsv", self.rh()), self.state()["number"], self.get("STATUS.md")))
        self.assertEqual(sorted(os.listdir(copy)), ["data"])
        self.put("OKR.md", "## KR1 free\n- check: `true`\n" + RULES, copy)
        code, out, err = self.run_("score", copy, role="worker")
        self.assertNotEqual(code, 0)
        self.assertIn("nothing is locked", err)


class Flow(Case):
    def test_stop_is_blocked_until_met(self):
        self.put("OKR.md", OKR)
        self.lock()
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("WORKING. You cannot stop yet.", err)
        self.assertIn("Not met: KR1", err)
        self.fill()
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: DONE", self.status())

    def test_background_work_lets_the_session_wait(self):
        self.put("OKR.md", OKR)
        self.lock()
        wf = {"background_tasks": [{"id": "w1", "type": "workflow", "status": "running", "name": "search"}]}
        for _ in range(5):
            self.assertEqual(self.stop(wf)[0], 0)
        self.assertIn("waiting on background tasks (workflow search)", self.get("STATUS.md"))
        self.assertEqual(self.stop()[0], 2)
        self.assertNotIn("waiting on background tasks", self.get("STATUS.md"))
        self.assertEqual(self.stop()[0], 2)
        code, err = self.stop()
        self.assertIn("STALLED", err)

    def test_a_shell_task_is_not_a_reason_to_wait_for_ever(self):
        self.put("OKR.md", OKR)
        self.lock()
        shell = {"background_tasks": [{"id": "s1", "type": "shell", "status": "running", "command": "tail -f /dev/null"}]}
        done = {"background_tasks": [{"id": "s1", "type": "shell", "status": "completed", "command": "make"}]}
        self.assertEqual(self.stop(done)[0], 2)
        self.assertEqual(self.stop(shell)[0], 0)
        self.assertEqual(self.stop(shell)[0], 0)
        st = self.state()
        st["idle"]["since"] = time.time() - 3600
        st["progress"]["at"] = time.time() - 7000
        st["real_progress"]["at"] = time.time() - 7000
        self.set_state(idle=st["idle"], progress=st["progress"], real_progress=st["real_progress"])
        code, err = self.stop(shell)
        self.assertEqual(code, 2)
        self.assertIn("You have waited 60 minutes for a background shell task", err)
        code, err = self.stop(shell)
        self.assertEqual(code, 2)
        self.assertIn("STALLED", err)
        self.assertEqual(self.stop(shell), (0, ""))
        wf = {"background_tasks": [{"id": "w1", "type": "workflow", "name": "search"}, shell["background_tasks"][0]]}
        self.assertEqual(self.stop(wf)[0], 0)

    def test_stall_then_advice_then_stall_again(self):
        self.put("OKR.md", OKR)
        self.lock()
        self.assertEqual(self.stop()[0], 2)
        self.assertEqual(self.stop()[0], 2)
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("STALLED (3 consecutive stop attempts without progress)", err)
        self.assertIn("Blockers", err)
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: STALLED", self.status())
        self.put("ADVISOR.md", "Try direction B.\n")
        self.assertIn("STATUS: WORKING", self.status())
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("WORKING", err)
        self.assertIn("Try direction B", err)
        self.assertEqual(self.stop()[0], 2)
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("STALLED", err)
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: STALLED", self.status())

    def test_progress_is_a_new_best_value_not_any_change(self):
        self.put("score.txt", "70\n")
        self.put("OKR.md", "## KR1 score\n- check: `cat score.txt`\n- target: >= 80\n" + RULES)
        self.lock()
        for v in ("71.2", "71.9", "72.5", "73.0", "74.1"):
            self.put("score.txt", v + "\n")
            code, err = self.stop()
            self.assertEqual(code, 2)
            self.assertNotIn("STALLED", err)
        for v in ("73.9", "74.0"):
            self.put("score.txt", v + "\n")
            self.assertNotIn("STALLED", self.stop()[1])
        self.put("score.txt", "73.8\n")
        self.assertIn("STALLED", self.stop()[1])
        self.assertIn("KR1 73.0 → 74.1", self.get("STATUS.md"))

    def test_patience_is_time_without_progress(self):
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 9h\n- patience: 1h\n")
        self.lock()
        wf = {"background_tasks": [{"id": "w1", "type": "workflow", "name": "search"}]}
        self.assertEqual(self.stop(wf)[0], 0)
        st = self.state()
        st["progress"]["at"] = time.time() - 2 * 3600
        self.set_state(progress=st["progress"])
        self.assertIn("STATUS: STALLED (no progress for 2.0 hours)", self.status())
        code, err = self.stop(wf)
        self.assertEqual(code, 2)
        self.assertIn("Blockers", err)
        self.assertEqual(self.stop(wf)[0], 0)
        self.put("data/f0", "x")
        self.assertIn("STATUS: WORKING", self.status())

    def test_wait_kr_lets_the_session_stop(self):
        self.fill()
        self.put("OKR.md", KR1 + "\n## KR2 remote score\n- check: `cat remote.txt`\n- target: >= 80\n- wait: remote evaluation\n" + RULES)
        self.lock()
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("WAITING (KR2: remote evaluation)", self.get("STATUS.md"))
        self.put("remote.txt", "81\n")
        self.assertIn("STATUS: DONE", self.status())

    def review_setup(self, rounds=2):
        self.fill()
        self.put("OKR.md", KR1 + RULES + "- review: %d\n" % rounds)
        self.lock()

    def test_review_accept(self):
        self.review_setup()
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: REVIEW", self.status())
        code, out, _ = self.run_("accept", self.root, role="advisor")
        self.assertEqual(code, 0)
        self.assertIn("DONE", out)
        self.assertIn("STATUS: DONE", self.status())
        self.assertNotEqual(self.run_("accept", self.root)[0], 0)

    def test_stop_after_a_review_handoff_reruns_no_check(self):
        self.review_setup(rounds=1)
        self.assertEqual(self.state()["last_status"], "REVIEW")
        number, history = self.state()["number"], self.get("history.tsv", self.rh())
        status_md = self.get("STATUS.md")
        evidence = sorted(os.listdir(os.path.join(self.rh(), "evidence")))
        self.assertEqual(self.stop(), (0, ""))
        st = self.state()
        self.assertEqual(st["number"], number)
        self.assertEqual(st["last_status"], "REVIEW")
        self.assertNotIn("accepted", st)
        self.assertEqual(self.get("history.tsv", self.rh()), history)
        self.assertEqual(self.get("STATUS.md"), status_md)
        self.assertEqual(sorted(os.listdir(os.path.join(self.rh(), "evidence"))), evidence)

    def test_a_working_stop_still_runs_the_checks_and_hands_off(self):
        self.put("OKR.md", KR1 + RULES + "- review: 1\n")
        self.lock()
        self.assertEqual(self.state()["last_status"], "WORKING")
        number = self.state()["number"]
        self.fill()
        self.assertEqual(self.stop(), (0, ""))
        st = self.state()
        self.assertEqual(st["number"], number + 1)
        self.assertEqual(st["last_status"], "REVIEW")
        self.assertNotIn("accepted", st)
        self.assertEqual(len(self.get("history.tsv", self.rh()).strip().splitlines()), number + 1)

    def test_new_advice_still_blocks_in_review(self):
        self.review_setup(rounds=1)
        number = self.state()["number"]
        self.put("ADVISOR.md", "Add a baseline.\n")
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("REVIEW. New advice arrived", err)
        self.assertIn("Add a baseline", err)
        self.assertEqual(self.state()["number"], number)
        self.assertEqual(self.stop(), (0, ""))
        self.assertEqual(self.state()["number"], number)

    def test_a_new_lock_is_not_reused_as_review(self):
        self.review_setup(rounds=1)
        self.assertEqual(self.stop(), (0, ""))
        self.draft("OKR.md", self.get("OKR.md").replace(
            "\n## Rules", "\n## KR2 marker\n- check: `test -f data/marker`\n\n## Rules"))
        self.assertEqual(self.lock(role="advisor")[0], 0)
        self.assertEqual(self.state()["last_status"], "WORKING")
        number = self.state()["number"]
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("WORKING. You cannot stop yet.", err)
        self.assertGreater(self.state()["number"], number)
        self.assertEqual(self.state()["last_status"], "WORKING")

    def test_accept_reruns_the_checks_and_refuses_a_broken_kr(self):
        self.review_setup(rounds=1)
        self.assertEqual(self.stop(), (0, ""))
        number = self.state()["number"]
        os.replace(os.path.join(self.root, "data", "f0"), os.path.join(self.top, "f0"))
        code, out, err = self.run_("accept", self.root, role="advisor")
        self.assertNotEqual(code, 0)
        self.assertIn("only possible while the status is REVIEW", err)
        self.assertGreater(self.state()["number"], number)
        self.assertEqual(self.state()["last_status"], "WORKING")

    def test_a_stop_of_another_role_still_runs_the_checks(self):
        self.review_setup(rounds=1)
        number = self.state()["number"]
        code, out, err = self.run_("hook", "stop", "--dir", self.root, role="advisor",
                                   stdin=json.dumps({"hook_event_name": "Stop"}))
        self.assertEqual(code, 0, err)
        self.assertGreater(self.state()["number"], number)
        self.assertEqual(self.state()["last_status"], "REVIEW")

    def test_a_rejection_is_a_new_kr_and_review_continues_autonomously(self):
        self.review_setup(rounds=1)
        self.stop()
        base = KR1 + RULES + "- review: 1\n"
        self.draft("OKR.md", base.replace("\n## Rules", "\n## KR2 marker\n- check: `test -f data/marker`\n\n## Rules"))
        self.put("ADVISOR.md", "## Must change\n- Added KR2: it needs a marker.\n")
        code, out, _ = self.lock(role="advisor")
        self.assertEqual(code, 0, out)
        self.assertIn("review round 1", self.events())
        self.assertNotEqual(self.run_("accept", self.root, role="advisor")[0], 0)
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("Not met: KR2", err)
        self.assertIn("needs a marker", err)
        self.put("data/marker", "x")
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: REVIEW (all KRs met, waiting for the strong model to accept (1 extra rounds so far, reference 1))", self.status())
        self.draft("OKR.md", self.get("OKR.md").replace("\n## Rules", "\n## KR3 more\n- check: `test -f data/more`\n\n## Rules"))
        code, out, err = self.lock(role="advisor")
        self.assertEqual(code, 0, out + err)
        self.assertIn("above reference 1", out)
        self.assertIn("STATUS: WORKING", self.status())
        self.put("data/more", "x")
        self.assertEqual(self.stop(), (0, ""))
        self.assertEqual(self.run_("accept", self.root, role="advisor")[0], 0)
        self.assertIn("STATUS: DONE", self.status())

    def test_advice_during_working_does_not_reset_stall_or_real_progress(self):
        self.put("OKR.md", OKR)
        self.lock()
        initial_real_at = self.state()["real_progress"]["at"]
        self.assertEqual(self.stop()[0], 2)
        self.put("ADVISOR.md", "Keep trying A.\n")
        self.assertEqual(self.stop()[0], 2)
        self.put("ADVISOR.md", "Keep trying B.\n")
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("STALLED (3 consecutive stop attempts without progress)", err)
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: STALLED", self.status())
        # Once STALLED, new advice unblocks back to WORKING without moving real_progress
        self.put("ADVISOR.md", "Unblock via C.\n")
        self.assertIn("STATUS: WORKING", self.status())
        self.assertEqual(self.state()["real_progress"]["at"], initial_real_at)
        # Legacy escalated marker in state.json is ignored in autonomous mode
        self.set_state(escalated="old handoff")
        self.assertIn("STATUS: WORKING", self.status())

    def test_escalate_is_disabled(self):
        self.put("OKR.md", OKR)
        self.lock()
        for role in ("worker", "advisor", None):
            code, out, err = self.run_("escalate", self.root, "need", "one", "GPU", role=role)
            self.assertNotEqual(code, 0)
            self.assertIn("disabled in autonomous mode", err)
        self.assertIn("STATUS: WORKING", self.status())

    def test_a_lock_in_review_that_adds_no_open_kr_costs_no_round(self):
        self.review_setup(rounds=1)
        self.stop()
        self.draft("OKR.md", self.get("OKR.md").replace("\n## Rules", "\n## KR2 guard\n- check: `true`\n\n## Rules"))
        self.assertEqual(self.lock(role="advisor")[0], 0)
        self.assertIn("0 extra rounds", self.status())
        self.assertEqual(self.run_("accept", self.root, role="advisor")[0], 0)

    def test_accept_needs_a_locked_version(self):
        self.fill()
        self.put("OKR.md", KR1 + RULES + "- review: 1\n")
        self.assertIn("STATUS: REVIEW", self.status())
        code, out, err = self.run_("accept", self.root, role="advisor")
        self.assertNotEqual(code, 0)
        self.assertIn("nothing is locked", err)

    def test_after_done_more_work_is_a_new_cycle(self):
        self.review_setup(rounds=1)
        self.stop()
        self.run_("accept", self.root, role="advisor")
        self.draft("OKR.md", self.get("OKR.md").replace("\n## Rules", "\n## KR2 more\n- check: `false`\n\n## Rules"))
        code, out, err = self.lock(role="advisor")
        self.assertNotEqual(code, 0)
        self.assertIn("lock with --new-cycle", err)
        self.assertEqual(self.lock("--new-cycle", role="advisor")[0], 0)
        self.assertEqual(self.state()["rounds"], 0)

    def test_patience_also_covers_waiting(self):
        self.fill()
        self.put("OKR.md", KR1 + "\n## KR2 remote\n- check: `cat remote.txt`\n- target: >= 80\n- wait: remote\n\n## Rules\n- budget: 9h\n- patience: 1h\n")
        self.lock()
        self.assertIn("STATUS: WAITING", self.status())
        st = self.state()
        st["progress"]["at"] = time.time() - 7200
        self.set_state(progress=st["progress"])
        self.assertIn("STATUS: STALLED (waited 2.0 hours and the external result did not arrive", self.status())

    def test_accept_needs_review_status(self):
        self.put("OKR.md", KR1 + RULES + "- review: 1\n")
        self.lock()
        code, out, err = self.run_("accept", self.root)
        self.assertNotEqual(code, 0)
        self.assertIn("only possible while the status is REVIEW", err)

    def test_new_cycle_after_accept(self):
        self.review_setup(rounds=1)
        self.stop()
        self.run_("accept", self.root)
        self.draft("OKR.md", self.get("OKR.md").replace(">= 3", ">= 5"))
        self.assertEqual(self.lock("--new-cycle", role="advisor")[0], 0)
        self.assertIn("STATUS: WORKING", self.status())
        self.assertEqual(self.state()["cycle"], 2)
        self.fill(5)
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: REVIEW", self.status())

    def test_new_advice_is_shown_once_but_not_after_done(self):
        self.put("OKR.md", OKR)
        self.lock()
        self.put("ADVISOR.md", "Add a baseline.\n")
        code, err = self.stop({"background_tasks": [{"id": "w", "type": "workflow", "name": "x"}]})
        self.assertEqual(code, 2)
        self.assertIn("Add a baseline", err)
        self.assertEqual(self.stop({"background_tasks": [{"id": "w", "type": "workflow", "name": "x"}]}), (0, ""))
        self.fill()
        self.put("ADVISOR.md", "Revisit next cycle.\n")
        self.assertEqual(self.stop(), (0, ""))
        self.assertIn("STATUS: DONE", self.status())

    def test_budget_is_informational_and_never_halts(self):
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 1m\n")
        self.lock()
        self.assertEqual(self.stop()[0], 2)
        self.set_state(cycle_start=time.time() - 120)
        self.assertEqual(self.stop()[0], 2)
        self.assertIn("STATUS: WORKING", self.status())
        status_md = self.get("STATUS.md")
        self.assertIn("Cycle elapsed:", status_md)
        self.assertIn("reference budget", status_md)

    def test_missing_or_broken_goal_fails_closed_then_releases(self):
        codes = [self.stop()[0] for _ in range(5)]
        self.assertEqual(codes, [2, 2, 2, 0, 0])

    def test_crash_fails_closed_then_releases(self):
        self.put("OKR.md", OKR)
        self.lock()
        os.replace(os.path.join(self.rh(), "history.tsv"), os.path.join(self.rh(), "history.keep"))
        os.makedirs(os.path.join(self.rh(), "history.tsv"))
        codes, errs = [], []
        for _ in range(5):
            code, err = self.stop()
            codes.append(code)
            errs.append(err)
        self.assertEqual(codes, [2, 2, 2, 0, 0])
        self.assertIn("okr-check crashed", errs[0])
        self.assertEqual(errs[4], "")

    def test_crash_that_cannot_be_counted_stays_closed(self):
        self.put("OKR.md", OKR)
        blocker = os.path.join(self.top, "not-a-dir")
        with open(blocker, "w") as f:
            f.write("x")
        codes = [self.run_("hook", "stop", "--dir", self.root, role="worker", stdin="{}", home=blocker)[0] for _ in range(5)]
        self.assertEqual(codes, [2, 2, 2, 2, 2])

    def test_the_working_directory_cannot_break_the_gate(self):
        self.put("OKR.md", OKR)
        self.lock()
        os.replace(os.path.join(self.root, ".rsearch"), os.path.join(self.root, ".rsearch.keep"))
        self.put(".rsearch", "x")
        self.put(".rsearch.keep/hook-crashes", "9")
        os.replace(os.path.join(self.root, "STATUS.md"), os.path.join(self.root, "STATUS.keep"))
        os.makedirs(os.path.join(self.root, "STATUS.md"))
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("WORKING. You cannot stop yet.", err)

    def test_a_link_in_place_of_the_run_directory_keeps_the_lock(self):
        self.put("OKR.md", OKR)
        self.lock()
        self.put("OKR.md", "## KR1 free\n- check: `true`\n" + RULES)
        os.replace(self.root, self.root + ".real")
        os.symlink("run.real", self.root)
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("Not met: KR1", err)
        self.assertIn("STATUS: WORKING", self.status())

    def test_nothing_locked_is_not_verifiable(self):
        self.put("OKR.md", "## KR1 free\n- check: `true`\n" + RULES)
        code, err = self.stop()
        self.assertEqual(code, 2)
        self.assertIn("nothing is locked", err)
        self.assertEqual([self.stop()[0] for _ in range(4)], [2, 2, 0, 0])

    def test_subagent_and_bad_input(self):
        self.put("OKR.md", OKR)
        self.assertEqual(self.run_("hook", "stop", "--dir", self.root, stdin='{"agent_id": "a1"}')[0], 0)
        self.assertEqual(self.run_("hook", "stop", "--dir", self.root, stdin="not json")[0], 2)
        self.assertEqual(self.run_("hook")[0], 1)
        self.assertEqual(self.run_("hook", "stop")[0], 1)

    def test_start_hook_gives_the_files_and_the_brief(self):
        self.put("OKR.md", OKR)
        self.check()
        self.put("JOURNAL.md", "## Next steps\n- Try A\n")
        self.put("brief.md", "You are the advisor.\n", self.top)
        code, out, _ = self.run_("hook", "start", "--dir", self.root, "--brief", os.path.join(self.top, "brief.md"),
                                 stdin='{"source": "compact"}')
        ctx = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        for needle in ("You are the advisor", "Try A", "KR1"):
            self.assertIn(needle, ctx["additionalContext"])

    def test_api_error_is_recorded_and_cleared_by_the_next_stop(self):
        self.put("OKR.md", OKR)
        self.lock()
        self.assertEqual(self.run_("hook", "fail", "--dir", self.root, role="worker", stdin='{"error_type": "overloaded"}')[0], 0)
        self.assertIn("api_error_at", self.state())
        self.assertIn("api-error", self.events())
        self.stop()
        self.assertNotIn("api_error_at", self.state())
        self.run_("hook", "fail", "--dir", self.root, role="advisor", stdin="{}")
        self.assertIn("advisor_error_at", self.state())
        self.assertNotIn("api_error_at", self.state())

    def test_parallel_checks_do_not_lose_history(self):
        self.put("OKR.md", OKR)
        self.lock()
        ps = [subprocess.Popen([PY, "-B", BIN, self.root], env=dict(os.environ, RSEARCH_HOME=self.home),
                               stdout=subprocess.DEVNULL) for _ in range(8)]
        for p in ps:
            p.wait()
        with open(os.path.join(self.rh(), "history.tsv"), encoding="utf-8") as f:
            rows = [l.split("\t") for l in f.read().splitlines()]
        self.assertEqual(sorted(int(r[0]) for r in rows), list(range(1, 10)))
        self.assertEqual(self.state()["number"], 9)

    def test_a_busy_run_does_not_let_the_session_stop(self):
        self.put("OKR.md", "## KR1 slow\n- check: `sleep 3; false`\n" + RULES)
        self.lock()
        slow = subprocess.Popen([PY, "-B", BIN, self.root], env=dict(os.environ, RSEARCH_HOME=self.home),
                                stdout=subprocess.DEVNULL)
        time.sleep(0.8)
        e = dict(os.environ, RSEARCH_HOME=self.home, RSEARCH_ROLE="worker", RSEARCH_LOCK_WAIT="0.5")
        p = subprocess.run([PY, "-B", BIN, "hook", "stop", "--dir", self.root], input="{}", env=e,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        slow.wait()
        self.assertEqual(p.returncode, 2)
        self.assertIn("was not verified", p.stderr)

    def test_usage_errors(self):
        self.assertNotEqual(self.run_("--bogus")[0], 0)
        self.assertNotEqual(self.run_("accept")[0], 0)
        self.assertNotEqual(self.run_("score")[0], 0)
        self.assertNotEqual(self.run_(os.path.join(self.top, "missing"))[0], 0)
        self.assertEqual(self.run_("--help")[0], 0)

    # the clocks do not run while nothing of the run is alive

    def test_time_before_the_first_start_does_not_count(self):
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 1h\n- patience: 30m\n")
        self.lock()
        self.status()                                               # a check by hand is not a sign of life
        st = self.state()
        self.assertNotIn("alive_at", st)
        st["progress"]["at"] -= 5 * 3600
        st["real_progress"]["at"] -= 5 * 3600
        self.set_state(cycle_start=st["cycle_start"] - 5 * 3600, progress=st["progress"],
                       real_progress=st["real_progress"])            # locked 5 hours ago
        self.assertIn("STALLED (no progress for 5.0 hours)", self.status())
        code, out, err = self.run_("clock", self.root)
        self.assertEqual(code, 0, err)
        self.assertIn("5.0 h in which nothing ran do not count", out)
        self.assertIn("\tclock\t", self.events())
        self.assertAlmostEqual(time.time() - self.state()["real_progress"]["at"], 0, delta=30)
        self.assertEqual(self.stop()[0], 2)                         # WORKING again: the stop is blocked
        self.assertIn("Cycle elapsed: 0.0 hours (reference budget 1.0 hours; never halts).", self.get("STATUS.md"))

    def test_time_between_a_stop_and_the_next_start_does_not_count(self):
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 4h\n- patience: 3h\n")
        self.lock()
        now = time.time()
        st = self.state()
        st["progress"]["at"] = now - 9 * 3600                        # the last progress came 1 hour after the start
        # the run started 10 hours ago; its last check was 7 hours ago; then nothing of it was alive
        self.set_state(cycle_start=now - 10 * 3600, progress=st["progress"], alive_at=now - 7 * 3600)
        self.assertEqual(self.run_("clock", self.root)[0], 0)
        st = self.state()
        self.assertAlmostEqual(now - st["cycle_start"], 3 * 3600, delta=30)
        self.assertAlmostEqual(now - st["progress"]["at"], 2 * 3600, delta=30)
        self.assertIn("STATUS: WORKING", self.status())
        self.assertEqual(self.run_("clock", self.root)[0], 0)       # a second call adds nothing
        self.assertAlmostEqual(now - self.state()["cycle_start"], 3 * 3600, delta=30)

    def test_the_clock_gives_back_only_the_time_since_the_last_sign_of_life(self):
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 1h\n- patience: 1h\n")
        self.lock()
        self.assertEqual(self.stop()[0], 2)                         # a check by a session of the run: a sign of life
        st = self.state()
        self.assertAlmostEqual(st["alive_at"], time.time(), delta=30)
        st["progress"]["at"] = st["cycle_start"] - 2 * 3600
        self.set_state(cycle_start=st["cycle_start"] - 2 * 3600, progress=st["progress"])   # alive for 2 hours
        self.assertEqual(self.run_("clock", self.root)[0], 0)
        self.assertAlmostEqual(time.time() - self.state()["cycle_start"], 2 * 3600, delta=30)
        self.assertIn("STALLED (no progress for 2.0 hours)", self.status())
        for role in ("worker", "advisor"):
            code, out, err = self.run_("clock", self.root, role=role)
            self.assertEqual(code, 4)
            self.assertIn("cannot move the clocks", err)

    def test_the_clock_with_bad_values(self):
        code, out, err = self.run_("clock", self.root)
        self.assertNotEqual(code, 0)
        self.assertIn("nothing is locked", err)
        self.put("OKR.md", KR1 + "\n## Rules\n- budget: 1h\n")
        self.lock()
        start = self.state()["cycle_start"]
        for bad in ("soon", -5, None, [1], float("inf")):
            self.set_state(alive_at=bad, clock_at=bad)
            self.assertEqual(self.run_("clock", self.root)[0], 0, bad)
        self.set_state(alive_at=time.time() + 9 * 3600)             # a time in the future gives nothing
        self.assertEqual(self.run_("clock", self.root)[0], 0)
        self.assertLess(self.state()["cycle_start"] - start, 60)
        self.assertIn("STATUS: WORKING", self.status())
        self.set_state(cycle_start="x")
        self.assertNotEqual(self.run_("clock", self.root)[0], 0)


if __name__ == "__main__":
    print("test root:", BASE)
    unittest.main(verbosity=1)
