"""Cross-domain migrations, installed in historical order.

Changes to a memory version and all derived withdrawals must succeed or
roll back together, including writes made outside an agent conversation.
"""

MEMORY_INPUTS = (
    # A cited version can be corrected or erased independently of the
    # original conversation. NULL is a durable barrier after deletion.
    """CREATE TABLE skill_memory_inputs (
        turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        version_id INTEGER REFERENCES memory_versions(id) ON DELETE SET NULL,
        UNIQUE(turn_id, version_id)
    )""",
    "CREATE INDEX skill_inputs_by_version ON skill_memory_inputs(version_id)",
)

WORKFLOW_INVALIDATION = (
    """CREATE TRIGGER workflow_forget_source AFTER INSERT ON memory_forgotten
       BEGIN
         DELETE FROM workflow_samples WHERE task=(
           SELECT number FROM task_checkpoints WHERE turn_id=new.turn_id);
       END""",
    """DELETE FROM workflow_samples WHERE task IN (
         SELECT number FROM task_checkpoints JOIN memory_forgotten USING(turn_id))""",
)

INVALID_TURNS = (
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
)

DRAFT_INVALIDATION = (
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

ROLLOUT_INVALIDATION = (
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


# A hand-written note or a newly generated paragraph must not revive a skill
# built from a withdrawn source. Exact quotations retain the revision they used.
SUMMARY_INPUTS = (
    """CREATE TABLE learning_summary_quotes (
        turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
        digest_id INTEGER REFERENCES memory_digests(id) ON DELETE SET NULL,
        UNIQUE(turn_id,digest_id)
    )""",
    "CREATE INDEX quotes_by_digest ON learning_summary_quotes(digest_id)",
    """CREATE TRIGGER invalidate_summary_quote AFTER UPDATE OF digest_id ON learning_summary_quotes
       WHEN new.digest_id IS NULL BEGIN
          INSERT INTO skill_memory_inputs(turn_id,version_id)
             SELECT new.turn_id,NULL WHERE NOT EXISTS (
             SELECT 1 FROM skill_memory_inputs WHERE turn_id=new.turn_id AND version_id IS NULL);
       END""",
    """CREATE TRIGGER withdraw_summary_input AFTER DELETE ON memory_summary_inputs
       WHEN EXISTS(SELECT 1 FROM turns WHERE turn_id=old.turn_id) BEGIN
          INSERT INTO skill_memory_inputs(turn_id,version_id)
             SELECT old.turn_id,NULL WHERE NOT EXISTS (
             SELECT 1 FROM skill_memory_inputs WHERE turn_id=old.turn_id AND version_id IS NULL);
       END""",
    """CREATE TRIGGER withdraw_invalid_learning AFTER INSERT ON skill_memory_inputs
       WHEN new.version_id IS NULL BEGIN
          INSERT OR IGNORE INTO skill_withdrawals(draft_id,reason)
            SELECT draft_id,'forgotten' FROM skill_draft_turns WHERE turn_id=new.turn_id;
          INSERT OR IGNORE INTO skill_rollout_withdrawals(skill_id,version,reason)
            SELECT skill_id,version,'forgotten' FROM skill_rollout_inputs WHERE turn_id=new.turn_id;
          DELETE FROM workflow_samples WHERE task=(
              SELECT number FROM task_checkpoints WHERE turn_id=new.turn_id);
       END""",
)


# Retries form one piece of evidence. A task rating never rates a loaded skill
# or alters its approval, source text, or a separately stored memory.
TASK_FEEDBACK = (
    """CREATE VIEW learning_rejected_tasks AS
       SELECT o.workspace,o.session_id,o.task_id FROM task_checkpoints t
       JOIN skill_observed_turns o USING(turn_id,workspace)
       WHERE t.feedback='unhelpful' AND NOT EXISTS (
         SELECT 1 FROM skill_invalid_turns i WHERE i.turn_id IN (o.turn_id,o.anchor_turn_id))""",
)

# Reversible holds are distinct from deletion and user-controlled enablement.
# Materialize the immutable draft provenance once at publication. Normal skill
# selection must not walk every draft or reparse its JSON on each model step.
FEEDBACK_HOLDS = (
    # A rating is reversible until explicitly cleared. Permanent withdrawal
    # has independent checks and must never revive a sibling demonstration.
    "DROP VIEW learning_rejected_tasks",
    """CREATE VIEW learning_rejected_tasks AS
       SELECT t.number,o.workspace,o.session_id,o.task_id FROM task_checkpoints t
       JOIN skill_observed_turns o USING(turn_id,workspace)
       WHERE t.feedback='unhelpful'""",
    """CREATE TABLE learning_release_inputs (
         release_id INTEGER NOT NULL REFERENCES skill_releases(id) ON DELETE CASCADE,
         turn_id TEXT NOT NULL, PRIMARY KEY(release_id,turn_id)
       ) WITHOUT ROWID""",
    "CREATE INDEX learning_inputs_by_turn ON learning_release_inputs(turn_id)",
    """INSERT INTO learning_release_inputs
       SELECT r.id,d.turn_id FROM skill_releases r JOIN skill_draft_turns d USING(draft_id)
       WHERE d.turn_id IS NOT NULL""",
    """CREATE TRIGGER learning_release_sources AFTER INSERT ON skill_releases
       WHEN new.draft_id IS NOT NULL
       BEGIN
         INSERT INTO learning_release_inputs
         SELECT new.id,turn_id FROM skill_draft_turns
         WHERE draft_id=new.draft_id AND turn_id IS NOT NULL;
       END""",
    """CREATE VIEW learning_skill_sources AS
       SELECT r.skill_id,v.version,i.turn_id FROM learning_release_inputs i
       JOIN skill_releases r ON r.id=i.release_id
       JOIN skill_versions v ON v.skill_id=r.skill_id AND v.version>=r.version
       UNION ALL SELECT skill_id,version,turn_id FROM skill_rollout_inputs""",
    # Also cover explicitly selected turns whose author opted out of automatic
    # observation. Only observed retries of that same task share its rating.
    """CREATE VIEW learning_rejected_turns AS
       SELECT workspace,number,turn_id FROM task_checkpoints WHERE feedback='unhelpful'
       UNION ALL SELECT r.workspace,r.number,o.turn_id FROM learning_rejected_tasks r
       JOIN skill_observed_turns o USING(workspace,session_id,task_id)""",
    """CREATE VIEW learning_held_versions AS
       SELECT skill_id,version FROM learning_skill_sources
       WHERE turn_id IN (SELECT turn_id FROM learning_rejected_turns)""",
    """CREATE VIEW learning_held_turns AS
       SELECT turn_id FROM learning_rejected_turns
       UNION ALL SELECT turn_id FROM skill_usage WHERE loaded_step IS NOT NULL
         AND (skill_id,skill_version) IN (SELECT skill_id,version FROM learning_held_versions)""",
)
