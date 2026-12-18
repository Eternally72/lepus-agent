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
            "store": {
                "admission", "assessments", "audit", "checks", "classification",
                "decisions", "generation", "learning", "maintenance", "monitoring",
                "observations", "patches", "preview", "publication", "rollouts",
                "store", "updates", "usage",
            },
            "lexical": {
                "composition", "engine", "fixtures", "learning", "management",
                "observations", "proposals", "retrieval", "store", "trials",
            },
            "history": {"commands", "evaluation", "idle", "learn_commands", "trials"},
            "engine": {"checks"},
            "policy": {"checks"},
        }
        self.assertLessEqual(
            dependencies("skills", "memory"),
            {(f"{file}.py", module) for module, files in allowed.items() for file in files},
        )

    def test_memory_to_skills(self):
        self.assertLessEqual(
            dependencies("memory", "skills"),
            {
                ("history.py", "publication"),
                ("history.py", "usage"),
                ("schema.py", "schema"),
                ("store.py", "publication"),
            },
        )
