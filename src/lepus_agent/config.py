import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from lepus_agent.core.context import DEFAULT_BUDGET, ContextBudget
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.observability.limits import TokenLimits
from lepus_agent.observability.pricing import ModelPrice
from lepus_agent.skills.policy import DEFAULT_SKILL_POLICY, SkillPolicy
from lepus_agent.storage.database import STATE_FILE
from lepus_agent.tools.search import terminal_search_url

# Source checkouts own their configuration. An installed wheel must never
# select a provider (or send a stored key) based on the current workspace.
_SOURCE = Path(__file__).resolve()
PROJECT_ROOT = _SOURCE.parents[2] if _SOURCE.parents[1].name == "src" else None


def config_file() -> Path:
    if PROJECT_ROOT is not None:
        return PROJECT_ROOT / ".env"
    return _home(os.environ.get("LEPUS_HOME")) / ".env"


def environment(
    env_file: Path | None = None,
    *,
    expected_home: Path | None = None,
    check_model: bool = False,
) -> dict[str, str | None]:
    values, error = model_environment(env_file)
    if check_model and error:
        from lepus_agent.provider.chatgpt.accounts import load

        # A conflicting API override must not disable an independently authorized plan.
        if env_file is not None or load(_home(values.get("LEPUS_HOME"))).active is None:
            raise ValueError(error)
    if expected_home is not None and _home(values.get("LEPUS_HOME")) != expected_home:
        raise ValueError("资料目录已变更，请重新打开终端")
    return values


def service_url(text: str) -> str:
    value = text.strip().rstrip("/").removesuffix("/chat/completions")
    try:
        url = urlsplit(value)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.port != 0
            and url.username is None
            and not url.query
            and not url.fragment
            and not any(c.isspace() or c in "\\?#" for c in value)
            and value.isprintable()
        ):
            return value
    except ValueError:
        pass
    raise ValueError(
        "LEPUS_BASE_URL 请填写完整的 HTTP 或 HTTPS 服务地址，不含凭据、参数或片段"
    )


def model_environment(
    env_file: Path | None = None,
) -> tuple[dict[str, str | None], str | None]:
    """Pair each file key with its own endpoint, even under shell overrides."""
    stored = dotenv_values(env_file or config_file())
    values = stored | os.environ
    if "LEPUS_BASE_URL" in os.environ and "LEPUS_API_KEY" not in os.environ:
        try:
            same = service_url(stored.get("LEPUS_BASE_URL") or "") == service_url(
                os.environ["LEPUS_BASE_URL"]
            )
        except ValueError:
            same = False
        if not same:
            values.pop("LEPUS_API_KEY", None)
            return values, (
                "请同时设置 LEPUS_BASE_URL 和 LEPUS_API_KEY，"
                "或取消地址覆盖后运行 lepus setup"
            )
    return values, None


def _home(value: str | None) -> Path:
    root = PROJECT_ROOT or Path.home().resolve()
    path = root / Path(value or ".lepus").expanduser()
    home = path.resolve()
    if home == root or not home.is_relative_to(root) or path.is_symlink():
        raise ValueError(f"LEPUS_HOME 必须是 {root} 下的真实子目录")
    for name in (STATE_FILE, "memories", "locks"):
        if (home / name).is_symlink():
            raise ValueError(f"资料目录中的 {name} 不能使用符号链接")
    return home


def profile_home(env_file: Path | None = None) -> Path:
    return _home(environment(env_file).get("LEPUS_HOME"))


def context_budget(values: dict[str, str | None]) -> ContextBudget:
    try:
        return ContextBudget(
            int(values.get("LEPUS_CONTEXT_TOKENS") or DEFAULT_BUDGET.window),
            int(values.get("LEPUS_OUTPUT_TOKENS") or DEFAULT_BUDGET.output),
        )
    except ValueError as exc:
        raise ValueError("请检查 LEPUS_CONTEXT_TOKENS 和 LEPUS_OUTPUT_TOKENS") from exc


def skill_policy(values: dict[str, str | None], override: str | None) -> SkillPolicy:
    try:
        calls = int(values.get("LEPUS_SKILL_OBSERVATION_CALLS") or "1")
    except ValueError as exc:
        raise ValueError("LEPUS_SKILL_OBSERVATION_CALLS 应为非负整数") from exc
    return SkillPolicy(
        override or values.get("LEPUS_SKILL_ACTIVATION") or "explicit",
        values.get("LEPUS_SKILL_LEARNING") or "explicit",
        calls,
        values.get("LEPUS_SKILL_APPROVAL") or "manual",
    )


@dataclass(frozen=True)
class Settings:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    home: Path = field(default_factory=profile_home)
    budget: ContextBudget = DEFAULT_BUDGET
    output_parameter: str = "max_completion_tokens"
    memory: MemoryPolicy = DEFAULT_POLICY
    skills: SkillPolicy = DEFAULT_SKILL_POLICY
    max_steps: int = 3
    record_runs: bool = False
    price: ModelPrice | None = None
    limits: TokenLimits | None = None
    search_url: str | None = field(default=None, repr=False)
    chatgpt_client: str | None = field(default=None, repr=False)
    background_model: str = "same"
    background_request: bool = False

    def __post_init__(self):
        if type(self.max_steps) is not int or self.max_steps < 1:
            raise ValueError("LEPUS_MAX_STEPS 应为正整数")

    def for_background(self) -> Settings | None:
        """Return the selected model on the same account, or keep work local."""
        if self.background_model == "off":
            return None
        model = self.model if self.background_model == "same" else self.background_model
        if model == self.model and self.chatgpt_client is None:
            return self
        # Even a shared plan model needs its own authorization check after an opt-out.
        return replace(self, model=model, background_request=True)

    @classmethod
    def load(
        cls,
        env_file: Path | None = None,
        *,
        memory_options: dict[str, str] | None = None,
        terminal: bool = False,
        skill_activation: str | None = None,
    ) -> Settings:
        from lepus_agent.provider.chatgpt.accounts import load
        from lepus_agent.provider.chatgpt.callback import RESOURCE

        values = environment(env_file, check_model=True)
        home = _home(values.get("LEPUS_HOME"))
        # An explicit API dotenv (including the setup wizard's draft) is self-contained.
        profile = load(home) if env_file is None else None
        plan = profile.active if profile else None
        if plan:
            if not profile.find(plan.client_id).authorized:
                raise ValueError("ChatGPT 未登录或未授权，请使用 /login 或 /model api")
            if plan.model is None:
                raise ValueError(
                    "使用 /model chatgpt 选择模型，或 /model api 切换到 API"
                )

        def required(name: str) -> str:
            value = (values.get(name) or "").strip()
            if not value:
                raise ValueError(f"缺少 {name}，请运行 lepus setup 或设置环境变量")
            return value

        base_url = RESOURCE if plan else service_url(required("LEPUS_BASE_URL"))
        budget = context_budget(values)
        try:
            max_steps = int(values.get("LEPUS_MAX_STEPS") or "3")
        except ValueError as exc:
            raise ValueError("LEPUS_MAX_STEPS 应为正整数") from exc
        parameter = values.get("LEPUS_OUTPUT_PARAMETER") or "max_completion_tokens"
        if plan:
            parameter = "responses"
        elif parameter not in ("max_completion_tokens", "max_tokens"):
            raise ValueError(
                "LEPUS_OUTPUT_PARAMETER 应为 max_completion_tokens 或 max_tokens"
            )
        record = (values.get("LEPUS_RECORD_RUNS") or "false").strip().lower()
        if record not in {"true", "false"}:
            raise ValueError("LEPUS_RECORD_RUNS 应为 true 或 false")
        model = plan.model if plan else required("LEPUS_MODEL")
        return cls(
            base_url,
            model,
            "" if plan else required("LEPUS_API_KEY"),
            home,
            budget,
            parameter,
            MemoryPolicy.from_values(
                values | (memory_options or {}), terminal=terminal
            ),
            skill_policy(values, skill_activation),
            max_steps,
            record_runs=record == "true",
            price=None
            if plan
            else ModelPrice.select(values.get("LEPUS_PRICES_CNY"), model),
            chatgpt_client=plan.client_id if plan else None,
            background_model=plan.background if plan else "same",
            limits=TokenLimits.from_values(values),
            search_url=terminal_search_url(values)
            if terminal
            else (values.get("LEPUS_SEARCH_URL") or "").strip() or None,
        )
