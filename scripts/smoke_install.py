"""Exercise a wheel in an empty workspace. Run after uv sync --locked."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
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
        for args in (
            ["sync", "--locked", "--no-dev", "--no-install-project"],
            ["build", "--out-dir", str(dist)],
        ):
            subprocess.run([uv, *args], cwd=ROOT, env=build_env, check=True, timeout=90)
        (wheel,) = dist.glob("*.whl")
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
        clean.update(HOME=str(stage), PYTHONUTF8="1", PYTHONNOUSERSITE="1")
        for name, arg, expected in (
            ("lepus", "/help", "/skills"),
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
        if (work / ".lepus/state.db").exists():
            raise SystemExit("只读浏览不应创建资料库")
        print("全新安装通过，四个入口可在未配置模型的空工作区启动。")


if __name__ == "__main__":
    main()
