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

# Only the reviewed range is reusable. Deleting either end removes the link.
MEMORY_SPANS = (
    """CREATE TABLE memory_spans (
        version_id INTEGER NOT NULL REFERENCES memory_versions ON DELETE CASCADE,
        turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        start INTEGER NOT NULL CHECK(start>=0), stop INTEGER NOT NULL CHECK(stop>start),
        digest TEXT NOT NULL, stated_at REAL NOT NULL,
        parts TEXT CHECK(parts IS NULL OR json_valid(parts)),
        PRIMARY KEY(version_id,turn_id,start,stop)
    )""",
    "CREATE INDEX spans_by_turn ON memory_spans(turn_id)",
    "CREATE INDEX versions_by_occurrence ON memory_versions(occurred_at) WHERE occurred_at IS NOT NULL",
)

# Only local candidate references. Their reviewed versions are resolved via memory_sources.
MEMORY_LINK_PROPOSALS = (
    """CREATE TABLE memory_link_proposals (
        id TEXT PRIMARY KEY,
        src TEXT NOT NULL REFERENCES memory_candidates(id) ON DELETE CASCADE,
        dst TEXT NOT NULL REFERENCES memory_candidates(id) ON DELETE CASCADE,
        relation TEXT NOT NULL,
        UNIQUE(src,dst,relation), CHECK(src!=dst)
    )""",
    "CREATE INDEX link_proposals_target ON memory_link_proposals(dst)",
    """CREATE TRIGGER reject_candidate_links AFTER UPDATE OF status ON memory_candidates
        WHEN new.status='rejected' BEGIN
        DELETE FROM memory_link_proposals WHERE src=new.id OR dst=new.id;
        END""",
)

# A queue entry grants permission for this committed turn only. Never scan old
# transcripts for work when upgrading or enabling session memory.
SESSION_MEMORY = (
    """CREATE TABLE memory_inbox (
        turn_id TEXT PRIMARY KEY REFERENCES turns(turn_id) ON DELETE CASCADE,
        stated_at REAL NOT NULL, ready_at REAL NOT NULL DEFAULT 0, lease TEXT,
        attempts INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX inbox_ready ON memory_inbox(ready_at)",
    """CREATE TABLE memory_cards (
        version_id INTEGER PRIMARY KEY REFERENCES memory_versions ON DELETE CASCADE,
        session_id TEXT NOT NULL, title TEXT NOT NULL
    )""",
    """CREATE TABLE memory_entities (
        version_id INTEGER NOT NULL REFERENCES memory_cards ON DELETE CASCADE,
        kind TEXT NOT NULL, name TEXT NOT NULL,
        PRIMARY KEY(version_id,kind,name)
    )""",
    "CREATE INDEX memory_entity_lookup ON memory_entities(kind,name,version_id)",
    """CREATE TRIGGER forget_inbox AFTER INSERT ON memory_forgotten
        BEGIN
          DELETE FROM memory_inbox WHERE turn_id=new.turn_id;
          DELETE FROM memory_candidates WHERE status='pending' AND EXISTS (
            SELECT 1 FROM json_each(proposal,'$.episode.sources')
            WHERE json_extract(value,'$.turn')=new.turn_id);
        END""",
)

# An explicit use of an earlier reviewed source is stronger than a co-mention.
# Parents always predate the child. No propagation through mere entity labels.
CARD_INPUTS = (
    """CREATE TABLE memory_card_inputs(
        parent INTEGER NOT NULL REFERENCES memory_cards ON DELETE CASCADE,
        child INTEGER NOT NULL REFERENCES memory_cards ON DELETE CASCADE,
        PRIMARY KEY(parent,child), CHECK(parent<child)
    )""",
    "CREATE INDEX memory_card_outputs ON memory_card_inputs(child)",
    """CREATE TRIGGER correct_card_inputs AFTER UPDATE OF closed_by ON memory_versions
       WHEN new.closed_by='corrected' AND old.closed_by IS NOT 'corrected'
       BEGIN
        UPDATE memory_versions SET closed_by='corrected' WHERE closed_by IS NOT 'corrected' AND id IN (
          WITH RECURSIVE affected(id) AS (
            SELECT child FROM memory_card_inputs WHERE parent=new.id
            UNION SELECT i.child FROM memory_card_inputs i JOIN affected a ON i.parent=a.id
          ) SELECT id FROM affected);
        DELETE FROM memory_candidates WHERE status='pending' AND EXISTS (
           SELECT 1 FROM json_each(proposal,'$.episode.sources') WHERE json_extract(value,'$.prior')=new.id);
       END""",
)

COLLECTION = (
    """CREATE TABLE memory_collection (
        workspace TEXT NOT NULL, session_id TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('off','skip')),
        PRIMARY KEY(workspace,session_id)
    )""",
)

CARD_CHANGES = (
    """CREATE TABLE memory_changes(
        previous INTEGER PRIMARY KEY REFERENCES memory_cards(version_id) ON DELETE CASCADE,
        replacement INTEGER NOT NULL UNIQUE REFERENCES memory_cards(version_id) ON DELETE CASCADE,
        action TEXT NOT NULL CHECK(action IN ('correct','update')),
        CHECK(previous<replacement)
    )""",
)

BATCH_LIMITS = (
    "ALTER TABLE memory_inbox ADD COLUMN batch_limit INTEGER NOT NULL DEFAULT 24 CHECK(batch_limit BETWEEN 1 AND 24)",
)

CHANGE_INDEX = (
    """CREATE INDEX memory_seeking_project ON memory_candidates(json_extract(proposal,'$.seek'))
    WHERE status='pending' AND json_extract(proposal,'$.seek') IS NOT NULL""",
    "CREATE INDEX memory_entity_by_name ON memory_entities(name,kind,version_id)",
    "CREATE INDEX memory_active_signals ON memory_versions(signal,id) WHERE signal!=''",
)

# An earlier opt-in to review is not permission to publish automatically.
AUTOMATIC = (
    "ALTER TABLE memory_inbox ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0 CHECK(automatic IN (0,1))",
    """CREATE TABLE memory_auto_saves (
        version_id INTEGER PRIMARY KEY REFERENCES memory_cards ON DELETE CASCADE,
        batch TEXT NOT NULL
    )""",
    "CREATE INDEX memory_auto_batch ON memory_auto_saves(batch)",
)

INBOX_PAGING = (
    "ALTER TABLE memory_inbox ADD COLUMN position INTEGER NOT NULL DEFAULT 0 CHECK(position >= 0)",
)

EVENTS = (
    "ALTER TABLE memory_cards ADD COLUMN event_id TEXT",
    "ALTER TABLE memory_cards ADD COLUMN revision INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE memory_cards ADD COLUMN state TEXT NOT NULL DEFAULT 'unknown'",
    "ALTER TABLE memory_cards ADD COLUMN details TEXT NOT NULL DEFAULT '{}'",
    """CREATE TRIGGER event_revision AFTER INSERT ON memory_changes BEGIN
        UPDATE memory_cards SET (event_id,revision)=(
          SELECT coalesce(c.event_id,v.memory_id),c.revision+1 FROM memory_cards c
          JOIN memory_versions v ON v.id=c.version_id WHERE c.version_id=new.previous
        ) WHERE version_id=new.replacement;
    END""",
)


def _index_titles(db):
    from lepus_agent.shared.lexical import terms

    db.executemany(
        "UPDATE memory_fts SET aliases=aliases||' '||? WHERE rowid=?",
        (
            (" ".join(terms(title)), key)
            for key, title in db.execute("SELECT version_id,title FROM memory_cards")
        ),
    )


EMBEDDINGS = (
    """CREATE TABLE memory_embeddings (
       version_id INTEGER PRIMARY KEY REFERENCES memory_cards(version_id) ON DELETE CASCADE,
       model TEXT NOT NULL,digest TEXT NOT NULL,vectors BLOB NOT NULL)""",
    _index_titles,
)

RETENTION = (
    "ALTER TABLE memory_cards ADD COLUMN last_cited REAL",
    "ALTER TABLE memory_cards ADD COLUMN shelved_at REAL",
    "CREATE INDEX memory_cold ON memory_cards(shelved_at) WHERE shelved_at IS NOT NULL",
)

EVENT_RANGES = (
    "ALTER TABLE memory_cards ADD COLUMN ends_at REAL",
    "CREATE INDEX event_end ON memory_cards(ends_at) WHERE ends_at IS NOT NULL",
)

EVIDENCE_ROLES = (
    "ALTER TABLE memory_spans ADD COLUMN role TEXT NOT NULL DEFAULT 'context'",
)

BEHAVIOR = (
    """CREATE TABLE memory_behavior (
        version_id INTEGER PRIMARY KEY REFERENCES memory_cards(version_id) ON DELETE CASCADE,
        topic TEXT NOT NULL, cue TEXT NOT NULL,
        previous INTEGER REFERENCES memory_cards(version_id) ON DELETE SET NULL
    )""",
    "CREATE INDEX behavior_by_topic ON memory_behavior(topic,version_id)",
    "CREATE INDEX behavior_by_previous ON memory_behavior(previous)",
)

# Only new, authorized inbox entries may supply raw context. Never infer consent
# for older transcripts from their presence in the conversation store.
RAW_RECALL = (
    "ALTER TABLE memory_inbox ADD COLUMN raw_allowed INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE memory_raw (
        id INTEGER PRIMARY KEY, turn_id TEXT UNIQUE NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        workspace TEXT NOT NULL, stated_at REAL NOT NULL, digest TEXT NOT NULL,
        model TEXT, vectors BLOB
    )""",
    "CREATE INDEX raw_in_workspace ON memory_raw(workspace,stated_at)",
    """CREATE VIRTUAL TABLE memory_raw_fts USING fts5(terms, tokenize='unicode61')""",
    """CREATE TRIGGER raw_remove_index AFTER DELETE ON memory_raw
       BEGIN DELETE FROM memory_raw_fts WHERE rowid=old.id; END""",
    """CREATE TRIGGER raw_forget AFTER INSERT ON memory_forgotten
       BEGIN DELETE FROM memory_raw WHERE turn_id=new.turn_id; END""",
    """CREATE TRIGGER raw_replaced AFTER UPDATE OF messages, workspace, session_id ON turns
       BEGIN DELETE FROM memory_raw WHERE turn_id=old.turn_id; END""",
    """CREATE TRIGGER raw_superseded AFTER INSERT ON memory_sources
       BEGIN DELETE FROM memory_raw WHERE turn_id=new.turn_id; END""",
    """CREATE TRIGGER raw_under_review AFTER INSERT ON memory_candidates
       BEGIN DELETE FROM memory_raw WHERE turn_id=new.turn_id; END""",
)

# A behavior version identifies one immutable pair. No transcript or inferred
# preference is copied here. Removing either card retires its feedback target.
PREDICTION_FEEDBACK = (
    """CREATE TABLE memory_feedback (
        turn_id TEXT PRIMARY KEY REFERENCES turns(turn_id) ON DELETE CASCADE,
        version_id INTEGER NOT NULL REFERENCES memory_behavior(version_id) ON DELETE CASCADE,
        previous INTEGER NOT NULL REFERENCES memory_cards(version_id) ON DELETE CASCADE,
        dismissed INTEGER NOT NULL DEFAULT 0 CHECK(dismissed IN (0,1))
    )""",
    "CREATE INDEX feedback_by_version ON memory_feedback(version_id, dismissed)",
    "CREATE INDEX feedback_by_previous ON memory_feedback(previous)",
    """CREATE TRIGGER feedback_forget AFTER INSERT ON memory_forgotten
       BEGIN DELETE FROM memory_feedback WHERE turn_id=new.turn_id; END""",
    """CREATE TRIGGER feedback_replaced AFTER UPDATE OF messages,workspace,session_id ON turns
       BEGIN DELETE FROM memory_feedback WHERE turn_id=old.turn_id; END""",
)

# Approved records, provenance and memory_edges are independent of these
# retired lookup hashes and suggestions between unapproved candidates.
SESSION_EVIDENCE = (
    "DROP TRIGGER reject_candidate_links",
    "DROP TABLE memory_link_proposals",
    "DROP TABLE memory_claims",
    "DROP INDEX versions_by_domain",
    "ALTER TABLE memory_candidates RENAME COLUMN topics TO entity_names",
)


def _bind_existing_mentions(db):
    """Index only already cited text. Never discover new names during an upgrade."""
    import hashlib

    from .taxonomy import supported_entities

    rows = db.execute(
        """SELECT s.version_id,s.turn_id,s.start,s.stop,e.kind,e.name,
                  substr(json_extract(t.messages,'$[0].content'),s.start+1,s.stop-s.start),
                  s.digest,s.role
           FROM memory_spans s JOIN memory_entities e USING(version_id)
           JOIN memory_cards c USING(version_id)
           JOIN memory_versions v ON v.id=s.version_id JOIN memories m ON m.id=v.memory_id
           JOIN turns t ON t.turn_id=s.turn_id AND t.workspace=m.workspace
               AND t.session_id=c.session_id
           WHERE s.role!='hypothesis' AND json_extract(t.messages,'$[0].role')='user'
             AND NOT EXISTS(SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)"""
    )
    db.executemany(
        "INSERT INTO memory_mentions VALUES(?,?,?,?,?,?)",
        (
            row[:6]
            for row in rows
            if row[6]
            and hashlib.sha256(row[6].encode()).hexdigest() == row[7]
            and supported_entities(row[6], row[8], [row[4:6]])
        ),
    )


# Incidence only. Neither graph edges nor a second copy of the user's words.
ENTITY_MENTIONS = (
    """CREATE TABLE memory_mentions (
        version_id INTEGER NOT NULL, turn_id TEXT NOT NULL,
        start INTEGER NOT NULL, stop INTEGER NOT NULL,
        kind TEXT NOT NULL, name TEXT NOT NULL,
        PRIMARY KEY(version_id,turn_id,start,stop,kind,name),
        FOREIGN KEY(version_id,turn_id,start,stop)
            REFERENCES memory_spans(version_id,turn_id,start,stop) ON DELETE CASCADE,
        FOREIGN KEY(version_id,kind,name)
            REFERENCES memory_entities(version_id,kind,name) ON DELETE CASCADE
    ) WITHOUT ROWID""",
    _bind_existing_mentions,
)

INBOX_EXCLUSION = ("ALTER TABLE memory_inbox ADD COLUMN exclusion TEXT",)

# A grant is created *with* an eligible completed turn. A previous transcript,
# card, or unprocessed review job does not confer permission to summarize it.
SESSION_INDEX = (
    """CREATE TABLE memory_summary_inputs (
        id INTEGER PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
        turn_id TEXT NOT NULL UNIQUE REFERENCES turns(turn_id) ON DELETE CASCADE,
        workspace TEXT NOT NULL, session_id TEXT NOT NULL, stated_at REAL NOT NULL,
        searchable INTEGER NOT NULL CHECK(searchable IN (0,1))
    )""",
    "CREATE INDEX summary_inputs_by_session ON memory_summary_inputs(workspace,session_id,id)",
    """CREATE VIRTUAL TABLE memory_history_fts USING fts5(question,answer)""",
    # A fresh id on replacement lets readers and in-flight jobs pin a revision.
    """CREATE TABLE memory_digests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
        session_id TEXT NOT NULL, through_id INTEGER NOT NULL, stated_at REAL NOT NULL,
        title TEXT NOT NULL, summary TEXT NOT NULL, takeaway TEXT NOT NULL,
        UNIQUE(workspace,session_id)
    )""",
    "CREATE INDEX digests_by_project ON memory_digests(workspace,stated_at,id)",
    "CREATE INDEX digests_by_preference ON memory_digests(workspace,stated_at,id) WHERE takeaway<>''",
    """CREATE VIRTUAL TABLE memory_digests_fts USING fts5(title,summary)""",
    """CREATE TRIGGER remove_digest_search AFTER DELETE ON memory_digests BEGIN
        DELETE FROM memory_digests_fts WHERE rowid=old.id;
    END""",
    """CREATE TRIGGER revoke_summary_input AFTER DELETE ON memory_summary_inputs BEGIN
        DELETE FROM memory_history_fts WHERE rowid=old.id;
        DELETE FROM memory_inbox WHERE turn_id=old.turn_id;
        DELETE FROM memory_digests WHERE workspace=old.workspace
          AND session_id=old.session_id AND through_id>=old.id;
    END""",
    """CREATE TRIGGER forget_summary_input AFTER INSERT ON memory_forgotten BEGIN
        DELETE FROM memory_summary_inputs WHERE turn_id=new.turn_id;
    END""",
    """CREATE TRIGGER change_summary_input BEFORE UPDATE OF
       id,turn_id,messages,workspace,session_id ON turns BEGIN
        DELETE FROM memory_summary_inputs WHERE id=old.id;
    END""",
)
