"""Keep the pending review and the last reversible change local to a project."""

CHANGES = (
    """CREATE TABLE sandbox_changes (
        workspace TEXT NOT NULL,
        slot TEXT NOT NULL CHECK(slot IN ('pending', 'undo')),
        revision TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (workspace, slot)
    )""",
)
