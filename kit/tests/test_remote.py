"""`pk remote` (0.6.0): heavy steps on other machines over ssh, git and tar, opt-in by the checks.yaml `remote`
section. A fake ssh (an executable that drops the options and the host and runs the remote command here with sh -c)
stands in for the machine; a local directory holds the bare mirror and the lanes. From 0.7.2 two fake hosts, each a
home of its own, stand in for several machines (hosts_env, lane sizes, lane worktree clean-up, status)."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import gate
import remote
import stepmarks
from common import KitError, write_yaml
from test_gate import checks_data

KIT = Path(__file__).resolve().parent.parent
PK = KIT / "scripts" / "pk.py"
PY = sys.executable
TASK = "P0-M01-S01-T01"
BRANCH = f"task/{TASK}"
# The fake ssh: options and the host go, the rest runs here, with python3 meaning this interpreter and git's own
# programs (git-receive-pack, for the push) on PATH. Each call is logged. With FAKE_HOMES set (0.7.2, several hosts)
# the destination names its own home, $FAKE_HOMES/<destination>, where the command starts as ssh starts in a home;
# a destination without one does not answer (exit 255, as ssh).
FAKE_SSH = '''#!/bin/sh
echo "$*" >> "$FAKE_SSH_LOG"
while [ $# -gt 0 ]; do
  case "$1" in
    -o|-p|-i|-l|-F) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
dest=$1
shift
if [ -n "$FAKE_HOMES" ]; then
  [ -d "$FAKE_HOMES/$dest" ] || { echo "ssh: connect to host $dest: Connection refused" >&2; exit 255; }
  HOME="$FAKE_HOMES/$dest"
  export HOME
  cd "$HOME" || exit 255
fi
PATH="$FAKE_BIN:$(git --exec-path):$PATH"
export PATH
exec sh -c "$*"
'''


def sh(cwd, *argv):
    return subprocess.run(list(argv), cwd=str(cwd), check=True, capture_output=True, text=True).stdout


def commit(cwd, message):
    sh(cwd, "git", "add", "-A")
    sh(cwd, "git", "commit", "-q", "-m", message)


def section(base, **over):
    data = {"dir": str(base), "lanes": ["lane1", "lane2"],
            "setup": [[PY, "-c", "open('setup-ran', 'w').write('yes')"]],
            "env": {"LANE_FLAG": "on"}, "wrap": ["env", "WRAPPED=yes"], "lane_wrap": {"lane1": ["env", "PINNED=1"]},
            "workers": 2}
    data.update(over)
    return data


class Parse(unittest.TestCase):
    def test_an_absent_section_is_none_and_a_full_one_is_checked(self):
        self.assertIsNone(remote.parse(None))
        parsed = remote.parse({"dir": "/srv/x/", "lanes": ["lane1"], "setup": [["make", "deps"]],
                               "env": {"PK_LOCK_NAME": "their-heavy"}, "wrap": ["nice", "-n", "5"],
                               "lane_wrap": {"lane1": ["taskset", "-c", "0-5"]}, "workers": 3})
        self.assertEqual(parsed, {"host_env": "PK_REMOTE_HOST", "dir": "/srv/x/", "dir_env": None, "lanes": ["lane1"],
                                  "setup": [["make", "deps"]], "env": {"PK_LOCK_NAME": "their-heavy"},
                                  "wrap": ["nice", "-n", "5"], "lane_wrap": {"lane1": ["taskset", "-c", "0-5"]},
                                  "workers": 3})
        self.assertEqual(remote.parse({"dir_env": "LANES_DIR", "lanes": ["a"], "host_env": "MY_HOST"})["host_env"],
                         "MY_HOST")

    def test_every_bad_value_is_refused_by_name(self):
        good = {"dir": "lanes", "lanes": ["lane1"]}
        for over, words in (({"host": "x"}, "unknown key host"), ({"host_env": "a-b"}, "host_env must name"),
                            ({"dir": None}, "exactly one of dir"), ({"dir_env": "X"}, "exactly one of dir"),
                            ({"dir": "~/lanes"}, "remote.dir must be"), ({"dir": "a/../b"}, "remote.dir must be"),
                            ({"dir": "h:x"}, "remote.dir must be"), ({"lanes": []}, "remote.lanes must list"),
                            ({"lanes": ["auto"]}, "remote.lanes must list"), ({"lanes": ["a b"]}, "remote.lanes"),
                            ({"lanes": ["a", "a"]}, "names a lane twice"), ({"setup": ["make deps"]}, "remote.setup"),
                            ({"setup": [[]]}, "remote.setup"), ({"env": {"A": 1}}, "remote.env"),
                            ({"env": {"PK_LOCK_NAME": "../x"}}, "lock name"), ({"wrap": "nice"}, "remote.wrap"),
                            ({"lane_wrap": {"lane9": ["x"]}}, "lane9, not in remote.lanes"),
                            ({"workers": 0}, "remote.workers"), ({"workers": True}, "remote.workers"), ([], "mapping")):
            value = over if isinstance(over, list) else {**good, **over}
            if isinstance(value, dict):
                value = {key: item for key, item in value.items() if item is not None}
            with self.assertRaises(KitError, msg=over) as ctx:
                remote.parse(value)
            self.assertIn(words, str(ctx.exception), over)

    def test_the_checks_loader_and_doctor_see_the_section(self):
        with self.assertRaisesRegex(KitError, "remote.lanes"):
            gate._parse_checks({"remote": {"dir": "x", "lanes": []}}, ())
        self.assertEqual(gate._parse_checks({"remote": {"dir": "x", "lanes": ["l"]}}, ())["remote"]["lanes"], ["l"])


class RemoteBase(unittest.TestCase):
    """A program repository with a task branch and worktree, a `remote` section on main, and a fake remote machine:
    `<remote>/repo.git` (bare) and two lanes cloned from it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root, self.machine, self.bin = self.base / "repo", self.base / "machine", self.base / "bin"
        for path in (self.root, self.machine, self.bin):
            path.mkdir()
        sh(self.root, "git", "init", "-q", "-b", "main")
        sh(self.root, "git", "config", "user.name", "Test")
        sh(self.root, "git", "config", "user.email", "test@example.com")
        (self.root / ".gitignore").write_text("__pycache__/\n.worktrees/\n")
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "gone.txt").write_text("to be deleted\n")
        shutil.copytree(KIT / "scripts", self.root / "kit" / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / "kit" / "VERSION").write_text((KIT / "VERSION").read_text())
        write_yaml(self.root / "program" / "checks.yaml", checks_data(remote=section(self.machine)))
        commit(self.root, "init")
        self.wt = self.root / ".worktrees" / TASK.lower()
        sh(self.root, "git", "worktree", "add", "-q", "-b", BRANCH, str(self.wt))
        (self.wt / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
        commit(self.wt, "task work")
        # --no-local: no hard links into a repository whose background gc may repack its objects meanwhile
        sh(self.base, "git", "clone", "-q", "--no-local", "--bare", str(self.root), str(self.machine / "repo.git"))
        for lane in ("lane1", "lane2"):
            sh(self.base, "git", "clone", "-q", "--no-local", str(self.machine / "repo.git"), str(self.machine / lane))
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(0o755)
        (self.bin / "python3").symlink_to(PY)
        self.log = self.base / "ssh.log"
        self.env = {**os.environ, "PK_REMOTE_HOST": "lanes-host", "PK_REMOTE_SSH": str(ssh), "FAKE_SSH_LOG": str(self.log),
                    "FAKE_BIN": str(self.bin), "PK_REMOTE_POLL": "0.1", "PK_LOCK_POLL": "0.1"}
        for var in ("GIT_SSH_COMMAND", "PK_LOCK_NAME", "PK_PLANT_WORKERS"):
            self.env.pop(var, None)

    def pk(self, *argv, cwd=None, env=None):
        return subprocess.run([PY, str(PK), "remote", *argv], cwd=str(cwd or self.root), env=env or self.env,
                              capture_output=True, text=True, timeout=120)

    def ssh_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class DryRun(RemoteBase):
    def test_a_gate_dry_run_prints_the_push_to_the_mirror_and_the_lane_plan_and_runs_nothing(self):
        result = self.pk("gate", TASK, "--dry-run", "--", "--no-reuse", "$(touch pwned)")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn(f"remote: gate {TASK} on lanes-host, lane auto (the first free of lane1, lane2; waits while all "
                      "are busy)", out)
        self.assertIn(f"remote: push (to the lanes' mirror only, never to origin): git push -q --atomic --porcelain "
                      f"lanes-host:{self.machine}/repo.git refs/heads/main:refs/heads/main "
                      f"+refs/heads/{BRANCH}:refs/heads/{BRANCH}", out)
        self.assertIn(f"remote: on the lane, under its pk lock 'pk-heavy': env PINNED=1 env WRAPPED=yes python3 "
                      f"kit/scripts/pk.py gate handback {TASK} --branch {BRANCH} --no-reuse '$(touch pwned)'", out)
        self.assertIn("remote: dry run: nothing pushed, nothing run", out)
        self.assertEqual(self.ssh_calls(), [])
        self.assertFalse((self.root / "pwned").exists())

    def test_a_plants_dry_run_names_the_rows_and_a_chosen_lane(self):
        result = self.pk("plants", TASK, "--rows", "g1,g2", "--lane", "lane2", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"remote: plants {TASK} on lanes-host, lane lane2", result.stdout)
        self.assertIn(f"env WRAPPED=yes python3 kit/scripts/pk.py gate plants {TASK} --branch {BRANCH} --rows g1,g2",
                      result.stdout)
        self.assertNotIn("PINNED", result.stdout.split("ssh: ")[0])  # lane1's prefix is lane1's alone
        self.assertEqual(self.ssh_calls(), [])

    def test_a_run_dry_run_lists_what_it_ships(self):
        (self.wt / "calc.py").write_text("changed\n")
        (self.wt / "new.txt").write_text("new\n")
        (self.wt / "gone.txt").unlink()
        result = self.pk("run", "--dry-run", "--lane", "lane1", "suite", "--", PY, "-c", "print(1)", cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("remote: ships 2 changed or untracked file(s): calc.py, new.txt; deletes 1: gone.txt",
                      result.stdout)
        self.assertIn(f"refs/runs/run-{TASK.lower()}", result.stdout)
        self.assertEqual(self.ssh_calls(), [])

    def test_refusals_name_the_fix(self):
        bare = {key: value for key, value in self.env.items() if key != "PK_REMOTE_HOST"}
        for argv, env, words in ((["gate", TASK, "--dry-run"], bare, "PK_REMOTE_HOST is not set"),
                                 (["gate", TASK, "--lane", "lane9", "--dry-run"], None, "no lane lane9"),
                                 (["gate", "bad id", "--dry-run"], None, "not a usable task id"),
                                 (["run", "a b", "--", "true"], None, "owner 'a b'"),
                                 (["run", "o", "--"], None, "no command given"),
                                 (["run", "--get", "../x", "o", "--", "true"], None, "--get '../x'"),
                                 (["run", "o", "--", "cat", str(Path.home() / "x")], None, "names a path on this machine"),
                                 (["plants", TASK, "--dry-run"], None, "pass --rows"),
                                 (["plants", TASK, "--rows", "a", "--chunk-seconds", "9", "--dry-run"], None,
                                  "--chunk-seconds splits --all-pending")):
            result = self.pk(*argv, env=env, cwd=self.wt if argv[0] == "run" else None)
            self.assertEqual(result.returncode, 1, argv)
            self.assertIn(words, result.stderr, argv)
        self.assertEqual(self.ssh_calls(), [])

    def test_without_a_remote_section_pk_remote_says_it_is_opt_in(self):
        write_yaml(self.root / "program" / "checks.yaml", checks_data())
        commit(self.root, "no remote")
        result = self.pk("status")
        self.assertEqual(result.returncode, 1)
        self.assertIn("has no remote section: pk remote is opt-in", result.stderr)


class Run(RemoteBase):
    def test_a_run_ships_head_and_the_uncommitted_changes_runs_under_the_lane_lock_and_brings_back_get_paths(self):
        (self.wt / "calc.py").write_text("changed here\n")
        (self.wt / "new.txt").write_text("untracked\n")
        (self.wt / "gone.txt").unlink()
        probe = ("import json, os, sys; json.dump({'args': sys.argv[1:], 'calc': open('calc.py').read(), "
                 "'gone': os.path.exists('gone.txt'), 'new': open('new.txt').read(), "
                 "'env': [os.environ.get(k) for k in ('LANE_FLAG', 'WRAPPED', 'PINNED', 'PK_PLANT_WORKERS')], "
                 "'setup': os.path.exists('setup-ran'), "
                 "'lock': open(os.path.join(os.popen('git rev-parse --git-common-dir').read().strip(), "
                 "'pk-heavy.lock', 'owner')).read()}, open('out.json', 'w')); print('lane says hi')")
        result = self.pk("run", "--lane", "lane1", "--get", "out.json", "suite", "--", PY, "-c", probe, "$(id)",
                         "a b", cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("lane says hi", result.stdout)
        import json
        seen = json.loads((self.wt / "out.json").read_text())
        self.assertEqual(seen["args"], ["$(id)", "a b"])
        self.assertEqual((seen["calc"], seen["gone"], seen["new"]), ("changed here\n", False, "untracked\n"))
        self.assertEqual(seen["env"], ["on", "yes", "1", "2"])
        self.assertTrue(seen["setup"])
        self.assertIn("owner=run-suite", seen["lock"])
        self.assertFalse((self.machine / "lane1" / ".git" / "pk-heavy.lock").exists())  # released
        log = (self.machine / "lane1.log").read_text().splitlines()
        self.assertRegex(log[0], r"start run-suite at [0-9a-f]{12}\Z")
        self.assertTrue(any(line.endswith(" lane says hi") for line in log), log)
        self.assertRegex(log[-1], r"end run-suite exit 0\Z")
        refs = sh(self.machine / "repo.git", "git", "for-each-ref", "--format=%(refname)")
        self.assertIn(f"refs/runs/run-{TASK.lower()}", refs)
        self.assertNotIn("origin", sh(self.root, "git", "remote"))  # nothing but the mirror was pushed to
        failed = self.pk("run", "--lane", "lane2", "suite", "--", PY, "-c", "raise SystemExit(5)", cwd=self.wt)
        self.assertEqual(failed.returncode, 5, failed.stderr)

    def test_a_run_names_new_evidence_it_left_on_the_lane_and_the_get_that_brings_it_back(self):
        # 0.9.1 (R1558): a 3.4 h producer run's results record stayed on the lane because --get was not given
        (self.wt / "program" / "evidence" / TASK).mkdir(parents=True)
        (self.wt / "program" / "evidence" / TASK / "shipped.txt").write_text("from here\n")  # untracked, shipped
        write = ("import os; d = 'program/evidence/" + TASK + "/results'; os.makedirs(d, exist_ok=True); "
                 "open(d + '/rec.json', 'w').write('{}'); open('program/evidence/" + TASK + "/latest.json', 'w')"
                 ".write('{}'); open('elsewhere.txt', 'w').write('x')")
        result = self.pk("run", "--lane", "lane1", "producer", "--", PY, "-c", write, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        said = [line for line in result.stderr.splitlines() if "not copied back" in line]
        self.assertEqual(said, [
            f"remote: not copied back: program/evidence/{TASK}/latest.json "
            f"(pk remote run --get program/evidence/{TASK}/latest.json brings it back)",
            f"remote: not copied back: program/evidence/{TASK}/results/rec.json "
            f"(pk remote run --get program/evidence/{TASK}/results/rec.json brings it back)"])
        self.assertFalse((self.wt / "program" / "evidence" / TASK / "results").exists())  # nothing more copied
        got = self.pk("run", "--lane", "lane1", "--get", f"program/evidence/{TASK}/results", "producer", "--", PY,
                      "-c", write, cwd=self.wt)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(f"latest.json (pk remote run --get", got.stderr)
        self.assertNotIn("results/rec.json (pk remote run", got.stderr)
        self.assertTrue((self.wt / "program" / "evidence" / TASK / "results" / "rec.json").is_file())

    def test_status_shows_each_lane_and_its_lock(self):
        (self.machine / "lane2" / ".git" / "pk-heavy.lock").mkdir()
        (self.machine / "lane2" / ".git" / "pk-heavy.lock" / "owner").write_text(
            f"owner=someone\npid={os.getpid()}\nstarted=2026-11-09T00:00:00Z\n")
        result = self.pk("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("== lane1: ", result.stdout)
        self.assertIn("lock: free", result.stdout)
        self.assertIn("lock: busy", result.stdout)
        self.assertIn("  owner=someone", result.stdout)

    def test_auto_takes_the_first_free_lane(self):
        lock_dir = self.machine / "lane1" / ".git" / "pk-heavy.lock"
        lock_dir.mkdir()
        (lock_dir / "owner").write_text(f"owner=busy\npid={os.getpid()}\nstarted=2026-11-09T00:00:00Z\n")
        result = self.pk("run", "o", "--", PY, "-c", "print('ran')", cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"o on lanes-host:lane2 at", result.stderr)
        self.assertTrue((self.machine / "lane2.log").exists())
        self.assertFalse((self.machine / "lane1.log").exists())


# --- 0.7.2: several hosts, lane sizes, lane worktree clean-up, status -------------------------------------------

LANES = [{"name": "big", "size": "big"}, {"name": "small1", "size": "small"}, {"name": "small2", "size": "small"}]
HOSTS = {"PK_A": "alpha-host", "PK_B": "beta-host"}


class ParseHosts(unittest.TestCase):
    def test_hosts_sizes_and_the_new_keys_are_checked_and_appear_only_when_set(self):
        parsed = remote.parse({"hosts_env": ["PK_A", "PK_B"], "dir": "lanes", "lanes": [*LANES, "spare"],
                               "sizes": {"gate": "big", "plants": "small"}, "keep_worktrees": True,
                               "disk_warn_percent": 80})
        self.assertEqual((parsed["host_env"], parsed["hosts_env"]), (None, ["PK_A", "PK_B"]))
        self.assertEqual(parsed["lanes"], ["big", "small1", "small2", "spare"])
        self.assertEqual(parsed["lane_sizes"], {"big": "big", "small1": "small", "small2": "small",
                                                "spare": "default"})
        self.assertEqual((parsed["sizes"], parsed["keep_worktrees"], parsed["disk_warn_percent"]),
                         ({"gate": "big", "plants": "small"}, True, 80))
        filled = remote.config(remote.parse({"dir": "lanes", "lanes": ["lane1"]}))
        self.assertEqual((filled["host_vars"], filled["lane_sizes"], filled["sizes"], filled["keep_worktrees"],
                          filled["disk_warn_percent"]), (["PK_REMOTE_HOST"], {"lane1": "default"}, {}, False, None))

    def test_bad_hosts_and_sizes_are_refused_by_name(self):
        good = {"dir": "lanes", "lanes": LANES}
        for over, words in (({"host_env": "PK_A", "hosts_env": ["PK_B"]}, "not both"),
                            ({"hosts_env": []}, "remote.hosts_env must list"),
                            ({"hosts_env": ["a-b"]}, "remote.hosts_env must list"),
                            ({"hosts_env": ["PK_A", "PK_A"]}, "names a variable twice"),
                            ({"lanes": [{"name": "x", "cores": 2}]}, "a name and a size only"),
                            ({"lanes": [{"size": "big"}]}, "a name and a size only"),
                            ({"lanes": [{"name": "x", "size": "any"}]}, "the size of x must be a word"),
                            ({"lanes": [{"name": "x", "size": "a b"}]}, "the size of x must be a word"),
                            ({"lanes": [{"name": "x", "size": "big"}, "x"]}, "names a lane twice"),
                            ({"sizes": {"gate": "huge"}}, "remote.sizes.gate: 'huge' is not the size of a lane"),
                            ({"sizes": {"merge": "big"}}, "remote.sizes must map gate, plants and run"),
                            ({"keep_worktrees": "yes"}, "remote.keep_worktrees"),
                            ({"disk_warn_percent": 0}, "remote.disk_warn_percent"),
                            ({"disk_warn_percent": 100}, "remote.disk_warn_percent")):
            with self.assertRaises(KitError, msg=over) as ctx:
                remote.parse({**good, **over})
            self.assertIn(words, str(ctx.exception), over)


class TwoHosts(RemoteBase):
    """Two fake hosts, PK_A and PK_B, each with `lanes/repo.git` and lanes big (size big), small1 and small2 (size
    small) under its own home; the section on main gives sizes {gate: big, run: small}."""

    def setUp(self):
        super().setUp()
        self.homes = self.base / "homes"
        self.write_section()
        for dest in HOSTS.values():
            lanes = self.homes / dest / "lanes"
            lanes.mkdir(parents=True)
            sh(self.base, "git", "clone", "-q", "--no-local", "--bare", str(self.root), str(lanes / "repo.git"))
            for lane in ("big", "small1", "small2"):
                sh(self.base, "git", "clone", "-q", "--no-local", str(lanes / "repo.git"), str(lanes / lane))
        self.env.pop("PK_REMOTE_HOST", None)
        self.env.update(HOSTS, FAKE_HOMES=str(self.homes))

    def write_section(self, resume=False, **over):
        data = {"hosts_env": ["PK_A", "PK_B"], "dir": "lanes", "lanes": LANES, "sizes": {"gate": "big", "run": "small"},
                "env": {"LANE_FLAG": "on"}, **over}
        top = {"gate_runs": {"resume_passed_steps": True}} if resume else {}
        write_yaml(self.root / "program" / "checks.yaml", checks_data(remote=data, **top))
        commit(self.root, "two hosts")

    def lane(self, dest, lane):
        return self.homes / dest / "lanes" / lane

    def hold(self, dest, *lanes):
        for lane in lanes:
            held = self.lane(dest, lane) / ".git" / "pk-heavy.lock"
            held.mkdir()
            (held / "owner").write_text(f"owner=busy\npid={os.getpid()}\nstarted=2026-11-09T00:00:00Z\n")

    def free(self, dest, lane):
        shutil.rmtree(self.lane(dest, lane) / ".git" / "pk-heavy.lock")

    def run_here(self, *argv, env=None):
        return self.pk("run", *argv, "o", "--", PY, "-c", "print('ran')", cwd=self.wt, env=env)

    def where_ran(self):
        return sorted(f"{dest}:{log.stem}" for dest in HOSTS.values()
                      for log in (self.homes / dest / "lanes").glob("*.log"))

    def assert_no_destination(self, result):
        for dest in HOSTS.values():
            self.assertNotIn(dest, result.stdout + result.stderr)


class Hosts(TwoHosts):
    def test_auto_takes_the_wanted_size_in_host_order_skipping_a_busy_host_and_pushes_there_only(self):
        self.hold("alpha-host", "small1", "small2")
        result = self.run_here()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("remote: o on PK_B:small1 at ", result.stderr)
        self.assertIn("ran", result.stdout)
        self.assert_no_destination(result)
        self.assertEqual(self.where_ran(), ["beta-host:small1"])
        log = (self.homes / "beta-host" / "lanes" / "small1.log").read_text().splitlines()
        self.assertRegex(log[0], r"start run-o at [0-9a-f]{12} on PK_B:small1\Z")
        pushes = [call for call in self.ssh_calls() if "git-receive-pack" in call]
        self.assertEqual(len(pushes), 1, pushes)
        self.assertIn("beta-host", pushes[0])
        refs = {dest: sh(self.homes / dest / "lanes" / "repo.git", "git", "for-each-ref", "--format=%(refname)")
                for dest in HOSTS.values()}
        self.assertIn(f"refs/runs/run-{TASK.lower()}", refs["beta-host"])
        self.assertNotIn("refs/runs/", refs["alpha-host"])

    def test_size_any_and_another_size_override_the_default_and_lane_and_host_pin(self):
        self.hold("alpha-host", "big")
        self.assertEqual(self.run_here("--size", "any").returncode, 0)  # big is busy: the next lane of any size
        self.assertEqual(self.where_ran(), ["alpha-host:small1"])
        self.assertIn("remote: o on PK_B:big at ", self.run_here("--size", "big").stderr)  # alpha's big is busy
        self.assertIn("remote: o on PK_A:small2 at ", self.run_here("--lane", "small2").stderr)
        self.assertIn("remote: o on PK_B:small2 at ", self.run_here("--host", "PK_B", "--lane", "small2").stderr)
        self.hold("alpha-host", "small1")
        self.assertIn("remote: o on PK_B:small1 at ", self.run_here("--lane", "small1").stderr)  # any host

    def test_auto_waits_while_every_lane_of_the_size_is_busy_and_never_takes_another_size(self):
        for dest in HOSTS.values():
            self.hold(dest, "small1", "small2")
        proc = subprocess.Popen([PY, str(PK), "remote", "run", "o", "--", PY, "-c", "print('ran')"], cwd=str(self.wt),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            def polls():  # the log is read by line; each poll's script ends with one `echo none` line (and a quote)
                return sum(call.startswith("echo none") for call in self.ssh_calls())

            deadline = time.time() + 300  # a second poll of both hosts has started, however loaded the machine is
            while polls() < 4 and time.time() < deadline:
                time.sleep(0.1)
            self.assertGreaterEqual(polls(), 4, "no second poll")
            self.assertIsNone(proc.poll())  # both big lanes are free, and still it waits
            self.free("beta-host", "small2")
            out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("remote: every lane of size small is busy; waiting for one", err)
        self.assertIn("remote: o on PK_B:small2 at ", err)
        self.assertEqual(self.where_ran(), ["beta-host:small2"])

    def test_an_unset_and_an_unreachable_host_are_skipped_with_one_note_each(self):
        unset = {key: value for key, value in self.env.items() if key != "PK_A"}
        result = self.run_here(env=unset)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("remote: PK_A is not set; its lanes are skipped", result.stderr)
        self.assertIn("remote: o on PK_B:small1 at ", result.stderr)
        result = self.run_here(env={**self.env, "PK_A": "gone-host"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("remote: PK_A does not answer; its lanes are skipped until it does"), 1)
        self.assertIn("remote: o on PK_B:small1 at ", result.stderr)
        self.assertNotIn("gone-host", result.stderr)

    def test_refusals_name_the_fix(self):
        bare = {key: value for key, value in self.env.items() if key not in HOSTS}
        for argv, env, words in ((["--size", "huge"], None, "no lane has size huge"),
                                 (["--lane", "big", "--size", "big"], None, "not both"),
                                 (["--host", "PK_C"], None, "no host variable PK_C in remote.hosts_env"),
                                 ([], bare, "none of PK_A, PK_B is set")):
            result = self.run_here(*argv, env=env)
            self.assertEqual(result.returncode, 1, argv)
            self.assertIn(words, result.stderr, argv)
        result = self.pk("gate", TASK, "--size", "tiny", "--dry-run")
        self.assertIn("no lane has size tiny", result.stderr)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_dry_run_names_the_host_variables_never_their_values(self):
        result = self.pk("gate", TASK, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"remote: gate {TASK} on PK_A or PK_B (in that order), lane auto (the first free big lane of "
                      "big; waits while all are busy)", result.stdout)
        self.assertIn("git push -q --atomic --porcelain '<PK_A>:lanes/repo.git'", result.stdout)
        self.assert_no_destination(result)
        result = self.pk("plants", TASK, "--rows", "g1", "--host", "PK_B", "--size", "any", "--dry-run")
        self.assertIn(f"remote: plants {TASK} on PK_B, lane auto (the first free of big, small1, small2;",
                      result.stdout)
        self.assertEqual(self.ssh_calls(), [])


class Worktrees(TwoHosts):
    def setUp(self):
        super().setUp()
        self.small1 = self.lane("beta-host", "small1")
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "keep.txt").write_text("not the lane's\n")
        trees = self.small1 / ".worktrees"
        sh(self.small1, "git", "worktree", "add", "-q", "--detach", str(trees / "old-task"))
        (trees / "old-task" / "node_modules").mkdir()
        (trees / "old-task" / "node_modules" / "out").symlink_to(self.outside)  # a link inside: unlinked only
        (trees / "run-stale").mkdir()
        (trees / "run-stale" / "big.bin").write_bytes(b"x" * 1024)
        (trees / "a-link").symlink_to(self.outside)  # a link at the top: unlinked only
        (trees / "stray.txt").write_text("stray\n")

    def test_a_step_keeps_only_its_own_worktree_and_never_follows_a_link_out(self):
        result = self.run_here("--host", "PK_B", "--lane", "small1", "--get", "out.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("remote: removed 4 earlier lane worktree(s) under .worktrees", result.stdout)
        self.assertEqual(sorted(os.listdir(self.small1 / ".worktrees")), [f"run-{TASK.lower()}"])
        self.assertEqual((self.outside / "keep.txt").read_text(), "not the lane's\n")
        listed = sh(self.small1, "git", "worktree", "list", "--porcelain")
        self.assertNotIn("old-task", listed)  # pruned
        self.assertIn(f"run-{TASK.lower()}", listed)
        marks = self.small1 / ".git" / "pk-fetch"
        self.assertEqual(os.listdir(marks), [])  # the copy-back cleared its mark
        again = self.run_here("--host", "PK_B", "--lane", "small1")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("removed", again.stdout)
        self.assertEqual(sorted(os.listdir(self.small1 / ".worktrees")), [f"run-{TASK.lower()}"])

    def test_keep_worktrees_turns_the_clean_up_off(self):
        self.write_section(keep_worktrees=True)
        result = self.run_here("--host", "PK_B", "--lane", "small1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(os.listdir(self.small1 / ".worktrees")),
                         ["a-link", "old-task", f"run-{TASK.lower()}", "run-stale", "stray.txt"])

    def clean(self, top, keep, wait="0.3"):
        common = self.base / "common"
        return subprocess.run([PY, "-c", remote._CLEAN, keep, str(common), wait], cwd=str(top), capture_output=True,
                              text=True, check=True).stdout

    def test_the_clean_up_waits_for_a_pending_copy_back_and_refuses_a_linked_worktrees_directory(self):
        top = self.base / "lane"
        (top / ".worktrees" / "earlier").mkdir(parents=True)
        (top / ".worktrees" / "mine").mkdir()
        (self.base / "common" / "pk-fetch").mkdir(parents=True)
        (self.base / "common" / "pk-fetch" / "earlier").write_text("")
        out = self.clean(top, "mine")
        self.assertIn("remote: waiting for the copy-back from .worktrees/earlier", out)
        self.assertEqual(os.listdir(top / ".worktrees"), ["mine"])
        self.assertEqual(os.listdir(self.base / "common" / "pk-fetch"), [])  # a mark past its wait goes too
        linked = self.base / "linked"
        linked.mkdir()
        (linked / ".worktrees").symlink_to(self.outside)
        self.assertIn(".worktrees is not a plain directory here; no lane worktree removed", self.clean(linked, "x"))
        self.assertEqual(os.listdir(self.outside), ["keep.txt"])


    # 0.11.1: a tool a step started in its own session outlives the step; the clean-up and the run's end stop it.
    def sleeper(self, *args, ignore_term=False):
        """A process in its own session (as Node's `detached` makes one) whose arguments are `args`; its pid."""
        code = ("import signal, time\n" + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "")
                + "time.sleep(120)")
        proc = subprocess.Popen([PY, "-c", code, *map(str, args)], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
        return proc

    def gone(self, proc, seconds=5.0):
        until = time.time() + seconds
        while proc.poll() is None and time.time() < until:
            time.sleep(0.1)
        return proc.poll() is not None

    def test_reap_stops_what_names_the_worktree_spares_the_rest_and_its_own_ancestors(self):
        wt = self.base / "lane" / ".worktrees" / "run-x"
        wt.mkdir(parents=True)
        tied = self.sleeper(wt / "node_modules" / "wrangler.js")
        stubborn = self.sleeper(wt / "workerd", ignore_term=True)
        other = self.sleeper(self.base / "elsewhere" / "tool.js")
        # the reaper runs under a shell that names the worktree itself: an ancestor, never stopped
        shell = f"cd {shlex.quote(str(wt.parent.parent))} && {shlex.quote(PY)} -c {shlex.quote(remote._REAP)} " \
                f".worktrees/run-x; echo after {shlex.quote(str(wt))}"
        done = subprocess.run(["sh", "-c", shell], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PK_REAP_WAIT": "1"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("remote: stopped 2 process(es) left running in .worktrees/run-x", done.stdout)
        self.assertIn("after", done.stdout)
        self.assertTrue(self.gone(tied) and self.gone(stubborn))
        self.assertIsNone(other.poll())

    def test_the_clean_up_stops_what_still_runs_in_an_earlier_worktree_and_in_its_own(self):
        top = self.base / "lane"
        (top / ".worktrees" / "earlier").mkdir(parents=True)
        (top / ".worktrees" / "mine").mkdir()
        old = self.sleeper(top / ".worktrees" / "earlier" / "server.js")
        own = self.sleeper(top / ".worktrees" / "mine" / "server.js")
        out = self.clean(top, "mine")
        self.assertIn("remote: stopped 1 process(es) left running in .worktrees/earlier", out)
        self.assertIn("remote: stopped 1 process(es) left running in .worktrees/mine", out)
        self.assertTrue(self.gone(old) and self.gone(own))
        self.assertEqual(os.listdir(top / ".worktrees"), ["mine"])


class Status(TwoHosts):
    def test_status_lists_every_host_with_disk_use_sizes_and_lock_holders_and_an_unreachable_one(self):
        self.write_section(disk_warn_percent=1)
        self.hold("beta-host", "small2")
        result = self.pk("status", env={**self.env, "PK_A": "gone-host"})
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("host PK_A: unreachable", out)
        self.assertRegex(out, r"host PK_B: disk \d+% used under lanes")
        self.assertRegex(out, r"warning: the disk of PK_B is \d+% used \(remote.disk_warn_percent 1\)")
        self.assertIn("== big: ", out)
        self.assertIn("size: big", out)
        self.assertIn("size: small", out)
        self.assertRegex(out, r"lock: busy \(held by busy for \d+d\d\dh\)")
        self.assertIn("  owner=busy", out)
        self.assertEqual(out.count("lock: free"), 2)
        self.assert_no_destination(result)
        self.assertNotIn("gone-host", out + result.stderr)
        unset = self.pk("status", env={key: value for key, value in self.env.items() if key != "PK_A"})
        self.assertIn("host PK_A: not set", unset.stdout)

    def test_a_step_warns_at_its_start_when_the_disk_is_past_the_mark(self):
        self.write_section(disk_warn_percent=1)
        result = self.run_here()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stderr, r"remote: warning: the disk of PK_A is \d+% used \(remote.disk_warn_percent 1\)")


# --- 0.7.3: main reaches the mirror as a fast-forward only (KF-67), ad-hoc tasks (KF-71), the fingerprint on a lane
# (KF-70) and pk remote doctor (KF-72) ---------------------------------------------------------------------------

PROBE = [PY, "-c", "print('ran')"]


class MirrorMain(RemoteBase):
    """The task branch and refs/runs/<name> stay forced; main is pushed only as a fast-forward of the mirror's."""

    def mirror(self, ref):
        return sh(self.machine / "repo.git", "git", "rev-parse", "-q", "--verify", ref).strip()

    def local(self, ref):
        return sh(self.root, "git", "rev-parse", ref).strip()

    def advance_mirror(self) -> str:
        """The mirror's main moves past this checkout's, as when a current checkout pushed meanwhile."""
        other = self.base / "other"
        sh(self.base, "git", "clone", "-q", "--no-local", str(self.machine / "repo.git"), str(other))
        sh(other, "git", "config", "user.name", "Test")
        sh(other, "git", "config", "user.email", "test@example.com")
        (other / "later.txt").write_text("later\n")
        commit(other, "a later main")
        sh(other, "git", "push", "-q", "origin", "main")
        return self.mirror("refs/heads/main")

    def test_a_fast_forward_of_main_is_pushed_and_the_task_branch_is_still_forced(self):
        (self.root / "more.txt").write_text("more\n")
        commit(self.root, "main moves on")
        sh(self.wt, "git", "commit", "-q", "--amend", "-m", "task work, amended")  # the branch is rewritten
        result = self.pk("gate", TASK, "--lane", "lane1", "--dry-run")
        self.assertIn(f"refs/heads/main:refs/heads/main +refs/heads/{BRANCH}:refs/heads/{BRANCH}", result.stdout)
        result = self.pk("run", "--lane", "lane1", "o", "--", *PROBE, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mirror("refs/heads/main"), self.local("main"))
        self.assertEqual(self.mirror(f"refs/runs/run-{TASK.lower()}"), self.local(BRANCH))
        sh(self.wt, "git", "commit", "-q", "--amend", "-m", "task work, amended again")
        result = self.pk("run", "--lane", "lane1", "o", "--", *PROBE, cwd=self.wt)  # a rewritten run ref is forced
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mirror(f"refs/runs/run-{TASK.lower()}"), self.local(BRANCH))

    def test_a_stale_main_is_refused_and_nothing_is_pushed_or_run(self):
        newer = self.advance_mirror()
        branch_before = self.mirror(f"refs/heads/{BRANCH}")
        (self.wt / "calc.py").write_text("changed\n")
        commit(self.wt, "more task work")
        for argv, cwd in ((["run", "--lane", "lane1", "o", "--", *PROBE], self.wt),
                          (["gate", TASK, "--lane", "lane1"], None)):
            result = self.pk(*argv, cwd=cwd)
            self.assertEqual(result.returncode, 1, (argv, result.stdout, result.stderr))
            self.assertIn("refused: the main of the lanes' mirror is not an ancestor of this checkout's main",
                          result.stderr, argv)
            self.assertIn("Nothing was pushed and nothing ran", result.stderr)
            self.assertIn("--force-main", result.stderr)
        self.assertEqual(self.mirror("refs/heads/main"), newer)
        self.assertEqual(self.mirror(f"refs/heads/{BRANCH}"), branch_before)  # atomic: the branch did not go either
        self.assertNotIn("refs/runs/", sh(self.machine / "repo.git", "git", "for-each-ref", "--format=%(refname)"))
        self.assertFalse((self.machine / "lane1.log").exists())
        self.assertEqual(sum("git-receive-pack" in call for call in self.ssh_calls()), 2)  # one try each, no retry

    def test_force_main_replaces_the_mirror_main(self):
        self.advance_mirror()
        dry = self.pk("gate", TASK, "--lane", "lane1", "--force-main", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(" +refs/heads/main:refs/heads/main ", dry.stdout)
        self.assertNotIn("--force-main", dry.stdout)  # a pk remote option, never passed to the gate
        result = self.pk("run", "--lane", "lane1", "--force-main", "o", "--", *PROBE, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ran", result.stdout)
        self.assertEqual(self.mirror("refs/heads/main"), self.local("main"))


class AdHoc(RemoteBase):
    """`pk remote gate` takes an ad-hoc AH-<nnnn> as `pk gate handback` does."""

    def test_an_ad_hoc_task_runs_its_gate_on_a_lane_like_a_register_task(self):
        adhoc, wt = "AH-0001", self.root / ".worktrees" / "ah-0001"
        missing = self.pk("gate", adhoc, "--lane", "lane2")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("pk worktree new AH-0001; ad-hoc work takes an ID first: pk adhoc add", missing.stderr)
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{adhoc}", str(wt))
        (wt / "chore.txt").write_text("a chore\n")
        commit(wt, "the chore")
        dry = self.pk("gate", adhoc, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"python3 kit/scripts/pk.py gate handback {adhoc} --branch task/{adhoc}", dry.stdout)
        # On the lane, echo stands in for the gate (wrap), so the test sees the command the lane ran.
        write_yaml(self.root / "program" / "checks.yaml",
                   checks_data(remote=section(self.machine, wrap=["echo", "lane-ran"], lane_wrap={})))
        commit(self.root, "echo on the lanes")
        result = self.pk("gate", adhoc, "--lane", "lane2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"lane-ran python3 kit/scripts/pk.py gate handback {adhoc} --branch task/{adhoc}", result.stdout)
        lane_wt = self.machine / "lane2" / ".worktrees" / "ah-0001"
        self.assertEqual((lane_wt / "chore.txt").read_text(), "a chore\n")
        self.assertEqual(sh(lane_wt, "git", "rev-parse", "HEAD"), sh(wt, "git", "rev-parse", "HEAD"))


class FingerprintOnALane(RemoteBase):
    """The release fingerprint runs through `pk remote run` from a clean checkout, and its record comes back with
    `--get` (the command playbook 08 and 12_lanes.md give)."""

    def test_the_documented_command_brings_back_a_record_that_validates(self):
        shutil.copytree(KIT / "templates", self.root / "kit" / "templates")  # the record's schema
        write_yaml(self.root / "program" / "checks.yaml", checks_data(remote=section(self.machine, setup=[])))
        write_yaml(self.root / "program" / "release-set.yaml", {"toolchain": [], "entries": [
            {"id": "unit", "argv": ["python3", "-c", "print('release ok')"], "track": "plain", "kind": "check"}]})
        commit(self.root, "a release set")
        head12 = self.local("HEAD")[:12]
        result = self.pk("run", "--lane", "lane1", "--get", f"program/evidence/fingerprint/{head12}", "fingerprint",
                         "--", "python3", "kit/scripts/pk.py", "fingerprint", "run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"fingerprint {head12}: complete true, all as expected true", result.stdout)
        record = self.root / "program" / "evidence" / "fingerprint" / head12 / "fingerprint.json"
        self.assertTrue(record.is_file())
        check = subprocess.run([PY, str(PK), "fingerprint", "validate", str(record)], cwd=str(self.root),
                               env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    local = MirrorMain.local


class Doctor(TwoHosts):
    def test_doctor_checks_each_host_and_names_each_problem(self):
        for var in ("SSL_CERT_FILE", "DOCKER_HOST"):  # the fake ssh passes this machine's environment on
            self.env.pop(var, None)
        result = self.pk("doctor")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for var in HOSTS:
            for what in ("python3 3.", "git", "tar", "mirror", "lane big", "lane small1", "lane small2"):
                self.assertIn(f"host {var}: ok {what}", result.stdout)
        self.assertIn("remote doctor: ok", result.stdout)
        shutil.rmtree(self.lane("beta-host", "small2"))
        self.write_section(env={"SSL_CERT_FILE": "/nowhere/cert.pem", "DOCKER_HOST": "unix:" + "///nowhere/docker.sock"})
        result = self.pk("doctor", env={**self.env, "PK_A": "gone-host"})
        self.assertEqual(result.returncode, 1)
        out = result.stdout
        self.assertIn("host PK_A: problem: unreachable", out)
        self.assertIn("host PK_B: problem: lane small2: no checkout at", out)
        self.assertIn("host PK_B: ok lane small1", out)
        self.assertIn("host PK_B: problem: SSL_CERT_FILE names a file that is not on this host", out)
        self.assertIn("host PK_B: problem: DOCKER_HOST names a socket that is not on this host", out)
        self.assertIn("remote doctor: problems found", out)
        self.assert_no_destination(result)
        self.assertNotIn("gone-host", out + result.stderr)


LANE_PREPARER = """import json
import os
from pathlib import Path


def prepare(ctx):
    if os.environ.get("LANE_PREPARE_STRAY"):
        (Path(ctx.tree) / "stray.txt").write_text("not ignored")
        return None
    (Path(ctx.tree) / "deps").mkdir(exist_ok=True)
    (Path(ctx.tree) / "deps" / "ctx.json").write_text(json.dumps({
        "purpose": ctx.purpose, "root": str(ctx.root), "tree": str(ctx.tree), "head": ctx.head,
        "installed": (Path(ctx.root) / "deps-cache" / "dep.txt").read_text()}))


def register(api):
    api.prepare_tree(prepare)
"""


class PrepareTreeOnALane(RemoteBase):
    """0.7.3 (KF-73): a lane's step tree is prepared by the extensions' prepare_tree, purpose remote, with the lane's
    checkout (which holds the lane's git-ignored dependencies) as ctx.root, before setup and the step."""

    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("__pycache__/\n.worktrees/\ndeps\ndeps-cache/\nsetup-ran\n")
        (self.root / "program" / "extensions").mkdir(parents=True)
        (self.root / "program" / "extensions.yaml").write_text("api: 1\nmodules:\n  - name: deps\n")
        (self.root / "program" / "extensions" / "deps.py").write_text(LANE_PREPARER)
        commit(self.root, "an extension that prepares trees")
        sh(self.wt, "git", "merge", "-q", "main")
        (self.machine / "lane1" / "deps-cache").mkdir()
        (self.machine / "lane1" / "deps-cache" / "dep.txt").write_text("installed on lane1\n")
        self.env.pop("PK_EXT_FROM", None)

    def test_the_lane_tree_is_prepared_with_the_lane_checkout_as_root(self):
        probe = [PY, "-c", "import json; print('seen', json.dumps(json.load(open('deps/ctx.json'))))"]
        result = self.pk("run", "--lane", "lane1", "o", "--", *probe, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("step ext:deps.prepare_tree: ok (remote tree)", result.stdout)
        import json
        seen = json.loads(result.stdout.split("seen ", 1)[1].splitlines()[0])
        lane = (self.machine / "lane1").resolve()
        self.assertEqual(seen, {"purpose": "remote", "root": str(lane),
                                "tree": str(lane / ".worktrees" / f"run-{TASK.lower()}"),
                                "head": sh(self.wt, "git", "rev-parse", "HEAD").strip(),
                                "installed": "installed on lane1\n"})
        dry = self.pk("gate", TASK, "--lane", "lane1", "--dry-run")
        self.assertIn(f"ext prepare-tree remote .worktrees/{TASK.lower()} --head ", dry.stdout)

    def test_a_refusing_preparer_fails_the_step_before_it_runs(self):
        result = self.pk("run", "--lane", "lane1", "o", "--", PY, "-c", "print('the step ran')", cwd=self.wt,
                         env={**self.env, "LANE_PREPARE_STRAY": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAILED: ext:deps.prepare_tree changed what git sees in the tree", result.stdout)
        self.assertNotIn("the step ran", result.stdout)


# A stand-in pk.py: it logs which kit ran which command to $KIT_MARK, then hands over to the real kit (pk_real.py)
# beside it. As main's 0.7.2 it lacks `ext prepare-tree`, failing as that kit's argparse did (KF-75); either kit's
# `gate` only says who judged it.
KIT_SHIM = """import os
import runpy
import sys
from pathlib import Path

WHO = "{who}"
with open(os.environ["KIT_MARK"], "a", encoding="utf-8") as mark:
    mark.write(WHO + " " + " ".join(sys.argv[1:3]) + "\\n")
if WHO == "main-kit" and sys.argv[1:3] == ["ext", "prepare-tree"]:
    sys.stderr.write("pk ext: invalid choice: 'prepare-tree'\\n")
    sys.exit(2)
if sys.argv[1:2] == ["gate"]:
    print(WHO + " judged the gate")
    sys.exit(0)
runpy.run_path(str(Path(__file__).with_name("pk_real.py")), run_name="__main__")
"""


class KitFromTheRunTree(RemoteBase):
    """0.7.4 (KF-75): a branch that upgrades the kit (0.7.4 here, main's 0.7.2) runs its step's kit commands on the
    lane with its own kit; only the lane lock keeps main's. A lane kit without what the step needs is refused up
    front, before anything is pushed."""

    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("__pycache__/\n.worktrees/\ndeps\ndeps-cache/\nsetup-ran\n")
        (self.root / "program" / "extensions").mkdir(parents=True)
        (self.root / "program" / "extensions.yaml").write_text("api: 1\nmodules:\n  - name: deps\n")
        (self.root / "program" / "extensions" / "deps.py").write_text(LANE_PREPARER)
        self.shim(self.root, "main-kit", "0.7.2")
        commit(self.root, "main: kit 0.7.2 and an extension that prepares trees")
        sh(self.wt, "git", "merge", "-q", "main")
        self.shim(self.wt, "tree-kit", "0.7.4")
        commit(self.wt, "kit: upgrade to 0.7.4")
        (self.machine / "lane1" / "deps-cache").mkdir()
        (self.machine / "lane1" / "deps-cache" / "dep.txt").write_text("installed on lane1\n")
        self.mark = self.base / "kit-mark.log"
        self.env["KIT_MARK"] = str(self.mark)
        self.env.pop("PK_EXT_FROM", None)

    @staticmethod
    def shim(tree, who, version):
        scripts = tree / "kit" / "scripts"
        if not (scripts / "pk_real.py").exists():
            (scripts / "pk.py").rename(scripts / "pk_real.py")
        (scripts / "pk.py").write_text(KIT_SHIM.replace("{who}", who))
        (tree / "kit" / "VERSION").write_text(version + "\n")

    def marks(self):
        return self.mark.read_text().splitlines() if self.mark.exists() else []

    def test_a_kit_upgrade_branch_runs_on_a_lane_with_its_own_kit(self):
        result = self.pk("run", "--lane", "lane1", "o", "--", PY, "-c", "print('the step ran')", cwd=self.wt)
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertNotIn("invalid choice", out)
        self.assertIn("kit on the lane: the run tree's (main's 0.7.2, the run tree's 0.7.4)", out)
        self.assertIn("step ext:deps.prepare_tree: ok (remote tree)", result.stdout)
        self.assertIn("the step ran", result.stdout)
        self.assertEqual(self.marks(), ["main-kit lock run", "tree-kit ext prepare-tree"])

    def test_the_gate_and_prepare_tree_run_through_the_run_trees_kit(self):
        kit = f".worktrees/{TASK.lower()}/kit/scripts/pk.py"
        dry = self.pk("gate", TASK, "--lane", "lane1", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"python3 {kit} gate handback {TASK} --branch {BRANCH}", dry.stdout)
        self.assertIn(f"python3 {kit} ext prepare-tree remote .worktrees/{TASK.lower()} --head ", dry.stdout)
        self.assertIn("remote: kit on the lane: the run tree's (main's 0.7.2, the run tree's 0.7.4)", dry.stdout)
        plants = self.pk("plants", TASK, "--rows", "g1", "--lane", "lane1", "--dry-run")
        self.assertIn(f"python3 {kit} gate plants {TASK} --branch {BRANCH} --rows g1", plants.stdout)
        result = self.pk("gate", TASK, "--lane", "lane1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("step ext:deps.prepare_tree: ok (remote tree)", result.stdout)
        self.assertIn("tree-kit judged the gate", result.stdout)
        self.assertEqual(self.marks(), ["main-kit lock run", "tree-kit ext prepare-tree", "tree-kit gate handback"])

    def test_a_lane_kit_without_prepare_tree_is_refused_up_front_and_pushes_nothing(self):
        (self.wt / "kit" / "VERSION").write_text("0.7.2\n")  # the branch's kit is main's again: no prepare-tree
        commit(self.wt, "kit: back to 0.7.2")
        for argv, cwd in ((["run", "--lane", "lane1", "o", "--", *PROBE], self.wt),
                          (["run", "--lane", "lane1", "--dry-run", "o", "--", *PROBE], self.wt),
                          (["gate", TASK, "--lane", "lane1"], None), (["gate", TASK, "--dry-run"], None),
                          (["plants", TASK, "--rows", "g1", "--lane", "lane1", "--dry-run"], None)):
            result = self.pk(*argv, cwd=cwd)
            self.assertEqual(result.returncode, 1, (argv, result.stdout, result.stderr))
            said = " ".join(result.stderr.split())
            self.assertIn("refused before any push: the lane would run this step's kit commands with main's kit 0.7.2 "
                          "(main's 0.7.2, the run tree's 0.7.2), older than 0.7.3, the first kit with `pk ext "
                          "prepare-tree`", said, argv)
            self.assertIn("Nothing was pushed and nothing ran; run the step here, or merge a kit", said, argv)
            self.assertNotIn("invalid choice", result.stdout + result.stderr)
        self.assertEqual(self.ssh_calls(), [])  # no lane polled, nothing pushed
        self.assertEqual(self.marks(), [])
        self.assertFalse((self.machine / "lane1.log").exists())
        self.assertNotIn("refs/runs/", sh(self.machine / "repo.git", "git", "for-each-ref", "--format=%(refname)"))
        (self.wt / "kit" / "VERSION").write_text("0.7.4\n")  # for run, a shipped kit/VERSION is the run tree's
        dry = self.pk("run", "--lane", "lane1", "--dry-run", "o", "--", *PROBE, cwd=self.wt)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("kit on the lane: the run tree's (main's 0.7.2, the run tree's 0.7.4)", dry.stdout)


class KitOfAnOlderBranch(RemoteBase):
    def test_a_branch_whose_kit_is_older_than_mains_keeps_mains_kit(self):
        (self.root / "kit" / "VERSION").write_text("9.9.9\n")
        commit(self.root, "main: a newer kit")
        old = (KIT / "VERSION").read_text().strip()
        dry = self.pk("gate", TASK, "--lane", "lane1", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(f"python3 kit/scripts/pk.py gate handback {TASK}", dry.stdout)
        self.assertIn(f"remote: kit on the lane: main's (main's 9.9.9, the run tree's {old})", dry.stdout)


# --- 0.7.6: a failed gate step's full output is kept on the lane until the task is done (KF-77) -----------------

# A stand-in for `pk gate handback` on the lane (the section's wrap puts it first): it keeps the step's long output
# with the lane's own kit (keptlogs, under PK_LOG_STAMP), prints the gate's lines and fails as a failed test step does.
FAKE_GATE = """import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.getcwd(), "kit", "scripts"))
import keptlogs

task = sys.argv[sys.argv.index("handback") + 1]
common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                        text=True, check=True).stdout.strip()
output = "".join("ok %d\\n" % i for i in range(60)) + "FAIL realtime.test.ts > reconnects\\nAssertionError: 1 != 2\\n"
output += "".join("after %d\\n" % i for i in range(30))
log, digest, count, failures = keptlogs.keep(common, task, "test", "step test: pnpm -r test (exit 1)", output)
print("FAILED: test pnpm -r test (exit 1)")
print("kept log: %s" % log)
sys.exit(1)
"""


class KeptLogsOnALane(TwoHosts):
    def setUp(self):
        super().setUp()
        (self.root / "fake_gate.py").write_text(FAKE_GATE)
        self.write_section(wrap=["python3", "fake_gate.py"])
        self.big = self.lane("beta-host", "big")
        self.kept = self.big / ".git" / "pk-logs" / TASK

    def test_a_gate_dry_run_names_where_a_failing_step_keeps_its_log_and_the_script_keeps_and_cleans(self):
        result = self.pk("gate", TASK, "--host", "PK_B", "--lane", "big", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"remote: a failing step keeps its full output on the lane, at lanes/big/\.git/"
                                        rf"pk-logs/{TASK}/[0-9]{{8}}T[0-9]{{6}}Z-<step>\.log \(until {TASK} is merged, "
                                        r"or 14 days\); its failure digest comes back here; read the log with "
                                        rf"pk remote log {TASK}")
        ssh = result.stdout.split("remote: ssh: ", 1)[1]
        self.assertRegex(ssh, r"export PK_LOG_STAMP=[0-9]{8}T[0-9]{6}Z")
        self.assertIn("the kept-log clean-up failed; the step runs on", ssh)
        self.assert_no_destination(result)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_failed_gate_step_keeps_its_full_log_on_the_lane_brings_its_digest_back_and_log_reads_it(self):
        result = self.pk("gate", TASK, "--host", "PK_B", "--lane", "big")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        logs = sorted(self.kept.glob("*.log"))
        self.assertEqual(len(logs), 1, result.stdout + result.stderr)
        log = logs[0]
        self.assertEqual(len(log.read_text().splitlines()), 92)
        self.assertIn(f"kept log: {log}", result.stdout)  # the lane's own line, streamed, with its path there
        shown = f"lanes/big/.git/pk-logs/{TASK}/{log.name}"  # the runner's: under remote.dir, as the section says
        self.assertIn(f"remote: kept log on PK_B:big: {shown} (the step's full output; kept until {TASK} is merged, or "
                      "14 days)", result.stderr)
        local = self.root / ".git" / "pk-logs" / TASK / f"PK_B-big-{log.stem}.digest"
        self.assertIn(f"remote: failure digest (2 line(s)) copied to {local}", result.stderr)
        self.assertEqual(local.read_text().splitlines()[2:], ["61: FAIL realtime.test.ts > reconnects",
                                                              "62: AssertionError: 1 != 2"])
        self.assertIn(f"remote: read it: pk remote log {TASK} --host PK_B --lane big --file {log.name} --tail 200",
                      result.stderr)
        self.assertEqual(sorted(self.lane("alpha-host", "big").glob(".git/pk-logs/*")), [])
        listed = self.pk("log", TASK)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout.splitlines(), [f"PK_B:big {log.name} {log.stat().st_size} bytes {shown}"])
        tail = self.pk("log", TASK, "--tail", "3")
        self.assertEqual((tail.returncode, tail.stdout), (0, "after 27\nafter 28\nafter 29\n"), tail.stderr)
        self.assertIn(f"remote: PK_B:big {shown}", tail.stderr)
        grep = self.pk("log", TASK, "--host", "PK_B", "--grep", "FAIL|Assertion")
        self.assertEqual(grep.stdout.splitlines(), ["61:FAIL realtime.test.ts > reconnects",
                                                    "62:AssertionError: 1 != 2"], grep.stderr)
        dest = self.base / "copied"
        dest.mkdir()
        copy = self.pk("log", TASK, "--file", log.name, "--copy", str(dest))
        self.assertEqual(copy.returncode, 0, copy.stderr)
        self.assertEqual((dest / log.name).read_bytes(), log.read_bytes())
        self.assertNotIn("beta-host", result.stderr)  # the lane's streamed lines may name its home; the runner never
        for done in (listed, tail, grep, copy):
            self.assert_no_destination(done)
        none = self.pk("log", TASK, "--host", "PK_A", "--tail", "3")
        self.assertEqual(none.returncode, 1)
        self.assertIn(f"no kept log of {TASK} on the lanes", none.stderr)

    def test_a_lane_step_removes_a_done_tasks_and_old_kept_logs_and_keeps_an_unmerged_recent_one(self):
        status_dir = self.root / "program" / "status"
        status_dir.mkdir(parents=True)
        (status_dir / "DONE-1.json").write_text('{"status": "done"}\n')
        commit(self.root, "DONE-1 is done")
        self.write_section()  # no stand-in gate: a plain run
        kept = self.lane("alpha-host", "small1") / ".git" / "pk-logs"
        for task, days in (("DONE-1", 0), ("OLD-1", 15), (TASK, 0)):
            (kept / task).mkdir(parents=True)
            log = kept / task / "20261101T000000Z-test.log"
            log.write_text("x\n")
            then = time.time() - days * 86400
            os.utime(log, (then, then))
        result = self.run_here("--host", "PK_A", "--lane", "small1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("remote: removed the kept logs of DONE-1 (done)", result.stdout)
        self.assertIn("remote: removed the kept logs of OLD-1 (older than 14 days)", result.stdout)
        self.assertEqual(os.listdir(kept), [TASK])


# A stand-in for `pk gate handback` on the lane whose test step is a missing tool (exit 127): it writes the gate's own
# outcome record with the lane's kit and exits 75, as the real gate does for an infra failure (KF-79).
FAKE_INFRA_GATE = """import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.getcwd(), "kit", "scripts"))
import outcome

task = sys.argv[sys.argv.index("handback") + 1]
common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                        text=True, check=True).stdout.strip()
cls, reason = outcome.classify("test", ["vitest"], 127, "", [])
rec = outcome.record(task_id=task, kind="handback", result="fail", cls=cls, step="test", reason=reason, head="a" * 40,
                     main="b" * 40, where="local")
outcome.write(__import__("pathlib").Path(common), task, rec)
print(outcome.line(rec))
sys.exit(outcome.exit_code(rec))
"""

# The same stand-in, but the lane command ends with status 255 (a wrapper or a step can: only ssh itself may).
FAKE_255_GATE = FAKE_INFRA_GATE.replace("sys.exit(outcome.exit_code(rec))", "sys.exit(255)")


class Outcomes(TwoHosts):
    """KF-79: the lane's gate outcome comes back; a lane that does not answer is an infra outcome here."""

    def setUp(self):
        super().setUp()
        (self.root / "fake_gate.py").write_text(FAKE_INFRA_GATE)
        self.write_section(wrap=["python3", "fake_gate.py"])
        self.common = self.root / ".git"

    def test_lane_outcome_is_copied_back(self):
        import outcome
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        got = outcome.latest(self.common, TASK)
        self.assertEqual((got["class"], got["where"], got["step"]), ("infra", "PK_A:big", "test"))
        self.assertEqual(got["reason"], "missing tool: vitest")
        files = sorted(p.name for p in (self.common / "pk-logs" / TASK).glob("*-outcome.json"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^PK_A-big-[0-9]{8}T[0-9]{6}Z-outcome\.json$")
        self.assertIn("gate outcome copied to", result.stderr)

    def test_a_lane_command_that_exits_255_is_not_an_unreachable_lane(self):
        import outcome
        (self.root / "fake_gate.py").write_text(FAKE_255_GATE)
        self.write_section(wrap=["python3", "fake_gate.py"])
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("unreachable", result.stdout + result.stderr)
        got = outcome.latest(self.common, TASK)
        self.assertEqual((got["where"], got["kind"]), ("PK_A:big", "handback"))  # the lane's own record came back
        log = (self.lane("alpha-host", "big").parent / "big.log").read_text()
        self.assertIn("exit 255 is not ssh's", log)

    def test_a_local_write_failure_is_said_and_the_lane_exit_stands(self):
        ro = self.common / "pk-logs" / TASK
        ro.mkdir(parents=True)
        ro.chmod(0o555)
        self.addCleanup(ro.chmod, 0o755)
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("gate outcome file: none (", result.stderr)
        self.assertIn("remote: exit 75;", result.stderr)

    def test_ssh_255_writes_unreachable_infra_and_exits_75(self):
        import outcome
        ssh = self.bin / "ssh255"
        ssh.write_text(f'#!/bin/sh\ncase "$*" in *"gate handback"*) exit 255 ;; esac\nexec {self.bin / "ssh"} "$@"\n')
        ssh.chmod(0o755)
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big", env={**self.env, "PK_REMOTE_SSH": str(ssh)})
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        got = outcome.latest(self.common, TASK)
        self.assertEqual((got["class"], got["kind"], got["where"]), ("infra", "remote", "PK_A:big"))
        self.assertEqual(got["reason"], "lane unreachable (ssh exit 255)")
        self.assertEqual(list((self.common / "pk-logs" / TASK).glob("PK_A-*")), [])
        self.assertNotIn("copied back", result.stderr)


class Preflight(TwoHosts):
    """KF-83: project tool probes, free space and a preflight before a step pushes anything."""
    TOOL = ["no-such-tool-xyz", "--version"]

    def doctor_on(self, **doctor):
        from unittest import mock
        self.write_section(doctor=doctor)
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        settings = remote._settings(self.root, quiet=True)
        return settings, remote._on(settings, settings["hosts"][0])

    def test_doctor_reports_missing_tool_with_remedy(self):
        self.write_section(doctor={"tools": [{"argv": self.TOOL, "remedy": "link node_modules"}]})
        result = self.pk("doctor")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("host PK_A: problem: lane big: no-such-tool-xyz --version exited 127 \u2014 fix: link node_modules",
                      result.stdout)

    def test_doctor_ok_tool(self):
        self.write_section(doctor={"tools": [{"argv": [PY, "--version"], "remedy": "install python"}]})
        result = self.pk("doctor")
        self.assertIn("host PK_A: ok lane big tool ", result.stdout)
        self.assertNotIn("install python", result.stdout)

    def without_timeout(self, setsid=False):
        """The doctor script as a host without a `timeout` command (and, unless `setsid`, without `setsid`) runs it."""
        from unittest import mock
        text = remote._TOOLS
        for name in ("timeout",) + (() if setsid else ("setsid",)):
            line = f"command -v {name} >/dev/null 2>&1 && have_{name}=1 || have_{name}="
            self.assertIn(line, text)
            text = text.replace(line, f"have_{name}=")
        return mock.patch.object(remote, "_TOOLS", text)

    def test_tool_probe_that_sleeps_reports_timed_out(self):
        from unittest import mock
        settings, host = self.doctor_on(tools=[{"argv": ["sleep", "20"], "remedy": "stop sleeping"}])
        with mock.patch.object(remote, "TOOL_SECONDS", 1), self.without_timeout():
            started = time.monotonic()
            problems = remote.preflight(host, "big")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(problems, ["lane big: sleep 20 timed out \u2014 fix: stop sleeping"])

    def test_probe_that_ignores_term_is_killed_in_its_group(self):
        from unittest import mock
        tool = ["sh", "-c", "trap '' TERM; sleep 30; sleep 30"]
        settings, host = self.doctor_on(tools=[{"argv": tool}])
        with mock.patch.object(remote, "TOOL_SECONDS", 1), self.without_timeout():
            started = time.monotonic()
            problems = remote.preflight(host, "big")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(" timed out", problems[0])

    def test_a_tools_own_exit_143_is_not_a_timeout(self):
        settings, host = self.doctor_on(tools=[{"argv": ["sh", "-c", "exit 143"]}])
        with self.without_timeout():
            problems = remote.preflight(host, "big")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("exited 143", problems[0])
        self.assertNotIn("timed out", problems[0])

    def test_the_timeout_branch_uses_timeout_with_a_kill_grace(self):
        from unittest import mock
        (self.bin / "timeout").write_text(
            '#!/bin/sh\necho "$*" >> "$FAKE_TIMEOUT_LOG"\n[ "$1" = -k ] && shift 2\ns=$1; shift\n"$@" & p=$!\n'
            '(sleep "$s"; kill $p) >/dev/null 2>&1 & w=$!\nwait $p; c=$?; kill $w 2>/dev/null\n'
            '[ $c = 143 ] && exit "${FAKE_TIMEOUT_EXIT:-124}"\nexit $c\n')
        (self.bin / "timeout").chmod(0o755)
        log = self.base / "timeout.log"
        self.env["FAKE_TIMEOUT_LOG"] = str(log)
        settings, host = self.doctor_on(tools=[{"argv": ["sleep", "20"], "remedy": "stop"},
                                               {"argv": [PY, "--version"]}])
        with mock.patch.object(remote, "TOOL_SECONDS", 1):
            problems = remote.preflight(host, "big")
        self.assertEqual(problems, ["lane big: sleep 20 timed out \u2014 fix: stop"])
        self.assertIn("-k 5 1 sleep 20", log.read_text())

    def test_backslashes_in_a_remedy_and_argv_stay_literal(self):
        settings, host = self.doctor_on(tools=[{"argv": ["no-such-tool-xyz", "a\\nb"], "remedy": "C:\\new\\table"}])
        self.assertEqual(remote.preflight(host, "big"),
                         ["lane big: no-such-tool-xyz 'a\\nb' exited 127 \u2014 fix: C:\\new\\table"])

    def test_the_timeout_branch_counts_exit_137_as_timed_out(self):
        (self.bin / "timeout").write_text('#!/bin/sh\nexit 137\n')
        (self.bin / "timeout").chmod(0o755)
        settings, host = self.doctor_on(tools=[{"argv": ["sleep", "20"], "remedy": "stop"}])
        self.assertEqual(remote.preflight(host, "big"), ["lane big: sleep 20 timed out \u2014 fix: stop"])

    def test_tools_run_with_remote_env_exported(self):
        settings, host = self.doctor_on(tools=[{"argv": ["sh", "-c", 'test "$LANE_FLAG" = on'], "remedy": "x"}])
        self.assertEqual(remote.preflight(host, "big"), [])

    def test_the_setsid_branch_gives_the_tool_its_own_group(self):
        from unittest import mock
        (self.bin / "setsid").write_text(
            '#!/bin/sh\necho "$*" >> "$FAKE_SETSID_LOG"\n'
            'exec python3 -c \'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])\' "$@"\n')
        (self.bin / "setsid").chmod(0o755)
        log, pidfile = self.base / "setsid.log", self.base / "child.pid"
        self.env["FAKE_SETSID_LOG"] = str(log)
        tool = ["sh", "-c", f"trap '' TERM; sleep 30 & echo $! > {pidfile}; wait"]
        settings, host = self.doctor_on(tools=[{"argv": tool}])
        with mock.patch.object(remote, "TOOL_SECONDS", 1), self.without_timeout(setsid=True):
            problems = remote.preflight(host, "big")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(" timed out", problems[0])
        self.assertIn("sh -c", log.read_text())
        child = int(pidfile.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(child)], capture_output=True))
        time.sleep(0.5)
        self.assertNotEqual(subprocess.run(["kill", "-0", str(child)], capture_output=True).returncode, 0,
                            "the tool's child outlived the kill of its group")

    def test_min_free_gb_problem(self):
        settings, host = self.doctor_on(min_free_gb=999999)
        problems = remote.preflight(host, "big")
        self.assertEqual(len(problems), 1, problems)
        self.assertRegex(problems[0], r"^only \d+ GiB free under the base directory \(remote.doctor.min_free_gb 999999\) \u2014 fix: free space on the host$")
        settings, host = self.doctor_on(min_free_gb=1)
        self.assertEqual(remote.preflight(host, "big"), [])

    def test_doctor_host_flag_limits_to_one_host(self):
        result = self.pk("doctor", "--host", "PK_B")
        self.assertNotIn("host PK_A", result.stdout)
        self.assertIn("host PK_B: ok mirror", result.stdout)
        result = self.pk("doctor", "--host", "NOPE")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no host variable NOPE", result.stderr)

    def refs(self):
        (self.wt / "more.txt").write_text("a newer head\n")  # so a push, if one happens, changes the mirror
        commit(self.wt, "newer")
        return sh(self.homes / "alpha-host" / "lanes" / "repo.git", "git", "for-each-ref")

    def test_gate_with_before_steps_and_problem_exits_75_and_pushes_nothing(self):
        import outcome
        self.write_section(doctor={"tools": [{"argv": self.TOOL, "remedy": "link node_modules"}],
                                   "before_steps": True})
        before = self.refs()
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(sh(self.homes / "alpha-host" / "lanes" / "repo.git", "git", "for-each-ref"), before)
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["kind"], got["where"]), ("infra", "remote", "PK_A:big"))
        self.assertTrue(got["reason"].startswith("preflight: lane big: no-such-tool-xyz --version exited 127"),
                        got["reason"])
        self.assertIn("link node_modules", got["reason"])
        self.assertIn("gate outcome: fail, infra", result.stderr)

    def test_no_preflight_flag_skips_it(self):
        self.write_section(doctor={"tools": [{"argv": self.TOOL}], "before_steps": True})
        before = self.refs()
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big", "--no-preflight")
        self.assertNotEqual(sh(self.homes / "alpha-host" / "lanes" / "repo.git", "git", "for-each-ref"), before)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)  # the lane ran the gate (it refused the stub task)
        self.assertNotIn("preflight", result.stderr)

    def test_preflight_flag_forces_it_and_run_stops_too(self):
        self.write_section(doctor={"tools": [{"argv": self.TOOL}]})
        result = self.run_here("--preflight", "--host", "PK_A")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("preflight", result.stderr)
        self.assertEqual(self.where_ran(), [])
        self.assertEqual(self.run_here("--host", "PK_A").returncode, 0)

    def test_parse_refuses_tool_without_argv(self):
        good = {"dir": "lanes", "lanes": ["l"]}
        for doctor, words in (({"tools": [{"remedy": "x"}]}, "argv"), ({"tools": ["make"]}, "remote.doctor.tools"),
                              ({"tools": [{"argv": "make"}]}, "argv"), ({"tools": [{"argv": ["a"], "fix": "x"}]}, "fix"),
                              ({"min_free_gb": 0}, "min_free_gb"), ({"before_steps": "yes"}, "before_steps"),
                              ({"tool": []}, "unknown key tool"), ([], "remote.doctor")):
            with self.assertRaises(KitError, msg=doctor) as ctx:
                remote.parse({**good, "doctor": doctor})
            self.assertIn(words, str(ctx.exception))
        parsed = remote.parse({**good, "doctor": {"tools": [{"argv": ["a", "b"], "remedy": "r"}], "min_free_gb": 5,
                                                  "before_steps": True}})
        self.assertEqual(parsed["doctor"], {"tools": [{"argv": ["a", "b"], "remedy": "r"}], "min_free_gb": 5,
                                            "before_steps": True})
        self.assertNotIn("doctor", remote.parse(good))


# A stand-in for `pk gate handback` on the lane that uses the lane's own stepmarks: a mark of the fixed tree key is
# resumed (the gate's own line) or else saved, with the kit's `where`, and the gate then fails at its plan step.
MARK_KEY = "ab" * 32
FAKE_MARK_GATE = """import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.getcwd(), "kit", "scripts"))
import stepmarks

task = sys.argv[sys.argv.index("handback") + 1]
common = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                             text=True, check=True).stdout.strip())
key = "%s"
print("stdin bytes: %%d" %% len(sys.stdin.buffer.read()))
mark = stepmarks.load(common, task, key)
if mark is not None:
    print("step test: passed earlier on this tree (%%s, %%s); not run again" %% (mark["where"], mark["at"]))
    sys.exit(0)
stepmarks.save(common, task, key, "test", [{"argv": ["t"], "exit": 0, "output": "ok"}], stepmarks.where())
print("FAILED: plan")
sys.exit(1)
""" % MARK_KEY


class Marks(TwoHosts):
    """KF-80: a step mark travels with the task between lanes."""

    def setUp(self):
        super().setUp()
        (self.root / "fake_gate.py").write_text(FAKE_MARK_GATE)
        self.write_section(resume=True, wrap=["python3", "fake_gate.py"])
        self.common = self.root / ".git"
        self.local = self.common / "pk-logs" / TASK / "steps"

    def lane_steps(self, dest, task=TASK):
        return self.lane(dest, "big") / ".git" / "pk-logs" / task / "steps"

    def test_mark_from_host_a_resumes_on_host_b(self):
        first = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        got = json.loads((self.local / f"{MARK_KEY}.json").read_text())
        self.assertEqual(got["where"], "PK_A:big")
        second = self.pk("gate", TASK, "--host", "PK_B", "--lane", "big")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("step test: passed earlier on this tree (PK_A:big", second.stdout)
        for done in (first, second):
            self.assert_no_destination(done)
        for mark in self.local.glob("*.json"):
            self.assertNotIn("alpha-host", mark.read_text())

    def test_marks_of_other_tasks_are_not_sent(self):
        other = self.common / "pk-logs" / "OTHER-1" / "steps"
        stepmarks.save(self.common, "OTHER-1", "cd" * 32, "test", [], "local")
        stepmarks.save(self.common, TASK, "ef" * 32, "test", [], "local")
        (self.local / "notes.json").write_text("{}\n")
        (self.local / ("12" * 32 + ".json")).write_text('{"key": "')  # truncated
        result = self.pk("gate", TASK, "--host", "PK_B", "--lane", "big")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(other.is_dir())
        self.assertFalse((self.lane("beta-host", "big") / ".git" / "pk-logs" / "OTHER-1").exists())
        names = sorted(p.name for p in self.lane_steps("beta-host").iterdir())
        self.assertEqual(names, sorted([f"{'ef' * 32}.json", f"{MARK_KEY}.json"]))

    def test_resume_off_sends_nothing_and_copies_nothing(self):
        self.write_section(wrap=["python3", "fake_gate.py"])  # resume off
        stepmarks.save(self.common, TASK, "ef" * 32, "test", [], "local")
        result = self.pk("gate", TASK, "--host", "PK_B", "--lane", "big")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stdin bytes: 0", result.stdout)
        self.assertEqual(sorted(p.name for p in self.lane_steps("beta-host").iterdir()), [f"{MARK_KEY}.json"])
        self.assertEqual(sorted(p.name for p in self.local.iterdir()), [f"{'ef' * 32}.json"])  # nothing came back
        self.assertNotIn("step marks", result.stderr)
        self.assertEqual(json.loads(self.lane_steps("beta-host").joinpath(f"{MARK_KEY}.json").read_text())["where"],
                         "local")


def tar_of(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


class MarksBack(unittest.TestCase):
    """`_lane_marks`: what a lane's steps folder brings back, and what it must never do."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        sh(self.root, "git", "init", "-q", "-b", "main")
        self.settings = {"host_var": "PK_A", "base": "lanes", "host": "alpha-host", "hosts_env": ["PK_A"],
                         "keep_worktrees": False}
        self.local = self.root / ".git" / "pk-logs" / TASK / "steps"

    def mark(self, key, where="alpha-host"):
        return json.dumps({"key": key, "step": "test", "at": "2026-11-30T00:00:00Z", "where": where,
                           "entries": []}).encode()

    def back(self, members):
        with mock.patch.object(remote, "_fetch_files", return_value=members):
            remote._lane_marks(self.root, self.settings, "big", TASK)

    def test_only_new_valid_named_marks_are_written_with_the_lane_as_where(self):
        have = "ab" * 32
        stepmarks.save(self.root / ".git", TASK, have, "test", [], "local")
        new = "cd" * 32
        self.back([(f"x/steps/{have}.json", self.mark(have)), (f"x/steps/{new}.json", self.mark(new)),
                   ("x/steps/notes.json", b"{}"), (f"x/steps/{'ee' * 32}.json", b'{"key": "'),
                   (f"x/steps/{'ff' * 32}.json", self.mark("00" * 32)), (f"x/steps/{'ab' * 31}.json", b"{}")])
        self.assertEqual(sorted(p.name for p in self.local.iterdir()), sorted([f"{have}.json", f"{new}.json"]))
        self.assertEqual(json.loads((self.local / f"{new}.json").read_text())["where"], "PK_A:big")
        self.assertEqual(json.loads((self.local / f"{have}.json").read_text())["where"], "local")

    def test_a_copy_back_that_fails_says_so_and_goes_on(self):
        for failure in (KitError("pk remote: cannot read the step's files back: ssh 255"), tarfile.TarError("bad"),
                        OSError("disk")):
            with mock.patch.object(remote, "_fetch_files", side_effect=failure), \
                    mock.patch.object(remote, "_say") as say:
                remote._lane_marks(self.root, self.settings, "big", TASK)
            self.assertIn("step marks", say.call_args[0][0])
        self.assertFalse(self.local.exists())

    def test_the_marks_sent_are_a_tar_of_the_tasks_valid_marks_only(self):
        stepmarks.save(self.root / ".git", TASK, "ab" * 32, "test", [], "local")
        (self.local / "notes.json").write_text("{}\n")
        data = remote._marks_tar(self.root, TASK)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(archive.getnames(), [f"{'ab' * 32}.json"])
        self.assertIsNone(remote._marks_tar(self.root, "NOPE-1"))


class BeforePush(TwoHosts):
    """KF-86: local checks in the task worktree before a lane gate pushes anything."""

    def mirror_refs(self):
        return sh(self.homes / "alpha-host" / "lanes" / "repo.git", "git", "for-each-ref")

    def gate(self, *extra):
        return self.pk("gate", TASK, "--host", "PK_A", "--lane", "big", *extra)

    def test_before_push_ok_prints_count_and_gate_runs(self):
        self.write_section(before_push=[["true"]])
        before = self.mirror_refs()
        result = self.gate()
        self.assertIn("before push: ok (1 check(s))", result.stderr)
        self.assertNotEqual(self.mirror_refs(), before)  # the gate went on and pushed
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)  # the lane refused the stub task

    def test_before_push_failure_exits_1_pushes_nothing_and_records_test_outcome(self):
        import outcome
        self.write_section(before_push=[["sh", "-c", "echo boom; exit 3"]])
        (self.wt / "more.txt").write_text("a newer head\n")
        commit(self.wt, "newer")
        before = self.mirror_refs()
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("before push: sh -c 'echo boom; exit 3' exited 3", result.stderr)
        self.assertIn("boom", result.stderr)
        self.assertEqual(self.mirror_refs(), before)
        self.assertEqual(self.ssh_calls(), [])
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["step"], got["reason"]), ("test", "before_push", "sh exited 3"))
        self.assertIn("gate outcome: fail, test", result.stderr)

    def test_before_push_sees_base_and_head(self):
        seen = self.base / "seen.txt"
        self.write_section(before_push=[["sh", "-c", f'echo "$PK_BASE $PK_HEAD $(pwd -P)" > {seen}']])
        main, head = sh(self.root, "git", "rev-parse", "main").strip(), sh(self.root, "git", "rev-parse", BRANCH).strip()
        self.gate()
        self.assertEqual(seen.read_text().split(), [main, head, str(self.wt)])
        self.assertNotEqual(main, head)

    def test_no_before_push_flag_skips_them(self):
        self.write_section(before_push=[["false"]])
        result = self.gate("--no-before-push")
        self.assertEqual(result.stderr.count("before push:"), 1, result.stderr)
        self.assertIn("before push: skipped (--no-before-push)", result.stderr)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotEqual(self.ssh_calls(), [])  # the gate ran on the lane
        for other in (("plants", TASK, "--no-before-push"), ("run", "--no-before-push", "o", "--", "true")):
            refused = self.pk(*other)  # not a flag of plants or run
            self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
            self.assertIn("unrecognized arguments: --no-before-push", refused.stderr)

    def test_absent_key_changes_nothing(self):
        import re
        stamp = lambda text: re.sub(r"[0-9]{8}T[0-9]{6}Z|[0-9]{2}:[0-9]{2}:[0-9]{2}", "STAMP", text)
        plain = self.gate()
        flagged = self.gate("--no-before-push")  # nothing configured, so nothing to skip and nothing said
        self.assertNotIn("before push", plain.stdout + plain.stderr)
        self.assertEqual((stamp(plain.stdout), stamp(plain.stderr)), (stamp(flagged.stdout), stamp(flagged.stderr)))
        self.assertEqual(plain.returncode, flagged.returncode)

    def test_parse_refuses_non_list_argv(self):
        good = {"dir": "lanes", "lanes": ["l"]}
        for bad in ("make lint", ["make lint"], [[]], [["a", 1]], [{"argv": ["a"]}]):
            with self.assertRaises(KitError, msg=bad) as ctx:
                remote.parse({**good, "before_push": bad})
            self.assertIn("remote.before_push", str(ctx.exception))
        self.assertEqual(remote.parse({**good, "before_push": [["a", "b"], ["c"]]})["before_push"],
                         [["a", "b"], ["c"]])
        self.assertNotIn("before_push", remote.parse(good))

    def test_only_the_last_20_lines_are_shown_scrubbed_and_no_shell_is_used(self):
        marker = self.base / "shell-ran"
        script = "i=0; while [ $i -lt 50 ]; do echo line$i alpha-host; i=$((i+1)); done; exit 2"
        self.write_section(before_push=[["sh", "-c", script], ["echo", f"$(touch {marker})"]])
        result = self.gate()
        self.assertEqual(len([l for l in result.stderr.splitlines() if l.startswith("remote: line")]), 20, result.stderr)
        self.assertIn("line49 <PK_A>", result.stderr)
        self.assertNotIn("line29 ", result.stderr)
        self.assertNotIn("alpha-host", result.stderr)
        self.assertFalse(marker.exists())

    def test_argv_is_not_passed_through_a_shell(self):
        marker = self.base / "shell-ran"
        self.write_section(before_push=[["echo", f"$(touch {marker}); touch {marker}"]])
        self.assertIn("before push: ok", self.gate().stderr)
        self.assertFalse(marker.exists())

    def test_a_timeout_is_infra_exit_75_and_pushes_nothing(self):
        import outcome
        self.write_section(before_push=[["sleep", "30"]])
        with mock.patch.dict(os.environ, self.env):
            settings = remote._settings(self.root, quiet=True)
        host = remote._on(settings, settings["hosts"][0])
        before = self.mirror_refs()
        head = sh(self.root, "git", "rev-parse", BRANCH).strip()
        started = time.monotonic()
        with mock.patch.object(remote, "BEFORE_PUSH_SECONDS", 1):
            code = remote._before_push_stop(self.root, host, "big", TASK, head, head, self.wt, False)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(code, 75)
        self.assertEqual(self.mirror_refs(), before)
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["step"], got["reason"]), ("infra", "before_push", "before push: sleep timed out"))


    def test_a_check_that_cannot_run_is_a_failed_check_not_a_traceback(self):
        import outcome
        self.write_section(before_push=[["no-such-check-binary-pk"]])
        before = self.mirror_refs()
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("before push: no-such-check-binary-pk exited 127", result.stderr)
        self.assertEqual(self.mirror_refs(), before)
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["step"], got["where"]), ("test", "before_push", "local"))

    def test_a_branch_that_moves_during_the_checks_is_refused_before_the_push(self):
        import outcome
        mover = ("git -c user.name=t -c user.email=t@t commit -q --allow-empty -m moved")
        self.write_section(before_push=[["sh", "-c", mover]])
        before = self.mirror_refs()
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{BRANCH} moved during the checks; run again", result.stderr)
        self.assertEqual(self.mirror_refs(), before)
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["reason"]), ("refused", f"{BRANCH} moved during the checks; run again"))

    def test_a_second_timeout_at_the_same_head_is_a_test_failure_exit_1(self):
        import outcome
        self.write_section(before_push=[["sleep", "30"]])
        with mock.patch.dict(os.environ, self.env):
            settings = remote._settings(self.root, quiet=True)
        host = remote._on(settings, settings["hosts"][0])
        head = sh(self.root, "git", "rev-parse", BRANCH).strip()
        with mock.patch.object(remote, "BEFORE_PUSH_SECONDS", 1):
            first = remote._before_push_stop(self.root, host, "big", TASK, head, head, self.wt, False)
            second = remote._before_push_stop(self.root, host, "big", TASK, head, head, self.wt, False)
        self.assertEqual((first, second), (75, 1))
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["where"]), ("test", "local"))


if __name__ == "__main__":
    unittest.main()


# --- 0.9.0: a gate train on one lane ------------------------------------------------------------------------

T2 = "P0-M01-S01-T02"
# The lane's `pk gate train` stand-in: it notes its arguments and each member's lane worktree head, then writes a
# hand-made results record in each member's worktree, as a producer would, so the copy-back has something to bring.
FAKE_TRAIN_GATE = """import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.getcwd(), "kit", "scripts"))
import store

at = sys.argv.index("train")
ids = [arg for arg in sys.argv[at + 1:] if not arg.startswith("-")]
seen = {"argv": sys.argv[sys.argv.index("gate"):], "heads": {}}
empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
for task in ids:
    wt = Path(".worktrees") / task.lower()
    head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    seen["heads"][task] = head
    row = {"builds": True, "killed": True, "kill_reason": "test failed", "test_output_sha256": empty,
           "path": "calc.py", "find": "a + b", "replace": "a - b", "build_argv": ["true"], "test_argv": ["false"]}
    store.record(wt, task, "results", {
        "task_id": task, "head": head, "main": head, "merge_base": head, "produced_at": "2026-01-01T00:00:00Z",
        "inputs": {"calc.py": empty}, "commands": [], "planted_bugs": [dict(row, id="made-up")],
        "planted_bugs_all_killed": True, "all_commands_as_expected": True, "tree_unchanged_by_run": True,
        "blocked_by": [], "deviations": []})
Path(os.environ["TRAIN_SEEN"]).write_text(json.dumps(seen))
print("fake train ran")
sys.exit(int(os.environ.get("TRAIN_EXIT", "0")))
"""


class Trains(TwoHosts):
    """`pk remote gate --train`: every member pushed in one push, one `pk gate train` on one lane, each member's
    records brought back into its own worktree; members that do not merge in order are refused before any push."""

    def setUp(self):
        super().setUp()
        (self.root / "fake_gate.py").write_text(FAKE_TRAIN_GATE)
        self.write_section(wrap=["python3", "fake_gate.py"])
        self.wt2 = self.root / ".worktrees" / T2.lower()
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{T2}", str(self.wt2))
        (self.wt2 / "second.py").write_text("VALUE = 2\n")
        commit(self.wt2, "T2 work")
        self.seen = self.base / "train-seen.json"
        self.env["TRAIN_SEEN"] = str(self.seen)

    def mirror_refs(self):
        return sh(self.homes / "alpha-host" / "lanes" / "repo.git", "git", "for-each-ref")

    def train(self, *extra, env=None):
        return self.pk("gate", "--train", TASK, T2, "--host", "PK_A", "--lane", "big", *extra, env=env)

    def test_one_lane_runs_one_train_and_each_member_gets_its_records_back(self):
        result = self.train()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        seen = json.loads(self.seen.read_text())
        self.assertEqual(seen["argv"], ["gate", "train", TASK, T2])
        for task_id, wt in ((TASK, self.wt), (T2, self.wt2)):
            head = sh(self.root, "git", "rev-parse", f"task/{task_id}").strip()
            self.assertEqual(seen["heads"][task_id], head)
            self.assertIn(f"copied back program/evidence/{task_id}/latest.json", result.stderr)
            self.assertTrue((wt / "program" / "evidence" / task_id / "latest.json").is_file())
        self.assertEqual(sum("gate train" in call for call in self.ssh_calls()), 1)
        self.assertIn(f"refs/heads/task/{T2}", self.mirror_refs())
        self.assert_no_destination(result)

    def test_members_that_do_not_merge_in_order_are_refused_before_any_push(self):
        (self.wt / "gone.txt").write_text("from T1\n")
        commit(self.wt, "T1 edits gone.txt")
        (self.wt2 / "gone.txt").write_text("from T2\n")
        commit(self.wt2, "T2 edits gone.txt")
        before = self.mirror_refs()
        result = self.train()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("refused before any push: the members do not merge in order", result.stderr)
        self.assertIn("gone.txt", result.stderr)
        self.assertEqual((self.mirror_refs(), self.ssh_calls()), (before, []))
        self.assertFalse(self.seen.exists())
        self.assertEqual([p for p in sh(self.root, "git", "worktree", "list").splitlines() if "pk-trial-" in p], [])

    def test_a_member_that_conflicts_with_main_is_refused_before_any_push(self):
        (self.wt2 / "gone.txt").write_text("from T2\n")
        commit(self.wt2, "T2 edits gone.txt")
        (self.root / "gone.txt").write_text("from main\n")
        commit(self.root, "main edits gone.txt")
        result = self.train()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"task/{T2} does not pass pk merge check alone", result.stderr)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_failed_train_names_each_members_remote_regate(self):
        result = self.train(env={**self.env, "TRAIN_EXIT": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for task_id in (TASK, T2):
            self.assertNotIn(f"re-gate {task_id} alone: pk remote gate {task_id}", result.stderr)  # both came back
        for wt in (self.wt, self.wt2):
            sh(wt, "git", "clean", "-fdq")  # the records that came back, uncommitted
        (self.root / "fake_gate.py").write_text(FAKE_TRAIN_GATE.replace("store.record(", "(lambda *a, **k: None)("))
        self.write_section(wrap=["python3", "fake_gate.py"])
        result = self.train(env={**self.env, "TRAIN_EXIT": "1"})
        for task_id in (TASK, T2):
            self.assertIn(f"re-gate {task_id} alone: pk remote gate {task_id}", result.stderr)

    def test_a_stacked_task_is_refused_before_any_push_and_trains_only_after_its_parent(self):
        """0.15.0, `stacked_tasks`: decided here, where the parent's branch is."""
        (self.wt / "program" / "evidence" / TASK).mkdir(parents=True)
        (self.wt / "program" / "evidence" / TASK / "report.md").write_text("# Report\n")
        commit(self.wt, "handed back")
        sh(self.wt2, "git", "merge", "-q", "--no-edit", BRANCH)
        checks = self.root / "program" / "checks.yaml"
        plain, before = checks.read_text(), self.mirror_refs()
        checks.write_text(plain + "stacked_tasks: true\n")
        commit(self.root, "stacked tasks on")
        place = ("--host", "PK_A", "--lane", "big")
        for argv in ((T2, *place), (T2, *place, "--dry-run"), ("--train", T2, TASK, *place)):
            result = self.pk("gate", *argv)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(f"pk remote gate: refused before any push: task/{T2} carries work of {TASK}", result.stderr)
        self.assertEqual((self.mirror_refs(), self.ssh_calls()), (before, []))
        self.assertEqual(self.pk("gate", TASK, *place, "--dry-run").returncode, 0)
        result = self.train()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        checks.write_text(plain)
        commit(self.root, "stacked tasks off")
        self.assertEqual(self.pk("gate", T2, *place, "--dry-run").returncode, 0)  # as before 0.15.0

    def test_main_without_trains_in_its_kit_is_refused_before_any_push(self):
        sh(self.root, "git", "rm", "-q", "kit/scripts/trains.py")
        sh(self.root, "git", "commit", "-q", "-m", "an older kit")
        result = self.train()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("main's kit has no gate trains", result.stderr)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_dry_run_names_every_member_and_pushes_nothing(self):
        before = self.mirror_refs()
        result = self.train("--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"gate train {TASK} {T2}", result.stdout)
        self.assertIn(f"refs/heads/task/{T2}", result.stdout)
        self.assertEqual(self.mirror_refs(), before)


class ScopedGateOnALane(RemoteBase):
    """0.9.0: the affected-only test step on a lane: `{base}` is the pushed main, which the lane resolves, and
    the record that comes back names the mode, the filter and the reason."""

    def setUp(self):
        super().setUp()
        from test_gate import CALC_TEST, PLAN, PRODUCE, REVIEW
        from test_tiers import FULL_PATHS, status_record

        for name, script in (("fake-scan", "exit 0"), ("scoped-test", 'echo "$@" >> "$SCOPED_LOG"')):
            (self.bin / name).write_text(f"#!/bin/sh\n{script}\n")
            (self.bin / name).chmod(0o755)
        (self.root / "test_calc.py").write_text(CALC_TEST)
        shutil.copytree(KIT / "templates", self.root / "kit" / "templates")  # the record schemas the gate reads
        task = self.root / "program" / "tasks" / TASK
        task.mkdir(parents=True)
        (task / "SPEC.md").write_text("# Spec\n\nTier: standard\n")
        (task / "PLAN.md").write_text(PLAN)
        (task / "review.md").write_text(REVIEW)
        (self.root / "program" / "status").mkdir()
        (self.root / "program" / "status" / f"{TASK}.json").write_text(
            json.dumps(status_record(TASK, tier="standard")))
        scope = {"mode": "affected", "affected": [["scoped-test", "--filter", "...[{base}]", "test"]],
                 "package_paths": ["calc.py"]}
        write_yaml(self.root / "program" / "checks.yaml", checks_data(
            remote=section(self.machine, setup=[]), tiers=FULL_PATHS, test_scope=scope, scan=[["fake-scan"]]))
        commit(self.root, "dispatch")
        sh(self.wt, "git", "merge", "-q", "main")
        (self.wt / "program" / "evidence" / TASK).mkdir(parents=True)
        (self.wt / "program" / "evidence" / TASK / "produce.py").write_text(PRODUCE)
        commit(self.wt, "producer")
        self.scoped = self.base / "scoped.log"
        self.env.update(PK_SCRIPTS=str(KIT / "scripts"), SCOPED_LOG=str(self.scoped))

    def test_the_lane_runs_the_affected_command_on_the_pushed_main(self):
        main = sh(self.root, "git", "rev-parse", "main").strip()
        result = self.pk("gate", TASK, "--lane", "lane1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.scoped.read_text().split(), ["--filter", f"...[{main}]", "test"])
        self.assertIn("test scope: affected", result.stdout)
        import store
        record = store.load_latest(self.wt, TASK, "results")[1]
        self.assertEqual((record["gate_run"]["test_scope"]["mode"], record["gate_run"]["test_scope"]["base"]),
                         ("affected", main))
