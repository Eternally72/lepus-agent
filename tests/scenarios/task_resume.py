"""Exercise cooperative pause and scheduled dispatch across real CLI processes."""

import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

ROOT = Path(__file__).resolve().parents[2]


def main():
    started, release = Event(), Event()
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer local-fixture"
            messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))[
                "messages"
            ]
            requests.append(messages)
            if len(requests) == 1:
                started.set()
                assert release.wait(timeout=15)
                reply = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "a",
                            "type": "function",
                            "function": {
                                "name": "echo",
                                "arguments": '{"text":"evidence"}',
                            },
                        }
                    ],
                }
                finish = "tool_calls"
            else:
                if messages[-1].get("content") == "scheduled-fixture":
                    started.set()
                    assert release.wait(timeout=15)
                reply = {"role": "assistant", "content": "finished"}
                finish = "stop"
            data = json.dumps(
                {
                    "id": "fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture",
                    "choices": [
                        {"index": 0, "finish_reason": finish, "message": reply}
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with (
        TemporaryDirectory(dir=ROOT) as project,
        HTTPServer(("127.0.0.1", 0), Provider) as server,
    ):
        env = dict(
            os.environ,
            UV_NO_SYNC="1",
            UV_OFFLINE="1",
            NO_PROXY="127.0.0.1",
            LEPUS_HOME=str(Path(project) / "profile"),
            LEPUS_MODEL="fixture",
            LEPUS_API_KEY="local-fixture",
            LEPUS_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
            LEPUS_SKILL_ACTIVATION="off",
            LEPUS_SKILL_LEARNING="off",
            LEPUS_MEMORY_WRITE="off",
            LEPUS_MEMORY_READ="off",
            LEPUS_TOOLS="none",
            LEPUS_RUN_TOKEN_LIMIT="",
            LEPUS_SESSION_TOKEN_LIMIT="",
            LEPUS_PROJECT_TOKEN_LIMIT="",
            LEPUS_MAX_STEPS="3",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def command(line):
            return subprocess.run(
                [ROOT / "start_cli.sh", line],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            ).stdout

        try:
            with subprocess.Popen(
                [ROOT / "start_cli.sh", "/task start demo"],
                cwd=project,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    assert started.wait(timeout=10)
                    assert "已请求暂停" in command("/task pause 1")
                finally:
                    release.set()
                    out, err = process.communicate(timeout=15)
                assert process.returncode == 0 and not out and "已暂停" in err
            assert "/task resume 1" in command("/tasks 1")
            assert command("/task resume 1").strip() == "finished"
            assert "已完成" in command("/tasks 1")
            assert len(requests) == 2 and requests[0][-1]["content"] == "demo"
            assert (
                requests[1][-1]["role"] == "tool"
                and requests[1][-1]["content"] == "evidence"
            )
            print(
                "CLI pause and resume OK • 2 loopback requests • 1 tool result • 1 completed task"
            )

            started.clear()
            release.clear()
            command("/schedule at 2000-01-01T00:00Z scheduled-fixture")
            command("/schedule at 2000-01-01T00:00Z should-not-run")
            with subprocess.Popen(
                [ROOT / "start_cli.sh", "/schedule run"],
                cwd=project,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as worker:
                try:
                    assert started.wait(timeout=10)
                    assert "运行中" in command("/schedule show 1")
                    assert "暂无" in command("/schedule run")
                    assert "已取消" in command("/schedule cancel 2")
                finally:
                    release.set()
                    out, err = worker.communicate(timeout=15)
                assert worker.returncode == 0 and "/tasks 2" in out, err
            assert command("/schedule result 1").strip() == "finished"
            assert "暂无" in command("/schedule run")
            assert len(requests) == 3
            print(
                "CLI schedules OK • 2 dispatchers • 1 loopback request • 1 queued plan cancelled"
            )
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
