"""Skill tables installed by the shared state.db migration sequence."""

SKILL_INSTALLS = (
    # Each attempt owns its provenance. Retries never rewrite the original source.
    """CREATE TABLE skill_sources (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, turn_id TEXT,
        scope TEXT NOT NULL CHECK(scope IN ('project','global')),
        kind TEXT NOT NULL CHECK(kind IN ('directory','file','zip','github')),
        location TEXT NOT NULL, revision TEXT, commit_sha TEXT, subdir TEXT,
        started_at REAL NOT NULL, fetched_at REAL, checked_at REAL, finished_at REAL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','failed','cancelled','installed','unchanged')),
        skill_id INTEGER, version INTEGER,
        CHECK((status IN ('installed','unchanged')) = (skill_id IS NOT NULL AND version IS NOT NULL)),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX skill_sources_by_version ON skill_sources(skill_id,version,status)",
    """CREATE TABLE skill_enable_events (
        id INTEGER PRIMARY KEY, skill_id INTEGER NOT NULL, version INTEGER NOT NULL,
        enabled INTEGER NOT NULL, created_at REAL NOT NULL,
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    """CREATE TRIGGER skill_enable_change AFTER UPDATE OF enabled ON skills
       WHEN old.enabled != new.enabled
       BEGIN
           INSERT INTO skill_enable_events(skill_id,version,enabled,created_at)
           VALUES(old.id,old.version,new.enabled,unixepoch('subsec'));
       END""",
)

SKILL_USAGE = (
    "ALTER TABLE run_events ADD COLUMN skill_id INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_version INTEGER",
    "ALTER TABLE run_events ADD COLUMN skill_trigger TEXT",
    "CREATE INDEX events_by_turn ON run_events(turn_id,kind,step,tool_call_id)",
    # A turn may end without a committed conversation (timeout or cancellation).
    """CREATE TABLE skill_usage (
        turn_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        skill_id INTEGER NOT NULL, skill_version INTEGER NOT NULL,
        trigger TEXT NOT NULL CHECK(trigger IN ('explicit','auto','skill_view')),
        selection_reason TEXT, selected_step INTEGER, loaded_step INTEGER, skip_reason TEXT,
        turn_status TEXT NOT NULL DEFAULT 'unknown'
            CHECK(turn_status IN ('unknown','completed','failed','timeout','cancelled')),
        created_at REAL NOT NULL, finished_at REAL,
        feedback TEXT CHECK(feedback IN ('helpful','unhelpful')), feedback_at REAL,
        CHECK(loaded_step IS NULL OR (selected_step IS NOT NULL AND skip_reason IS NULL)),
        CHECK(feedback IS NULL OR (loaded_step IS NOT NULL AND turn_status='completed')),
        FOREIGN KEY(skill_id,skill_version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX usage_by_workspace ON skill_usage(workspace,created_at DESC)",
)

SKILL_ALIASES = (
    "ALTER TABLE skills ADD COLUMN local_aliases TEXT NOT NULL DEFAULT '[]'",
)

SKILL_SCHEMA = (
    """CREATE TABLE skills (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, name TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('bundled','user','imported','learned')),
        owner TEXT NOT NULL CHECK(owner IN ('system','user','external','agent')),
        version INTEGER NOT NULL CHECK(version > 0),
        status TEXT NOT NULL CHECK(status IN ('ready','missing','invalid','conflict')),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        CHECK(enabled=0 OR status='ready'), UNIQUE(workspace, name),
        FOREIGN KEY(id, version) REFERENCES skill_versions(skill_id, version)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE TABLE skill_versions (
        skill_id INTEGER NOT NULL REFERENCES skills(id), version INTEGER NOT NULL,
        parent_version INTEGER, source TEXT NOT NULL, content_hash TEXT NOT NULL,
        description TEXT NOT NULL, aliases TEXT NOT NULL, categories TEXT NOT NULL,
        rule_map TEXT NOT NULL, author TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY(skill_id, version),
        FOREIGN KEY(skill_id, parent_version) REFERENCES skill_versions(skill_id, version)
    )""",
    """CREATE VIRTUAL TABLE skill_fts USING fts5(
        name, aliases, description, conditions, categories, body, tokenize='unicode61'
    )""",
    """CREATE TRIGGER skill_remove_index AFTER UPDATE OF enabled,version ON skills
       WHEN new.enabled=0 OR new.version!=old.version
       BEGIN DELETE FROM skill_fts WHERE rowid=old.id; END""",
)

SKILL_UPDATES = (
    # The upstream text can differ from the published version after a local edit.
    """CREATE TABLE skill_packages (
        source_id INTEGER PRIMARY KEY REFERENCES skill_sources,
        source TEXT NOT NULL, content_hash TEXT NOT NULL, manifest TEXT, archive_hash TEXT, package_hash TEXT
    )""",
    """INSERT INTO skill_packages(source_id,source,content_hash)
       SELECT s.id,v.source,v.content_hash FROM skill_sources s JOIN skill_versions v
         ON v.skill_id=s.skill_id AND v.version=s.version WHERE s.status='installed'""",
    # Full local snapshots already live in skill_versions. Bind each to the upstream
    # in effect at that version, even if a newer package is installed later.
    """CREATE VIEW skill_overrides AS
       SELECT v.skill_id,v.version,p.source_id,v.source,v.content_hash
       FROM skill_versions v JOIN skill_packages p ON p.source_id=(
           SELECT s.id FROM skill_sources s WHERE s.skill_id=v.skill_id
             AND s.version<=v.version AND s.status='installed'
           ORDER BY s.version DESC LIMIT 1)
       WHERE v.content_hash!=p.content_hash""",
    """CREATE TABLE skill_pending (
        source_id INTEGER PRIMARY KEY REFERENCES skill_packages,
        skill_id INTEGER NOT NULL UNIQUE, base_version INTEGER NOT NULL,
        candidate TEXT, candidate_hash TEXT, checker TEXT NOT NULL, policy TEXT NOT NULL,
        CHECK((candidate IS NULL)=(candidate_hash IS NULL)),
        FOREIGN KEY(skill_id,base_version) REFERENCES skill_versions(skill_id,version)
    )""",
    """CREATE TABLE skill_checks (
        package_hash TEXT NOT NULL, checker TEXT NOT NULL, policy TEXT NOT NULL,
        script_dependent INTEGER NOT NULL CHECK(script_dependent IN (0,1)),
        PRIMARY KEY(package_hash,checker,policy)
    )""",
    # Committed before a filesystem write, removed atomically with the new version.
    """CREATE TABLE skill_publications (
        workspace TEXT NOT NULL, name TEXT NOT NULL, token TEXT NOT NULL,
        skill_id INTEGER, version INTEGER, new_hash TEXT NOT NULL,
        installation INTEGER REFERENCES skill_sources,
        PRIMARY KEY(workspace,name),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
)

SKILL_CANDIDATES = (
    # Drafts have no registration, grant, file path or FTS entry. IDs aren't reused
    # after discard, so a stale UI cannot remove a subsequent draft.
    """CREATE TABLE skill_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
        name TEXT NOT NULL, source TEXT NOT NULL, content_hash TEXT NOT NULL,
        input_hash TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('description','file','turns')),
        evidence TEXT NOT NULL, method TEXT NOT NULL CHECK(method IN ('local','model')),
        created_at REAL NOT NULL, UNIQUE(workspace,input_hash), UNIQUE(workspace,name)
    )""",
)

# An edit can refer to an immutable published version or an unpublished draft.
# Revisions get new IDs so an old confirmation can never approve new wording.
SKILL_PATCHES = (
    """CREATE TABLE skill_patches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
        ref TEXT NOT NULL, skill_id INTEGER, base_version INTEGER, draft_id INTEGER,
        binding TEXT NOT NULL, instruction TEXT NOT NULL, method TEXT NOT NULL,
        edit TEXT NOT NULL, reason TEXT NOT NULL, verification TEXT NOT NULL,
        candidate_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','approved','rejected','superseded')),
        previous_id INTEGER REFERENCES skill_patches(id),
        created_at REAL NOT NULL, reviewed_at REAL,
        CHECK((skill_id IS NOT NULL AND base_version IS NOT NULL AND draft_id IS NULL)
           OR (skill_id IS NULL AND base_version IS NULL AND draft_id IS NOT NULL)),
        FOREIGN KEY(skill_id,base_version) REFERENCES skill_versions(skill_id,version),
        FOREIGN KEY(draft_id) REFERENCES skill_candidates(id) ON DELETE CASCADE
    )""",
    """CREATE UNIQUE INDEX skill_active_patch ON skill_patches(workspace, fingerprint)
       WHERE status IN ('pending','approved')""",
)

SKILL_RELEASES = (
    # Keep the original draft and reviewed patch immutable and addressable.
    # A retry, even after rollback, cannot consume the same approval twice.
    """CREATE TABLE skill_releases (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, request TEXT NOT NULL,
        draft_id INTEGER UNIQUE REFERENCES skill_candidates(id),
        patch_id INTEGER UNIQUE REFERENCES skill_patches(id),
        skill_id INTEGER NOT NULL, version INTEGER NOT NULL, content_hash TEXT NOT NULL,
        confirmation TEXT NOT NULL, reviewer TEXT NOT NULL, published_at REAL NOT NULL,
        CHECK(draft_id IS NOT NULL OR patch_id IS NOT NULL),
        UNIQUE(workspace,request), UNIQUE(skill_id,version),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
)

SKILL_OBSERVATIONS = (
    # Failed and cancelled turns have a terminal event but no chat history.
    """CREATE INDEX skill_terminal_events ON run_events(session_id,id DESC)
       WHERE kind IN ('turn.completed','turn.failed','turn.cancelled')""",
    """CREATE TABLE skill_observed_turns (
        event_id INTEGER PRIMARY KEY REFERENCES run_events(id),
        turn_id TEXT NOT NULL UNIQUE, workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        task_id TEXT NOT NULL, anchor_turn_id TEXT NOT NULL REFERENCES skill_observed_turns(turn_id),
        skill_id INTEGER, skill_version INTEGER,
        CHECK((skill_id IS NULL)=(skill_version IS NULL)),
        FOREIGN KEY(skill_id,skill_version) REFERENCES skill_versions(skill_id,version)
    )""",
    """CREATE INDEX skill_tasks_by_workspace ON skill_observed_turns(workspace,session_id,task_id)""",
    """CREATE TABLE skill_observations (
        id INTEGER PRIMARY KEY, evidence_key TEXT NOT NULL UNIQUE,
        turn_id TEXT NOT NULL REFERENCES skill_observed_turns(turn_id),
        target_turn_id TEXT NOT NULL REFERENCES skill_observed_turns(turn_id),
        event_id INTEGER NOT NULL REFERENCES run_events(id),
        source TEXT NOT NULL CHECK(source IN ('correction','verification','tool','turn')),
        outcome TEXT NOT NULL,
        analysis TEXT NOT NULL DEFAULT 'local' CHECK(analysis IN ('local','requested','located','unclear','failed')),
        quote_start INTEGER, quote_end INTEGER,
        CHECK(source='correction' OR analysis='local'),
        CHECK((analysis='located' AND quote_start IS NOT NULL AND quote_end IS NOT NULL
               AND quote_start>=0 AND quote_end>quote_start)
           OR (analysis!='located' AND quote_start IS NULL AND quote_end IS NULL))
    )""",
    "CREATE INDEX skill_observations_by_turn ON skill_observations(turn_id)",
    "CREATE INDEX skill_observations_by_target ON skill_observations(target_turn_id)",
)

SKILL_CLASSIFICATIONS = (
    # A classification points at either S31 evidence or an explicit user
    # statement in an observed turn. Neither can be published as an S21 draft.
    """CREATE TABLE skill_classifications (
        observation_id INTEGER UNIQUE REFERENCES skill_observations(id),
        statement_turn_id TEXT UNIQUE REFERENCES skill_observed_turns(turn_id),
        statement_key TEXT UNIQUE,
        category TEXT NOT NULL CHECK(category IN ('memory','skill','development','observe')),
        reason TEXT NOT NULL, procedure_hash TEXT,
        CHECK((observation_id IS NULL) != (statement_turn_id IS NULL)),
        CHECK((statement_turn_id IS NULL) = (statement_key IS NULL)),
        CHECK((category='skill') = (procedure_hash IS NOT NULL))
    )""",
    "CREATE INDEX skill_procedures ON skill_classifications(procedure_hash) WHERE category='skill'",
)

# Proposals are a live projection. Only the human's additional evidence needs
# durable storage. Never save another copy of the user's words.
SKILL_ADMISSION = (
    """CREATE TABLE skill_admission_marks (
        turn_id TEXT PRIMARY KEY REFERENCES skill_observed_turns(turn_id),
        procedure_hash TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('verified','priority'))
    )""",
)
