"""End-to-end tests: every one drives the real command line in a real git repository."""
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import yaml

TOOL = Path(__file__).resolve().parent.parent / "stage8.py"
sys.path.insert(0, str(TOOL.parent))
import stage8  # noqa: E402

TIER3 = {
    "plan": {"intent": {"use": "intent"}, "ticket": {"use": "ticket"}, "compliance": "true"},
    "code": {"committed": {"use": "committed"}, "branch": {"use": "branch"},
             "review": {"use": "review"}},
    "build": {"package": "mkdir -p dist && cp app.txt dist/", "sign": "true",
              "artifacts": ["dist"]},
    "test": {"lint": {"use": "syntax"}, "unit": "true", "e2e": "true", "sast": "true",
             "load": "true"},
    "release": {"tag": {"use": "tag"}, "version": {"use": "version"},
                "changelog": {"use": "changelog"}},
    "deploy": {"canary": "true", "push": 'echo "$S8_SHA" > "$LIVE"',
               "rollback": 'echo "back to $S8_PREVIOUS_SHA" > "$LIVE"'},
    "operate": {"config": "true", "scaling": "true", "flags": "true", "secrets": "true"},
    "monitor": {"ping": "true", "alerts": "true", "traces": "true", "feedback": "true"},
}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.live = self.tmp / "live"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "GITHUB_", "S8_", "GITLAB_", "BITBUCKET_", "CIRCLE"))
                    and k not in ("CI", "JENKINS_URL")}  # tests start on "somebody's own computer"
        self.env |= {"LIVE": str(self.live), "HOME": str(self.tmp), "PYTHONDONTWRITEBYTECODE": "1"}
        self.key = self.tmp / "key"
        self.keygen(self.key)
        self.env["S8_SIGNING_KEY"] = str(self.key)
        self.git("init", "-qb", "main")
        self.git("config", "user.email", "dev@example.com")
        self.git("config", "user.name", "Dev")

    def keygen(self, path):
        subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                       check=True)

    def git(self, *a, cwd=None):
        return subprocess.run(["git", *a], cwd=cwd or self.repo, env=self.env, check=True,
                              text=True, capture_output=True).stdout.strip()

    def s8(self, *a, code=0, cwd=None):
        p = subprocess.run([sys.executable, str(TOOL), *a], cwd=cwd or self.repo, env=self.env,
                           text=True, capture_output=True)
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, code, out)
        return out

    def write(self, name, text):
        p = self.repo / name
        p.parent.mkdir(exist_ok=True)
        p.write_text(text)

    def commit(self, msg="change"):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD")

    def config(self, tier=3, **over):
        self.s8("trust", "dev", str(self.key) + ".pub")
        stages = {**TIER3, **over}
        self.write("stage8.yaml", yaml.safe_dump(
            {"stage8": 1, "project": "demo", "tier": tier, "stages": stages}, sort_keys=False))

    def ready(self, tier=3, msg="feat: thing", **over):
        """A repository on a reviewed feature branch that satisfies tier 3."""
        self.write(".gitignore", "dist/\n")
        self.write("app.txt", "hello")
        self.config(tier, **over)
        self.commit("start")
        self.git("checkout", "-qb", "work")
        self.s8("plan", "Ship the thing", "--ticket", "ABC-1")
        return self.commit(msg + "\n\nReviewed-by: Pat <pat@example.com>")

    def state(self, ref="HEAD"):
        return json.loads(self.s8("status", ref, "--json"))


class Tiers(Base):
    def test_init_is_runnable_out_of_the_box(self):
        self.write("app.py", "print('hi')\n")
        self.s8("init")
        self.s8("plan", "First ship")
        self.commit()
        self.assertIn("passed through monitor", self.s8("run"))
        out = self.s8("verify")
        self.assertIn("waived: deploy.push, monitor.ping", out)

    def test_generated_config_is_valid_for_every_stack(self):
        stacks = {
            "package.json": '{"scripts": {"build": "x", "test": "y", "lint": "z"}}',
            "go.mod": "module x", "Cargo.toml": "", "vercel.json": "{}", "fly.toml": "",
        }
        for name, text in stacks.items():
            with self.subTest(name):
                self.write(name, text)
                self.s8("init", "--project", "my app: x")
                cfg = yaml.safe_load((self.repo / "stage8.yaml").read_text())
                self.assertEqual(stage8.validate(cfg), ([], []))
                (self.repo / "stage8.yaml").unlink()
                (self.repo / name).unlink()

    def test_tiers_are_cumulative(self):
        for stage, tiers in stage8.REQUIRED.items():
            self.assertLessEqual(set(tiers[1]), set(tiers[2]), stage)
            self.assertLessEqual(set(tiers[2]), set(tiers[3]), stage)

    def test_tier_3_runs_end_to_end(self):
        sha = self.ready()
        self.s8("run")
        self.assertEqual(self.live.read_text().strip(), sha)
        self.assertIn("v0.1.0", self.git("tag", "--points-at", "HEAD"))
        self.s8("verify")

    def test_raising_the_tier_lists_gaps_and_blocks_until_filled(self):
        self.write("app.py", "")
        self.s8("init")
        out = self.s8("tier", "3", "--set", code=1)
        self.assertIn("sast: <your command>", out)
        self.assertIn("review: {use: review}", out)
        self.assertIn("tier: 1", (self.repo / "stage8.yaml").read_text())
        self.config(1)
        self.s8("tier", "3", "--set")
        self.assertIn("tier: 3", (self.repo / "stage8.yaml").read_text())


class Config(Base):
    def problems(self, text=None, **over):
        self.config(**over)
        if text:
            self.write("stage8.yaml", text((self.repo / "stage8.yaml").read_text()))
        self.commit()
        return self.s8("run", code=2)

    def test_missing_stage(self):
        self.config()
        cfg = yaml.safe_load((self.repo / "stage8.yaml").read_text())
        del cfg["stages"]["operate"]
        self.assertIn("stage 'operate' is missing: all eight must appear, even if empty",
                      stage8.validate(cfg)[0])

    def test_extra_stage(self):
        self.assertIn("eight stages are fixed", self.problems(party={"x": "true"}))

    def test_duplicate_key(self):
        self.assertIn("duplicate key", self.problems(text=lambda t: t + "tier: 1\n"))

    def test_wrong_order(self):
        d = {"push": "true", "canary": "true", "rollback": "true"}
        self.assertIn("in this order: canary, push, rollback", self.problems(deploy=d))

    def test_unknown_builtin(self):
        t = {**TIER3["test"], "unit": {"use": "magic"}}
        self.assertIn("unknown built-in", self.problems(test=t))

    def test_waivers(self):
        t = {k: v for k, v in TIER3["test"].items() if k != "load"}
        for waiver, expect in [("later", "need an 'until' date"),
                               ({"reason": "x", "until": "2001-01-01"}, "must be a date"),
                               ({"until": None}, "needs a reason")]:
            with self.subTest(expect):
                self.config(test={**t, "waive": {"load": waiver}})
                cfg = yaml.safe_load((self.repo / "stage8.yaml").read_text())
                self.assertIn(expect, " ".join(stage8.validate(cfg)[0]))

    def test_expired_waiver_blocks(self):
        import datetime
        t = {k: v for k, v in TIER3["test"].items() if k != "load"}
        t["waive"] = {"load": {"reason": "x", "until": datetime.date(2001, 1, 1)}}
        self.assertIn("waiver expired", self.problems(test=t))


class Gates(Base):
    def test_uncommitted_work_is_refused(self):
        self.ready()
        self.write("app.txt", "changed")
        self.assertIn("commit your changes first", self.s8("run", code=2))

    def test_no_plan(self):
        self.config()
        self.commit()
        self.assertIn("in this commit", self.s8("run", code=1))

    def test_direct_commit_to_main_fails_but_a_merge_passes(self):
        self.ready()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m",
                 "merge\n\nReviewed-by: Pat <pat@example.com>")
        self.s8("run", "--to", "code")
        self.s8("plan", "More", "--ticket", "ABC-2")
        self.commit("direct")
        self.assertIn("committed straight to main", self.s8("run", code=1))

    def test_reviewing_yourself_does_not_count(self):
        self.ready()
        self.git("commit", "-q", "--amend", "-m", "x\n\nReviewed-by: Dev <DEV@example.com>")
        self.assertIn("other than the author", self.s8("run", code=1))

    def test_a_shipped_plan_cannot_be_reused(self):
        self.ready()
        self.s8("run")
        self.write("app.txt", "v2")
        self.commit("fix: y\n\nReviewed-by: Pat <pat@example.com>")
        self.assertIn("already shipped", self.s8("run", code=1))

    def test_syntax_error(self):
        self.write("bad.py", "def (:\n")
        self.ready()
        self.assertIn("bad.py", self.s8("run", code=1))

    def test_step_that_edits_source_fails(self):
        self.ready(build={**TIER3["build"], "sign": "echo x >> app.txt"})
        self.assertIn("no longer matches the commit", self.s8("run", code=1))

    def test_build_without_identity_fails(self):
        self.ready(build={"package": "true", "sign": "true"})
        self.assertIn("nothing identifies what was built", self.s8("run", code=1))

    def test_swapped_artifact_is_not_deployed(self):
        self.ready()
        self.s8("run", "--to", "release")
        (self.repo / "dist/app.txt").write_text("evil")
        self.assertIn("artifacts differ", self.s8("run", code=1))
        self.assertFalse(self.live.exists())
        self.s8("run", "--from", "build")

    def test_timeout_kills_the_step(self):
        self.ready(test={**TIER3["test"], "unit": {"run": "sleep 60", "timeout": 1}})
        self.assertIn("timed out after 1s", self.s8("run", code=1))

    def test_failure_inside_a_pipe_or_multiline_command(self):
        for cmd in ("false | cat", "false\ntrue"):
            with self.subTest(cmd):
                self.git("checkout", "-q", "--orphan", "o" + str(len(cmd)))
                self.write("stage8.yaml", "")
                self.ready_again(cmd)
                self.s8("run", code=1)

    def ready_again(self, cmd):
        self.write(".gitignore", "dist/\n")
        self.write("app.txt", "x")
        self.config(1, test={"lint": cmd})
        self.s8("plan", "p")
        self.commit()


class StateMachine(Base):
    def test_resume_keeps_finished_stages(self):
        flag = self.tmp / "ok"
        self.ready(test={**TIER3["test"], "unit": f"test -e {flag}"})
        self.s8("run", code=1)
        self.assertEqual(self.state()["stages"]["test"]["status"], "failed")
        flag.touch()
        out = self.s8("run")
        self.assertIn("3. build: already passed", out)

    def test_cannot_jump_ahead(self):
        self.ready()
        self.assertIn("plan has not passed", self.s8("run", "--from", "deploy", code=2))

    def test_repeating_a_stage_reopens_later_ones(self):
        self.ready()
        self.s8("run")
        self.s8("run", "--from", "test", "--to", "test")
        self.assertIsNone(self.state()["stages"]["deploy"])
        self.assertIn("release has not passed", self.s8("verify", code=1))

    def test_monitor_failure_rolls_back_and_feeds_the_next_plan(self):
        first = self.ready()
        self.s8("run")
        self.config(3, monitor={**TIER3["monitor"], "ping": "false"})
        self.s8("plan", "Second", "--ticket", "ABC-2")
        second = self.commit("fix: y\n\nReviewed-by: Pat <pat@example.com>")
        self.assertIn("Rolling back", self.s8("run", code=1))
        self.assertEqual(self.live.read_text().strip(), f"back to {first}")
        self.assertEqual(self.state()["stages"]["deploy"]["status"], "rolled_back")
        self.s8("plan", "Third", "--ticket", "ABC-3")
        self.assertIn(f"follows: '{second[:12]}: monitor.ping failed'",
                      (self.repo / ".stage8/plan.md").read_text())

    def test_cancelled_deploy_is_stopped_recorded_and_rolled_back(self):
        started = self.tmp / "started"
        self.ready(deploy={**TIER3["deploy"], "push": f"touch {started}; sleep 60"})
        p = subprocess.Popen([sys.executable, str(TOOL), "run"], cwd=self.repo, env=self.env,
                             stdout=subprocess.DEVNULL)
        while not started.exists():
            time.sleep(0.05)
        p.terminate()
        self.assertEqual(p.wait(20), 1)
        self.assertIn("back to", self.live.read_text())
        self.assertEqual(self.state()["stages"]["deploy"]["status"], "rolled_back")

    def test_failure_before_deploy_does_not_roll_back(self):
        self.ready(test={**TIER3["test"], "unit": "false"})
        self.assertNotIn("Rolling back", self.s8("run", code=1))

    def test_outputs_flow_to_later_steps(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/ok" else 500)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        for path, code in (("ok", 0), ("bad", 1)):
            with self.subTest(path):
                self.write("n", path)
                self.config(1, deploy={"push": f'echo "url={base}/{path}" >> "$S8_OUTPUT"'},
                            monitor={"ping": {"use": "ping", "url": "${S8_OUT_URL}",
                                              "retries": 1}})
                self.write(".gitignore", "dist/\n")
                self.write("app.txt", "x")
                self.s8("plan", "p " + path)
                self.git("checkout", "-qB", "b" + path)
                for k in ("ticket",):
                    self.write(".stage8/plan.md", (self.repo / ".stage8/plan.md").read_text()
                               .replace("intent:", "ticket: T-1\nintent:"))
                self.commit("x\n\nReviewed-by: Pat <pat@example.com>")
                self.s8("run", code=code)


class Ledger(Base):
    def rewrite(self, fn):
        text = self.git("notes", "--ref=stage8", "show", "HEAD")
        self.git("notes", "--ref=stage8", "add", "-f", "-m", fn(text), "HEAD")

    def test_edited_record_is_detected(self):
        self.ready(test={**TIER3["test"], "unit": "false"})
        self.s8("run", code=1)
        self.rewrite(lambda t: t.replace('"failed"', '"passed"'))
        self.assertIn("changed after it was written", self.s8("verify", code=1))
        self.assertIn("refusing to extend", self.s8("run", code=2))

    def test_rewritten_history_with_valid_hashes_fails_on_signature(self):
        self.ready(test={**TIER3["test"], "unit": "false"})
        self.s8("run", code=1)

        def forge(text):
            prev, out = "", []
            for e in sorted(map(json.loads, text.splitlines()), key=lambda e: e["seq"]):
                e = json.loads(json.dumps(e).replace('"failed"', '"passed"')) | {"prev": prev}
                prev = e["hash"] = stage8.digest(e)
                out.append(json.dumps(e))
            return "\n".join(out)
        self.rewrite(forge)
        self.assertIn("no valid signature", self.s8("verify", "--through", "test", code=1))
        self.assertIn("untrusted record", self.s8("run", code=2))

    def test_tier_3_needs_a_trusted_key_before_running(self):
        self.ready()
        other = self.tmp / "other"
        self.keygen(other)
        self.env["S8_SIGNING_KEY"] = str(other)
        self.assertIn("not in .stage8/signers", self.s8("run", code=2))
        del self.env["S8_SIGNING_KEY"]
        self.assertIn("must be signed", self.s8("run", code=2))
        self.assertIn("Nothing was recorded", self.s8("run", "--to", "test", "--unsigned"))
        self.assertIn("plan has not passed", self.s8("verify", code=1))
        self.assertIn("only for checks", self.s8("run", "--unsigned", code=2))

    def test_verify_against_signers_kept_elsewhere(self):
        self.ready()
        self.s8("run")
        self.assertIn("signed by dev", self.s8("verify"))
        empty = self.tmp / "empty"
        empty.write_text("")
        self.s8("verify", "--signers", str(empty), code=1)

    def test_sign_with_sets_up_this_machine(self):
        del self.env["S8_SIGNING_KEY"]
        self.write("a.py", "")
        self.s8("init")
        self.s8("sign-with", str(self.key))
        self.s8("plan", "x")
        self.commit()
        self.s8("run")
        self.assertIn("signed by dev@example.com", self.s8("verify", "--signed"))

    def test_removed_entry_is_detected(self):
        self.ready()
        self.s8("run")
        self.rewrite(lambda t: "\n".join(t.splitlines()[:2] + t.splitlines()[3:]))
        self.assertIn("sequence is broken", self.s8("verify", code=1))

    def test_record_does_not_change_the_commit(self):
        sha = self.ready()
        self.s8("run")
        self.assertEqual(self.git("rev-parse", "HEAD"), sha)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_records_travel_between_clones(self):
        self.ready()
        remote = self.tmp / "remote.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "work")
        self.s8("run", "--to", "test")
        self.s8("sync")
        clone = self.tmp / "clone"
        self.git("clone", "-qb", "work", str(remote), str(clone))
        self.s8("sync", cwd=clone)
        self.s8("verify", "--through", "test", cwd=clone)
        self.s8("run", "--to", "release", cwd=clone)
        self.s8("sync", cwd=clone)
        self.s8("sync")
        self.s8("verify", "--through", "release")

    def test_forked_records_are_detected(self):
        self.ready()
        remote = self.tmp / "remote.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "work")
        clone = self.tmp / "clone"
        self.git("clone", "-qb", "work", str(remote), str(clone))
        self.git("config", "user.email", "other@example.com", cwd=clone)
        self.s8("run", "--to", "plan")
        self.s8("run", "--to", "plan", cwd=clone)
        self.s8("sync", cwd=clone)
        self.s8("sync")
        self.assertIn("sequence is broken", self.s8("verify", "--through", "plan", code=1))


class Shared(Base):
    """One project, one remote and a teammate's copy."""

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.write("a.py", "")
        self.s8("init")
        self.git("remote", "add", "origin", str(self.remote))
        self.s8("sync", "--always")
        self.s8("plan", "First")
        self.commit()
        self.git("push", "-q", "origin", "main")
        self.mate = self.tmp / "mate"
        self.git("clone", "-q", str(self.remote), str(self.mate))
        self.git("config", "user.email", "mate@example.com", cwd=self.mate)
        self.git("config", "user.name", "Mate", cwd=self.mate)

    def new_commit(self, cwd, name):
        (cwd / f"{name}.py").write_text("")
        self.s8("plan", name, cwd=cwd)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", name, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)


class Sharing(Shared):
    def test_a_run_is_shared_and_picked_up(self):
        self.assertIn("Records shared", self.s8("run"))
        # The teammate's run fetches first, so it finds the work already done.
        self.assertIn("already done through monitor", self.s8("run", cwd=self.mate))
        self.s8("verify", cwd=self.mate)

    def test_two_people_recording_at_once_both_survive(self):
        mine, theirs = self.new_commit(self.repo, "mine"), self.new_commit(self.mate, "theirs")
        env = {**self.env}
        runs = [subprocess.Popen([sys.executable, str(TOOL), "run"], cwd=d, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for d in (self.repo, self.mate)]
        outs = [p.communicate(timeout=60)[0] for p in runs]
        for p, out in zip(runs, outs):
            self.assertEqual(p.returncode, 0, out)
            self.assertIn("Records shared", out)
        listed = self.git("notes", "--ref=stage8", "list", cwd=self.remote)
        self.assertIn(mine, listed)
        self.assertIn(theirs, listed)

    def test_offline_run_still_works_and_says_so(self):
        self.git("remote", "set-url", "origin", str(self.tmp / "gone"))
        out = self.s8("run")
        self.assertIn("only on this computer", out)
        self.assertTrue(stage8.unsent(self.repo))
        self.git("remote", "set-url", "origin", str(self.remote))
        self.s8("sync")
        self.assertFalse(stage8.unsent(self.repo))

    def test_the_github_workflow_steps_work_in_order(self):
        """Run the generated workflow's own commands, as a pull request and then as a merge."""
        self.s8("ci")
        self.commit("ci")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-qb", "change")
        self.new_commit(self.repo, "hours")
        self.git("push", "-q", "origin", "change")
        flow = yaml.safe_load((self.repo / ".github/workflows/stage8.yml").read_text())

        def github(event, ref):
            box = self.tmp / event
            self.git("clone", "-q", str(self.remote), str(box))
            if event == "pull_request":   # GitHub tests a temporary merge, on no branch
                self.git("checkout", "-q", "--detach", "origin/main", cwd=box)
                self.git("-c", "user.name=g", "-c", "user.email=g@x", "merge", "-q", "--no-ff",
                         "-m", "merge", "origin/change", cwd=box)
            env = {**self.env, "GITHUB_ACTOR": "amira-dev", "GITHUB_REF_NAME": ref, "KEY": "",
                   "RUNNER_TEMP": str(self.tmp), "GITHUB_ENV": str(self.tmp / "genv")}
            env.pop("S8_SIGNING_KEY")
            for step in flow["jobs"]["stage8"]["steps"]:
                cond = step.get("if", event)
                if "run" in step and event in cond and "pip install" not in step["run"]:
                    cmd = step["run"].replace("python ", f"{sys.executable} ")
                    p = subprocess.run(["bash", "-e", "-c", cmd], cwd=box, env=env, text=True,
                                       capture_output=True)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        github("pull_request", "1/merge")
        self.assertEqual(self.git("for-each-ref", "refs/notes", cwd=self.remote), "")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge change", "change")
        self.git("push", "-q", "origin", "main")
        github("push", "main")
        self.s8("sync")
        self.assertIn("passed through monitor", self.s8("verify"))
        self.assertEqual(self.state()["stages"]["plan"]["actor"], "amira-dev")
        self.assertIn("s8-", self.git("tag", cwd=self.remote))

    def test_dashboard_fetches_but_never_sends(self):
        self.s8("run")
        self.git("push", "-q", "origin", "main")
        before = self.git("for-each-ref", cwd=self.remote)
        board = stage8.Board([self.mate], logs=True)
        board.sync(self.mate, "origin")
        self.assertEqual(board.synced[self.mate]["problem"], "")
        self.assertFalse(board.synced[self.mate]["unsent"])
        self.assertIn("not run", self.s8("status", self.new_commit(self.mate, "x"), cwd=self.mate))
        self.s8("verify", "HEAD~1", cwd=self.mate)
        self.assertEqual(self.git("for-each-ref", cwd=self.remote), before)

    def test_problem_text_hides_credentials(self):
        p = subprocess.CompletedProcess([], 1, "", "fatal: unable to access 'https://me:tok3n@x.example/r'")
        self.assertNotIn("tok3n", stage8.why(p))


class Report(Base):
    def report(self, *a):
        self.s8("report", "-o", "../r.json", *a)
        return json.loads((self.tmp / "r.json").read_text())

    def test_outcomes_reviews_and_gaps(self):
        first = self.ready(msg="feat: <b>first</b>")
        self.s8("run")
        self.config(3, monitor={**TIER3["monitor"], "ping": "false"})
        self.s8("plan", "Second", "--ticket", "ABC-2")
        second = self.commit("fix: y\n\nReviewed-by: Pat <pat@example.com>")
        self.s8("run", code=1)
        self.write("app.txt", "later")
        third = self.commit("=cmd()")
        r = self.report()
        self.assertEqual([(d["commit"], d["outcome"], d["reviewed_by"], d["ticket"])
                          for d in r["deployments"]],
                         [(first, "Live", "pat@example.com", "ABC-1"),
                          (second, "Rolled back", "pat@example.com", "ABC-2")])
        self.assertEqual([g["commit"] for g in r["not_shipped"]], [third])
        self.assertIn("signed by dev", r["deployments"][0]["record"])
        self.s8("report", "-o", "../r.html")
        page = (self.tmp / "r.html").read_text()
        self.assertIn("&lt;b&gt;first", page)
        self.assertNotIn("<b>first", page)
        self.s8("report", "-o", "../r.csv")
        self.assertEqual(len((self.tmp / "r.csv").read_text().splitlines()), 3)
        self.assertEqual(self.report("--since", "2001-01-01", "--until", "2001-02-01")
                         ["deployments"], [])

    def test_waived_deploy_is_not_reported_as_a_deployment(self):
        self.write("a.py", "")
        self.s8("init")
        self.s8("plan", "x")
        self.commit()
        self.s8("run")
        r = self.report()
        self.assertEqual((len(r["deployments"]), len(r["not_shipped"])), (0, 1))

    def test_order_holds_when_everything_happens_in_one_second(self):
        self.git("checkout", "-qb", "w")
        shas = []
        for n in range(6):
            self.config(1, deploy={"push": "true"})
            self.write("app.txt", str(n))
            self.write(".gitignore", "dist/")
            self.s8("plan", f"p{n}", "--ticket", "T-1")
            shas.append(self.commit(f"c{n}\n\nReviewed-by: P <p@example.com>"))
            self.s8("run")

        for sha in shas:   # give every record the same time, with valid hashes
            prev, out = "", []
            for e in sorted(map(json.loads, self.git("notes", "--ref=stage8", "show", sha)
                                .splitlines()), key=lambda e: e["seq"]):
                e |= {"at": "2026-12-22T12:00:00+00:00", "prev": prev}
                prev = e["hash"] = stage8.digest(e)
                out.append(json.dumps(e))
            self.git("notes", "--ref=stage8", "add", "-f", "-m", "\n".join(out), sha)
        rows = self.report("--since", "2026-12-01", "--until", "2026-12-31")["deployments"]
        self.assertEqual([d["commit"] for d in rows], shas)
        self.assertEqual([d["outcome"] for d in rows], ["Replaced"] * 5 + ["Live"])
        self.s8("dashboard", "-o", str(self.tmp / "b.html"))
        text = (self.tmp / "b.html").read_text().split('type="application/json">')[1]
        views = json.loads(text.split("</script>")[0])["projects"][0]["releases"]
        self.assertEqual([v["sha"] for v in views], shas[::-1])

    def test_redeploy_is_a_second_row(self):
        self.ready()
        self.s8("run")
        self.s8("run", "--from", "deploy")
        self.assertEqual([d["outcome"] for d in self.report()["deployments"]],
                         ["Replaced", "Live"])

    def test_carried_over_plan_is_called_out(self):
        self.config(1, deploy={"push": "true"})
        self.write("app.txt", "1")
        self.write(".gitignore", "dist/")
        self.git("checkout", "-qb", "w")
        self.s8("plan", "First", "--ticket", "T-1")
        for n in "12":
            self.write("app.txt", n)
            self.commit(f"change {n}\n\nReviewed-by: P <p@example.com>")
            self.s8("run")
        self.assertEqual([d["intent"] for d in self.report()["deployments"]],
                         ["First", "No new plan. Last one: First"])


FAKE_NPX = r"""#!/bin/bash
# Stand-in for the Vercel tool. $FAKE/live holds the live deployment's id.
shift 2
case $1 in
  inspect) echo "{\"url\":\"shop-$(cat $FAKE/live)-team-1.vercel.app\",\"aliases\":[\"shop.vercel.app\",\"shop-team-1.vercel.app\"]}";;
  deploy) id=$(date +%N | md5sum | cut -c1-9); cp -r "$2" $FAKE/$id; echo "https://shop-$id-team-1.vercel.app";;
  promote|rollback) id=$(sed -E 's/.*shop-([a-z0-9]{9})-.*/\1/' <<< "$2"); [ -d $FAKE/$id ] && echo $id > $FAKE/live;;
esac
"""


class Vercel(Base):
    def test_recipe_deploys_checks_and_rolls_back(self):
        fake = self.tmp / "fake"
        (fake / "firstdep0").mkdir(parents=True)
        (fake / "live").write_text("firstdep0")
        for name, text in (("npx", FAKE_NPX),
                           ("curl", '#!/bin/bash\ncat $FAKE/$(cat $FAKE/live)/version.txt\n')):
            (fake / name).write_text(text)
            (fake / name).chmod(0o755)
        self.env |= {"FAKE": str(fake), "PATH": f"{fake}:{self.env['PATH']}"}
        self.write(".gitignore", "build/\n")
        self.s8("recipe", "vercel", "--project", "shop", "--site", "shop.vercel.app")
        stages = {"build": {"package": 'mkdir -p build && echo "$S8_SHA" > build/version.txt',
                            "artifacts": ["build"]},
                  "deploy": {k: f"bash ci/vercel.sh {k}" for k in ("before", "push", "rollback")}}
        check = {"ping": "true", "version": "bash ci/vercel.sh check"}

        def ship(msg, monitor, code=0):
            self.config(1, **stages, monitor=monitor)
            self.s8("plan", msg, "--ticket", "T-1")
            self.commit(msg + "\n\nReviewed-by: P <p@example.com>")
            self.s8("run", code=code)
            return (fake / "live").read_text()
        self.git("checkout", "-qb", "w")
        good = ship("good", check)
        self.assertNotEqual(good, "firstdep0")
        self.assertEqual(ship("bad", {**check, "drill": "false"}, code=1), good)
        self.assertEqual(self.state()["stages"]["deploy"]["status"], "rolled_back")
        self.assertNotEqual(ship("good again", check), good)

    def test_init_never_deploys(self):
        self.write("vercel.json", "{}")
        self.write("package.json", '{"scripts":{"build":"x"},"dependencies":{"react-scripts":"5"}}')
        self.s8("init")
        text = (self.repo / "stage8.yaml").read_text()
        self.assertIn("push: no deploy target yet", text)
        self.assertIn('artifacts: ["build"]', text)
        self.assertIn("build/", (self.repo / ".gitignore").read_text())


class Tools(Base):
    def test_tools_are_recognised(self):
        scripts = {"build": "react-scripts build", "test": "vitest"}
        for step, want in {
            "npm ci && npm run build": ["npm", "React Scripts"], "npm test": ["npm", "Vitest"],
            "CI=true npx react-scripts test": ["React Scripts"],
            "bash ci/vercel.sh push": ["Vercel"], "npx -y vercel@69.7.0 deploy": ["Vercel"],
            "python3 -m pytest -q": ["pytest"], "docker build . | tee log": ["Docker"],
            "echo go make docker": [], "./ci/custom.sh": [],
        }.items():
            self.assertEqual(stage8.tools_in(step, scripts), want, step)
        self.assertEqual(stage8.tools_in({"use": "syntax"}, {}), ["stage8"])
        self.assertEqual(stage8.tools_in({"run": "./x", "tool": "Our scanner"}, {}), ["Our scanner"])

    def test_links(self):
        fill = stage8.fill_link
        self.assertEqual(fill("https://j.example/browse/{ticket}", {"ticket": "A 1/2"}),
                         "https://j.example/browse/A%201%2F2")
        self.assertEqual(fill("https://{deployed}", {"deployed": "x-1.vercel.app"}),
                         "https://x-1.vercel.app")
        self.assertEqual(fill("https://j.example/{ticket}", {}), "")
        self.assertEqual(fill("{report}", {"report": "https://r.example/7"}), "https://r.example/7")
        self.assertEqual(fill("{report}", {"report": "javascript:alert(1)"}), "")
        self.assertEqual(stage8.tool_home("https://j.example/browse/{ticket}"), "https://j.example")
        self.assertEqual(stage8.tool_home("https://{deployed}"), "")
        for bad in ("javascript:alert(1)", "ftp://x", 7):
            self.assertTrue(stage8.check_step("x", {"run": "true", "link": bad}), bad)

    def test_links_reach_the_dashboard_and_hide_credentials(self):
        self.ready(plan={**TIER3["plan"],
                         "ticket": {"use": "ticket", "link": "https://j.example/browse/{ticket}"}},
                   test={**TIER3["test"], "sast": {
                       "run": 'echo "scan=https://s.example/9" >> "$S8_OUTPUT"', "link": "{scan}"}})
        self.s8("run")
        self.git("remote", "add", "origin", "https://user:tok3n@github.com/acme/shop.git")
        self.git("update-ref", "refs/remotes/origin/work", "HEAD")
        self.s8("dashboard", "-o", str(self.tmp / "b.html"))
        page = (self.tmp / "b.html").read_text()
        r = json.loads(page.split('type="application/json">')[1].split("</script>")[0]
                       )["projects"][0]["releases"][0]
        self.assertEqual(r["ticket_link"], "https://j.example/browse/ABC-1")
        self.assertEqual(r["commit_link"], "https://github.com/acme/shop/commit/" + r["sha"])
        self.assertEqual([x["link"] for x in r["stages"]["test"]["steps"] if x["name"] == "sast"],
                         ["https://s.example/9"])
        self.assertNotIn("tok3n", page)

    def test_where_each_stage_was_done(self):
        self.ready(plan={**TIER3["plan"],
                         "ticket": {"use": "ticket", "link": "https://j.example/{ticket}"}},
                   test={**TIER3["test"], "unit": {"run": "true", "tool": "Jest"},
                         "e2e": {"run": "true", "tool": "Playwright"}},
                   deploy={**TIER3["deploy"], "canary": "true", "push": {
                       "run": 'echo "at=https://d.example/7" >> "$S8_OUTPUT"', "link": "{at}",
                       "tool": "Vercel"}})
        self.s8("run", "--to", "build")
        self.env |= {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "https://github.com",
                     "GITHUB_REPOSITORY": "acme/shop", "GITHUB_RUN_ID": "42"}
        self.s8("run")
        self.git("remote", "add", "origin", "https://github.com/acme/shop.git")
        self.git("update-ref", "refs/remotes/origin/work", "HEAD")
        self.s8("dashboard", "-o", str(self.tmp / "b.html"))
        page = (self.tmp / "b.html").read_text()
        r = json.loads(page.split('type="application/json">')[1].split("</script>")[0]
                       )["projects"][0]["releases"][0]
        got = {k: (v["ref"].get("text"), v["ref"].get("url")) for k, v in r["stages"].items()}
        run = "https://github.com/acme/shop/actions/runs/42"
        self.assertEqual(got["plan"], ("ABC-1", "https://j.example/ABC-1"))
        self.assertEqual(got["code"], (r["sha"][:7], "https://github.com/acme/shop/commit/" + r["sha"]))
        self.assertEqual(got["test"], ("Jest +1", run))
        self.assertEqual(got["release"], ("v0.1.0", "https://github.com/acme/shop/releases/tag/v0.1.0"))
        self.assertEqual(got["deploy"], ("Vercel", "https://d.example/7"))
        failed = {"status": "failed", "ran_on": {}, "steps": [
            {"status": "passed", "tools": ["ESLint"]}, {"status": "failed", "tools": ["Jest"]}]}
        self.assertEqual(stage8.where_done("test", failed, "a" * 40, "", {}, "")["text"], "Jest")
        self.assertEqual(r["stages"]["build"]["ran_on"], {"name": "Own computer"})
        self.assertEqual(r["stages"]["test"]["ran_on"], {"name": "GitHub Actions", "url": run})

    def test_repository_name_never_shows_credentials(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        self.assertEqual(stage8.repository(), {"name": "", "url": ""})
        self.git("remote", "add", "origin", "x")
        for remote, name, url in (
                ("https://me:tok3n@github.com/acme/shop.git", "acme/shop", "https://github.com/acme/shop"),
                ("git@gitlab.com:acme/web/shop.git", "acme/web/shop", "https://gitlab.com/acme/web/shop"),
                ("https://me:tok3n@git.corp.example/acme/shop.git", "acme/shop", ""),
                ("git@git.corp.example:acme/shop.git", "acme/shop", "")):
            self.git("remote", "set-url", "origin", remote)
            self.assertEqual(stage8.repository(), {"name": name, "url": url}, remote)

    def test_assign_keeps_the_rest_of_the_file(self):
        self.write("a.py", "")
        self.s8("init")
        before = (self.repo / "stage8.yaml").read_text()
        self.s8("assign", "all", "Amira")
        self.s8("assign", "operate", "Platform: team")   # was `operate: {}`
        self.s8("assign", "test", "Sam")
        self.s8("assign", "test", "Priya")
        text = (self.repo / "stage8.yaml").read_text()
        cfg = yaml.safe_load(text)
        self.assertEqual((cfg["owner"], cfg["stages"]["test"]["owner"],
                          cfg["stages"]["operate"]["owner"]), ("Amira", "Priya", "Platform: team"))
        self.assertEqual(text.count("owner:"), 3)
        for line in before.splitlines():
            if line != "  operate: {}":
                self.assertIn(line, text)
        self.assertEqual(stage8.validate(cfg), ([], []))
        self.assertIn("Priya", self.s8("tools"))

    def test_assign_refuses_a_layout_it_cannot_edit(self):
        self.config(1)
        p = self.repo / "stage8.yaml"
        cfg = yaml.safe_load(p.read_text())
        p.write_text(f"stage8: 1\nproject: x\ntier: 1\nstages: {json.dumps(cfg['stages'])}\n")
        before = p.read_text()
        self.assertIn("yourself", self.s8("assign", "test", "Sam", code=2))
        self.assertEqual(p.read_text(), before)


class Dashboard(Base):
    def snapshot(self, *a, cwd=None):
        self.s8("dashboard", "-o", str(self.tmp / "b.html"), *a, cwd=cwd)
        page = (self.tmp / "b.html").read_text()
        text = page.split('type="application/json">')[1].split("</script>")[0]
        return json.loads(text)["projects"]

    def test_snapshot_shows_live_and_rolled_back(self):
        self.ready(msg="feat: </script><script>alert(1)</script>")
        self.s8("run")
        self.config(3, monitor={**TIER3["monitor"], "ping": "echo hunter2; false"})
        self.s8("plan", "Second", "--ticket", "ABC-2")
        self.commit("fix: y\n\nReviewed-by: Pat <pat@example.com>")
        self.s8("run", code=1)
        self.write("app.txt", "later")
        self.commit("not run")
        self.s8("assign", "monitor", "Sam")
        p, = self.snapshot(cwd=self.tmp)
        self.assertEqual(p["tooling"]["monitor"]["owner"], "Sam")
        self.assertNotIn("command", p["tooling"]["test"]["steps"][0])
        old = p["releases"][2]["stages"]["test"]
        self.assertEqual((old["owner"], old["steps"][0]["tools"], old["ran_by"]),
                         ("", ["stage8"], "dev@example.com"))
        self.assertEqual([r["result"] for r in p["releases"]],
                         ["Not run yet", "Rolled back", "Live"])
        self.assertEqual(p["releases"][1]["stages"]["monitor"]["status"], "failed")
        self.assertEqual(p["live"], p["releases"][2]["sha"])
        page = (self.tmp / "b.html").read_text()
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("hunter2", page)  # logs stay out of snapshots
        self.assertNotIn(str(self.repo), page)

    def test_broken_project_does_not_hide_the_others(self):
        self.write("a.py", "")
        self.s8("init")
        self.commit()
        other = self.tmp / "other"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        (other / "stage8.yaml").write_text("tier: [")
        a, b = self.snapshot(cwd=self.tmp)
        self.assertIn("not valid YAML", a.get("error", "") + b.get("error", ""))
        self.assertEqual(len(a["releases"]) + len(b["releases"]), 1)

    def test_people_and_access(self):
        self.write("a.py", "")
        self.s8("init")
        self.s8("person", "Amira", "dev@example.com", "amira-dev")
        self.s8("person", "Amira", "amira@work.example")
        self.s8("person", "Sam: ops", "sam-gh")
        self.assertIn("listed under both", self.s8("person", "Sam: ops", "AMIRA-DEV", code=2))
        self.s8("trust", "dev@example.com", str(self.key) + ".pub")
        self.commit()
        self.git("remote", "add", "origin", "https://github.com/acme/shop.git")
        p, = self.snapshot()
        self.assertEqual(p["people"], {
            "Amira": ["dev@example.com", "amira-dev", "amira@work.example"], "Sam: ops": ["sam-gh"]})
        self.assertEqual((p["signers"], p["repo"], p["access"]), (["dev@example.com"], "acme/shop", {}))

    def test_github_roles(self):
        import unittest.mock
        fake = self.tmp / "bin"
        fake.mkdir()
        gh = fake / "gh"
        gh.write_text("#!/bin/sh\necho 'amira-dev admin'\necho 'sam-gh read'\n")
        gh.chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{fake}:/usr/bin:/bin"}):
            self.assertEqual(stage8.github_roles("acme/shop")["roles"],
                             {"amira-dev": "admin", "sam-gh": "read"})
            gh.write_text("#!/bin/sh\nexit 1\n")
            self.assertIn("did not share", stage8.github_roles("acme/shop")["problem"])

    def test_tier_is_earned_from_what_ran(self):
        self.ready(tier=1)                     # set to 1, but it does everything tier 3 asks
        self.assertEqual(self.snapshot()[0]["earned"], 0)
        self.s8("run")
        self.assertEqual(self.snapshot()[0]["earned"], 3)

        def next_run(tier, code=0, **over):
            self.config(tier, **over)
            self.s8("plan", os.urandom(4).hex(), "--ticket", "ABC-2")
            self.commit("x\n\nReviewed-by: Pat <pat@example.com>")
            self.s8("run", code=code)
            return self.snapshot()[0]
        fewer = {k: v for k, v in TIER3["test"].items() if k not in ("load", "sast")}
        p = next_run(1, test=fewer)
        self.assertEqual((p["earned"], p["lacks"]), (2, ["test: sast", "test: load"]))
        # Skipping with a reason is fine at the tier you chose, but earns nothing above it.
        skip = {"until": __import__("datetime").date(2999, 1, 1), "reason": "x"}
        waived = {**fewer, "waive": {"load": skip, "sast": skip}}
        self.assertEqual(next_run(2, test=waived)["earned"], 2)
        self.assertEqual(next_run(3, test=waived)["earned"], 3)
        self.assertEqual(next_run(1, test={**TIER3["test"], "unit": "false"}, code=1)["earned"], 3)
        del self.env["S8_SIGNING_KEY"]
        self.assertEqual(next_run(2)["lacks"], ["signed records"])

    def test_brief_roles_and_shared_stages(self):
        self.write("a.py", "")
        self.s8("init")
        self.s8("brief")
        self.assertIn("## Requirements", (self.repo / ".stage8/brief.md").read_text())
        self.write(".stage8/brief.md", "Sells things.\n\n- [x] SHOP-1 </script>\n")
        self.assertIn("already there", self.s8("brief"))
        self.s8("assign", "deploy", "Priya", "Sam")
        self.s8("person", "Priya", "--role", "Platform: lead")
        self.s8("person", "Priya", "priya@example.com", "--role", "Head of platform")
        self.assertIn("say something", self.s8("person", "Priya", code=2))
        self.assertIn("'site' must be", self.s8("site", "javascript:alert(1)", code=2))
        self.s8("site", "https://shop.example")
        self.assertIn("Priya, Sam", self.s8("tools"))
        self.commit()
        p, = self.snapshot()
        self.assertEqual(p["tooling"]["deploy"]["owners"], ["Priya", "Sam"])
        self.assertEqual((p["roles"], p["people"]), ({"Priya": "Head of platform"},
                                                     {"Priya": ["priya@example.com"]}))
        self.assertEqual((p["site"], p["online"]), ("https://shop.example", {}))
        self.assertIn("SHOP-1", p["brief"])

    def test_online_check(self):
        class H(http.server.BaseHTTPRequestHandler):
            code = 200

            def do_GET(self):
                self.send_response(H.code)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}"
        for code, ok in ((200, True), (401, True), (404, False), (500, False)):
            H.code = code
            self.assertEqual(stage8.is_online(url)["ok"], ok, code)
        self.assertEqual(stage8.is_online("http://127.0.0.1:9")["note"],
                         "no answer from this computer")
        board = stage8.Board([], logs=True)
        board.cache = {"a": (0, {"site": url})}
        board.check_sites()
        since = board.sites[url]["since"]
        time.sleep(1.1)
        board.check_sites()
        self.assertEqual(board.sites[url]["since"], since)   # still down since the same moment
        H.code = 200
        board.check_sites()
        self.assertNotEqual(board.sites[url]["since"], since)

    def test_site_comes_from_the_live_release(self):
        ping = {"use": "ping", "url": "https://${S8_OUT_HOST}/x"}
        cfg = {"stages": {"monitor": {"ping": ping}}}
        self.assertEqual(stage8.site_of(cfg, {"host": "a.example"}), "https://a.example/x")
        self.assertEqual(stage8.site_of(cfg, {}), "")
        self.assertEqual(stage8.site_of({**cfg, "site": "https://b.example"}, {}), "https://b.example")

    def test_groups_come_from_folders_or_the_config(self):
        for path, extra in (("solo", ""), ("shop/web", ""), ("shop/api", ""),
                            ("other", "group: Shop team\n"), ("shop/node_modules", "")):
            d = self.tmp / "home" / path
            d.mkdir(parents=True)
            self.git("init", "-q", "-b", "main", cwd=d)
            self.git("config", "user.name", "Dev", cwd=d)
            self.git("config", "user.email", "dev@example.com", cwd=d)
            (d / "a.py").write_text("")
            self.s8("init", cwd=d)
            with open(d / "stage8.yaml", "a") as f:
                f.write(extra)
            self.git("add", "-A", cwd=d)
            self.git("commit", "-qm", "x", cwd=d)
        found = self.snapshot(cwd=self.tmp / "home")
        self.assertEqual({p["name"]: p["group"] for p in found},
                         {"solo": "home", "web": "shop", "api": "shop", "other": "Shop team"})
        self.assertEqual({p["group"] for p in self.snapshot(cwd=self.tmp / "home/shop")}, {"shop"})
        self.assertEqual({p["group"] for p in self.snapshot(cwd=self.tmp / "home/shop/web")}, {""})

    def test_nothing_to_show(self):
        self.assertIn("no stage8 projects here", self.s8("dashboard", cwd=self.tmp, code=2))

    def test_live_page_follows_a_run_and_refuses_other_hosts(self):
        import urllib.error
        import urllib.request
        gate = self.tmp / "gate"
        self.ready(test={**TIER3["test"], "unit": f"until [ -e {gate} ]; do sleep 0.1; done"})
        board = subprocess.Popen([sys.executable, str(TOOL), "dashboard", "--port", "18808"],
                                 cwd=self.repo, env=self.env, text=True, stdout=subprocess.PIPE)
        self.addCleanup(board.stdout.close)
        self.addCleanup(board.wait)
        self.addCleanup(board.terminate)
        board.stdout.readline()
        url = board.stdout.readline().split()[1]

        def result():
            with urllib.request.urlopen(url + "/data.json") as r:
                return json.load(r)["projects"][0]["releases"][0]["result"]
        self.assertEqual(result(), "Not run yet")
        run = subprocess.Popen([sys.executable, str(TOOL), "run"], cwd=self.repo, env=self.env,
                               stdout=subprocess.DEVNULL)
        for _ in range(100):
            if (seen := result()) == "Running test":
                break
            time.sleep(0.1)
        self.assertEqual(seen, "Running test")
        gate.touch()
        self.assertEqual(run.wait(30), 0)
        self.assertEqual(result(), "Live")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, headers={"Host": "evil.example"}))
        self.assertEqual(e.exception.code, 403)
        e.exception.close()


class Calendar(Shared):
    """Hours and bookings: who may write what, and that they reach the other computer."""

    def soon(self, hours=24):
        return int(time.time()) // 1800 + hours * 2

    def as_(self, who, where=None):
        self.git("config", "user.name", who, cwd=where)
        self.git("config", "user.email", f"{who.lower()}@example.com", cwd=where)

    def board(self, where=None):
        board = stage8.Board([where or self.repo], logs=True)
        write = board.write

        def settled(*a):  # sharing happens in the background: let it finish
            write(*a)
            for t in threading.enumerate():
                if t.name == "share":
                    t.join()
        board.write = settled
        return board

    def test_only_the_lead_books_and_people_set_only_their_own_hours(self):
        self.addCleanup(os.chdir, os.getcwd())
        self.s8("lead", "Amira")
        a = self.soon()
        self.as_("Sam")
        b = self.board()
        b.write(0, {"type": "hours", "free": True, "slots": [[a, a + 6]], "by": "Amira"})
        b.write(0, {"type": "hours", "free": False, "slots": [[a + 2, a + 4]]})
        view = b.data()["projects"][0]
        self.assertEqual(view["calendar"]["hours"], {"Sam": [[a, a + 2], [a + 4, a + 6]]})
        self.assertEqual(view["seat"], {"name": "Sam", "lead": False})
        ask = {"type": "booking", "kind": "meeting", "title": "Release review", "with": ["Sam"],
               "run": self.git("rev-parse", "HEAD"), "stage": "release", "slots": [[a, a + 2]]}
        with self.assertRaisesRegex(stage8.Stage8Error, "only the project's lead"):
            b.write(0, ask)
        self.as_("Amira")
        b = self.board()
        b.write(0, ask)
        made = b.data()["projects"][0]["calendar"]["bookings"]
        self.assertEqual([(m["title"], m["by"], m["stage"]) for m in made],
                         [("Release review", "Amira", "release")])
        for bad in ({"title": ""}, {"with": []}, {"run": "0" * 40}, {"stage": "lunch"}, {"kind": "party"},
                    {"slots": []}, {"slots": [[a, a]]}, {"slots": [[a, a + 49]]}, {"slots": [["a", 2]]},
                    {"slots": [[a + 9999, a + 10000]]}, {"slots": [[a - 100, a - 90]]}, {"type": "other"}):
            with self.assertRaises(stage8.Stage8Error, msg=bad):
                b.write(0, {**ask, **bad})
        self.as_("Sam")
        with self.assertRaisesRegex(stage8.Stage8Error, "can cancel"):
            self.board().write(0, {"type": "cancel", "booking": made[0]["id"]})
        self.as_("Amira")
        b = self.board()
        b.write(0, {"type": "cancel", "booking": made[0]["id"]})
        self.assertEqual(b.data()["projects"][0]["calendar"]["bookings"], [])

    def test_hours_from_two_computers_meet_and_stay_out_of_snapshots(self):
        self.addCleanup(os.chdir, os.getcwd())
        a = self.soon()
        self.as_("Amira")
        self.as_("Sam", self.mate)
        self.board().write(0, {"type": "hours", "free": True, "slots": [[a, a + 2]]})
        self.board(self.mate).write(0, {"type": "hours", "free": True, "slots": [[a + 1, a + 3]]})
        self.s8("sync")
        self.s8("sync", cwd=self.mate)
        self.s8("sync")
        want = {"Amira": [[a, a + 2]], "Sam": [[a + 1, a + 3]]}
        for where in (self.repo, self.mate):
            self.assertEqual(self.board(where).data()["projects"][0]["calendar"]["hours"], want)
        self.assertFalse(stage8.unsent(self.repo))
        snap = stage8.Board([self.repo], logs=False).data()["projects"][0]
        self.assertIsNone(snap["calendar"])
        self.assertEqual((snap["ids"], snap["seat"]), ([], {}))

    def test_the_calendar_ignores_lines_it_cannot_read(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        good = {"v": 1, "id": "a", "at": "2027-01-01T00:00:00+00:00", "by": "Sam", "type": "hours",
                "free": True, "times": [["2027-01-04T09:00Z", "2027-01-04T10:00Z"]]}
        self.assertTrue(stage8.read_event(json.dumps(good)))
        for bad in ("nonsense", "[]", "null", json.dumps({**good, "v": 2}), json.dumps({**good, "by": 3}),
                    json.dumps({**good, "times": [["2027-01-04T09:15Z", "2027-01-04T10:00Z"]]}),
                    json.dumps({**good, "times": [["2027-13-04T09:00Z", "2027-01-04T10:00Z"]]}),
                    json.dumps({**good, "times": 5}), json.dumps({**good, "free": "yes"})):
            self.assertIsNone(stage8.read_event(bad), bad)

    def test_only_the_dashboards_own_page_can_write(self):
        self.addCleanup(os.chdir, os.getcwd())
        self.s8("lead", "Dev")
        p = subprocess.Popen([sys.executable, str(TOOL), "dashboard", "--port", "8931"], cwd=self.repo,
                             env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.terminate)
        base = next(l for l in p.stdout if l.startswith("Dashboard:")).split()[1]
        with urllib.request.urlopen(base) as r:
            page = r.read().decode()
        token = re.search(r'"token": "([^"]+)"', page)[1]
        a = self.soon()
        body = {"project": 0, "type": "hours", "free": True, "slots": [[a, a + 2]]}

        def post(headers, data=body):
            q = urllib.request.Request(base + "/calendar", json.dumps(data).encode(), headers)
            try:
                with urllib.request.urlopen(q) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                with e:
                    return e.code
        good = {"X-Stage8": token, "Origin": base}
        self.assertEqual(post({}), 403)
        self.assertEqual(post({"Origin": base}), 403)
        self.assertEqual(post({**good, "X-Stage8": "wrong"}), 403)
        self.assertEqual(post({**good, "Origin": "http://evil.example"}), 403)
        self.assertEqual(post({**good, "Host": "evil.example", "Origin": "http://evil.example"}), 403)
        self.assertEqual(post(good, {**body, "project": 7}), 400)
        self.assertEqual(post(good, {**body, "project": -1}), 400)
        self.assertEqual(post(good, [1]), 400)
        self.assertEqual(post(good), 200)
        with urllib.request.urlopen(base + "/data.json") as r:
            text = r.read().decode()
        self.assertNotIn(token, text)
        self.assertEqual(json.loads(text)["projects"][0]["calendar"]["hours"], {"Dev": [[a, a + 2]]})


class Spec(Base):
    """SPEC.md and the code must say the same thing."""
    spec = (TOOL.parent / "SPEC.md").read_text()

    def test_step_table_matches(self):
        for stage, tiers in stage8.REQUIRED.items():
            cells = [", ".join(f"`{n}`" for n in tiers[3] if n in tiers[t] and
                               (t == 1 or n not in tiers[t - 1])) or "none" for t in (1, 2, 3)]
            self.assertIn(f"| {stage} | " + " | ".join(cells) + " |", self.spec)

    def test_hash_vector_matches(self):
        import re
        block = re.search(r"```json vector\n(.*?)```", self.spec, re.S).group(1)
        e = json.loads(block)
        self.assertEqual(stage8.digest(e), e["hash"])
        self.assertIsNone(stage8.check_chain([e], e["sha"]))

    def test_ci_files(self):
        self.config(1)
        self.s8("ci")
        flow = yaml.safe_load((self.repo / ".github/workflows/stage8.yml").read_text())
        self.assertEqual(flow[True]["push"]["branches"], ["main"])
        steps = flow["jobs"]["stage8"]["steps"]
        self.assertTrue(any("printf '%s\\n'" in x.get("run", "") for x in steps))
        self.assertEqual((self.repo / "tools/stage8.py").read_text(), TOOL.read_text())
        self.s8("ci", code=2)


class Versions(Base):
    def test_semver_bumps(self):
        self.write("stage8.yaml", "")
        self.config(1, release={"tag": {"use": "tag"}, "version": {"use": "version"}},
                    build={}, monitor={"ping": "true"}, deploy={"push": "true"})
        self.git("checkout", "-qb", "w")
        for i, (msg, want) in enumerate([
                ("feat: a", "v0.1.0"), ("fix: b", "v0.1.1"), ("feat(x): c", "v0.2.0"),
                ("feat!: d", "v0.3.0")]):
            self.s8("plan", f"p{i}", "--ticket", "T-1")
            self.commit(msg + "\n\nReviewed-by: P <p@example.com>")
            self.s8("run")
            self.assertIn(want, self.git("tag", "--points-at", "HEAD").splitlines())
        self.git("tag", "v1.0.0")
        self.git("tag", "-d", "v0.3.0")
        self.s8("plan", "major", "--ticket", "T-1")
        self.commit("fix: e\n\nBREAKING CHANGE: gone\nReviewed-by: P <p@example.com>")
        self.s8("run")
        self.assertIn("v2.0.0", self.git("tag", "--points-at", "HEAD"))


if __name__ == "__main__":
    unittest.main()
