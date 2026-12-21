"""Check release metadata without creating a tag or uploading artifacts."""

import argparse
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="拟发布的 vX.Y.Z 标签")
    tag = parser.parse_args().tag
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = [p["version"] for p in lock["package"] if p["name"] == project["name"]]
    version = project["version"]
    if versions != [version]:
        parser.error("锁文件的项目版本与 pyproject.toml 不一致")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    if "## 未发布" not in changelog:
        parser.error("CHANGELOG.md 缺少未发布章节")
    if tag is not None:
        if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or tag != "v" + version:
            parser.error("标签与项目版本不一致")
        if f"## {tag}" not in changelog:
            parser.error("CHANGELOG.md 缺少对应版本章节")
    print(f"{project['name']} {version}")


if __name__ == "__main__":
    main()
