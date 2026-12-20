from .base import Permission, Tool, ToolDefinition


def echo(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text 必须是字符串")
    return text


ECHO = Tool(
    ToolDefinition(
        name="echo",
        description="原样返回输入文本。",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    ),
    echo,
    Permission.ALLOW,
    effect="read",
)
