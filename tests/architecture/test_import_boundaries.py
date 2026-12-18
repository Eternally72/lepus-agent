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
            ("commands.py", "history"),
            ("evaluation.py", "history"),
            ("idle.py", "history"),
            ("learn_commands.py", "history"),
            ("trials.py", "history"),
            ("checks.py", "engine"),
            ("checks.py", "policy"),
        }
        self.assertFalse(dependencies("skills", "memory") - allowed)

    def test_memory_to_skills(self):
        allowed = {
            ("history.py", "publication"),
            ("history.py", "usage"),
            ("schema.py", "schema"),
            ("store.py", "publication"),
        }
        self.assertFalse(dependencies("memory", "skills") - allowed)

    def test_infrastructure_is_independent(self):
        for package in ("storage", "shared"):
            for path in (PACKAGE / package).rglob("*.py"):
                for name in imports(path):
                    if name.startswith("lepus_agent."):
                        self.assertTrue(
                            name.startswith(f"lepus_agent.{package}."), (path, name)
                        )
