"""Verify distributions and exercise the wheel in an empty workspace."""

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tomllib
from email.parser import BytesHeaderParser
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def package_files() -> set[str]:
    package = ROOT / "src/lepus_agent"
    expected = {
        path.relative_to(ROOT / "src").as_posix()
        for path in package.rglob("*.py")
        if not any(p.startswith(".") for p in path.relative_to(package).parts)
    }
    expected.update(
        {
            "lepus_agent/branding/ascii.txt",
            "lepus_agent/branding/compact.txt",
            "lepus_agent/branding/mark.txt",
            "lepus_agent/lepus_tui/lepus.tcss",
        }
    )
    return expected


def model_keys() -> list[bytes]:
    keys = (
        os.environ.get("LEPUS_API_KEY"),
        dotenv_values(ROOT / ".env").get("LEPUS_API_KEY"),
    )
    return [key.encode() for key in keys if key and len(key) >= 8]


def check_wheel(wheel: Path) -> bytes:
    """Reject unexpected files and accidental inclusion of the local model key."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    info = f"lepus_agent-{project['version']}.dist-info"
    license_file = f"{info}/licenses/LICENSE"
    expected = package_files() | {
        f"{info}/METADATA",
        f"{info}/WHEEL",
        f"{info}/RECORD",
        f"{info}/entry_points.txt",
        license_file,
    }
    secrets = model_keys()
    with ZipFile(wheel) as archive:
        files = [entry for entry in archive.infolist() if not entry.is_dir()]
        if len(files) != len(expected) or {f.filename for f in files} != expected:
            raise SystemExit("wheel 文件清单不匹配，请排查缺失资源、额外文件或重复路径")
        for entry in files:
            contents = archive.read(entry)
            if any(secret in contents for secret in secrets):
                raise SystemExit("wheel 中出现了本地模型密钥，禁止分发")
            if entry.filename == license_file:
                license_path = ROOT / "LICENSE"
                if (
                    license_path.is_symlink()
                    or not license_path.is_file()
                    or contents != license_path.read_bytes()
                ):
                    raise SystemExit("wheel 中的许可证与仓库 LICENSE 不一致")
            if entry.filename.startswith("lepus_agent/"):
                source = ROOT / "src" / entry.filename
                if source.is_symlink() or contents != source.read_bytes():
                    raise SystemExit("wheel 与当前源码或资源内容不一致")
        metadata = archive.read(f"{info}/METADATA")
        headers = BytesHeaderParser().parsebytes(metadata)
        if (headers["Name"], headers["Version"], headers["Requires-Python"]) != (
            "lepus-agent",
            project["version"],
            project["requires-python"],
        ):
            raise SystemExit("wheel 名称、版本或 Python 要求与项目不一致")
        expression = headers.get_all("License-Expression")
        license_files = headers.get_all("License-File")
        if expression != [project.get("license")] or license_files != ["LICENSE"]:
            raise SystemExit("wheel 的许可证声明与项目不一致")
    print(f"wheel 检查通过，共 {len(files)} 个文件。")
    return metadata


def check_dist(dist: Path) -> Path:
    """Accept only a matching sdist and wheel built from this checkout."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    stem = f"lepus_agent-{project['version']}"
    wheel = dist / f"{stem}-py3-none-any.whl"
    source = dist / f"{stem}.tar.gz"
    files = {p for p in dist.iterdir() if p.name != ".gitignore"}
    if files != {source, wheel} or any(
        p.is_symlink() or not p.is_file() for p in files
    ):
        raise SystemExit("发行目录清单不符，只允许当前版本的源码包和 wheel")

    metadata = check_wheel(wheel)
    expected = {
        "LICENSE",
        "PKG-INFO",
        "pyproject.toml",
        project["readme"],
        "start_cli.sh",
        "start_tui.sh",
        *(f"src/{name}" for name in package_files()),
    }
    secrets = model_keys()
    with tarfile.open(source, "r:gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            root, _, name = member.name.partition("/")
            if root != stem or name not in expected or not member.isfile():
                raise SystemExit("源码包中有额外文件、链接或重复条目")
            expected.remove(name)
            contents = archive.extractfile(member).read()
            if any(key in contents for key in secrets):
                raise SystemExit("源码包中出现了本地模型密钥，禁止分发")
            path = ROOT / name
            if name == "PKG-INFO":
                if contents != metadata:
                    raise SystemExit("源码包和 wheel 的元数据不一致")
            elif path.is_symlink() or contents != path.read_bytes():
                raise SystemExit("源码包与当前工作树不一致")
    if expected:
        raise SystemExit("源码包文件缺失")
    print("源码包检查通过，与 wheel 和当前源码一致。")
    return wheel


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--wheel", type=Path, help="直接检查和安装已经构建的 wheel")
    inputs.add_argument("--dist-dir", type=Path, help="检查同一目录的源码包和 wheel")
    args = parser.parse_args()
    with TemporaryDirectory() as folder:
        stage = Path(folder)
        env = stage / "venv"
        dist = stage / "dist"
        work = stage / "empty"
        work.mkdir()
        uv = os.environ.get("UV", "uv")
        build_env = {
            **os.environ,
            "UV_PROJECT_ENVIRONMENT": str(env),
            "UV_OFFLINE": "1",
        }
        build_env.pop("VIRTUAL_ENV", None)
        if args.wheel:
            wheel = args.wheel.resolve(strict=True)
            check_wheel(wheel)
        elif args.dist_dir:
            wheel = check_dist(args.dist_dir.resolve(strict=True))
        else:
            subprocess.run(
                [uv, "build", "--out-dir", str(dist)],
                cwd=ROOT,
                env=build_env,
                check=True,
                timeout=90,
            )
            wheel = check_dist(dist)
        subprocess.run(
            [uv, "sync", "--locked", "--no-dev", "--no-install-project"],
            cwd=ROOT,
            env=build_env,
            check=True,
            timeout=90,
        )
        bin_dir = env / ("Scripts" if sys.platform == "win32" else "bin")
        python = bin_dir / ("python.exe" if sys.platform == "win32" else "python")
        subprocess.run(
            [uv, "pip", "install", "--python", str(python), "--no-deps", str(wheel)],
            cwd=stage,
            env=build_env,
            check=True,
            timeout=60,
        )

        # No inherited model settings or import path. Never use the checkout's .env.
        clean = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
        clean.update(
            HOME=str(stage),
            USERPROFILE=str(stage),
            PYTHONUTF8="1",
            PYTHONNOUSERSITE="1",
        )

        def run_cli(
            name: str, *args: str, expected: str, stdin: str | None = None
        ) -> str:
            entry = bin_dir / (name + ".exe" if sys.platform == "win32" else name)
            result = subprocess.run(
                [entry, *args],
                input=stdin,
                cwd=work,
                env=clean,
                check=False,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            if result.returncode or expected not in result.stdout:
                raise SystemExit(f"{name} {args} 启动失败 {result.stderr}")
            return result.stdout

        for name, arg, expected in (
            ("lepus", "info", str(stage / ".lepus" / "memories" / "USER.md")),
            ("lepus", "/home", str(stage / ".lepus" / "SOUL.md")),
            ("lepus", "/help", "/skills"),
            ("lepus", "/help", "/setup"),
            ("lepus", "/help", "/login"),
            ("lepus", "/help model", "/model background"),
            ("lepus", "/help profile", "/profile edit"),
            ("lepus", "/runtime status", "未运行"),
            ("lepus", "/notify status", "桌面通知已关闭"),
            ("lepus", "/sessions", "暂无已完成的会话"),
            ("lepus-tui", "--help", "lepus-tui"),
            ("lepus-memory", "--help", "lepus-memory"),
            ("lepus-skill", "--help", "lepus-skill"),
        ):
            output = run_cli(name, arg, expected=expected)
            if arg == "info" and (
                "site-packages" not in output
                or "安装版" not in output
                or (stage / ".lepus").exists()
            ):
                raise SystemExit("lepus info 应只读展示实际安装路径")
        if (work / ".lepus/state.db").exists() or (stage / ".lepus/state.db").exists():
            raise SystemExit("只读浏览不应创建资料库")
        profile = stage / ".lepus"
        # A clean install can deliver an overdue reminder without credentials.
        run_cli(
            "lepus",
            "remind",
            "at",
            "2000-01-01T00:00Z",
            "安装检查",
            expected="本地提醒",
        )
        run_cli("lepus", "schedule", "run", expected="提醒已送达")
        run_cli("lepus", "inbox", "1", expected="安装检查")
        run_cli("lepus", "schedule", "on-event", "build", expected="本地")
        for expected in ("已排队", "未重复入队"):
            receipt = run_cli(
                "lepus",
                "event",
                "send",
                "build",
                "job-42",
                stdin="离线构建通过\n/schedule run\n",
                expected=expected,
            )
            if "离线构建通过" in receipt:
                raise SystemExit("事件回执不应回显正文")
        run_cli("lepus", "schedule", "run", expected="已收到")
        run_cli("lepus", "event", "status", "1", expected="/inbox 2")
        run_cli("lepus", "inbox", "2", expected="│ 离线构建通过")
        if (profile / ".env").exists() or (work / ".lepus").exists():
            raise SystemExit("本地提醒不得建立密钥文件或使用工作目录作为安装版资料库")
        db = sqlite3.connect(profile / "state.db")
        try:
            notices = db.execute(
                "SELECT count(*),sum(unread) FROM schedule_notices"
            ).fetchone()
            if (
                notices != (2, 0)
                or db.execute(
                    "SELECT count(*),count(body) FROM incoming_events"
                ).fetchone()
                != (1, 0)
                or db.execute("SELECT 1 FROM turns LIMIT 1").fetchone()
            ):
                raise SystemExit("本地提醒和事件必须各投递一次且不创建对话")
        finally:
            db.close()
        (profile / ".env").write_text(
            "LEPUS_BASE_URL=https://model.invalid/v1\nLEPUS_MODEL=example\nLEPUS_API_KEY=fake\n"
        )
        (work / ".env").write_text("LEPUS_BASE_URL=https://other.invalid\n")
        subprocess.run(
            [
                python,
                "-I",
                "-c",
                (
                    "from lepus_agent.api import Settings\n"
                    "from pathlib import Path\n"
                    "settings = Settings.load()\n"
                    "assert settings.home == Path.home() / '.lepus'\n"
                    "assert settings.base_url == 'https://model.invalid/v1'"
                ),
            ],
            cwd=work,
            env=clean,
            check=True,
            timeout=30,
        )
        # Exercise the installed SDK and crypto wheels without adding src/ to the import path.
        cases = work / "tests"
        cases.mkdir()
        (cases / "__init__.py").touch()
        for item in (ROOT / "tests").glob("*chatgpt*.py"):
            shutil.copyfile(item, cases / item.name)
        shutil.copyfile(
            ROOT / "tests/test_subscriptions.py", cases / "test_subscriptions.py"
        )
        subprocess.run(
            [
                python,
                "-m",
                "unittest",
                "tests.test_chatgpt_cli",
                "tests.test_chatgpt_tui",
                "tests.test_subscriptions",
                "-q",
            ],
            cwd=work,
            env=clean,
            check=True,
            timeout=90,
        )
        print(
            "全新安装通过，四个入口均可启动，本地提醒无需密钥，模型配置独立于工作目录，订阅登录与服务切换回归通过。"
        )


if __name__ == "__main__":
    main()
