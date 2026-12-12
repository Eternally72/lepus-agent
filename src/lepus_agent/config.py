import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy


def profile_home(env_file: Path = Path(".env")) -> Path:
    return Path(
        os.getenv("LEPUS_HOME", dotenv_values(env_file).get("LEPUS_HOME")) or "~/.lepus"
    ).expanduser()


@dataclass(frozen=True)
class Settings:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    home: Path = field(default_factory=lambda: Path.home() / ".lepus")
    budget: ContextBudget = DEFAULT_BUDGET
    output_parameter: str = "max_completion_tokens"
    memory: MemoryPolicy = DEFAULT_POLICY

    @classmethod
    def load(
        cls,
        env_file: Path = Path(".env"),
        *,
        memory_options: dict[str, str] | None = None,
    ) -> Settings:
        values = dotenv_values(env_file) | os.environ

        def required(name: str) -> str:
            value = (values.get(name) or "").strip()
            if not value:
                raise ValueError(f"请在 .env 或环境变量中填写 {name}")
            return value

        base_url = required("LEPUS_BASE_URL")
        url = urlsplit(base_url)
        if url.scheme not in {"http", "https"} or not url.hostname:
            raise ValueError("LEPUS_BASE_URL 需要填写完整的 HTTP 或 HTTPS 地址")
        home = values.get("LEPUS_HOME") or "~/.lepus"
        try:
            budget = ContextBudget(
                int(values.get("LEPUS_CONTEXT_TOKENS") or DEFAULT_BUDGET.window),
                int(values.get("LEPUS_OUTPUT_TOKENS") or DEFAULT_BUDGET.output),
            )
        except ValueError as exc:
            raise ValueError(
                "请检查 LEPUS_CONTEXT_TOKENS 和 LEPUS_OUTPUT_TOKENS"
            ) from exc
        parameter = values.get("LEPUS_OUTPUT_PARAMETER") or "max_completion_tokens"
        if parameter not in ("max_completion_tokens", "max_tokens"):
            raise ValueError(
                "LEPUS_OUTPUT_PARAMETER 应为 max_completion_tokens 或 max_tokens"
            )
        return cls(
            base_url,
            required("LEPUS_MODEL"),
            required("LEPUS_API_KEY"),
            Path(home).expanduser(),
            budget,
            parameter,
            MemoryPolicy.from_values(values | (memory_options or {})),
        )
