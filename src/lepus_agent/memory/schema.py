"""Memory tables and historical changes to the shared state database."""

MEMORY_SCHEMA = (
    """CREATE TABLE memories (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, kind TEXT NOT NULL,
        version INTEGER NOT NULL, archived INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX memories_by_workspace ON memories(workspace, archived)",
    """CREATE TABLE memory_versions (
        id INTEGER PRIMARY KEY, memory_id TEXT NOT NULL REFERENCES memories ON DELETE CASCADE,
        version INTEGER NOT NULL, content TEXT NOT NULL, aliases TEXT NOT NULL,
        recorded_at REAL NOT NULL, occurred_at REAL, valid_from REAL NOT NULL,
        valid_until REAL, closed_by TEXT, UNIQUE(memory_id, version)
    )""",
    """CREATE VIRTUAL TABLE memory_fts USING fts5(terms, aliases, tokenize='unicode61')""",
    """CREATE TABLE memory_aliases (
        alias TEXT NOT NULL, version_id INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        PRIMARY KEY(alias, version_id)
    )""",
    "CREATE INDEX aliases_by_version ON memory_aliases(version_id)",
    """CREATE TRIGGER memory_remove_index AFTER DELETE ON memory_versions
       BEGIN DELETE FROM memory_fts WHERE rowid=old.id; END""",
    """CREATE TABLE memory_sources (
        version_id INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        turn_id TEXT NOT NULL, operation_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        PRIMARY KEY(turn_id, operation_id)
    )""",
    """CREATE TABLE memory_edges (
        src INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        dst INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        relation TEXT NOT NULL, weight REAL NOT NULL CHECK(weight > 0 AND weight <= 1),
        PRIMARY KEY(src, dst, relation), CHECK(src != dst)
    )""",
    "CREATE INDEX memory_incoming ON memory_edges(dst)",
    """CREATE TABLE memory_forgotten (
        turn_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(turn_id,operation_id)
    )""",
)

MEMORY_CANDIDATES = (
    """CREATE TABLE memory_candidates (
        id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','approved','rejected')),
        content TEXT, evidence TEXT, kind TEXT, topics TEXT, created_at REAL NOT NULL,
        UNIQUE(turn_id, fingerprint)
    )""",
    "CREATE INDEX candidates_pending ON memory_candidates(status,created_at)",
    """CREATE TRIGGER forget_candidates AFTER INSERT ON memory_forgotten
        BEGIN DELETE FROM memory_candidates WHERE turn_id=new.turn_id; END""",
)

MEMORY_PROFILES = (
    "ALTER TABLE memory_versions ADD COLUMN domain TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE memory_versions ADD COLUMN signal TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE memory_versions ADD COLUMN declared INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX versions_by_domain ON memory_versions(domain) WHERE domain!=''",
    "CREATE INDEX versions_by_signal ON memory_versions(signal) WHERE signal!=''",
    "ALTER TABLE memory_candidates ADD COLUMN domain TEXT",
    "ALTER TABLE memory_candidates ADD COLUMN signal TEXT",
    # A confirmation belongs to two exact source versions. A rejection is
    # scoped to the claim, without retaining copies of the rejected text.
    """CREATE TABLE profile_reviews (
        workspace TEXT NOT NULL, claim TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
        first_version INTEGER REFERENCES memory_versions ON DELETE CASCADE,
        second_version INTEGER REFERENCES memory_versions ON DELETE CASCADE,
        PRIMARY KEY(workspace,claim),
        CHECK((status='rejected' AND first_version IS NULL AND second_version IS NULL)
           OR (status='confirmed' AND first_version IS NOT NULL AND second_version IS NOT NULL
               AND first_version != second_version))
    )""",
)

MEMORY_IMPORT_BLOCKS = (
    """CREATE TABLE memory_import_blocks (
        workspace TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(workspace, digest)
    )""",
    "CREATE INDEX sources_by_version ON memory_sources(version_id)",
)

MEMORY_RATINGS = (
    "ALTER TABLE memory_versions ADD COLUMN importance REAL CHECK(importance BETWEEN 0 AND 1)",
    "ALTER TABLE memory_versions ADD COLUMN confidence REAL CHECK(confidence BETWEEN 0 AND 1)",
    "ALTER TABLE memory_versions ADD COLUMN confirmed_at REAL",
)

MEMORY_REVIEWS = ("ALTER TABLE memory_candidates ADD COLUMN review_digest TEXT",)


MEMORY_DECISIONS = (
    """ALTER TABLE memory_candidates ADD COLUMN proposal TEXT
       CHECK(proposal IS NULL OR json_valid(proposal))""",
    # Only digests of the slot and value survive review, bound to one version.
    """CREATE TABLE memory_claims (
       version_id INTEGER PRIMARY KEY REFERENCES memory_versions ON DELETE CASCADE,
       slot TEXT NOT NULL, value_hash TEXT NOT NULL)""",
    "CREATE INDEX memory_claims_by_slot ON memory_claims(slot)",
    # A pending change must not outlive a forgotten target or recreate its text.
    """CREATE TRIGGER forget_review_targets BEFORE DELETE ON memories
       BEGIN
         UPDATE memory_candidates SET status='rejected',content=NULL,evidence=NULL,
              kind=NULL,topics=NULL,domain=NULL,signal=NULL,proposal=NULL,review_digest=NULL
         WHERE status='pending' AND EXISTS (
              SELECT 1 FROM json_each(proposal, '$.targets')
              WHERE json_extract(value, '$[0]')=old.id);
       END""",
)

MEMORY_CONTENT_LOOKUP = (
    "CREATE INDEX memory_versions_by_content ON memory_versions(content)",
)
