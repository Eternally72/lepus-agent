PLUGINS = (
    """CREATE TABLE tool_plugins (
        number INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
        filename TEXT NOT NULL, source TEXT NOT NULL, digest TEXT NOT NULL,
        catalog TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 1, UNIQUE(workspace,digest)
    )""",
)
