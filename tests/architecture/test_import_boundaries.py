"""Track remaining direct dependencies, including local and relative imports."""

import ast
import subprocess
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "lepus_agent"


def imports(path: Path):
    package = ".".join(path.parent.relative_to(PACKAGE.parent).parts)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield f"{module}.{alias.name}"


def dependencies(source: str, target: str) -> set[tuple[str, str]]:
    """Pairs of importing file and imported module, relative to the two packages."""
    root = PACKAGE / source
    prefix = f"lepus_agent.{target}."
    return {
        (path.relative_to(root).as_posix(), name.removeprefix(prefix).split(".")[0])
        for path in root.rglob("*.py")
        for name in imports(path)
        if name.startswith(prefix) or name == prefix[:-1]
    }


class ImportBoundaries(unittest.TestCase):
    def check_in_fresh_process(self, script: str) -> None:
        result = subprocess.run(
            [sys.executable, "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_model_protocol_and_context_work_without_optional_tools_or_storage(self):
        # A provider adapter can describe a call without a workspace or a sandbox.
        script = """
import sys
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.core.context import ContextBudget
from lepus_agent.tools import ToolCall
message = AssistantMessage(None, (ToolCall("id", "echo", "{}"),))
if ContextBudget().message_cost(message) <= 0:
    raise AssertionError("tool calls must contribute to the context budget")
blocked = ("lepus_agent.storage", "lepus_agent.tools.sandbox",
           "lepus_agent.tools.git", "lepus_agent.tools.web",
           "lepus_agent.tools.browser", "lepus_agent.application")
unexpected = [name for name in sys.modules if name.startswith(blocked)]
if unexpected:
    raise AssertionError(unexpected)
"""
        self.check_in_fresh_process(script)

    def test_standalone_loop_needs_no_profile_or_skill_registry(self):
        script = """
import asyncio, sys
from lepus_agent.core.loop import run_turn
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.tools import ECHO

class Offline:
    async def complete(self, messages, *, tools):
        if [t.name for t in tools] != ["echo"]:
            raise AssertionError("the caller's tools must remain usable")
        return AssistantMessage("ok")

result = asyncio.run(run_turn("hello", Offline(), tools=(ECHO,)))
if result.answer != "ok":
    raise AssertionError(result)
blocked = ("application", "storage", "skills", "sessions", "memory", "learning")
for domain in blocked:
    if "lepus_agent." + domain in sys.modules:
        raise AssertionError(domain)
"""
        self.check_in_fresh_process(script)

    def test_runtime_does_not_depend_on_terminals_or_concrete_model_sdk(self):
        terminals = {"commands", "lepus_cli", "lepus_tui", "terminal", "cli"}
        for path in PACKAGE.rglob("*.py"):
            source = path.relative_to(PACKAGE).parts[0].removesuffix(".py")
            for name in imports(path):
                if source != "provider":
                    self.assertNotEqual(name.split(".")[0], "openai", (path, name))
                if source not in terminals and name.startswith("lepus_agent."):
                    self.assertNotIn(name.split(".")[1], terminals, (path, name))

    def test_core_does_not_assemble_application_services(self):
        # Old imports of the two Python entry points remain valid.
        from lepus_agent import api
        from lepus_agent.core import agent

        self.assertIs(agent.run_agent, api.run_agent)
        self.assertIs(agent.resume_task, api.resume_task)
        for path in (PACKAGE / "core").rglob("*.py"):
            for name in imports(path):
                if path.name == "agent.py" and name in {
                    "lepus_agent.application.agent.run_agent",
                    "lepus_agent.application.agent.resume_task",
                }:
                    continue
                self.assertFalse(
                    name.startswith(
                        (
                            "lepus_agent.application.",
                            "lepus_agent.memory.",
                            "lepus_agent.learning.",
                            "lepus_agent.skills.store.",
                        )
                    ),
                    (path, name),
                )
        for path in PACKAGE.rglob("*.py"):
            for name in imports(path):
                self.assertFalse(name.startswith("lepus_agent.core.agent."), path)

    def test_skills_to_memory(self):
        self.assertFalse(dependencies("skills", "memory"))

    def test_memory_to_skills(self):
        self.assertFalse(dependencies("memory", "skills"))

    def test_memory_reading_uses_one_way_dependencies(self):
        # SQL belongs to the stores and individual queries, not the turn facade.
        for module, forbidden in (
            ("engine", {"retrieval", "transcript", "inbox", "digest", "store"}),
            ("session_index", {"engine", "transcript", "inbox", "digest", "retrieval"}),
            ("transcript", {"engine", "session_index", "inbox", "digest", "retrieval"}),
            ("digest", {"engine", "retrieval"}),
            ("inbox", {"engine", "digest", "session_index", "retrieval"}),
            ("retrieval", {"engine", "transcript", "session_index", "digest", "inbox"}),
        ):
            path = PACKAGE / "memory" / f"{module}.py"
            if module == "engine":
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(
                        node.func, ast.Attribute
                    ):
                        self.assertNotIn(
                            node.func.attr,
                            {"execute", "executemany", "executescript"},
                            path,
                        )
            for name in imports(path):
                target = name.removeprefix("lepus_agent.memory.")
                self.assertNotIn(target.split(".")[0], forbidden, (path, name))
                self.assertNotIn(target, forbidden, (path, name))

    def test_core_stores_and_checks_do_not_load_the_other_domain(self):
        for module, forbidden in (
            ("memory.store", "skills"),
            ("skills.checks", "memory"),
        ):
            script = f"""
import sys
import lepus_agent.{module}
for name in sys.modules:
    if name.startswith(('lepus_agent.{forbidden}', 'lepus_agent.application')):
        raise AssertionError(name)
"""
            self.check_in_fresh_process(script)

    def test_sessions_are_independent(self):
        for target in ("memory", "skills", "application"):
            self.assertFalse(dependencies("sessions", target))

    def test_only_lineage_manages_turn_citations(self):
        for path in PACKAGE.rglob("*.py"):
            if path in {
                PACKAGE / "learning/schema.py",
                PACKAGE / "learning/lineage.py",
            }:
                continue
            self.assertNotIn(
                "skill_memory_inputs", path.read_text(encoding="utf-8"), path
            )

    def test_business_packages_do_not_query_each_others_tables(self):
        for package, tables in (
            ("skills", "memories|memory_\\w+|profile_reviews"),
            ("memory", "skills|skill_\\w+"),
        ):
            sql = rf"(?i)\b(?:FROM|JOIN|INTO|UPDATE|REFERENCES|TABLE|ON)\s+({tables})\b"
            for path in (PACKAGE / package).rglob("*.py"):
                self.assertNotRegex(path.read_text(encoding="utf-8"), sql, path)

    def test_local_commands_do_not_open_conversations(self):
        paths = [PACKAGE / "terminal.py"]
        for package in ("commands", "skills", "lepus_cli", "lepus_tui"):
            paths.extend((PACKAGE / package).rglob("*.py"))
        for path in paths:
            self.assertNotIn(
                "lepus_agent.application.runtime.open_session", imports(path), path
            )

    def test_terminals_do_not_query_memory_tables(self):
        paths = [PACKAGE / "terminal.py", PACKAGE / "cli.py"]
        for package in ("commands", "lepus_cli", "lepus_tui"):
            paths.extend((PACKAGE / package).rglob("*.py"))
        for path in paths:
            self.assertNotRegex(
                path.read_text(encoding="utf-8"),
                r"(?i)\b(?:FROM|JOIN|INTO|UPDATE)\s+(?:memories|memory_\w+|profile_reviews)\b",
                path,
            )

    def test_legacy_session_imports_are_only_for_external_callers(self):
        for path in PACKAGE.rglob("*.py"):
            for name in imports(path):
                if name.startswith("lepus_agent.memory."):
                    self.assertNotIn(name.split(".")[2], {"history", "summary"}, path)

    def test_infrastructure_is_independent(self):
        for package in ("storage", "shared"):
            for path in (PACKAGE / package).rglob("*.py"):
                for name in imports(path):
                    if name.startswith("lepus_agent."):
                        self.assertTrue(
                            name.startswith(f"lepus_agent.{package}."), (path, name)
                        )

    def test_sqlite_connections_open_only_in_storage(self):
        for path in PACKAGE.rglob("*.py"):
            if path.parent == PACKAGE / "storage":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            aliases = {
                alias.asname or alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
                if alias.name == "sqlite3"
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                    self.assertNotIn("connect", {a.name for a in node.names}, path)
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == "connect"
                    and isinstance(node.value, ast.Name)
                ):
                    self.assertNotIn(node.value.id, aliases, path)
