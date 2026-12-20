from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .base import Permission, Tool, ToolDefinition


def clock_tool(now: Callable[[], float]) -> Tool:
    def current_time(timezone: str = "local") -> str:
        if not isinstance(timezone, str) or not timezone or len(timezone) > 100:
            raise ValueError("请提供有效时区名")
        moment = datetime.fromtimestamp(now(), UTC)
        if timezone == "local":
            moment = moment.astimezone()
            label = moment.tzname()
        else:
            try:
                moment = moment.astimezone(
                    UTC if timezone == "UTC" else ZoneInfo(timezone)
                )
            except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
                raise ValueError("无法识别时区，请使用 UTC 或 IANA 时区名") from exc
            label = timezone
        return f"{moment.isoformat(timespec='seconds')} ({label})"

    return Tool(
        ToolDefinition(
            "current_time",
            "获取日期和时间，默认本地时区，可指定 UTC 或 Asia/Shanghai 等时区。",
            {
                "type": "object",
                "properties": {"timezone": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
        current_time,
        Permission.ALLOW,
        final_answer_on_limit=True,
        effect="read",
    )
