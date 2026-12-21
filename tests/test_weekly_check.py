"""Tests for weekly_check.py on synthetic logs and a made-up machine snapshot. Standard library only, no network."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "examples"))

import make_synthetic_logs as synth  # noqa: E402
import weekly_check as wc  # noqa: E402

EX = os.path.join(REPO, "examples")
DEMO = os.path.join(EX, "demo-project")
CONFIG = os.path.join(EX, "weekly-check.example.json")
SNAPSHOT = os.path.join(EX, "process-snapshot.example.json")
STATE_EX = os.path.join(EX, "weekly-state.example.json")
SAMPLE = os.path.join(EX, "sample-weekly-check.md")


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = wc.main(list(args))
    return rc, out.getvalue(), err.getvalue()


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.logs = tempfile.mkdtemp()
        cls.projects = synth.build(cls.logs)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.logs, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state.json")
        self.out = os.path.join(self.tmp, "report.md")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def demo(self, *extra, state_from=STATE_EX, today="2026-01-07"):
        if state_from and not os.path.exists(self.state):
            shutil.copy(state_from, self.state)
        return run("--projects", self.projects, "--repo", DEMO, "--config", CONFIG, "--processes-from", SNAPSHOT,
                   "--state", self.state, "--out", self.out, "--today", today, *extra)


class TestSample(Base):
    def test_committed_sample_is_a_real_run(self):
        rc, _, _ = self.demo()
        self.assertEqual(rc, 0)
        self.assertEqual(read(self.out), read(SAMPLE))

    def test_first_line_is_the_summary_and_matches_stdout(self):
        _, out, _ = self.demo()
        head = read(self.out).splitlines()[0]
        self.assertTrue(head.startswith("Weekly check 2026-01-07: "))
        self.assertEqual(out.splitlines()[0], head)


class TestFindings(Base):
    def test_every_demo_problem_is_found(self):
        self.demo()
        head = read(self.out).splitlines()[0]
        for part in ("tokens +32 % against 2025-12-31", "free RAM only 3.2 GB", "1x claude older than 24 h",
                     "4x node older than 24 h", "14 node processes", "3x orphaned node", "backup-tool running 9 h",
                     "sync-client is not running", "notes/todo.md"):
            self.assertIn(part, head)
        self.assertNotIn("CLAUDE.md", head)  # under its cap

    def test_strict_exit_code(self):
        rc, _, _ = self.demo("--strict")
        self.assertEqual(rc, 1)
        cfg = os.path.join(self.tmp, "calm.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"file_caps": {}}, f)
        rc, out, _ = run("--projects", self.projects, "--repo", DEMO, "--config", cfg, "--no-processes", "--no-audit",
                         "--state", self.state, "--out", self.out, "--strict")
        self.assertEqual(rc, 0, out)
        self.assertIn("no findings", out)

    def test_posix_parent_1_counts_as_orphan(self):
        cfg = wc.load_config(None)
        procs = [{"name": "node", "pid": 10, "ppid": 1, "age_h": 1, "mb": 5}, {"name": "init", "pid": 1, "ppid": 0, "age_h": 9, "mb": 1}]
        _, finds, _ = wc.machine_section(cfg, procs, 8.0, posix=True)
        self.assertIn("1x orphaned node", finds)
        _, finds, _ = wc.machine_section(cfg, procs, 8.0, posix=False)
        self.assertEqual(finds, [])

    def test_unreadable_process_list_is_said_not_hidden(self):
        lines, finds, unchecked = wc.machine_section(wc.load_config(None), [], None, posix=True)
        self.assertIn("- Process list: could not be read", lines)
        self.assertIn("- Free RAM: not measured on this system", lines)
        self.assertEqual(finds, [])
        self.assertEqual(unchecked, ["free RAM", "process list"])


class TestState(Base):
    def history(self):
        return json.loads(read(self.state))["history"]

    def test_run_is_appended_to_history(self):
        self.demo()
        self.assertEqual([h["date"] for h in self.history()], ["2025-12-24", "2025-12-31", "2026-01-07"])

    def test_second_run_same_day_replaces_and_still_compares_with_last_week(self):
        self.demo()
        self.demo()
        self.assertEqual([h["date"] for h in self.history()], ["2025-12-24", "2025-12-31", "2026-01-07"])
        self.assertIn("vs 2025-12-31", read(self.out))

    def test_no_audit_leaves_history_alone(self):
        self.demo("--no-audit")
        self.assertEqual(len(self.history()), 2)
        self.assertNotIn("## Tokens", read(self.out))

    def test_another_window_is_not_compared(self):
        self.demo("--days", "14")
        txt = read(self.out)
        self.assertIn("No earlier 14-day run", txt)
        self.assertNotIn("tokens +", txt.splitlines()[0])

    def test_damaged_state_is_moved_aside_not_lost(self):
        cut = '{\n "history": [{"date": "2025-12-31", "da'
        with open(self.state, "w", encoding="utf-8") as f:
            f.write(cut)
        rc, _, _ = self.demo(state_from=None)
        self.assertEqual(rc, 0)
        self.assertEqual(read(self.state + ".bad"), cut)
        self.assertIn("state file was damaged", read(self.out))
        self.assertEqual(len(self.history()), 1)

    def test_history_is_capped(self):
        hist = [{"date": f"2025-{m:02d}-01", "days": 7, "total_wt": 1000} for m in range(1, 13)]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        self.demo(state_from=None)
        h = [x["date"] for x in self.history()]
        self.assertEqual(h, ["2025-10-01", "2025-11-01", "2025-12-01", "2026-01-07"])  # 16 weeks back

    def test_no_logs_in_window(self):
        rc, _, _ = run("--projects", os.path.join(self.tmp, "none"), "--repo", DEMO, "--no-processes",
                       "--state", self.state, "--out", self.out)
        self.assertEqual(rc, 0)
        self.assertIn("No session logs in the window", read(self.out))


class TestConfig(Base):
    def cfg(self, obj):
        p = os.path.join(self.tmp, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        return run("--config", p, "--no-audit", "--no-processes", "--repo", DEMO, "--projects", self.projects,
                   "--state", self.state, "--out", self.out)

    def test_bad_configs_stop_with_exit_2(self):
        for bad in ({"start_context_maximum": 1}, {"watch": [1]}, {"ram_free_gb_min": True},
                    {"watch": {"node": -1}}, {"must_run": [3]}, "[1]", "{oops"):
            rc, _, err = self.cfg(bad)
            self.assertEqual(rc, 2, bad)
            self.assertIn("weekly_check:", err)
            self.assertFalse(os.path.exists(self.out))

    def test_example_config_loads(self):
        cfg = wc.load_config(CONFIG)
        self.assertEqual(cfg["long_running"], {"backup-tool": 6})


class TestHelpers(unittest.TestCase):
    def test_parse_etime(self):
        self.assertAlmostEqual(wc.parse_etime("05:00"), 5 / 60)
        self.assertAlmostEqual(wc.parse_etime("1:30:00"), 1.5)
        self.assertAlmostEqual(wc.parse_etime("2-01:00:00"), 49)
        self.assertIsNone(wc.parse_etime("soon"))

    def test_names_are_normalised(self):
        self.assertEqual(wc.norm("C:/Tools/Node.EXE"), "node")
        self.assertEqual(wc.norm("/usr/local/bin/claude"), "claude")

    def test_live_machine_does_not_crash(self):
        procs = wc.processes_live()
        self.assertIsInstance(procs, list)
        if procs:
            self.assertTrue({"name", "pid", "ppid", "age_h", "mb"} <= set(procs[0]))
        free = wc.ram_free_gb_live()
        self.assertTrue(free is None or free > 0)

    def test_runs_in_isolated_mode_from_another_folder(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "weekly_check.py"), "--help"],
                           capture_output=True, text=True, cwd=tempfile.gettempdir())
        self.assertEqual(r.returncode, 0)
        self.assertIn("--processes-from", r.stdout)


class TestPrivacy(Base):
    def test_no_message_content_or_local_paths_in_outputs(self):
        self.demo()
        for text in (read(self.out), read(self.state)):
            self.assertNotIn(synth.MARKER, text)
            self.assertNotIn(self.logs, text)
            self.assertNotIn(self.tmp, text)
            self.assertNotIn(synth.CWD, text)

    def test_only_watched_process_names_are_reported(self):
        self.demo()
        self.assertNotIn("explorer", read(self.out))


class TestBlindReviewFixes(Base):
    """Cases found by a blind review: each one used to print 'no findings', crash or touch the wrong file."""

    def plain(self, *extra):
        return run("--projects", self.projects, "--repo", DEMO, "--no-processes", "--state", self.state, "--out", self.out, *extra)

    def test_missing_data_is_in_the_headline_and_strict_exit_3(self):
        rc, out, _ = run("--projects", os.path.join(self.tmp, "nope"), "--repo", DEMO, "--no-processes",
                         "--state", self.state, "--out", self.out, "--strict")
        self.assertEqual(rc, 3)
        self.assertIn("NOT CHECKED: tokens (no session logs in the window)", out.splitlines()[0])

    def test_mistyped_file_cap_is_not_checked_not_silent(self):
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"file_caps": {"notes/tdo.md": 3000, "notes": 10}}, f)
        rc, out, _ = self.plain("--config", cfg, "--strict")
        self.assertEqual(rc, 3)
        self.assertIn("notes/tdo.md, notes", out.splitlines()[0].split("NOT CHECKED: ")[1])
        self.assertIn("- notes: not a file", read(self.out))

    def test_missing_repo_is_an_error_and_creates_nothing(self):
        repo = os.path.join(self.tmp, "no", "such")
        rc, _, err = run("--repo", repo, "--no-audit", "--no-processes")
        self.assertEqual(rc, 2)
        self.assertIn("--repo", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "no")))

    def test_state_path_that_is_not_a_state_file_is_never_touched(self):
        folder = os.path.join(self.tmp, "victim")
        os.makedirs(folder)
        readme = os.path.join(self.tmp, "README.md")
        other = os.path.join(self.tmp, "other.json")
        for path, text in ((readme, "# precious"), (other, '{"name": "something else"}')):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        for target in (folder, readme, other):
            rc, _, err = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", target, "--out", self.out)
            self.assertEqual(rc, 2, target)
            self.assertIn("--state", err)
        self.assertTrue(os.path.isdir(folder))
        self.assertEqual(read(readme), "# precious")
        self.assertEqual(read(other), '{"name": "something else"}')
        self.assertFalse(os.path.exists(self.out))

    def test_state_cannot_be_the_config_or_the_report(self):
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("{}")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--config", cfg, "--state", cfg, "--out", self.out)
        self.assertEqual(rc, 2)
        self.assertEqual(read(cfg), "{}")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.out, "--out", self.out)
        self.assertEqual(rc, 2)

    def test_wrong_typed_history_is_dropped_with_a_note(self):
        hist = [{"date": "2025-12-30", "days": 7, "total_wt": "500000"},
                {"date": "2025-12-29", "days": 7, "agents": {"x": "5"}},
                {"date": "2025-12-28", "days": 7, "agents": ["x"]},
                {"date": "2025-12-27", "days": 7, "start_median": "x"},
                {"date": "31.12.2025", "days": 7, "total_wt": 1},
                {"date": "2025-12-26", "total_wt": 1},
                {"date": "2025-12-25", "days": 7, "total_wt": -5},
                {"date": "2027-06-01", "days": 7, "total_wt": 1},
                {"date": 5, "days": 7},
                {"date": "2025-12-31", "days": 7, "total_wt": 560400, "main_wt": 1, "start_median": 1, "images": 1, "agents": {}}]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        rc, _, _ = self.demo(state_from=None)
        self.assertEqual(rc, 0)
        txt = read(self.out)
        self.assertIn("8 malformed history entries dropped", txt)
        self.assertIn("1 history entry is dated after 2026-01-07; kept, but not compared", txt)
        self.assertIn("tokens +32 % against 2025-12-31", txt.splitlines()[0])
        self.assertEqual([h["date"] for h in json.loads(read(self.state))["history"]], ["2025-12-31", "2026-01-07", "2027-06-01"])

    def test_nan_infinity_and_negative_config_values_are_refused(self):
        for text in ('{"ram_free_gb_min": NaN}', '{"watch": {"node": Infinity}}', '{"token_growth_max_pct": 1e400}',
                     '{"logs_gb_max": -1}', '{"max_count": {"node": -Infinity}}'):
            p = os.path.join(self.tmp, "c.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
            rc, _, _ = self.plain("--config", p, "--no-audit")
            self.assertEqual(rc, 2, text)

    def test_names_that_are_the_same_process_are_refused(self):
        p = os.path.join(self.tmp, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"watch": {"Node.EXE": 24, "node": 1}}, f)
        rc, _, err = self.plain("--config", p, "--no-audit")
        self.assertEqual(rc, 2)
        self.assertIn("same process", err)

    def test_file_caps_must_stay_inside_the_repo(self):
        for rel in ("C:/Windows/win.ini", "/etc/hostname", "../README.md", "notes/../../x"):
            p = os.path.join(self.tmp, "c.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"file_caps": {rel: 1}}, f)
            rc, _, _ = self.plain("--config", p, "--no-audit")
            self.assertEqual(rc, 2, rel)

    def test_compares_with_the_last_run_of_the_same_window_a_week_back(self):
        hist = [{"date": "2025-12-31", "days": 7, "total_wt": 560400, "agents": {}},
                {"date": "2026-01-05", "days": 7, "total_wt": 700000, "agents": {}},
                {"date": "2026-01-06", "days": 14, "total_wt": 900000, "agents": {}}]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        self.demo(state_from=None)
        self.assertIn("tokens +32 % against 2025-12-31", read(self.out).splitlines()[0])
        self.demo("--days", "14")  # same day, other window: must not replace the 7-day entry
        h = [(x["date"], x["days"]) for x in json.loads(read(self.state))["history"]]
        self.assertIn(("2026-01-07", 7), h)
        self.assertIn(("2026-01-07", 14), h)

    def test_slow_creep_is_flagged(self):
        hist = [{"date": d, "days": 7, "total_wt": w, "agents": {}} for d, w in
                (("2025-12-10", 430000), ("2025-12-17", 515000), ("2025-12-24", 618000), ("2025-12-31", 700000))]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        self.demo(state_from=None)
        self.assertIn("tokens +72 % since 2025-12-10 (slow creep)", read(self.out).splitlines()[0])

    def test_damaged_state_twice_keeps_both_copies(self):
        for text in ('{\n "history": [{"date": "FIRST', '{\n "history": [{"date": "SECOND'):
            with open(self.state, "w", encoding="utf-8") as f:
                f.write(text)
            self.plain("--no-audit")
        kept = sorted(read(os.path.join(self.tmp, n)) for n in os.listdir(self.tmp) if ".bad" in n)
        self.assertEqual(kept, ['{\n "history": [{"date": "FIRST', '{\n "history": [{"date": "SECOND'])

    def test_bad_snapshots_are_errors(self):
        for snap in ({"ram_free_gb": "3.2", "processes": []}, {"processes": [{"name": "n", "pid": 1, "age_h": "40"}]},
                     {"processes": [{"name": "n", "pid": 1, "mb": "80"}]}, [1, 2], {"processes": {"a": 1}},
                     {"processes": [{"pid": 1}]}, {"processes": [{"name": "n", "pid": "x"}]}):
            p = os.path.join(self.tmp, "snap.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(snap, f)
            rc, _, _ = run("--repo", DEMO, "--no-audit", "--processes-from", p, "--state", self.state, "--out", self.out)
            self.assertEqual(rc, 2, snap)
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--processes-from", os.path.join(self.tmp, "missing.json"),
                       "--state", self.state, "--out", self.out)
        self.assertEqual(rc, 2)

    def test_string_pids_match_their_parent(self):
        p = os.path.join(self.tmp, "snap.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"processes": [{"name": "node", "pid": "10", "ppid": 11, "age_h": 1},
                                     {"name": "shell", "pid": 11, "ppid": 0, "age_h": 2}]}, f)
        self.assertEqual(wc.load_snapshot(p)[0][0]["pid"], 10)
        _, finds, _ = wc.machine_section(wc.load_config(None), wc.load_snapshot(p)[0], 8.0, posix=False)
        self.assertEqual(finds, [])

    def test_reused_parent_pid_is_an_orphan(self):
        procs = [{"name": "node", "pid": 10, "ppid": 11, "age_h": 30, "mb": 5},
                 {"name": "notepad", "pid": 11, "ppid": 0, "age_h": 1, "mb": 5}]
        _, finds, _ = wc.machine_section(wc.load_config(None), procs, 8.0, posix=False)
        self.assertIn("1x orphaned node", finds)

    def test_long_names_match_truncated_linux_ps(self):
        cfg = wc.load_config(None)
        cfg["must_run"] = ["my-long-sync-client"]
        procs = [{"name": "my-long-sync-cl", "pid": 5, "ppid": 1, "age_h": 1, "mb": 5}]
        _, finds, _ = wc.machine_section(cfg, procs, 8.0, posix=True)
        self.assertNotIn("my-long-sync-client is not running", finds)

    def test_days_out_of_range(self):
        with self.assertRaises(SystemExit):
            run("--days", "99999999", "--no-audit", "--repo", DEMO)

    def test_this_project_only_skips_other_projects(self):
        rc, out, _ = self.plain("--this-project-only", "--strict")
        self.assertEqual(rc, 3)  # the synthetic sessions ran in another folder than DEMO
        self.assertIn("NOT CHECKED: tokens", out)


class TestRoundTwoFixes(Base):
    """Second blind review: crashes on odd input, files touched that are not ours, silent gaps."""

    def write(self, name, text, bom=False):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8-sig" if bom else "utf-8") as f:
            f.write(text)
        return p

    def quick(self, *extra):
        return run("--repo", DEMO, "--projects", self.projects, "--no-audit", "--no-processes",
                   "--state", self.state, "--out", self.out, *extra)

    def test_huge_integers_never_crash(self):
        big = "1" + "0" * 400
        rc, _, _ = self.quick("--config", self.write("c.json", '{"logs_gb_max": %s}' % big))
        self.assertEqual(rc, 2)
        snap = self.write("s.json", '{"processes": [{"name": "n", "pid": 1, "mb": %s}]}' % big)
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--processes-from", snap, "--state", self.state, "--out", self.out)
        self.assertEqual(rc, 2)
        self.write("state.json", '{"history": [{"date": "2025-12-30", "days": 7, "total_wt": 1}, {"date": "2025-12-31", "days": 7, "total_wt": %s}]}' % big)
        rc, _, _ = self.demo(state_from=None)
        self.assertEqual(rc, 0)
        self.assertIn("1 malformed history entry dropped", read(self.out))

    def test_deep_nesting_is_an_error_not_a_crash(self):
        deep = "[" * 100000 + "]" * 100000
        rc, _, _ = self.quick("--config", self.write("c.json", deep))
        self.assertEqual(rc, 2)
        self.write("state.json", deep)
        rc, _, _ = self.quick()
        self.assertEqual(rc, 2)
        self.assertEqual(read(self.state), deep)

    def test_foreign_json_as_state_is_left_alone(self):
        for text in ('{\n  // editor settings\n  "a": 1,\n}', "", "{}", '{"history": 5}'):
            self.write("state.json", text)
            rc, _, err = self.quick()
            self.assertEqual(rc, 2, text)
            self.assertIn("refusing to touch it", err)
            self.assertEqual(read(self.state), text)
            self.assertFalse(os.path.exists(self.state + ".bad"))

    def test_bom_files_are_read(self):
        rc, _, _ = self.quick("--config", self.write("c.json", '{"logs_gb_max": 5}', bom=True))
        self.assertEqual(rc, 0)
        self.write("state.json", read(STATE_EX), bom=True)
        self.demo(state_from=None)
        self.assertIn("tokens +32 % against 2025-12-31", read(self.out).splitlines()[0])

    def test_out_never_overwrites_a_file_that_is_not_its_report(self):
        snap = self.write("snap.json", read(SNAPSHOT))
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--processes-from", snap, "--state", self.state, "--out", snap)
        self.assertEqual(rc, 2)
        readme = self.write("README.md", "# precious")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", readme)
        self.assertEqual(rc, 2)
        self.assertEqual(read(readme), "# precious")
        self.assertEqual(read(snap), read(SNAPSHOT))
        self.quick()
        rc, _, _ = self.quick()  # its own report from an earlier run may be replaced
        self.assertEqual(rc, 0)

    def test_paths_under_a_file_are_refused_before_writing(self):
        f = self.write("file.txt", "x")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", os.path.join(f, "r.md"))
        self.assertEqual(rc, 2)
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", os.path.join(f, "s.json"), "--out", self.out)
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(self.out))

    def test_unmeasured_ram_and_missing_log_folder_are_not_checked(self):
        snap = self.write("snap.json", '{"ram_free_gb": null, "processes": [{"name": "node", "pid": 5, "ppid": 4}, {"name": "x", "pid": 4, "ppid": 1}]}')
        rc, out, _ = run("--repo", DEMO, "--projects", os.path.join(self.tmp, "nonexist"), "--no-audit",
                         "--processes-from", snap, "--state", self.state, "--out", self.out, "--strict")
        self.assertEqual(rc, 3)
        self.assertIn("free RAM", out)
        self.assertIn("session log folder", out)

    def test_missing_or_old_baseline_is_in_the_headline(self):
        rc, out, _ = self.demo("--strict", state_from=None)  # no state at all
        self.assertIn("NOT CHECKED: token trend (no earlier 7-day run)", out)
        shutil.copy(STATE_EX, self.state)
        _, out, _ = self.demo(today="2026-12-21")
        self.assertIn("token trend (previous 7-day run is 355 days old)", out)

    def test_creep_survives_mid_week_and_daily_runs(self):
        hist = [{"date": d, "days": 7, "total_wt": w, "agents": {}} for d, w in
                (("2025-11-23", 300000), ("2025-11-30", 300000), ("2025-12-07", 300000), ("2025-12-11", 700000),
                 ("2025-12-12", 700000), ("2025-12-13", 700000), ("2025-12-14", 700000))]
        hist += [{"date": f"2025-12-{d:02d}", "days": 1, "total_wt": 1, "agents": {}} for d in range(1, 31)]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        self.demo(today="2025-12-21", state_from=None)
        self.assertIn("since 2025-11-23 (slow creep)", read(self.out).splitlines()[0])
        kept = [(h["date"], h["days"]) for h in json.loads(read(self.state))["history"]]
        self.assertIn(("2025-11-23", 7), kept)

    def test_strict_snapshot_types(self):
        for snap in ('{"posix": "false", "processes": []}', '{"processes": [{"name": "n", "pid": 1.5}]}',
                     '{"processes": [{"name": "n", "pid": true}]}'):
            p = self.write("snap.json", snap)
            rc, _, _ = run("--repo", DEMO, "--no-audit", "--processes-from", p, "--state", self.state, "--out", self.out)
            self.assertEqual(rc, 2, snap)

    def test_names_equal_after_linux_truncation_are_flagged_only_on_linux(self):
        cfg = self.write("c.json", '{"watch": {"backup-runner-alpha": 1, "backup-runner-alphb": 100}}')
        for posix in ("true", "false"):
            snap = self.write("s.json", '{"posix": %s, "ram_free_gb": 8, "processes": [{"name": "backup-runner-a", "pid": 5, "ppid": 0, "age_h": 5}]}' % posix)
            rc, out, _ = run("--repo", DEMO, "--projects", self.projects, "--no-audit", "--config", cfg,
                             "--processes-from", snap, "--state", self.state, "--out", self.out)
            self.assertEqual(rc, 0)
            self.assertEqual("the same 15 characters on Linux" in out, posix == "true", posix)

    def test_same_file_twice_in_file_caps_is_refused(self):
        rc, _, _ = self.quick("--config", self.write("c.json", '{"file_caps": {"notes/todo.md": 1, "notes\\\\todo.md": 2}}'))
        self.assertEqual(rc, 2)

    def test_impossible_today_is_refused(self):
        for bad in ("2026-02-30", "\uff12\uff10\uff12\uff16-01-01"):
            rc, _, _ = self.quick("--today", bad)
            self.assertEqual(rc, 2, bad)

    def test_internal_error_is_exit_4_not_findings(self):
        old = wc.main
        try:
            wc.main = lambda argv=None: 1 / 0
            with redirect_stderr(io.StringIO()):
                self.assertEqual(wc.cli(), 4)
        finally:
            wc.main = old


class TestRoundThreeFixes(Base):
    """Third blind review: other spellings of the same file, and gaps the first line did not show."""

    def write(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def quick(self, *extra):
        return run("--repo", DEMO, "--projects", self.projects, "--no-audit", "--no-processes",
                   "--state", self.state, "--out", self.out, *extra)

    @unittest.skipUnless(os.name == "nt", "Windows path spellings")
    def test_windows_aliases_of_a_file_are_refused(self):
        victim = self.write("victim.txt", "precious")
        for out in (self.state + ".", self.state + " ", victim + ":x", os.path.join(self.tmp, "LONGFI~1.JSO")):
            rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", out)
            self.assertEqual(rc, 2, out)
        self.assertEqual(read(victim), "precious")
        self.assertFalse(os.path.exists(self.state))

    def test_report_never_replaces_the_state_it_just_moved_aside(self):
        cut = '{\n "history": [{"date": "2026-12-14", "days": 7, "total_wt": 123'
        self.write("state.json", cut)
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", self.state + ".bad")
        self.assertEqual(rc, 2)
        self.assertEqual(read(self.state), cut)
        self.assertFalse(os.path.exists(self.state + ".bad"))

    def test_large_valid_state_is_read_whole(self):
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": [{"date": "2025-12-31", "days": 7, "total_wt": 1,
                                    "agents": {f"agent-{i}": i for i in range(300000)}}]}, f)
        self.assertGreater(os.path.getsize(self.state), 5_000_000)
        rc, out, _ = self.quick()
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.state + ".bad"))

    def test_a_note_that_only_starts_like_a_report_is_kept(self):
        note = self.write("notes.md", "Weekly check notes: buy milk")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", note)
        self.assertEqual(rc, 2)
        self.assertEqual(read(note), "Weekly check notes: buy milk")

    def test_runs_over_another_scope_are_not_compared(self):
        self.demo(today="2026-01-07", state_from=None)  # no hand-made entries without a scope
        rc, out, _ = run("--projects", self.projects, "--repo", DEMO, "--config", CONFIG, "--processes-from", SNAPSHOT,
                         "--state", self.state, "--out", self.out, "--today", "2026-01-14", "--this-project-only")
        self.assertIn("NOT CHECKED: tokens", out)  # nothing counted in DEMO, and no cross-scope comparison
        other = os.path.join(self.tmp, "other-logs")
        shutil.copytree(self.projects, other)
        _, out, _ = run("--projects", other, "--repo", DEMO, "--no-processes", "--state", self.state,
                        "--out", self.out, "--today", "2026-01-14")
        self.assertIn("token trend (no earlier 7-day run)", out)

    def test_skipped_parts_are_in_the_first_line(self):
        _, out, _ = self.quick()
        self.assertIn("SKIPPED: tokens (--no-audit), machine (--no-processes)", out.splitlines()[0])

    def test_overlapping_and_old_baselines_are_not_checked_and_not_findings(self):
        hist = [{"date": "2026-01-05", "days": 7, "total_wt": 100000, "agents": {}}]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        _, out, _ = self.demo(state_from=None)
        head = out.splitlines()[0]
        self.assertIn("token trend (previous 7-day run only 2 days ago)", head)
        self.assertNotIn("tokens +", head)
        os.remove(self.state)
        shutil.copy(STATE_EX, self.state)
        _, out, _ = self.demo(today="2026-12-21")
        head = out.splitlines()[0]
        self.assertIn("is 355 days old", head)
        self.assertNotIn("tokens +", head)

    def test_baseline_without_total_is_not_checked(self):
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": [{"date": "2025-12-31", "days": 7, "total_wt": None, "agents": {}}]}, f)
        _, out, _ = self.demo(state_from=None)
        self.assertIn("token trend (run 2025-12-31 has no total)", out)

    def test_missing_main_thread_means_startup_not_checked(self):
        logs = os.path.join(self.tmp, "logs")
        shutil.copytree(self.projects, logs)
        for root, _d, files in os.walk(logs):
            for fn in files:
                if fn.endswith(".jsonl") and os.path.basename(root) != "subagents":
                    os.utime(os.path.join(root, fn), (0, 0))
        _, out, _ = run("--projects", logs, "--repo", DEMO, "--no-processes", "--state", self.state, "--out", self.out)
        self.assertIn("startup context (no main-thread session in the window)", out)

    def test_notes_are_announced_in_the_first_line(self):
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": [{"date": 5}, {"date": "2025-12-31", "days": 7}]}, f)
        _, out, _ = self.quick()
        self.assertIn("1 NOTE in the report", out.splitlines()[0])

    def test_backslash_file_caps_work_everywhere(self):
        cfg = self.write("c.json", '{"file_caps": {"notes\\\\todo.md": 3000}}')
        _, out, _ = self.quick("--config", cfg)
        self.assertIn("notes/todo.md 3 606 B", out)


class TestRoundFourFixes(Base):
    def write(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_own_report_with_a_long_first_line_is_still_recognised(self):
        cfg = self.write("c.json", json.dumps({"must_run": [f"some-long-service-name-{i}" for i in range(40)]}))
        for _ in range(2):
            rc, out, _ = run("--repo", DEMO, "--no-audit", "--config", cfg, "--processes-from", SNAPSHOT,
                             "--state", self.state, "--out", self.out)
            self.assertEqual(rc, 0)
        self.assertGreater(len(out.splitlines()[0]), 600)

    def test_user_note_mentioning_the_tool_is_kept(self):
        note = self.write("c.md", "Weekly check 2026-01-01: x\n\nSee _weekly_check.py output.\nMY NOTES\n")
        rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", note)
        self.assertEqual(rc, 2)
        self.assertIn("MY NOTES", read(note))

    def test_foreign_json_with_a_history_key_is_left_alone(self):
        for text in ('{"history": ["ls -la", "git status"], "settings": {"theme": "dark"}, "version": 3}',
                     '{"history": ["ls -la"]}', '{\n  "history": [], // recent files\n  "maxItems": 50\n}\n'):
            self.write("state.json", text)
            rc, _, _ = run("--repo", DEMO, "--no-audit", "--no-processes", "--state", self.state, "--out", self.out)
            self.assertEqual(rc, 2, text)
            self.assertEqual(read(self.state), text)
            self.assertFalse(os.path.exists(self.state + ".bad"))

    def test_creep_baseline_has_an_age_limit(self):
        hist = [{"date": "2025-09-17", "days": 7, "total_wt": 1000, "agents": {}},
                {"date": "2025-12-31", "days": 7, "total_wt": 741000, "agents": {}}]
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"history": hist}, f)
        self.demo(state_from=None)
        self.assertNotIn("slow creep", read(self.out).splitlines()[0])

    def test_move_aside_never_replaces_an_existing_copy(self):
        a, b = self.write("a.json", "A"), self.write("b.json", "B")
        with self.assertRaises(OSError):
            wc.move_no_replace(a, b)
        self.assertEqual((read(a), read(b)), ("A", "B"))


if __name__ == "__main__":
    unittest.main()
