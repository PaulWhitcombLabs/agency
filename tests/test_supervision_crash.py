"""Fresh-process synthetic crash and recovery tests for supervision safety.

Uses isolated temporary directories and child Python processes (sys.executable)
that exit via os._exit after recording an external side effect and before
acknowledgment. No real network, no live provider, and no OS signals to
unrelated processes.
"""
from __future__ import annotations

import collections
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agency import capacity, dispatch
from agency.inbox import InboxScope

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUEST = "add a small parser"

_MEMORY_RUNNER_SCRIPT = """\
import json
import os
from pathlib import Path
import sys

from agency import capacity, memory
from agency.journal import Journal

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
mode = cfg["mode"]
counter_path = Path(cfg["counter_path"])


def record_side_effect(label: str) -> None:
    with counter_path.open("a", encoding="utf-8") as handle:
        handle.write(label + "\\n")
        handle.flush()
        os.fsync(handle.fileno())


def model(prompt: str) -> str:
    role = memory.extract_role(prompt)
    record_side_effect(role)
    if cfg.get("crash_role") == role:
        os._exit(99)
    return f"{role} synthetic output"


journal = Journal(cfg["journal_db"], cfg["project"])

if mode == "run":
    if cfg.get("claim_slot"):
        capacity.allocate(
            cfg["capacity_db"],
            cfg["job_id"],
            cfg["hosts"],
            cfg["eligible"],
        )
    report = memory.run(
        journal,
        cfg["request"],
        run_id=cfg["run_id"],
        team=cfg["team"],
        provider=cfg["provider"],
        keys=cfg["keys"],
        live=True,
        approved=True,
        workers=cfg.get("workers", 2),
        model=model,
        show_output=cfg.get("show_output", False),
    )
    if cfg.get("release_on_complete") and report["status"] == "completed":
        capacity.release(
            cfg["capacity_db"],
            cfg["job_id"],
            cfg["eligible"][0],
            verified=True,
        )
    print(json.dumps(report))
elif mode == "resolve":
    result = memory.resolve(
        journal,
        cfg["request"],
        run_id=cfg["run_id"],
        role=cfg["resolve_role"],
        output=cfg["resolve_output"],
        team=cfg["team"],
        provider=cfg["provider"],
        keys=cfg["keys"],
    )
    print(json.dumps(result))
else:
    raise ValueError(f"unknown mode: {mode!r}")
"""

_DISPATCH_RUNNER_SCRIPT = """\
import json
import os
from pathlib import Path
import sys

from agency import dispatch
from agency.inbox import InboxScope

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
counter_path = Path(cfg["counter_path"])


def record_side_effect(label: str) -> None:
    with counter_path.open("a", encoding="utf-8") as handle:
        handle.write(label + "\\n")
        handle.flush()
        os.fsync(handle.fileno())


def remote_runner(*, host, provider, request, timeout, approve, ssh_executable=None) -> str:
    record_side_effect(f"{host}:{provider}:{request}")
    if cfg.get("crash_before_ack"):
        os._exit(99)
    return "remote ok"


scope = InboxScope(**cfg["scope"])
try:
    result = dispatch.dispatch_approved(
        scope=scope,
        text=cfg["text"],
        host=cfg["host"],
        provider=cfg["provider"],
        approval_digest=cfg["approval_digest"],
        hosts=cfg["hosts"],
        capacity_db=cfg["capacity_db"],
        state_db=cfg["state_db"],
        approve_send=True,
        remote_runner=remote_runner,
    )
except dispatch.ReplayError as exc:
    print(json.dumps({"status": "replay_blocked", "error": str(exc)}))
    raise SystemExit(3)

print(json.dumps(result.to_dict()))
"""


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    )
    return env


def _read_counter(path: Path) -> collections.Counter[str]:
    if not path.exists():
        return collections.Counter()
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return collections.Counter(lines)


class SupervisionCrashTests(unittest.TestCase):
    """Fresh-process crash injection before acknowledgment."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.journal_db = self.tmp_dir / "journal.sqlite3"
        self.capacity_db = self.tmp_dir / "capacity.sqlite3"
        self.state_db = self.tmp_dir / "dispatch_state.sqlite3"
        self.counter_path = self.tmp_dir / "side_effects.log"
        self.memory_runner = self.tmp_dir / "memory_runner.py"
        self.memory_runner.write_text(_MEMORY_RUNNER_SCRIPT, encoding="utf-8")
        self.dispatch_runner = self.tmp_dir / "dispatch_runner.py"
        self.dispatch_runner.write_text(_DISPATCH_RUNNER_SCRIPT, encoding="utf-8")

    def _run_child(
        self, script: Path, cfg: dict, name: str
    ) -> subprocess.CompletedProcess[str]:
        cfg_path = self.tmp_dir / f"{name}.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(script), str(cfg_path)],
            cwd=str(self.tmp_dir),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_memory_run_crash_before_ack_retains_slot_blocks_resend_and_recovers(
        self,
    ) -> None:
        from agency.journal import Journal

        Journal(self.journal_db, "alpha").remember("style", "use four spaces")

        base_cfg = {
            "journal_db": str(self.journal_db),
            "capacity_db": str(self.capacity_db),
            "counter_path": str(self.counter_path),
            "project": "alpha",
            "request": REQUEST,
            "run_id": "run-crash-1",
            "job_id": "job-crash-1",
            "team": "build",
            "provider": "claude",
            "keys": ["style"],
            "hosts": {"worker-a": 1},
            "eligible": ["worker-a"],
            "workers": 1,
        }

        # 1. Fresh process claims one slot, appends side effect for 'builder',
        #    and exits abruptly before journal.finish() or capacity.release().
        crash_proc = self._run_child(
            self.memory_runner,
            {
                **base_cfg,
                "mode": "run",
                "claim_slot": True,
                "crash_role": "builder",
                "release_on_complete": True,
            },
            "step1_crash",
        )
        self.assertEqual(
            crash_proc.returncode,
            99,
            f"expected synthetic crash exit 99; stderr={crash_proc.stderr!r}",
        )

        counts_after_crash = _read_counter(self.counter_path)
        self.assertEqual(counts_after_crash["builder"], 1)
        self.assertEqual(counts_after_crash["reviewer"], 0)

        # Slot is still retained on worker-a (capacity 1): another job cannot claim it,
        # and unverified release is refused.
        with self.assertRaises(capacity.NoCapacityError):
            capacity.allocate(
                self.capacity_db, "other-job", {"worker-a": 1}, ["worker-a"]
            )
        with self.assertRaises(capacity.DuplicateJobError):
            capacity.allocate(
                self.capacity_db, "job-crash-1", {"worker-a": 1}, ["worker-a"]
            )
        with self.assertRaises(capacity.ReleaseError):
            capacity.release(
                self.capacity_db, "job-crash-1", "worker-a", verified=False
            )

        # 2. Restart same job in a fresh process with identical configuration.
        #    The crashed role ('builder') must be blocked and never re-sent.
        restart_proc = self._run_child(
            self.memory_runner,
            {
                **base_cfg,
                "mode": "run",
                "claim_slot": False,
                "crash_role": None,
                "release_on_complete": True,
            },
            "step2_restart",
        )
        self.assertEqual(
            restart_proc.returncode,
            0,
            f"restart failed: stdout={restart_proc.stdout!r} stderr={restart_proc.stderr!r}",
        )
        restart_report = json.loads(restart_proc.stdout)
        restart_tasks = {t["role"]: t for t in restart_report["tasks"]}
        self.assertEqual(restart_report["status"], "blocked")
        self.assertEqual(restart_tasks["builder"]["checkpoint"], "blocked")
        self.assertEqual(restart_tasks["reviewer"]["status"], "paused")

        # External side-effect counter for 'builder' must remain 1 (never re-sent).
        counts_after_restart = _read_counter(self.counter_path)
        self.assertEqual(counts_after_restart["builder"], 1)
        self.assertEqual(counts_after_restart["reviewer"], 0)

        # The single slot is still retained because the job has not completed.
        with self.assertRaises(capacity.NoCapacityError):
            capacity.allocate(
                self.capacity_db, "other-job-2", {"worker-a": 1}, ["worker-a"]
            )

        # 3. Explicit recovery: resolve the blocked role with verified output.
        resolve_proc = self._run_child(
            self.memory_runner,
            {
                **base_cfg,
                "mode": "resolve",
                "resolve_role": "builder",
                "resolve_output": "verified builder output",
            },
            "step3_resolve",
        )
        self.assertEqual(
            resolve_proc.returncode,
            0,
            f"resolve failed: stdout={resolve_proc.stdout!r} stderr={resolve_proc.stderr!r}",
        )
        self.assertEqual(json.loads(resolve_proc.stdout)["status"], "resolved")

        # Resolve sends nothing; counter is unchanged.
        self.assertEqual(_read_counter(self.counter_path), counts_after_restart)

        # 4. Restart again in a fresh process: job completes, releases slot,
        #    and produces no duplicate side effect for any role.
        complete_proc = self._run_child(
            self.memory_runner,
            {
                **base_cfg,
                "mode": "run",
                "claim_slot": False,
                "crash_role": None,
                "release_on_complete": True,
                "show_output": True,
            },
            "step4_complete",
        )
        self.assertEqual(
            complete_proc.returncode,
            0,
            f"completion failed: stdout={complete_proc.stdout!r} stderr={complete_proc.stderr!r}",
        )
        complete_report = json.loads(complete_proc.stdout)
        complete_tasks = {t["role"]: t for t in complete_report["tasks"]}
        self.assertEqual(complete_report["status"], "completed")
        self.assertEqual(
            complete_tasks["builder"]["output"], "verified builder output"
        )
        self.assertEqual(complete_tasks["reviewer"]["checkpoint"], "sent")

        final_counts = _read_counter(self.counter_path)
        self.assertEqual(
            dict(final_counts),
            {"planner": 1, "tester": 1, "builder": 1, "reviewer": 1},
        )

        # Verified completion released the slot so a new job can proceed,
        # while the completed job ID cannot be reused.
        self.assertEqual(
            capacity.allocate(
                self.capacity_db, "followup-job", {"worker-a": 1}, ["worker-a"]
            ),
            "worker-a",
        )
        with self.assertRaises(capacity.DuplicateJobError):
            capacity.allocate(
                self.capacity_db, "job-crash-1", {"worker-a": 1}, ["worker-a"]
            )

    def test_dispatch_crash_before_ack_retains_slot_and_blocks_replay(self) -> None:
        scope = InboxScope(
            channel="C01234567",
            parent_ts="1700000000.000100",
            message_ts="1700000001.000200",
            sender="U01234567",
        )
        text = "run the unit checks"
        host = "worker-a"
        provider = "claude"
        digest = dispatch.compute_approval_digest(
            scope=scope, text=text, host=host, provider=provider
        )
        key = dispatch.event_key(scope)
        job_id = f"dispatch:{key}"

        base_cfg = {
            "scope": scope.to_dict(),
            "text": text,
            "host": host,
            "provider": provider,
            "approval_digest": digest,
            "hosts": {host: 1},
            "capacity_db": str(self.capacity_db),
            "state_db": str(self.state_db),
            "counter_path": str(self.counter_path),
        }

        # 1. Fresh process crashes right after appending side effect, before ack.
        crash_proc = self._run_child(
            self.dispatch_runner,
            {**base_cfg, "crash_before_ack": True},
            "dispatch_step1_crash",
        )
        self.assertEqual(
            crash_proc.returncode,
            99,
            f"expected synthetic crash exit 99; stderr={crash_proc.stderr!r}",
        )
        expected_entry = f"{host}:{provider}:{text}"
        self.assertEqual(_read_counter(self.counter_path)[expected_entry], 1)

        # Slot is retained on worker-a.
        with self.assertRaises(capacity.NoCapacityError):
            capacity.allocate(
                self.capacity_db, "other-dispatch", {host: 1}, [host]
            )

        # 2. Restarting the exact same dispatch in a fresh process is blocked by
        #    ReplayError and never re-sends.
        replay_proc = self._run_child(
            self.dispatch_runner,
            {**base_cfg, "crash_before_ack": False},
            "dispatch_step2_replay",
        )
        self.assertEqual(
            replay_proc.returncode,
            3,
            f"expected replay block exit 3; stdout={replay_proc.stdout!r} stderr={replay_proc.stderr!r}",
        )
        self.assertEqual(
            json.loads(replay_proc.stdout)["status"], "replay_blocked"
        )
        self.assertEqual(_read_counter(self.counter_path)[expected_entry], 1)

        # 3. Explicit verified release frees the retained slot for a new job,
        #    while the original event remains non-replayable.
        capacity.release(self.capacity_db, job_id, host, verified=True)
        self.assertEqual(
            capacity.allocate(
                self.capacity_db, "next-dispatch", {host: 1}, [host]
            ),
            host,
        )
        self.assertEqual(_read_counter(self.counter_path)[expected_entry], 1)


if __name__ == "__main__":
    unittest.main()
