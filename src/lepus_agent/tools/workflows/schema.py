CANDIDATES = (
    """CREATE TABLE workflow_candidates(
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
        digest TEXT NOT NULL, tasks TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        UNIQUE(workspace,name,version))""",
    "CREATE INDEX workflow_project ON workflow_candidates(workspace,number)",
)
