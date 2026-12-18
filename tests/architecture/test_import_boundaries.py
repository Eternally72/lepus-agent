"""Track remaining direct dependencies, including local and relative imports."""

import ast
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
    def test_skills_to_memory(self):
        allowed = {
            ("checks.py", "engine"),
            ("checks.py", "policy"),
        }
        self.assertFalse(dependencies("skills", "memory") - allowed)

    def test_memory_to_skills(self):
        allowed = {("store.py", "publication")}
        self.assertFalse(dependencies("memory", "skills") - allowed)

    def test_sessions_are_independent(self):
        for target in ("memory", "skills", "application"):
            self.assertFalse(dependencies("sessions", target))

    def test_only_lineage_manages_turn_citations(self):
        for path in PACKAGE.rglob("*.py"):
            if path.name == "schema.py" or path == PACKAGE / "learning/lineage.py":
                continue
            self.assertNotIn(
                "skill_memory_inputs", path.read_text(encoding="utf-8"), path
            )

    def test_local_commands_do_not_open_conversations(self):
        paths = [PACKAGE / "terminal.py"]
        for package in ("skills", "lepus_cli", "lepus_tui"):
            paths.extend((PACKAGE / package).rglob("*.py"))
        for path in paths:
            self.assertNotIn(
                "lepus_agent.application.runtime.open_session", imports(path), path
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
