"""Run the source terminal contract against a wheel built from the sdist."""

import os
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
RUN_WHEEL_TESTS = """
import sys, unittest
from pathlib import Path

wheel = Path("unpacked").resolve()
sys.path.insert(0, str(wheel))
import lepus_agent
from lepus_agent import api
assert all(hasattr(api, name) for name in api.__all__)
assert "lepus_agent.cli" not in sys.modules and "textual" not in sys.modules
assert Path(lepus_agent.__file__).resolve().is_relative_to(wheel)
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_skill_terminals.py")
assert suite.countTestCases()
raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
"""


class SkillPackagingTests(unittest.TestCase):
    def test_offline_wheel_matches_source_terminals(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        build = subprocess.run(
            [
                os.environ.get("UV", "uv"),
                "build",
                "--offline",
                "--no-cache",
                "--out-dir",
                str(work),
            ],
            cwd=ROOT,
            capture_output=True,
            check=False,
            text=True,
            timeout=60,
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        with (
            tarfile.open(next(work.glob("*.tar.gz"))) as source,
            ZipFile(next(work.glob("*.whl"))) as wheel,
        ):
            files = {name.partition("/")[2] for name in source.getnames()}
            for path in (
                "lepus_agent/api.py",
                "lepus_agent/memory/digest.py",
                "lepus_agent/memory/transcript.py",
                "lepus_agent/memory/session_index.py",
                "lepus_agent/memory/query.py",
                "lepus_agent/tracing.py",
                "lepus_agent/shared/references.py",
                "lepus_agent/provider/observed.py",
                "lepus_agent/branding/mark.txt",
                "lepus_agent/branding/compact.txt",
                "lepus_agent/branding/ascii.txt",
                "lepus_agent/lepus_tui/lepus.tcss",
                "lepus_agent/application/inspection.py",
                "lepus_agent/application/lifecycle.py",
                "lepus_agent/application/migrations.py",
                "lepus_agent/application/runtime.py",
                "lepus_agent/application/session.py",
                "lepus_agent/application/turns.py",
                "lepus_agent/sessions/events.py",
                "lepus_agent/sessions/history.py",
                "lepus_agent/sessions/locks.py",
                "lepus_agent/sessions/schema.py",
                "lepus_agent/sessions/summary.py",
                "lepus_agent/shared/lexical.py",
                "lepus_agent/storage/database.py",
                "lepus_agent/storage/locks.py",
                "lepus_agent/storage/migration.py",
                "lepus_agent/storage/transaction.py",
                "lepus_agent/skills/evaluation.py",
                "lepus_agent/skills/management.py",
                "lepus_agent/skills/commands.py",
                "lepus_agent/skills/publication.py",
                "lepus_agent/skills/updates.py",
                "lepus_agent/skills/learning.py",
                "lepus_agent/skills/drafting.py",
                "lepus_agent/skills/learn_commands.py",
                "lepus_agent/skills/edits.py",
                "lepus_agent/skills/patches.py",
                "lepus_agent/skills/releases.py",
                "lepus_agent/skills/observations.py",
                "lepus_agent/skills/classification.py",
                "lepus_agent/skills/admission.py",
                "lepus_agent/skills/proposals.py",
                "lepus_agent/skills/reviews.py",
                "lepus_agent/skills/composition.py",
                "lepus_agent/skills/generation.py",
                "lepus_agent/skills/fixtures.py",
                "lepus_agent/skills/trials.py",
                "lepus_agent/skills/assessments.py",
                "lepus_agent/skills/judgment.py",
                "lepus_agent/skills/decisions.py",
                "lepus_agent/skills/rollouts.py",
                "lepus_agent/skills/monitoring.py",
                "lepus_agent/skills/checks.py",
                "lepus_agent/skills/maintenance.py",
                "lepus_agent/skills/audit.py",
                "lepus_agent/skills/idle.py",
                "lepus_agent/learning/analysis.py",
                "lepus_agent/learning/inbox.py",
                "lepus_agent/learning/lineage.py",
                "lepus_agent/learning/observation.py",
                "lepus_agent/learning/pipeline.py",
                "lepus_agent/learning/review.py",
                "lepus_agent/learning/schema.py",
                "lepus_agent/learning/sources.py",
                "lepus_agent/lepus_cli/skills.py",
            ):
                self.assertIn("src/" + path, files)
                self.assertIn(path, wheel.namelist())
            self.assertTrue({"start_cli.sh", "start_tui.sh"} <= files)
            for name in files.union(wheel.namelist()):
                self.assertFalse(
                    {".lepus", ".env", "state.db"}.intersection(Path(name).parts), name
                )
            scripts = next(
                name
                for name in wheel.namelist()
                if name.endswith(".dist-info/entry_points.txt")
            )
            self.assertIn(
                "lepus-skill=lepus_agent.lepus_cli.skills:main",
                wheel.read(scripts).decode().replace(" ", ""),
            )
            wheel.extractall(work / "unpacked")

        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", RUN_WHEEL_TESTS, str(ROOT / "tests")],
            cwd=work,
            capture_output=True,
            check=False,
            text=True,
            # This subprocess runs the entire terminal suite, including TUI waits.
            timeout=240,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
