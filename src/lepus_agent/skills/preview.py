"""Local, bounded inspection of text-only skill packages. Never a model message."""

import json
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from lepus_agent.storage.transaction import write_transaction

from .loader import parse_skill
from .models import SkillDocument, text_hash
from .policy import required_tools
from .sources import InstallRequest, PackageFile, TextPackage

if TYPE_CHECKING:
    from .store import SkillInfo, SkillRegistry

# Bump independently when detection or the text-only acceptance rules change.
CHECKER_VERSION = "1"
POLICY_VERSION = "1"

_SCRIPT_SUFFIXES = {
    ".py",
    ".pyw",
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".ps1",
    ".bat",
    ".cmd",
    ".js",
    ".ts",
    ".mjs",
    ".cjs",
    ".rb",
    ".pl",
    ".lua",
    ".php",
    ".exe",
}
# Match the target of common invocations. A command like "python main.py"
# in a project guide does not itself imply a dependency on a packaged script.
_SCRIPT_COMMAND = re.compile(
    r"(?:\b(?:python[\d.]*|node|bash|sh|zsh|pwsh|ruby|perl|php|lua)\s+"
    r"(?:-\S+\s+)*|\b(?:run|execute)\s+|执行\s*|运行\s*|\./)"
    r"(?=[`\"']?(?:\./)?([\w./-]{1,1024}))",
    re.IGNORECASE,
)


def _script(file: PackageFile) -> bool:
    path = Path(file.path)
    return file.path != "SKILL.md" and (
        file.executable
        or "scripts" in file.path.casefold().split("/")
        or path.suffix.lower() in _SCRIPT_SUFFIXES
    )


def _plain(text: str, limit: int) -> str:
    # Collapse line breaks and remove terminal control and bidi formatting characters.
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _excerpt(body: str) -> str:
    lines = [line for line in body[:400].splitlines() if line.strip()]
    excerpt = "\n".join(f"│ {_plain(line, 400)}" for line in lines[:10])
    return excerpt + ("\n│ …" if len(lines) > 10 or len(body) > 400 else "")


@dataclass(frozen=True)
class SkillPreview:
    request: InstallRequest
    commit_sha: str | None
    subdir: str | None
    name: str
    content_hash: str
    description: str
    excerpt: str
    file_count: int
    total_bytes: int
    scripts: tuple[str, ...]
    required_tools: tuple[str, ...]
    allowed_tools: str
    script_dependent: bool

    def describe(self) -> str:
        lines = [
            f"目标   {self.request.scope}/{self.name}",
            f"来源   {self.request.source}",
        ]
        if self.commit_sha:
            lines.append(f"提交   {self.request.ref or 'HEAD'} → {self.commit_sha}")
        if self.subdir:
            lines.append(f"子目录   {self.subdir}")
        lines.extend(
            (
                f"SKILL.md SHA-256   {self.content_hash}",
                f"选中目录   {self.file_count} 个文件 · {self.total_bytes} 字节",
                f"必需工具   {_plain('、'.join(self.required_tools), 512) or '未声明'}",
                f"allowed-tools（仅声明）   {_plain(self.allowed_tools, 256) or '未声明'}",
                f"随附脚本或可执行文件   {len(self.scripts)} 个",
            )
        )
        lines.extend(f"  · {_plain(path, 160)}" for path in self.scripts[:12])
        if len(self.scripts) > 12:
            lines.append(f"  … 另有 {len(self.scripts) - 12} 个文件")
        lines.extend(
            (
                f"简介   {_plain(self.description, 300)}",
                f"正文摘录\n{self.excerpt}",
                "仅导入 SKILL.md 文本。随附文件不会安装或执行，工具声明不授予权限。",
            )
        )
        if self.script_dependent:
            lines.append(
                "检测到脚本执行步骤或必需脚本声明，当前文本模式无法完成该流程，已阻止安装。"
            )
        elif self.scripts:
            lines.append("请核对是否依赖上述文件。依赖这些文件的步骤无法运行。")
        return "\n".join(lines)


type ReviewInstall = Callable[[SkillPreview], Awaitable[bool]]


def _depends_on_scripts(doc: SkillDocument, scripts: tuple[str, ...]) -> bool:
    metadata = doc.frontmatter.get("metadata", {}).get("lepus", {})
    if isinstance(metadata, dict) and metadata.get("required-scripts"):
        return True
    script_paths = {path.casefold() for path in scripts}
    commands = (
        match[1].casefold().rstrip(".") for match in _SCRIPT_COMMAND.finditer(doc.body)
    )
    return any(path.startswith("scripts/") or path in script_paths for path in commands)


def _check_scripts(
    db: sqlite3.Connection | None,
    package: TextPackage,
    doc: SkillDocument,
    scripts: tuple[str, ...],
) -> bool:
    if db is None:
        return _depends_on_scripts(doc, scripts)
    key = (package.digest, CHECKER_VERSION, POLICY_VERSION)
    row = db.execute(
        "SELECT script_dependent FROM skill_checks WHERE package_hash=? AND checker=? AND policy=?",
        key,
    ).fetchone()
    if row:
        return bool(row[0])
    decision = _depends_on_scripts(doc, scripts)
    with write_transaction(db):
        db.execute(
            "INSERT OR IGNORE INTO skill_checks VALUES(?,?,?,?)", (*key, decision)
        )
    return decision


def inspect_package(
    request: InstallRequest,
    package: TextPackage,
    sha: str | None,
    *,
    db: sqlite3.Connection | None = None,
) -> tuple[SkillDocument, SkillPreview]:
    # Neither path safety, document parsing, nor user approval may be cached.
    doc = parse_skill(package.source)
    scripts = tuple(sorted(file.path for file in package.files if _script(file)))
    preview = SkillPreview(
        request=request,
        commit_sha=sha,
        subdir=package.subdir,
        name=doc.name,
        content_hash=doc.content_hash,
        description=doc.description,
        excerpt=_excerpt(doc.body),
        file_count=len(package.files),
        total_bytes=sum(file.size for file in package.files),
        scripts=scripts,
        required_tools=required_tools(doc),
        allowed_tools=doc.frontmatter.get("allowed-tools", ""),
        script_dependent=_check_scripts(db, package, doc, scripts),
    )
    return doc, preview


def check_import(
    registry: SkillRegistry, item: SkillInfo, doc: SkillDocument
) -> str | None:
    """Check the new instructions against the original package's sidecar inventory."""
    row = registry.db.execute(
        """SELECT p.source,p.content_hash,p.manifest,p.archive_hash,p.package_hash
           FROM skill_sources s LEFT JOIN skill_packages p ON s.id=p.source_id
           WHERE s.skill_id=? AND s.status='installed' AND s.version<=?
           ORDER BY s.version DESC LIMIT 1""",
        (item.id, item.version),
    ).fetchone()
    if row is None:
        return None  # A manually registered text file has no package.
    source, digest, manifest, archive, package_hash = row
    if source is None or text_hash(source) != digest:
        raise ValueError("上游原文校验失败")
    if manifest is None and package_hash is None:
        return digest  # A v10 import predates inventories.
    try:
        files = tuple(PackageFile(*entry) for entry in json.loads(manifest))
        package = TextPackage(source, None, files, archive)
        if package.digest != package_hash:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("上游清单校验失败") from exc
    _, report = inspect_package(
        InstallRequest("SKILL.md"), package.with_source(doc.source), None
    )
    if report.script_dependent:
        raise ValueError("候选依赖原包随附脚本，当前仅支持纯文本技能")
    return package_hash


async def preview_skill(
    request: InstallRequest, *, workspace: Path, home: Path
) -> SkillPreview:
    """Inspect without opening the registry, writing an install record or calling a model."""
    workspace, home = workspace.resolve(), home.absolute()
    data, sha = await request.fetch(workspace, home)
    package = request.read(data, workspace, home)
    return inspect_package(request, package, sha)[1]
