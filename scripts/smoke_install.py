"""Exercise a wheel in an empty workspace. Run after uv sync --locked."""

import argparse
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def check_wheel(wheel: Path) -> None:
    """Reject unexpected files and accidental inclusion of the local model key."""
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
    version = wheel.name.split("-")[1]
    expected.update(
        f"lepus_agent-{version}.dist-info/{name}"
        for name in ("METADATA", "WHEEL", "RECORD", "entry_points.txt")
    )
    keys = (
        os.environ.get("LEPUS_API_KEY"),
        dotenv_values(ROOT / ".env").get("LEPUS_API_KEY"),
    )
    secrets = [key.encode() for key in keys if key and len(key) >= 8]
    with ZipFile(wheel) as archive:
        files = [entry for entry in archive.infolist() if not entry.is_dir()]
        if len(files) != len(expected) or {f.filename for f in files} != expected:
            raise SystemExit("wheel 文件清单不匹配，请排查缺失资源、额外文件或重复路径")
        for entry in files:
            contents = archive.read(entry)
            if any(secret in contents for secret in secrets):
                raise SystemExit("wheel 中出现了本地模型密钥，禁止分发")
            if entry.filename.startswith("lepus_agent/"):
                source = ROOT / "src" / entry.filename
                if source.is_symlink() or contents != source.read_bytes():
                    raise SystemExit("wheel 与当前源码或资源内容不一致")
    print(f"wheel 检查通过，共 {len(files)} 个文件。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, help="直接检查和安装已经构建的 wheel")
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
        else:
            subprocess.run(
                [uv, "build", "--out-dir", str(dist)],
                cwd=ROOT,
                env=build_env,
                check=True,
                timeout=90,
            )
            (wheel,) = dist.glob("*.whl")
        check_wheel(wheel)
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
        for name, arg, expected in (
            ("lepus", "/help", "/skills"),
            ("lepus", "/help", "/setup"),
            ("lepus", "/sessions", "暂无已完成的会话"),
            ("lepus-tui", "--help", "lepus-tui"),
            ("lepus-memory", "--help", "lepus-memory"),
            ("lepus-skill", "--help", "lepus-skill"),
        ):
            entry = bin_dir / (name + ".exe" if sys.platform == "win32" else name)
            result = subprocess.run(
                [entry, arg],
                cwd=work,
                env=clean,
                check=False,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            if result.returncode or expected not in result.stdout:
                raise SystemExit(f"{name} {arg} 启动失败 {result.stderr}")
        if (work / ".lepus/state.db").exists() or (stage / ".lepus/state.db").exists():
            raise SystemExit("只读浏览不应创建资料库")
        profile = stage / ".lepus"
        profile.mkdir(exist_ok=True)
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
        print("全新安装通过，四个入口均可启动，用户模型配置独立于工作目录。")


if __name__ == "__main__":
    main()
