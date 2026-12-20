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

RECEIPTS = (
    """CREATE TABLE sandbox_receipts (
        revision TEXT PRIMARY KEY,
        workspace TEXT NOT NULL,
        event_id INTEGER UNIQUE REFERENCES run_events(id),
        state TEXT NOT NULL CHECK(state IN ('pending','applied','discarded','undone'))
    )""",
    """INSERT INTO sandbox_receipts(revision,workspace,state)
       SELECT revision, workspace, CASE slot WHEN 'pending' THEN 'pending' ELSE 'applied' END
       FROM sandbox_changes""",
    """CREATE TABLE sandbox_writes (
        workspace TEXT PRIMARY KEY,
        revision TEXT NOT NULL UNIQUE REFERENCES sandbox_receipts(revision),
        operation TEXT NOT NULL CHECK(operation IN ('apply','undo')),
        attempt TEXT NOT NULL
    )""",
)
