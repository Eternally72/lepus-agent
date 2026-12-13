"""Bounded, local summaries of the completed prefix omitted from session replay."""

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field

from .history import SessionHistory

_SENSITIVE = re.compile(
    r"(?i)(?:api[_ -]?key|password|secret|token|密钥|密码|口令|令牌)\s*[:=：是]|"
    r"-----BEGIN .*PRIVATE KEY|Bearer\s+\S+|sk-[a-zA-Z0-9_-]{12,}"
)
_DECISION = re.compile(
    r"决定|确定|采用|改用|选择|约定|确认|decided|agreed|chosen", re.IGNORECASE
)
_TODO = re.compile(
    r"待办|下一步|接下来|尚未|还需|TODO|pending|next step", re.IGNORECASE
)


def sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


def _excerpt(text: str, limit: int = 100) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class SessionDigest:
    first_id: int = 0
    through_id: int = 0
    turn_count: int = 0
    goal: str = ""
    decisions: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    recent: list[str] = field(default_factory=list)

    def add(self, row_id: int, prompt: str, answer: str) -> None:
        self.first_id = self.first_id or row_id
        self.through_id = row_id
        self.turn_count += 1
        if sensitive(prompt) or sensitive(answer):
            return
        if not self.goal:
            self.goal = _excerpt(prompt)
        for sentence in re.split(r"[\n。！？]", prompt):
            sentence = _excerpt(sentence, 70)
            if not sentence:
                continue
            for pattern, entries in [
                (_DECISION, self.decisions),
                (_TODO, self.pending),
            ]:
                if pattern.search(sentence) and sentence not in entries:
                    entries.append(sentence)
                    del entries[:-3]
        self.recent.append(f"用户 {_excerpt(prompt, 60)} / 助手 {_excerpt(answer, 70)}")
        del self.recent[:-2]

    def render(self) -> str:
        if not self.goal:
            return ""
        parts = [
            f"## 早期会话摘要（{self.turn_count} 轮，仅历史参考）",
            f"初始目标 · {self.goal}",
        ]
        if self.decisions:
            parts.append("用户曾提及的决策 · " + " / ".join(self.decisions))
        if self.pending:
            parts.append("当时待办（状态须核实） · " + " / ".join(self.pending))
        parts.extend(reversed(self.recent))
        return "\n".join(parts)


def load_digest(
    db: sqlite3.Connection, workspace: str, session_id: str
) -> SessionDigest:
    row = db.execute(
        "SELECT digest FROM session_summaries WHERE workspace=? AND session_id=?",
        (workspace, session_id),
    ).fetchone()
    return SessionDigest(**json.loads(row[0])) if row else SessionDigest()


def summarize_prefix(session: SessionHistory, replayed: int) -> str:
    """Never combine an old summary with raw turns already covered by it."""
    if session.workspace is None:
        return ""
    db = session.db
    key = (str(session.workspace), session.session_id)
    # Count legacy rows for the same replay boundary, but don't derive a
    # project summary from rows with no recorded workspace.
    cutoff = db.execute(
        """SELECT id FROM turns WHERE (workspace=? OR workspace IS NULL)
        AND session_id=? ORDER BY id DESC LIMIT 1 OFFSET ?""",
        (*key, replayed),
    ).fetchone()
    if not cutoff:
        return ""
    end = cutoff[0]
    with db:
        db.execute("BEGIN IMMEDIATE")
        digest = load_digest(db, *key)
        if end == digest.through_id:
            return digest.render()
        if end < digest.through_id:
            digest = SessionDigest()
        rows = db.execute(
            """SELECT t.id, json_extract(messages,'$[0].content'),
                json_extract(messages,'$[#-1].content') FROM turns t
            WHERE workspace=? AND session_id=? AND id>? AND id<=?
            AND json_extract(messages,'$[0].role')='user'
            AND json_extract(messages,'$[#-1].role')='assistant'
            AND NOT EXISTS (SELECT 1 FROM memory_forgotten f WHERE f.turn_id=t.turn_id)
            ORDER BY t.id""",
            (*key, digest.through_id, end),
        )
        for row_id, prompt, answer in rows:
            digest.add(row_id, prompt, answer or "")
        if digest.turn_count:
            db.execute(
                """INSERT OR REPLACE INTO session_summaries
                 (workspace,session_id,first_id,through_id,turn_count,digest)
                 VALUES(?,?,?,?,?,?)""",
                (
                    *key,
                    digest.first_id,
                    digest.through_id,
                    digest.turn_count,
                    json.dumps(asdict(digest), ensure_ascii=False),
                ),
            )
        return digest.render()
