CANDIDATES = (
    """CREATE TABLE workflow_candidates(
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
        digest TEXT NOT NULL, tasks TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        UNIQUE(workspace,name,version))""",
    "CREATE INDEX workflow_project ON workflow_candidates(workspace,number)",
)


EVALUATIONS = (
    """CREATE TABLE workflow_evaluations(
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate INTEGER NOT NULL REFERENCES workflow_candidates(number),
        digest TEXT NOT NULL,
        outcome TEXT NOT NULL DEFAULT 'running',
        baseline_calls INTEGER NOT NULL DEFAULT 0,
        candidate_calls INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX workflow_evaluation_history ON workflow_evaluations(candidate,number)",
)


RELEASES = (
    """CREATE TABLE workflow_releases(
        number INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace TEXT NOT NULL, name TEXT NOT NULL,
        candidate INTEGER NOT NULL REFERENCES workflow_candidates(number),
        evaluation INTEGER NOT NULL REFERENCES workflow_evaluations(number),
        previous INTEGER REFERENCES workflow_releases(number),
        rollback_of INTEGER REFERENCES workflow_releases(number))""",
    "CREATE INDEX workflow_head ON workflow_releases(workspace,name,number)",
    "CREATE INDEX workflow_published ON workflow_releases(candidate)",
)
