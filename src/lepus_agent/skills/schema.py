"""Skill tables installed by the shared state.db migration sequence."""

SKILL_REVOCATIONS = (
    "ALTER TABLE skills ADD COLUMN revocations INTEGER NOT NULL DEFAULT 0",
    # Publishing a new version also clears enabled. That transition alone
    # must not revoke the immutable instructions pinned by an existing turn.
    """CREATE TRIGGER revoke_skill AFTER UPDATE OF enabled,archived,status ON skills
       WHEN old.version=new.version AND (
          (old.enabled=1 AND new.enabled=0) OR (old.archived=0 AND new.archived=1)
          OR (old.status='ready' AND new.status!='ready'))
       BEGIN UPDATE skills SET revocations=revocations+1 WHERE id=new.id; END""",
)

SKILL_AUDIT = (
    """CREATE TABLE skill_maintenance_runs (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, created_at REAL NOT NULL,
        trigger TEXT NOT NULL CHECK(trigger IN ('manual','idle')),
        operation TEXT NOT NULL CHECK(operation IN
            ('check','merge-preview','pin','unpin','archive','restore','importance')),
        result TEXT NOT NULL CHECK(result IN ('ok','issues','unchanged','failed')),
        undo TEXT, next_id INTEGER, model_calls INTEGER NOT NULL DEFAULT 0 CHECK(model_calls=0),
        CHECK(trigger='manual' OR operation='check')
    )""",
    "CREATE INDEX maintenance_by_workspace ON skill_maintenance_runs(workspace,id)",
    """CREATE TABLE skill_maintenance_items (
        run_id INTEGER NOT NULL REFERENCES skill_maintenance_runs,
        skill_id INTEGER NOT NULL, version INTEGER NOT NULL, evidence TEXT NOT NULL,
        enable_event INTEGER NOT NULL, PRIMARY KEY(run_id,skill_id),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX skill_last_enable ON skill_enable_events(skill_id,id)",
    "CREATE INDEX maintenance_by_skill ON skill_maintenance_items(skill_id,run_id)",
)

SKILL_LIBRARY = (
    "ALTER TABLE skills ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1))",
    "ALTER TABLE skills ADD COLUMN importance REAL CHECK(importance BETWEEN 0 AND 1)",
    """ALTER TABLE skills ADD COLUMN archived INTEGER NOT NULL DEFAULT 0
       CHECK(archived=0 OR (archived=1 AND enabled=0 AND pinned=0))""",
    """CREATE TABLE skill_signatures (
        skill_id INTEGER PRIMARY KEY, version INTEGER NOT NULL, body TEXT NOT NULL, steps TEXT,
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX skill_by_body ON skill_signatures(body)",
    "CREATE INDEX skill_by_steps ON skill_signatures(steps) WHERE steps IS NOT NULL",
    """CREATE TRIGGER invalidate_skill_signature AFTER UPDATE OF version,status,archived ON skills
       WHEN old.version!=new.version OR new.status!='ready' OR new.archived=1
       BEGIN DELETE FROM skill_signatures WHERE skill_id=new.id; END""",
    "CREATE INDEX usage_by_skill ON skill_usage(workspace,skill_id,created_at) WHERE loaded_step IS NOT NULL",
)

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

# Review decisions contain digests only. Turn provenance already exists on
# explicit drafts, including those published before this migration.
SKILL_REVIEWS = (
    """CREATE TABLE skill_reviews (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, suggestion TEXT NOT NULL,
        snapshot TEXT NOT NULL, tasks TEXT NOT NULL,
        decision TEXT NOT NULL CHECK(decision IN ('accept','reject')),
        reviewed_at REAL NOT NULL
    )""",
    "CREATE INDEX skill_reviews_by_target ON skill_reviews(workspace,suggestion,id)",
    # A cited version can be corrected or erased independently of the
    # original conversation. NULL is a durable barrier after deletion.
    """CREATE TABLE skill_memory_inputs (
        turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        version_id INTEGER REFERENCES memory_versions(id) ON DELETE SET NULL,
        UNIQUE(turn_id, version_id)
    )""",
    "CREATE INDEX skill_inputs_by_version ON skill_memory_inputs(version_id)",
    # A selected answer can itself have been produced by a learned skill.
    # Follow only actual loads. UNION bounds cycles and shared ancestry.
    """CREATE VIEW skill_draft_turns AS
       WITH RECURSIVE direct(draft_id,turn_id) AS (
           SELECT c.id,json_extract(e.value,'$.turn_id')
           FROM skill_candidates c, json_each(CASE WHEN c.kind='turns'
               AND json_valid(c.evidence) THEN c.evidence ELSE '[]' END) e
           WHERE e.type='object'
       ), sources(draft_id,turn_id) AS (
           SELECT * FROM direct
           UNION
           SELECT s.draft_id,d.turn_id FROM sources s JOIN skill_usage u USING(turn_id)
           JOIN skill_releases r ON r.skill_id=u.skill_id AND r.version<=u.skill_version
           JOIN direct d ON d.draft_id=r.draft_id WHERE u.loaded_step IS NOT NULL
       ) SELECT * FROM sources""",
    """CREATE TABLE skill_withdrawals (
        draft_id INTEGER NOT NULL REFERENCES skill_candidates(id) ON DELETE CASCADE,
        reason TEXT NOT NULL CHECK(reason IN ('corrected','forgotten')),
        file_pending INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(draft_id,reason)
    )""",
    # A draft always starts a new project skill at v1. Every subsequent
    # version, including edits and rollbacks, belongs to that same lineage.
    """CREATE VIEW skill_withdrawn_versions AS
       SELECT r.skill_id,v.version,w.reason FROM skill_withdrawals w
       JOIN skill_releases r ON r.draft_id=w.draft_id
       JOIN skill_versions v ON v.skill_id=r.skill_id AND v.version>=r.version""",
    """CREATE VIEW skill_invalid_turns AS
       SELECT turn_id,'forgotten' AS reason FROM memory_forgotten
       UNION ALL
       SELECT s.turn_id,'corrected' FROM memory_sources s
       JOIN memory_versions v ON v.id=s.version_id WHERE v.closed_by='corrected'
       UNION ALL
       SELECT i.turn_id,coalesce(v.closed_by,'forgotten') FROM skill_memory_inputs i
       LEFT JOIN memory_versions v ON v.id=i.version_id
       WHERE i.version_id IS NULL OR v.closed_by='corrected'
       UNION ALL
       SELECT u.turn_id,v.reason FROM skill_usage u JOIN skill_withdrawn_versions v
         ON v.skill_id=u.skill_id AND v.version=u.skill_version
       WHERE u.loaded_step IS NOT NULL""",
    """CREATE TRIGGER skill_withdraw AFTER INSERT ON skill_withdrawals
       BEGIN
         UPDATE skills SET enabled=0,status='invalid'
           WHERE id IN (SELECT skill_id FROM skill_releases WHERE draft_id=new.draft_id);
         UPDATE skill_patches SET status='superseded'
           WHERE status IN ('pending','approved') AND NOT EXISTS
             (SELECT 1 FROM skill_releases WHERE patch_id=skill_patches.id)
           AND (draft_id=new.draft_id OR skill_id IN
               (SELECT skill_id FROM skill_releases WHERE draft_id=new.draft_id));
       END""",
    """CREATE TRIGGER skill_erase AFTER INSERT ON skill_withdrawals
       WHEN new.reason='forgotten'
       BEGIN
         UPDATE skill_candidates SET source='',evidence='[]',name='[forgotten-'||id||']'
           WHERE id=new.draft_id;
         UPDATE skill_patches SET binding='{}',instruction='',edit='{}',reason='',verification=''
           WHERE draft_id=new.draft_id OR skill_id IN
             (SELECT skill_id FROM skill_releases WHERE draft_id=new.draft_id);
         UPDATE skill_versions SET source='',description='',aliases='[]',categories='[]',rule_map='[]'
           WHERE skill_id IN (SELECT skill_id FROM skill_releases WHERE draft_id=new.draft_id);
         UPDATE skills SET local_aliases='[]'
           WHERE id IN (SELECT skill_id FROM skill_releases WHERE draft_id=new.draft_id);
         UPDATE skill_withdrawals SET file_pending=1 WHERE draft_id=new.draft_id
           AND reason='forgotten' AND EXISTS (SELECT 1 FROM skill_releases WHERE draft_id=new.draft_id);
       END""",
    """CREATE TRIGGER skill_correct_source AFTER UPDATE OF closed_by ON memory_versions
       WHEN new.closed_by='corrected'
       BEGIN
         INSERT OR IGNORE INTO skill_withdrawals(draft_id,reason)
           SELECT d.draft_id,'corrected' FROM skill_draft_turns d
           WHERE d.turn_id IN (SELECT turn_id FROM memory_sources WHERE version_id=new.id
                             UNION ALL SELECT turn_id FROM skill_memory_inputs WHERE version_id=new.id);
       END""",
    """CREATE TRIGGER skill_forget_source AFTER INSERT ON memory_forgotten
       BEGIN
         INSERT OR IGNORE INTO skill_withdrawals(draft_id,reason)
           SELECT draft_id,'forgotten' FROM skill_draft_turns WHERE turn_id=new.turn_id;
       END""",
    """CREATE TRIGGER skill_forget_input AFTER UPDATE OF version_id ON skill_memory_inputs
       WHEN new.version_id IS NULL
       BEGIN
         INSERT OR IGNORE INTO skill_withdrawals(draft_id,reason)
           SELECT draft_id,'forgotten' FROM skill_draft_turns WHERE turn_id=new.turn_id;
       END""",
    """INSERT OR IGNORE INTO skill_withdrawals(draft_id,reason)
       SELECT DISTINCT draft_id,reason FROM skill_draft_turns JOIN skill_invalid_turns USING(turn_id)""",
)

# S41 candidates cannot be submitted to the manual draft/patch release API.
# Rebuild their bytes from live, accepted reviews so withdrawing a memory
# never leaves a second copy of its text in the generation history.
SKILL_GENERATIONS = (
    """CREATE TABLE skill_generations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
        snapshots TEXT NOT NULL, base_hash TEXT NOT NULL, candidate_hash TEXT NOT NULL,
        created_at REAL NOT NULL, UNIQUE(workspace,snapshots)
    )""",
)

# Only comparisons and cost counters survive a trial. No inputs, model answers,
# tool payloads, paths, credentials or real session IDs belong in the report.
SKILL_EVALUATIONS = (
    """CREATE TABLE skill_evaluations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation_id INTEGER NOT NULL REFERENCES skill_generations(id),
        binding TEXT NOT NULL, suite_version INTEGER NOT NULL, suite_hash TEXT NOT NULL,
        settings TEXT NOT NULL, results TEXT NOT NULL, digest TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    "CREATE INDEX evaluations_by_candidate ON skill_evaluations(generation_id,id)",
)

# A verdict is evidence for a future publication check, never a write grant.
SKILL_DECISIONS = (
    """CREATE TABLE skill_release_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation_id INTEGER NOT NULL REFERENCES skill_generations(id),
        fingerprint TEXT NOT NULL, verdict TEXT NOT NULL
            CHECK(verdict IN ('eligible','review','blocked')),
        reports TEXT NOT NULL, reasons TEXT NOT NULL,
        policy TEXT NOT NULL, created_at REAL NOT NULL,
        UNIQUE(generation_id,fingerprint)
    )""",
)

# Rollout history is independent of S23 approvals. A rollback creates a new
# version but never resets the clock or reopens an old decision.
SKILL_ROLLOUTS = (
    """CREATE TABLE skill_maintenance (
        id INTEGER PRIMARY KEY, skill_id INTEGER NOT NULL, version INTEGER NOT NULL,
        owner TEXT NOT NULL CHECK(owner IN ('user','agent')), changed_at REAL NOT NULL,
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    """CREATE TABLE skill_rollouts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, skill_id INTEGER NOT NULL,
        decision_id INTEGER NOT NULL UNIQUE REFERENCES skill_release_decisions(id),
        base_version INTEGER NOT NULL, version INTEGER NOT NULL CHECK(version=base_version+1),
        base_hash TEXT NOT NULL, content_hash TEXT NOT NULL, edits INTEGER NOT NULL,
        published_at REAL NOT NULL, UNIQUE(skill_id,version),
        FOREIGN KEY(skill_id,base_version) REFERENCES skill_versions(skill_id,version),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    """CREATE TABLE skill_rollout_actions (
        id INTEGER PRIMARY KEY, rollout_id INTEGER NOT NULL REFERENCES skill_rollouts(id),
        action TEXT NOT NULL CHECK(action IN ('pause','restore')),
        actor TEXT NOT NULL CHECK(actor IN ('agent','user')), reason TEXT NOT NULL,
        version INTEGER NOT NULL, created_at REAL NOT NULL
    )""",
    "CREATE INDEX rollout_actions_by_release ON skill_rollout_actions(rollout_id,id)",
    "CREATE INDEX usage_by_skill_version ON skill_usage(skill_id,skill_version,workspace)",
    # Store only provenance. Inherit from the exact source of an edit/restore,
    # so a later withdrawal cannot affect an unrelated restored version.
    """CREATE TABLE skill_rollout_inputs (
        skill_id INTEGER NOT NULL, version INTEGER NOT NULL, turn_id TEXT NOT NULL,
        PRIMARY KEY(skill_id,version,turn_id),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    "CREATE INDEX rollout_inputs_by_turn ON skill_rollout_inputs(turn_id)",
    """CREATE TABLE skill_rollout_withdrawals (
        skill_id INTEGER NOT NULL, version INTEGER NOT NULL,
        reason TEXT NOT NULL CHECK(reason IN ('corrected','forgotten')),
        file_pending INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(skill_id,version,reason),
        FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version)
    )""",
    # Follow both S23 and S44 sources when a later draft uses a selected turn.
    "DROP VIEW skill_draft_turns",
    """CREATE VIEW skill_draft_turns AS
       WITH RECURSIVE direct(draft_id,turn_id) AS (
           SELECT c.id,json_extract(e.value,'$.turn_id')
           FROM skill_candidates c, json_each(CASE WHEN c.kind='turns'
               AND json_valid(c.evidence) THEN c.evidence ELSE '[]' END) e
           WHERE e.type='object'
       ), sources(draft_id,turn_id) AS (
           SELECT * FROM direct
           UNION
           SELECT s.draft_id,d.turn_id FROM sources s JOIN skill_usage u USING(turn_id)
           JOIN skill_releases r ON r.skill_id=u.skill_id AND r.version<=u.skill_version
           JOIN direct d ON d.draft_id=r.draft_id WHERE u.loaded_step IS NOT NULL
           UNION
           SELECT s.draft_id,i.turn_id FROM sources s JOIN skill_usage u USING(turn_id)
           JOIN skill_rollout_inputs i ON i.skill_id=u.skill_id AND i.version=u.skill_version
           WHERE u.loaded_step IS NOT NULL
       ) SELECT * FROM sources""",
    "DROP VIEW skill_withdrawn_versions",
    """CREATE VIEW skill_withdrawn_versions AS
       SELECT r.skill_id,v.version,w.reason FROM skill_withdrawals w
       JOIN skill_releases r ON r.draft_id=w.draft_id
       JOIN skill_versions v ON v.skill_id=r.skill_id AND v.version>=r.version
       UNION ALL SELECT skill_id,version,reason FROM skill_rollout_withdrawals""",
    """CREATE TRIGGER rollout_withdraw AFTER INSERT ON skill_rollout_withdrawals
       BEGIN
         UPDATE skills SET enabled=0,status='invalid'
           WHERE id=new.skill_id AND version=new.version;
         UPDATE skill_patches SET status='superseded'
           WHERE skill_id=new.skill_id AND base_version=new.version AND status IN ('pending','approved')
             AND NOT EXISTS (SELECT 1 FROM skill_releases WHERE patch_id=skill_patches.id);
       END""",
    """CREATE TRIGGER rollout_erase AFTER INSERT ON skill_rollout_withdrawals
       WHEN new.reason='forgotten'
       BEGIN
         UPDATE skill_versions SET source='',description='',aliases='[]',categories='[]',rule_map='[]'
           WHERE skill_id=new.skill_id AND version=new.version;
         UPDATE skill_patches SET binding='{}',instruction='',edit='{}',reason='',verification=''
           WHERE skill_id=new.skill_id AND base_version=new.version;
         UPDATE skills SET local_aliases='[]' WHERE id=new.skill_id AND version=new.version;
         UPDATE skill_rollout_withdrawals SET file_pending=1
           WHERE skill_id=new.skill_id AND version=new.version AND reason='forgotten'
           AND EXISTS (SELECT 1 FROM skills WHERE id=new.skill_id AND version=new.version);
       END""",
    """CREATE TRIGGER rollout_correct_source AFTER UPDATE OF closed_by ON memory_versions
       WHEN new.closed_by='corrected'
       BEGIN
         INSERT OR IGNORE INTO skill_rollout_withdrawals(skill_id,version,reason)
           SELECT skill_id,version,'corrected' FROM skill_rollout_inputs
           WHERE turn_id IN (SELECT turn_id FROM memory_sources WHERE version_id=new.id
                             UNION ALL SELECT turn_id FROM skill_memory_inputs WHERE version_id=new.id);
       END""",
    """CREATE TRIGGER rollout_forget_source AFTER INSERT ON memory_forgotten
       BEGIN
         INSERT OR IGNORE INTO skill_rollout_withdrawals(skill_id,version,reason)
           SELECT skill_id,version,'forgotten' FROM skill_rollout_inputs WHERE turn_id=new.turn_id;
       END""",
    """CREATE TRIGGER rollout_forget_input AFTER UPDATE OF version_id ON skill_memory_inputs
       WHEN new.version_id IS NULL
       BEGIN
         INSERT OR IGNORE INTO skill_rollout_withdrawals(skill_id,version,reason)
           SELECT skill_id,version,'forgotten' FROM skill_rollout_inputs WHERE turn_id=new.turn_id;
       END""",
)
