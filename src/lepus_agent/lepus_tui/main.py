import sys

from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    memory_options,
    terminal_parser,
    tool_overrides,
)


def main() -> int:
    parser = terminal_parser("lepus-tui", "启动 Lepus 全屏对话。")
    args = parser.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "全屏对话需要交互式终端。管道输入请使用 ./start_cli.sh。", file=sys.stderr
        )
        return 1

    from .app import LepusApp

    try:
        chat = Conversation(
            args.session,
            lambda: tool_overrides(args),
            memory_options(args),
            args.skills,
            detect_loops=args.detect_loops,
        )
        app = LepusApp(chat)
        app.run()
        return app.return_code or 0
    except TURN_ERRORS as exc:
        print(f"Lepus · {exc}", file=sys.stderr)
        return 1
