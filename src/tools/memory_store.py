"""SQLite FTS5 structured memory store with markdown sync and post-session distillation."""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.tools.ai_sessions import _clean as _clean_secrets

FACT_TYPES: tuple[str, ...] = (
    "preference",
    "project",
    "workflow",
    "environment",
    "correction",
    "general",
)
MAX_FACTS = 500
MAX_NOTE_CHARS = 300
MAX_MEMORY_CHARS = 8000
CORE_MEMORY_CHARS = 2400
MAX_DISTILL_PER_SESSION = 3
MEMORY_HEADER = '# Paperduck memory\n\nOne note per line starting with "- ". The AI chat reads these in every chat.\n\n'

_SCOPED_TAG = re.compile(r"^\[(project|app|topic):([^\]]+)\]\s*", re.I)
_TYPE_TAG = re.compile(r"^\[(preference|project|workflow|environment|correction|general)\]\s*", re.I)
_FTS_TOKEN = re.compile(r"[a-zA-Z0-9_.-]+")

_DISTILL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("preference", re.compile(r"^(?:from now on|always|never|i prefer|please prefer|don't|do not)\b.{6,}", re.I)),
    ("correction", re.compile(r"^(?:actually|remember that|note that|correction:)\b.{6,}", re.I)),
    ("environment", re.compile(r"^(?:tests run with|run tests with|build with|we use|our stack uses)\b.{6,}", re.I)),
)


@dataclass(frozen=True)
class MemoryFact:
    """One structured memory fact stored in SQLite FTS5."""

    id: int
    fact_type: str
    scope: str
    content: str
    source: str
    confidence: float
    created_at: float
    updated_at: float
    use_count: int


def memory_db_path(md_path: Path) -> Path:
    """Return the SQLite database path beside `md_path`."""
    return md_path.with_name("memory.db")


def _parse_note_line(raw: str) -> tuple[str, str, str]:
    """Parse optional `[project:x]` scope and `[type]` tags from a markdown `- ` note."""
    text = " ".join(raw.split())
    scope = ""
    fact_type = "general"
    while True:
        m_scope = _SCOPED_TAG.match(text)
        if m_scope:
            scope = f"{m_scope.group(1).lower()}:{m_scope.group(2).strip()}"
            text = text[m_scope.end():].strip()
            continue
        m_type = _TYPE_TAG.match(text)
        if m_type:
            fact_type = m_type.group(1).lower()
            text = text[m_type.end():].strip()
            continue
        break
    return fact_type, scope, text


def _format_markdown_line(fact: MemoryFact) -> str:
    parts: list[str] = []
    if fact.scope:
        parts.append(f"[{fact.scope}]")
    if fact.fact_type and fact.fact_type != "general":
        parts.append(f"[{fact.fact_type}]")
    prefix = " ".join(parts)
    return f"- {prefix} {fact.content}" if prefix else f"- {fact.content}"


_PROMPT_STOP = frozenset(
    "the and for with this that from have what when where how check fix run test file code".split()
)


class MemoryStore:
    """SQLite FTS5-backed structured memory store synced with `memory.md`."""

    def __init__(self, md_path: Path) -> None:
        self.md_path = Path(md_path)
        self.db_path = memory_db_path(self.md_path)
        self._init_db()
        self._sync_from_markdown()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact_type TEXT NOT NULL DEFAULT 'general',
                    scope TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    content_norm TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL DEFAULT 'user',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_used_at REAL NOT NULL DEFAULT 0.0,
                    use_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
                    content, scope, fact_type,
                    content='facts', content_rowid='id',
                    tokenize='porter unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
                    INSERT INTO facts_fts(rowid, content, scope, fact_type)
                    VALUES (new.id, new.content, new.scope, new.fact_type);
                END;
                CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
                    INSERT INTO facts_fts(facts_fts, rowid, content, scope, fact_type)
                    VALUES ('delete', old.id, old.content, old.scope, old.fact_type);
                END;
                CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
                    INSERT INTO facts_fts(facts_fts, rowid, content, scope, fact_type)
                    VALUES ('delete', old.id, old.content, old.scope, old.fact_type);
                    INSERT INTO facts_fts(rowid, content, scope, fact_type)
                    VALUES (new.id, new.content, new.scope, new.fact_type);
                END;
                """
            )

    @staticmethod
    def _row_to_fact(row: sqlite3.Row) -> MemoryFact:
        return MemoryFact(
            id=int(row["id"]),
            fact_type=str(row["fact_type"]),
            scope=str(row["scope"]),
            content=str(row["content"]),
            source=str(row["source"]),
            confidence=float(row["confidence"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            use_count=int(row["use_count"]),
        )

    def _md_stamp(self) -> str:
        try:
            st = self.md_path.stat()
            return f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            return ""

    def _sync_from_markdown(self) -> None:
        stamp = self._md_stamp()
        if not stamp:
            return
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'md_stamp'").fetchone()
            total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            if row is not None and row["value"] == stamp and total > 0:
                return
            try:
                lines = self.md_path.read_text("utf-8", "replace").splitlines()
            except OSError:
                return
            raw_notes = [line[2:].strip() for line in lines if line.startswith("- ") and line[2:].strip()]
            parsed = [_parse_note_line(n) for n in raw_notes]
            seen_norms: set[str] = set()
            now = time.time()
            for ftype, scope, content in parsed:
                if not content:
                    continue
                norm = content.casefold()
                seen_norms.add(norm)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO facts
                        (fact_type, scope, content, content_norm, source, confidence, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'migrated', 1.0, ?, ?)
                    """,
                    (ftype, scope, content[:MAX_NOTE_CHARS], norm, now, now),
                )
            if row is not None and row["value"] != stamp:
                existing_rows = conn.execute("SELECT id, content_norm FROM facts").fetchall()
                for erow in existing_rows:
                    if erow["content_norm"] not in seen_norms:
                        conn.execute("DELETE FROM facts WHERE id = ?", (erow["id"],))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('md_stamp', ?)", (stamp,))

    def _export_to_markdown(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT * FROM facts ORDER BY id ASC").fetchall()
        lines = MEMORY_HEADER.splitlines() + [_format_markdown_line(self._row_to_fact(r)) for r in rows]
        text = "\n".join(lines) + "\n"
        self.md_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.md_path.parent),
                prefix=".mem_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                temp_path = Path(tmp.name)
                tmp.write(text)
                tmp.flush()
            os.replace(temp_path, self.md_path)
            temp_path = None
        except OSError:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            return
        stamp = self._md_stamp()
        if stamp:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('md_stamp', ?)", (stamp,))

    def all_facts(self) -> list[MemoryFact]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM facts ORDER BY id ASC").fetchall()
            return [self._row_to_fact(r) for r in rows]

    def add_fact(
        self,
        content: Any,
        *,
        fact_type: str = "general",
        scope: str = "",
        source: str = "user",
        confidence: float = 1.0,
    ) -> MemoryFact:
        raw = " ".join(content.split()) if isinstance(content, str) else ""
        if not raw:
            raise ValueError("give the note's text")
        parsed_type, parsed_scope, clean_content = _parse_note_line(raw)
        if not clean_content:
            raise ValueError("give the note's text")
        if len(clean_content) > MAX_NOTE_CHARS:
            raise ValueError(f"keep a note under {MAX_NOTE_CHARS} characters")
        if _clean_secrets(clean_content) != clean_content:
            raise ValueError("refusing to store secret-shaped text in memory")

        final_type = fact_type.strip().lower() if isinstance(fact_type, str) and fact_type.strip().lower() in FACT_TYPES else parsed_type
        final_scope = scope.strip().lower() if isinstance(scope, str) and scope.strip() else parsed_scope
        norm = clean_content.casefold()
        now = time.time()

        with self._connect() as conn:
            existing = conn.execute("SELECT 1 FROM facts WHERE content_norm = ?", (norm,)).fetchone()
            if existing is not None:
                raise ValueError("that is already in memory")
            count = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            if count >= MAX_FACTS:
                raise ValueError("memory is full; forget an old or stale note first")
            cur = conn.execute(
                """
                INSERT INTO facts
                    (fact_type, scope, content, content_norm, source, confidence, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (final_type, final_scope, clean_content, norm, source, float(confidence), now, now),
            )
            row = conn.execute("SELECT * FROM facts WHERE id = ?", (cur.lastrowid,)).fetchone()
            self._export_to_markdown(conn)
            return self._row_to_fact(row)

    def forget_fact(self, query: Any) -> MemoryFact:
        text = " ".join(query.split()) if isinstance(query, str) else ""
        if not text:
            raise ValueError("give the note's text")
        with self._connect() as conn:
            if text.startswith("#") and text[1:].isdigit():
                row = conn.execute("SELECT * FROM facts WHERE id = ?", (int(text[1:]),)).fetchone()
                if row is None:
                    raise ValueError("no note contains that text")
                fact = self._row_to_fact(row)
                conn.execute("DELETE FROM facts WHERE id = ?", (fact.id,))
                self._export_to_markdown(conn)
                return fact
            rows = conn.execute("SELECT * FROM facts ORDER BY id ASC").fetchall()
            low = text.casefold()
            hits = []
            for r in rows:
                fact = self._row_to_fact(r)
                if (
                    low in str(r["content"]).casefold()
                    or low in f"[{r['scope']}] {r['content']}".casefold()
                    or low in _format_markdown_line(fact).casefold()
                ):
                    hits.append(fact)
            if len(hits) != 1:
                raise ValueError(
                    "no note contains that text" if not hits
                    else f"{len(hits)} notes contain that text; quote more of the one to forget"
                )
            conn.execute("DELETE FROM facts WHERE id = ?", (hits[0].id,))
            self._export_to_markdown(conn)
            return hits[0]

    def search(
        self,
        query: Any,
        *,
        fact_type: str = "",
        scope: str = "",
        limit: int = 20,
    ) -> list[MemoryFact]:
        q_str = query.strip() if isinstance(query, str) else ""
        if not q_str:
            return []
        ftype = fact_type.strip().lower() if isinstance(fact_type, str) else ""
        fscope = scope.strip().lower() if isinstance(scope, str) else ""
        tokens = [t for t in _FTS_TOKEN.findall(q_str) if len(t) > 1]
        filters: list[str] = []
        params: list[Any] = []
        if ftype and ftype in FACT_TYPES:
            filters.append("f.fact_type = ?")
            params.append(ftype)
        if fscope:
            filters.append("LOWER(f.scope) LIKE ?")
            params.append(f"%{fscope}%")
        where_extra = (" AND " + " AND ".join(filters)) if filters else ""

        with self._connect() as conn:
            rows: list[sqlite3.Row] = []
            if tokens:
                fts_expr = " OR ".join(f'"{t}"*' for t in tokens[:12])
                try:
                    rows = conn.execute(
                        f"""
                        SELECT f.* FROM facts_fts
                        JOIN facts f ON f.id = facts_fts.rowid
                        WHERE facts_fts MATCH ?{where_extra}
                        ORDER BY bm25(facts_fts) ASC, f.confidence DESC, f.updated_at DESC
                        LIMIT ?
                        """,
                        (fts_expr, *params, max(1, limit)),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                like_q = f"%{q_str.lower()}%"
                rows = conn.execute(
                    f"""
                    SELECT f.* FROM facts f
                    WHERE (LOWER(f.content) LIKE ? OR LOWER(f.scope) LIKE ?){where_extra}
                    ORDER BY f.confidence DESC, f.updated_at DESC
                    LIMIT ?
                    """,
                    (like_q, like_q, *params, max(1, limit)),
                ).fetchall()
            now = time.time()
            for r in rows:
                conn.execute(
                    "UPDATE facts SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                    (now, r["id"]),
                )
            return [self._row_to_fact(r) for r in rows]

    def _recall_for_prompt(self, query: str, exclude_ids: set[int], limit: int = 3) -> list[MemoryFact]:
        """Read-only BM25 recall of non-project omitted facts matching meaningful query tokens."""
        tokens = [
            t for t in _FTS_TOKEN.findall((query or "").lower())
            if len(t) >= 3 and t not in _PROMPT_STOP
        ]
        if not tokens:
            return []
        fts_expr = " OR ".join(f'"{t}"*' for t in dict.fromkeys(tokens[:8]))
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT f.* FROM facts_fts
                    JOIN facts f ON f.id = facts_fts.rowid
                    WHERE facts_fts MATCH ? AND f.scope NOT LIKE 'project:%'
                    ORDER BY bm25(facts_fts) ASC, f.confidence DESC, f.updated_at DESC
                    LIMIT ?
                    """,
                    (fts_expr, max(1, limit + len(exclude_ids))),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        out: list[MemoryFact] = []
        for r in rows:
            fact = self._row_to_fact(r)
            if fact.id not in exclude_ids:
                out.append(fact)
                if len(out) >= limit:
                    break
        return out

    def prompt_block(self, scope_hint: str = "", max_chars: int = CORE_MEMORY_CHARS) -> str:
        facts = self.all_facts()
        if not facts:
            return ""
        hint = (scope_hint or "").lower()
        core: list[MemoryFact] = []
        scoped: list[MemoryFact] = []
        omitted = 0
        for fact in facts:
            if not fact.scope:
                core.append(fact)
            else:
                scope_val = fact.scope.split(":", 1)[1].strip().lower() if ":" in fact.scope else fact.scope.lower()
                if not hint or scope_val in hint:
                    scoped.append(fact)
                else:
                    omitted += 1
        selected = sorted(
            [*core, *scoped],
            key=lambda f: (0 if f.source != "distilled" else 1, -f.use_count, -f.updated_at, f.id),
        )
        if omitted > 0 and hint.strip():
            recalled = self._recall_for_prompt(hint, {f.id for f in selected}, limit=3)
            if recalled:
                selected.extend(recalled)
                omitted = max(0, omitted - len(recalled))
        if not selected and omitted:
            return f"Your memory has {omitted} scoped note(s); call search_memory to query them."
        cap = max_chars if omitted else MAX_MEMORY_CHARS
        lines: list[str] = []
        used = 0
        for fact in selected:
            line = _format_markdown_line(fact)
            if used + len(line) + 1 > cap and lines:
                omitted += 1
                continue
            lines.append(line)
            used += len(line) + 1
        rows = "\n".join(lines)[:cap]
        extra = f"\n({omitted} off-topic scoped notes omitted; use search_memory if needed)" if omitted else ""
        return (
            "Your memory: notes you saved in earlier chats with remember, each allowed by the user. Follow them "
            f"unless the user says otherwise now, and forget a note that turns out wrong or stale:\n{rows}{extra}"
        )


def extract_session_facts(history: list[dict[str, Any]], *, project: str = "") -> list[tuple[str, str, str]]:
    """Locally extract up to MAX_DISTILL_PER_SESSION durable preference/correction/environment facts from user turns."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    proj_scope = f"project:{Path(project).name.lower()}" if project else ""
    for turn in history:
        if turn.get("role") != "user":
            continue
        raw = turn.get("said") or turn.get("content") or ""
        if not isinstance(raw, str):
            continue
        for sentence in re.split(r"(?<=[.!])\s+|\n+", raw.strip()):
            clean = " ".join(sentence.split())
            if not clean or len(clean) < 12 or len(clean) > MAX_NOTE_CHARS or clean.endswith("?"):
                continue
            if _clean_secrets(clean) != clean:
                continue
            for ftype, pat in _DISTILL_PATTERNS:
                if pat.match(clean):
                    norm = clean.casefold()
                    if norm not in seen:
                        seen.add(norm)
                        scope = proj_scope if ftype == "environment" and proj_scope else ""
                        found.append((ftype, scope, clean))
                    break
            if len(found) >= MAX_DISTILL_PER_SESSION:
                return found
    return found


def distill_session(md_path: Path, history: list[dict[str, Any]], *, project: str = "") -> list[MemoryFact]:
    """Extract durable facts from `history` and store any new ones as distilled facts."""
    candidates = extract_session_facts(history, project=project)
    if not candidates:
        return []
    store = MemoryStore(md_path)
    added: list[MemoryFact] = []
    for ftype, scope, content in candidates:
        try:
            added.append(store.add_fact(content, fact_type=ftype, scope=scope, source="distilled", confidence=0.8))
        except ValueError:
            continue
    return added
