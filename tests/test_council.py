import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COUNCIL_PY = REPO_ROOT / "skill" / "agent-council" / "scripts" / "council.py"
INSTALL_SH = REPO_ROOT / "install.sh"
UNINSTALL_SH = REPO_ROOT / "uninstall.sh"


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

        # Mock agy, codex, claude CLIs
        make_mock_cli(
            self.bin_dir,
            "agy",
            """
import os, sys
assert os.environ.get("AGENT_COUNCIL_DEPTH") == "1"
assert "--mode" in sys.argv and "plan" in sys.argv
assert "--sandbox" in sys.argv
p_idx = sys.argv.index("--print")
assert p_idx + 1 < len(sys.argv) and "Task & Solution Brief" in sys.argv[p_idx + 1]
print("Verdict: Approve\\nCritical Issues: None\\nNotes from agy.")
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
assert "--no-session-persistence" in sys.argv
assert "--strict-mcp-config" in sys.argv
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

    def test_self_exclusion_and_json_output(self) -> None:
        for caller, expected in (
            ("agy", ["codex", "claude"]),
            ("codex", ["agy", "claude"]),
            ("claude", ["agy", "codex"]),
        ):
            env = self.base_env()
            env["CLAUDECODE"] = "1"  # verify claude sanitizer strips it cleanly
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
            agents = [r["agent"] for r in payload["results"]]
            self.assertEqual(agents, expected)
            for res in payload["results"]:
                self.assertEqual(res["status"], "ok", msg=res)
                self.assertIn(f"Notes from {res['agent']}", res["output"])
                # Verify codex used -o output file instead of noisy stdout
                if res["agent"] == "codex":
                    self.assertNotIn("progress log noise", res["output"])

    def test_recursion_guard_blocks_nested_call(self) -> None:
        env = self.base_env()
        env["AGENT_COUNCIL_DEPTH"] = "1"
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
        self.assertEqual(proc.returncode, 2)
        self.assertIn("recursion guard", proc.stderr.lower())

    def test_partial_failure_still_returns_healthy_peer(self) -> None:
        make_mock_cli(
            self.bin_dir,
            "claude",
            "import sys; sys.stderr.write('rate limit reached\\n'); sys.exit(1)\n",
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
                "Test partial failure",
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
        self.assertEqual(by_agent["codex"]["status"], "ok")
        self.assertEqual(by_agent["claude"]["status"], "error")
        self.assertIn("rate limit", by_agent["claude"]["error"])

    def test_timeout_handling(self) -> None:
        make_mock_cli(
            self.bin_dir,
            "codex",
            "import time; time.sleep(5)\n",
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
                "Test timeout",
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

    def test_install_idempotency_and_clean_uninstall(self) -> None:
        env = self.base_env()
        fake_home = Path(env["HOME"])
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".claude" / "CLAUDE.md").write_text("@RTK.md\n", encoding="utf-8")
        (fake_home / ".codex" / "AGENTS.md").write_text("@/custom/RTK.md\n", encoding="utf-8")

        # Install twice to prove idempotency
        for _ in range(2):
            p = subprocess.run(["bash", str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, msg=p.stdout + p.stderr)

        claude_md = (fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        codex_md = (fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
        gemini_md = (fake_home / ".gemini" / "config" / "GEMINI.md").read_text(encoding="utf-8")

        self.assertIn("@RTK.md", claude_md)
        self.assertEqual(claude_md.count("<!-- agent-council:start -->"), 1)
        self.assertIn("@/custom/RTK.md", codex_md)
        self.assertEqual(codex_md.count("<!-- agent-council:start -->"), 1)
        self.assertEqual(gemini_md.count("<!-- agent-council:start -->"), 1)
        self.assertTrue((fake_home / ".local" / "bin" / "agent-council").is_symlink())
        self.assertTrue((fake_home / ".agents" / "skills" / "agent-council").is_symlink())

        # Uninstall cleanly restores original user instructions
        u = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(u.returncode, 0, msg=u.stdout + u.stderr)

        self.assertEqual((fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8").strip(), "@RTK.md")
        self.assertEqual((fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8").strip(), "@/custom/RTK.md")
        self.assertFalse((fake_home / ".local" / "bin" / "agent-council").exists())
        self.assertFalse((fake_home / ".agents" / "skills" / "agent-council").exists())


if __name__ == "__main__":
    unittest.main()
