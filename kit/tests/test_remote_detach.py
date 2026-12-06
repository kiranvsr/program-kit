"""Remote runs that survive a dropped ssh session (0.10.0, `remote.detach`): the lane step runs detached on its host,
the runner follows it with short retried polls, a host that stays unreachable is an infra outcome with the run left
going, `pk remote attach` follows it again and copies back what a normal finish copies, and a second copy of a run
still going is refused. The fake ssh of test_remote stands in for the hosts; a wrapper around it drops polls."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import json
import os
import time
import unittest

import remote
from common import KitError
from test_remote import FAKE_INFRA_GATE, PY, TASK, TwoHosts

# A stand-in gate on the lane that takes a while, then writes its outcome and exits 75 (as FAKE_INFRA_GATE).
SLOW_GATE = FAKE_INFRA_GATE.replace("import sys\n", "import sys\nimport time\ntime.sleep(float(os.environ.get("
                                    "'FAKE_SLEEP', '0')))\n", 1)


class DetachParse(unittest.TestCase):
    def test_absent_or_false_is_off_true_takes_the_defaults_and_bad_values_are_refused(self):
        base = {"dir": "lanes", "lanes": ["l"]}
        self.assertNotIn("detach", remote.parse(base))
        self.assertNotIn("detach", remote.parse({**base, "detach": False}))
        self.assertEqual(remote.parse({**base, "detach": True})["detach"], remote.DETACH_DEFAULTS)
        self.assertEqual(remote.parse({**base, "detach": {"poll_seconds": 2}})["detach"],
                         {**remote.DETACH_DEFAULTS, "poll_seconds": 2})
        for bad in ("yes", {"poll_seconds": 0}, {"every": 1}, {"unreachable_seconds": True}):
            with self.assertRaisesRegex(KitError, "remote.detach", msg=bad):
                remote.parse({**base, "detach": bad})

    def test_plants_wrap_is_exported_to_the_lane(self):
        parsed = remote.config(remote.parse({"dir": "lanes", "lanes": ["l"], "plants_wrap": ["slot", "run", "small",
                                                                                              "--"]}))
        self.assertIn("export PK_PLANTS_WRAP='slot run small --'", remote._exports(parsed))
        with self.assertRaisesRegex(KitError, "remote.plants_wrap"):
            remote.parse({"dir": "lanes", "lanes": ["l"], "plants_wrap": "slot run small --"})


class Detached(TwoHosts):
    def setUp(self):
        super().setUp()
        self.drops = self.base / "drops"
        dropper = self.bin / "sshdrop"
        # follow polls (and only they) fail while the drops file holds a count above 0, as a lost session does
        dropper.write_text(f'''#!/bin/sh
case "$*" in *pk-follow*)
  n=$(cat "{self.drops}" 2>/dev/null || echo 0)
  if [ "$n" -gt 0 ]; then echo $((n-1)) > "{self.drops}"; echo "Read from remote host: Operation timed out" >&2; exit 255; fi
  ;;
esac
exec {self.bin / "ssh"} "$@"
''')
        dropper.chmod(0o755)
        self.env["PK_REMOTE_SSH"] = str(dropper)
        self.env.pop("PK_REMOTE_POLL", None)

    def detach(self, **over):
        self.write_section(detach={"poll_seconds": 0.2, "unreachable_seconds": 3}, **over)

    def runs(self, dest="alpha-host"):
        folder = self.homes / dest / "lanes" / remote.RUNS
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def follows(self):
        folder = self.root / ".git" / remote.FOLLOW_DIR
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def test_a_run_survives_dropped_polls_and_copies_back_its_get_paths(self):
        self.detach()
        self.drops.write_text("3")
        code = "import time; time.sleep(1.5); open('out.txt', 'w').write('made on the lane')"
        result = self.pk("run", "--host", "PK_A", "--get", "out.txt", "o", "--", PY, "-c", code, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("did not answer; trying again (the run goes on there)", result.stderr)
        self.assertIn("answers again after", result.stderr)
        self.assertEqual((self.wt / "out.txt").read_text(), "made on the lane")
        self.assertIn("remote: copied back out.txt", result.stderr)
        self.assertEqual((self.runs(), self.follows()), ([], []))  # the run's folder and the follow record are gone
        self.assert_no_destination(result)

    def test_an_unreachable_lane_is_infra_the_run_goes_on_a_second_start_is_refused_and_attach_copies_back(self):
        import outcome
        (self.root / "fake_gate.py").write_text(SLOW_GATE)
        self.detach(wrap=["python3", "fake_gate.py"], env={"LANE_FLAG": "on", "FAKE_SLEEP": "6"})
        self.drops.write_text("1000")
        started = time.monotonic()
        result = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertLess(time.monotonic() - started, 30)
        got = outcome.latest(self.root / ".git", TASK)
        self.assertEqual((got["class"], got["kind"], got["where"]), ("infra", "remote", "PK_A:big"))
        self.assertIn("while following the run", got["reason"])
        self.assertIn(f"pk remote attach {TASK} follows it", result.stderr)
        self.assertEqual(self.follows(), [f"gate-{TASK}.json"])
        self.drops.write_text("0")
        again = self.pk("gate", TASK, "--host", "PK_A", "--lane", "big")
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn(f"the run gate-{TASK} on PK_A:big is still going", again.stderr)
        self.assertIn("Nothing was pushed and nothing started", again.stderr)
        attached = self.pk("attach", TASK)
        self.assertEqual(attached.returncode, 75, attached.stdout + attached.stderr)  # the lane gate's own exit
        self.assertIn("missing tool: vitest", attached.stdout)  # the lane's output, followed
        self.assertIn("gate outcome copied to", attached.stderr)
        lane_outcomes = list((self.root / ".git" / "pk-logs" / TASK).glob("PK_A-big-*-outcome.json"))
        self.assertEqual(len(lane_outcomes), 1)
        self.assertEqual(json.loads(lane_outcomes[0].read_text())["where"], "PK_A:big")
        self.assertEqual((self.runs(), self.follows()), ([], []))
        none = self.pk("attach", TASK)
        self.assertEqual(none.returncode, 1)
        self.assertIn(f"no detached run of {TASK} is followed from this checkout", none.stderr)

    def test_a_detached_run_stops_what_its_command_left_running_in_its_worktree(self):
        self.detach()
        pidfile = self.base / "left.pid"
        code = ("import os, subprocess, sys\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', "
                "os.path.join(os.getcwd(), 'server.js')], start_new_session=True)\n"
                f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n")
        result = self.pk("run", "--host", "PK_A", "o", "--", PY, "-c", code, cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"remote: stopped 1 process\(es\) left running in \.worktrees/run-")
        pid = int(pidfile.read_text())
        until = time.time() + 5
        alive = True
        while alive and time.time() < until:
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except OSError:
                alive = False
        self.assertFalse(alive)

    def test_without_detach_a_dropped_session_is_infra_as_before(self):
        result = self.pk("run", "--host", "PK_A", "o", "--", PY, "-c", "print('ran')", cwd=self.wt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.runs(), self.follows()), ([], []))
        self.assertNotIn("pk-follow", "\n".join(self.ssh_calls()))


if __name__ == "__main__":
    unittest.main()
