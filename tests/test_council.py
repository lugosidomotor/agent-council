import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COUNCIL_PY = REPO_ROOT / "skill" / "agent-council" / "scripts" / "council.py"
INSTALL_SH = REPO_ROOT / "install.sh"
UNINSTALL_SH = REPO_ROOT / "uninstall.sh"

_spec = importlib.util.spec_from_file_location("council", COUNCIL_PY)
assert _spec and _spec.loader
council = importlib.util.module_from_spec(_spec)
sys.modules["council"] = council
_spec.loader.exec_module(council)


def make_mock_cli(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestAgentCouncil(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agent-council-test-")
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "demo.py").write_text("print('hello')\n", encoding="utf-8")

        make_mock_cli(
            self.bin_dir,
            "agy",
            """
import json, os, sys
assert os.environ.get("AGENT_COUNCIL_DEPTH") == "1"
assert "--mode" in sys.argv and "plan" in sys.argv
assert "--sandbox" in sys.argv
assert "--input-format" in sys.argv and "stream-json" in sys.argv
assert "--print" not in sys.argv
line = sys.stdin.read().strip()
payload = json.loads(line)
assert payload["event"] == "user"
assert "Task & Solution Brief" in payload["message"]["content"]
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Verdict: Approve\\nNotes from agy."}}))
""",
        )
        make_mock_cli(
            self.bin_dir,
            "codex",
            """
import os, sys
from pathlib import Path
assert os.environ.get("AGENT_COUNCIL_DEPTH") == "1"
assert "read-only" in sys.argv
assert "--ephemeral" in sys.argv
assert "--skip-git-repo-check" in sys.argv
prompt = sys.stdin.read()
assert "Task & Solution Brief" in prompt
out_idx = sys.argv.index("-o") + 1
Path(sys.argv[out_idx]).write_text("Verdict: Approve with minor notes\\nNotes from codex.", encoding="utf-8")
print("progress log noise on stdout")
""",
        )
        make_mock_cli(
            self.bin_dir,
            "claude",
            """
import os, sys
assert os.environ.get("AGENT_COUNCIL_DEPTH") == "1"
assert "CLAUDECODE" not in os.environ
assert "--permission-mode" in sys.argv and "plan" in sys.argv
assert "--no-session-persistence" in sys.argv
assert "--strict-mcp-config" in sys.argv
assert "--disable-slash-commands" in sys.argv
assert "--allowedTools" in sys.argv
prompt = sys.stdin.read()
assert "Task & Solution Brief" in prompt
print("Verdict: Approve\\nNotes from claude.")
""",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["HOME"] = str(self.root / "home")
        (self.root / "home").mkdir(exist_ok=True)
        env.pop("AGENT_COUNCIL_DEPTH", None)
        return env

    def test_self_exclusion_and_stdin_transport(self) -> None:
        for caller, expected in (
            ("agy", ["codex", "claude"]),
            ("codex", ["agy", "claude"]),
            ("claude", ["agy", "codex"]),
        ):
            env = self.base_env()
            env["CLAUDECODE"] = "1"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(COUNCIL_PY),
                    "review",
                    "--self",
                    caller,
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Implemented feature X",
                    "--files",
                    "demo.py",
                    "--format",
                    "json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual([r["agent"] for r in payload["results"]], expected)
            for res in payload["results"]:
                self.assertEqual(res["status"], "ok", msg=res)
                self.assertIn(f"Notes from {res['agent']}", res["output"])
                if res["agent"] == "codex":
                    self.assertNotIn("progress log noise", res["output"])

    def test_recursion_guard_fails_closed_strictly(self) -> None:
        for bad_depth in ("", " ", "00", "1", "2", "-1", "abc"):
            env = self.base_env()
            env["AGENT_COUNCIL_DEPTH"] = bad_depth
            proc = subprocess.run(
                [
                    sys.executable,
                    str(COUNCIL_PY),
                    "review",
                    "--self",
                    "agy",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Nested call attempt",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=f"depth={bad_depth!r}: {proc.stderr}")
            self.assertIn("recursion guard", proc.stderr.lower())

    def test_invalid_configs_fail_loudly(self) -> None:
        for bad_cfg, expected_err in (
            ('{"agents": null}', "agents"),
            ('{"agents": {"claude": null}}', "agents.claude"),
            ('{"timeout": 60}', "unknown config key"),
            ('{"timeout_sec": 0}', "timeout_sec"),
        ):
            env = self.base_env()
            cfg_dir = Path(env["HOME"]) / ".config" / "agent-council"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "config.json").write_text(bad_cfg, encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(COUNCIL_PY),
                    "review",
                    "--self",
                    "agy",
                    "--cwd",
                    str(self.workspace),
                    "--brief",
                    "Config validation test",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=f"cfg={bad_cfg}")
            self.assertIn(expected_err, proc.stderr.lower())

    def test_timeout_kills_sigterm_ignoring_descendant(self) -> None:
        pid_file = self.root / "grandchild.pid"
        make_mock_cli(
            self.bin_dir,
            "codex",
            f"""
import subprocess, sys, time
from pathlib import Path
# Spawn a helper that explicitly ignores SIGTERM, then sleep
child = subprocess.Popen([
    sys.executable, "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
])
Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(30)
""",
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(COUNCIL_PY),
                "review",
                "--self",
                "agy",
                "--cwd",
                str(self.workspace),
                "--brief",
                "Test SIGKILL escalation on helper",
                "--timeout",
                "1",
                "--format",
                "json",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        by_agent = {r["agent"]: r for r in json.loads(proc.stdout)["results"]}
        self.assertEqual(by_agent["codex"]["status"], "timeout")
        self.assertEqual(by_agent["claude"]["status"], "ok")

        # PID file MUST have been written and grandchild MUST be dead via SIGKILL
        self.assertTrue(pid_file.is_file(), "grandchild pid file was not written")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_run_bounded_git_stalled_process_times_out(self) -> None:
        start = time.monotonic()
        rc, text, truncated = council.run_bounded_git(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=self.workspace,
            max_bytes=1024,
            timeout=0.5,
        )
        elapsed = time.monotonic() - start
        self.assertEqual(rc, 124)
        self.assertEqual(text, "")
        self.assertFalse(truncated)
        self.assertLess(elapsed, 3.0)

    def test_parse_agy_stream_delta_fallback(self) -> None:
        ndjson = "\n".join(
            [
                json.dumps({"event": "init", "init": {}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Hello "}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "world"}}),
            ]
        )
        self.assertEqual(council.parse_agy_stream_output(ndjson), "Hello world")

    def test_install_uninstall_exact_bytes_and_basename_collision_symlink(self) -> None:
        env = self.base_env()
        fake_home = Path(env["HOME"])
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)
        # Preserve leading indentation verbatim
        orig_claude = b"  @RTK.md\n  # keep leading indent\n"
        orig_codex = b"@/custom/RTK.md\n"
        (fake_home / ".claude" / "CLAUDE.md").write_bytes(orig_claude)
        (fake_home / ".codex" / "AGENTS.md").write_bytes(orig_codex)

        # Install twice
        for _ in range(2):
            p = subprocess.run(["bash", str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, msg=p.stdout + p.stderr)

        # Create a foreign binary WITH THE SAME BASENAME (`agent-council`)
        foreign_dir = self.root / "opt_team_bin"
        foreign_dir.mkdir()
        foreign_same_name = foreign_dir / "agent-council"
        foreign_same_name.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
        bin_link = fake_home / ".local" / "bin" / "agent-council"
        bin_link.unlink()
        bin_link.symlink_to(foreign_same_name)

        u = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(u.returncode, 0, msg=u.stdout + u.stderr)

        self.assertEqual((fake_home / ".claude" / "CLAUDE.md").read_bytes(), orig_claude)
        self.assertEqual((fake_home / ".codex" / "AGENTS.md").read_bytes(), orig_codex)
        self.assertFalse((fake_home / ".agents" / "skills" / "agent-council").exists())
        # Foreign symlink with identical basename MUST survive uninstall!
        self.assertTrue(bin_link.is_symlink())
        self.assertEqual(os.path.realpath(bin_link), os.path.realpath(foreign_same_name))

    def test_malformed_marker_refuses_to_modify_file(self) -> None:
        env = self.base_env()
        fake_home = Path(env["HOME"])
        (fake_home / ".claude").mkdir(parents=True)
        malformed = b"<!-- agent-council:start -->\n# Important user note with missing end marker\n"
        (fake_home / ".claude" / "CLAUDE.md").write_bytes(malformed)

        p = subprocess.run(["bash", str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("malformed", p.stderr.lower())
        self.assertEqual((fake_home / ".claude" / "CLAUDE.md").read_bytes(), malformed)


if __name__ == "__main__":
    unittest.main()
