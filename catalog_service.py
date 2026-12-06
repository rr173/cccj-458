#!/usr/bin/env python3
"""青少年工艺联展图录刊发后端。

仅使用 Python 标准库与 SQLite。核心约束：

* 开馆前登记公开作者名册、作者标签以及作者与作品的一对一真实对应；开馆后固定。
* 每个参观团独立累积所有已刊出的标签和署名，下架刊次不会清除这些事实。
* 刊发前枚举/检验所有与已知事实和“每位作者恰好一件作品”相符的一对一分配。
* 任何已展示但从未在该团署名的作品，必须仍有至少两位可能作者，否则整批拒绝。
* 刊发请求以唯一 request_id 幂等；成功请求原样重放返回原结果，同号改内容拒绝。
* SQLite 写事务串行化刊发、撤回和状态变更，因此每个结果都对应一个完整先后顺序。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

MAX_BODY_BYTES = 20 * 1024 * 1024
DEFAULT_LIBRARIAN_TOKEN = os.environ.get(
    "CATALOG_LIBRARIAN_TOKEN", "dev-librarian-token"
)

ID_RE = re.compile(r"^[A-Za-z0-9_:.\-一-鿿]{1,80}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_:.\-]{1,128}$")
NUMBER_RE = re.compile(r"^[A-Za-z0-9_:.\-一-鿿]{1,64}$")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exhibition (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'open')),
    created_at TEXT NOT NULL,
    opened_at TEXT
);

CREATE TABLE IF NOT EXISTS authors (
    author_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS author_tags (
    author_id TEXT NOT NULL REFERENCES authors(author_id),
    tag_category TEXT NOT NULL,
    tag_value TEXT NOT NULL,
    PRIMARY KEY (author_id, tag_category, tag_value)
);

CREATE TABLE IF NOT EXISTS works (
    work_id TEXT PRIMARY KEY,
    author_id TEXT NOT NULL UNIQUE REFERENCES authors(author_id),
    title TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 同一参观团内，一件作品永远使用同一个公开编号。
CREATE TABLE IF NOT EXISTS group_work_numbers (
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    work_id TEXT NOT NULL REFERENCES works(work_id),
    public_number TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (group_id, work_id),
    UNIQUE (group_id, public_number)
);

CREATE TABLE IF NOT EXISTS author_group_grants (
    author_id TEXT NOT NULL REFERENCES authors(author_id),
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    granted_at TEXT NOT NULL,
    revoked_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (author_id, group_id)
);

CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('librarian', 'author', 'group')),
    author_id TEXT REFERENCES authors(author_id),
    group_id TEXT REFERENCES groups(group_id),
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 全局事件顺序。所有写操作都在 SQLite 写事务中插入一条事件，seq 即完整先后顺序。
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    group_id TEXT,
    author_id TEXT,
    request_id TEXT,
    issue_id TEXT,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_group_seq ON events(group_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_author_seq ON events(author_id, seq);

CREATE TABLE IF NOT EXISTS issues (
    issue_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    request_id TEXT NOT NULL UNIQUE,
    issue_number INTEGER NOT NULL,
    order_seq INTEGER NOT NULL,
    available INTEGER NOT NULL DEFAULT 1 CHECK (available IN (0, 1)),
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE (group_id, issue_number)
);

CREATE TABLE IF NOT EXISTS issue_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id TEXT NOT NULL REFERENCES issues(issue_id) ON DELETE CASCADE,
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    work_id TEXT NOT NULL REFERENCES works(work_id),
    public_number TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    attributed INTEGER NOT NULL CHECK (attributed IN (0, 1)),
    attributed_author_id TEXT REFERENCES authors(author_id),
    entry_position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (issue_id, work_id)
);

CREATE INDEX IF NOT EXISTS idx_issue_entries_group_work
    ON issue_entries(group_id, work_id);
CREATE INDEX IF NOT EXISTS idx_issue_entries_issue_pos
    ON issue_entries(issue_id, entry_position);

CREATE TABLE IF NOT EXISTS publication_requests (
    request_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    http_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    issue_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class ValidationError(ApiError):
    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(400, "VALIDATION_ERROR", message, details)


class NotFoundError(ApiError):
    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(404, "NOT_FOUND", message, details)


class ConflictError(ApiError):
    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(409, "CONFLICT", message, details)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def canonical_json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def tag_tuple(tag: object) -> tuple[str, str]:
    if isinstance(tag, str):
        value = tag.strip()
        if not value:
            raise ValidationError("标签不能为空")
        return ("标签", value)
    if isinstance(tag, dict):
        category = str(tag.get("category", "")).strip()
        value = str(tag.get("value", "")).strip()
        if not category or not value:
            raise ValidationError("标签必须包含非空 category 和 value")
        return (category, value)
    raise ValidationError("标签必须是字符串或 {category, value} 对象")


def normalize_tags(tags: object) -> list[tuple[str, str]]:
    if tags is None:
        return []
    if not isinstance(tags, list):
        raise ValidationError("tags 必须是数组")
    result: set[tuple[str, str]] = set()
    for tag in tags:
        result.add(tag_tuple(tag))
    return sorted(result)


def tag_dicts(tags: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"category": category, "value": value} for category, value in tags]


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 20000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str | Path) -> None:
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute(
            """
            INSERT OR IGNORE INTO tokens(token, role, label, created_at)
            VALUES (?, 'librarian', '本地演示馆员令牌', ?)
            """,
            (DEFAULT_LIBRARIAN_TOKEN, now_iso()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')"
        )
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def add_event(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    group_id: str | None = None,
    author_id: str | None = None,
    request_id: str | None = None,
    issue_id: str | None = None,
    detail: dict | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO events(
            event_type, group_id, author_id, request_id, issue_id,
            detail_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_type,
            group_id,
            author_id,
            request_id,
            issue_id,
            json.dumps(detail or {}, ensure_ascii=False),
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def bearer_token(handler: BaseHTTPRequestHandler) -> str | None:
    authorization = handler.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization[7:].strip()
        if token:
            return token
    for header_name in ("X-Auth-Token", "X-API-Token"):
        token = handler.headers.get(header_name, "").strip()
        if token:
            return token
    return None


def authenticate(
    conn: sqlite3.Connection,
    handler: BaseHTTPRequestHandler,
    required_role: str,
) -> sqlite3.Row:
    token = bearer_token(handler)
    if not token:
        raise ApiError(401, "UNAUTHENTICATED", "缺少 Bearer 访问令牌")
    row = conn.execute(
        "SELECT * FROM tokens WHERE token = ?", (token,)
    ).fetchone()
    if row is None:
        raise ApiError(401, "INVALID_TOKEN", "访问令牌无效")
    if row["role"] != required_role:
        raise ApiError(
            403,
            "FORBIDDEN",
            f"该接口需要 {required_role} 角色令牌",
            {"token_role": row["role"]},
        )
    return row


# ---------------------------------------------------------------------------
# 知识推理
# ---------------------------------------------------------------------------


def matching_covers(
    work_ids: list[str], allowed: dict[str, set[str]]
) -> bool:
    """判断是否存在覆盖所有已知作品的一对一匹配。

    未在本团出现的作品由剩余作者承接；因为每位作者恰好一件作品，所以
    任意覆盖已知作品的部分匹配都可以扩展为完整一一对应。
    """
    match_author_to_work: dict[str, str] = {}
    sys.setrecursionlimit(max(1000, len(work_ids) * 10 + 100))

    def augment(work_id: str, seen: set[str]) -> bool:
        for author_id in allowed.get(work_id, ()):  # type: ignore[arg-type]
            if author_id in seen:
                continue
            seen.add(author_id)
            current_work = match_author_to_work.get(author_id)
            if current_work is None or augment(current_work, seen):
                match_author_to_work[author_id] = work_id
                return True
        return False

    for work_id in work_ids:
        if not augment(work_id, set()):
            return False
    return True


def evaluate_knowledge(
    author_ids: list[str],
    author_tags: dict[str, set[tuple[str, str]]],
    facts: dict[str, dict],
) -> dict:
    """枚举所有符合事实的分配，并计算每件未署名作品的可能作者集合。"""
    allowed: dict[str, set[str]] = {}
    base_results: list[dict] = []

    for work_id, fact in facts.items():
        attributed_author = fact.get("attributed_author")
        if attributed_author:
            work_allowed = {attributed_author}
        else:
            required_tags = fact["tags"]
            work_allowed = {
                author_id
                for author_id in author_ids
                if required_tags.issubset(author_tags.get(author_id, set()))
            }
        allowed[work_id] = work_allowed
        base_results.append(
            {
                "work_id": work_id,
                "attributed": bool(attributed_author),
                "allowed_author_ids": sorted(work_allowed),
            }
        )

    work_ids = list(facts.keys())
    consistent = matching_covers(work_ids, allowed)

    results: list[dict] = []
    for base in base_results:
        work_id = base["work_id"]
        if facts[work_id].get("attributed_author"):
            possible = sorted(allowed[work_id])
        else:
            possible = []
            for author_id in sorted(allowed[work_id]):
                # 强制 work_id -> author_id 后，该作者不能再分配给其他作品。
                reduced_allowed = {
                    other_id: set(allowed[other_id]) - {author_id}
                    for other_id in work_ids
                    if other_id != work_id
                }
                other_works = [wid for wid in work_ids if wid != work_id]
                if matching_covers(other_works, reduced_allowed):
                    possible.append(author_id)

        results.append(
            {
                **base,
                "possible_author_ids": possible,
                "possible_author_count": len(possible),
            }
        )

    return {"consistent": consistent, "works": results}


def load_group_facts(
    conn: sqlite3.Connection, group_id: str
) -> dict[str, dict]:
    """汇总该团所有已刊次的标签和署名，包括已停止提供的刊次。"""
    rows = conn.execute(
        """
        SELECT
            e.work_id AS work_id,
            e.public_number AS public_number,
            e.tags_json AS tags_json,
            e.attributed AS attributed,
            e.attributed_author_id AS attributed_author_id
        FROM issue_entries e
        JOIN issues i ON i.issue_id = e.issue_id
        WHERE e.group_id = ?
        ORDER BY e.id
        """,
        (group_id,),
    ).fetchall()

    facts: dict[str, dict] = {}
    for row in rows:
        work_id = row["work_id"]
        fact = facts.setdefault(
            work_id,
            {
                "numbers": set(),
                "tags": set(),
                "attributed_author": None,
            },
        )
        fact["numbers"].add(row["public_number"])
        for tag in json.loads(row["tags_json"]):
            fact["tags"].add((tag["category"], tag["value"]))
        if row["attributed"]:
            author_id = row["attributed_author_id"]
            if (
                fact["attributed_author"] is not None
                and fact["attributed_author"] != author_id
            ):
                raise ConflictError(
                    "同一作品出现相互冲突的历史署名",
                    {"work_id": work_id},
                )
            fact["attributed_author"] = author_id
    return facts


def merge_proposed_facts(
    facts: dict[str, dict], entries: list[dict]
) -> dict[str, dict]:
    for entry in entries:
        fact = facts.setdefault(
            entry["work_id"],
            {
                "numbers": set(),
                "tags": set(),
                "attributed_author": None,
            },
        )
        fact["numbers"].add(entry["public_number"])
        fact["tags"].update(
            (tag["category"], tag["value"]) for tag in entry["tags"]
        )
        if entry["named"]:
            if (
                fact["attributed_author"] is not None
                and fact["attributed_author"] != entry["attributed_author_id"]
            ):
                raise ConflictError(
                    "本次署名与该作品已有署名冲突",
                    {"work_id": entry["work_id"]},
                )
            fact["attributed_author"] = entry["attributed_author_id"]
    return facts


# ---------------------------------------------------------------------------
# 业务 API
# ---------------------------------------------------------------------------


def setup_exhibition(conn: sqlite3.Connection, body: dict) -> dict:
    title = str(body.get("title") or "青少年工艺联展").strip()
    authors_raw = body.get("authors")
    works_raw = body.get("works")

    if not isinstance(authors_raw, list) or not authors_raw:
        raise ValidationError("authors 必须是非空数组")
    if not isinstance(works_raw, list) or not works_raw:
        raise ValidationError("works 必须是非空数组")

    authors: list[tuple[str, str, list[tuple[str, str]]]] = []
    author_ids: set[str] = set()
    for index, raw_author in enumerate(authors_raw, start=1):
        if not isinstance(raw_author, dict):
            raise ValidationError(f"第 {index} 位作者必须是对象")
        author_id = str(raw_author.get("author_id", "")).strip()
        name = str(raw_author.get("name", "")).strip()
        if not ID_RE.match(author_id):
            raise ValidationError(f"第 {index} 位作者的 author_id 非法")
        if not name:
            raise ValidationError(f"作者 {author_id} 缺少姓名")
        if author_id in author_ids:
            raise ValidationError(f"作者编号重复: {author_id}")
        tags = normalize_tags(raw_author.get("tags", []))
        author_ids.add(author_id)
        authors.append((author_id, name, tags))

    works: list[tuple[str, str, str]] = []
    work_ids: set[str] = set()
    author_work_count: dict[str, int] = {}
    for index, raw_work in enumerate(works_raw, start=1):
        if not isinstance(raw_work, dict):
            raise ValidationError(f"第 {index} 件作品必须是对象")
        work_id = str(raw_work.get("work_id", "")).strip()
        author_id = str(raw_work.get("author_id", "")).strip()
        work_title = str(raw_work.get("title", "")).strip() or work_id
        if not ID_RE.match(work_id):
            raise ValidationError(f"第 {index} 件作品的 work_id 非法")
        if work_id in work_ids:
            raise ValidationError(f"作品编号重复: {work_id}")
        if author_id not in author_ids:
            raise ValidationError(
                f"作品 {work_id} 登记的作者 {author_id} 不在公开名册中"
            )
        work_ids.add(work_id)
        works.append((work_id, author_id, work_title))
        author_work_count[author_id] = author_work_count.get(author_id, 0) + 1

    for author_id in sorted(author_ids):
        count = author_work_count.get(author_id, 0)
        if count != 1:
            raise ValidationError(
                f"每位作者必须恰好对应一件作品；作者 {author_id} 对应 {count} 件"
            )
    if len(works) != len(authors):
        raise ValidationError("作品数必须等于作者数")

    now = now_iso()
    with write_transaction(conn):
        exhibition = conn.execute(
            "SELECT status FROM exhibition WHERE id = 1"
        ).fetchone()
        if exhibition is not None and exhibition["status"] == "open":
            raise ConflictError(
                "展览已经开馆，公开名册、标签和真实对应关系均已固定"
            )

        if exhibition is None:
            conn.execute(
                """
                INSERT INTO exhibition(id, title, status, created_at)
                VALUES (1, ?, 'draft', ?)
                """,
                (title, now),
            )
        else:
            conn.execute(
                "UPDATE exhibition SET title = ? WHERE id = 1", (title,)
            )

        for author_id, name, tags in authors:
            conn.execute(
                """
                INSERT INTO authors(author_id, display_name, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(author_id) DO UPDATE SET display_name = excluded.display_name
                """,
                (author_id, name, now),
            )
            conn.execute(
                "DELETE FROM author_tags WHERE author_id = ?", (author_id,)
            )
            for category, value in tags:
                conn.execute(
                    """
                    INSERT INTO author_tags(author_id, tag_category, tag_value)
                    VALUES (?, ?, ?)
                    """,
                    (author_id, category, value),
                )

        for work_id, author_id, work_title in works:
            conn.execute(
                """
                INSERT INTO works(work_id, author_id, title, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(work_id) DO UPDATE SET
                    author_id = excluded.author_id,
                    title = excluded.title
                """,
                (work_id, author_id, work_title, now),
            )

        add_event(
            conn,
            "exhibition_setup",
            detail={"author_count": len(authors), "work_count": len(works)},
        )

    return {
        "status": "draft",
        "title": title,
        "author_count": len(authors),
        "work_count": len(works),
        "message": "名册、标签和真实对应关系已登记；调用开馆后不可修改。",
    }


def open_exhibition(conn: sqlite3.Connection) -> dict:
    with write_transaction(conn):
        exhibition = conn.execute(
            "SELECT * FROM exhibition WHERE id = 1"
        ).fetchone()
        if exhibition is None:
            raise ConflictError("请先登记公开名册和作者-作品对应关系")
        if exhibition["status"] == "draft":
            opened_at = now_iso()
            conn.execute(
                "UPDATE exhibition SET status = 'open', opened_at = ? WHERE id = 1",
                (opened_at,),
            )
            add_event(conn, "exhibition_opened")
        else:
            opened_at = exhibition["opened_at"]
    return {"status": "open", "opened_at": opened_at}


def create_group(conn: sqlite3.Connection, body: dict) -> dict:
    group_id = str(body.get("group_id") or f"group-{secrets.token_hex(4)}").strip()
    name = str(body.get("name") or group_id).strip()
    if not ID_RE.match(group_id):
        raise ValidationError("group_id 非法")
    if not name:
        raise ValidationError("参观团名称不能为空")

    with write_transaction(conn):
        exists = conn.execute(
            "SELECT 1 FROM groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        if exists:
            raise ConflictError(f"参观团已存在: {group_id}")
        now = now_iso()
        conn.execute(
            "INSERT INTO groups(group_id, name, created_at) VALUES (?, ?, ?)",
            (group_id, name, now),
        )
        token = "grp_" + secrets.token_urlsafe(24)
        conn.execute(
            """
            INSERT INTO tokens(token, role, group_id, label, created_at)
            VALUES (?, 'group', ?, ?, ?)
            """,
            (token, group_id, f"参观团令牌：{name}", now),
        )
        add_event(
            conn,
            "group_created",
            group_id=group_id,
            detail={"name": name},
        )

    return {
        "group_id": group_id,
        "name": name,
        "token": token,
        "token_role": "group",
        "message": "请安全保存团令牌；该令牌只能访问本团刊次和公开名册。",
    }


def create_token(conn: sqlite3.Connection, body: dict) -> dict:
    role = str(body.get("role", "")).strip()
    if role not in ("librarian", "author", "group"):
        raise ValidationError("role 必须是 librarian、author 或 group")
    author_id = str(body.get("author_id", "")).strip() or None
    group_id = str(body.get("group_id", "")).strip() or None
    label = str(body.get("label", "")).strip()

    if role == "author":
        if not author_id:
            raise ValidationError("author 令牌需要 author_id")
        author = conn.execute(
            "SELECT 1 FROM authors WHERE author_id = ?", (author_id,)
        ).fetchone()
        if author is None:
            raise NotFoundError(f"作者不存在: {author_id}")
    if role == "group":
        if not group_id:
            raise ValidationError("group 令牌需要 group_id")
        group = conn.execute(
            "SELECT 1 FROM groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        if group is None:
            raise NotFoundError(f"参观团不存在: {group_id}")

    token = f"{role[:3]}_" + secrets.token_urlsafe(24)
    now = now_iso()
    with write_transaction(conn):
        conn.execute(
            """
            INSERT INTO tokens(token, role, author_id, group_id, label, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (token, role, author_id, group_id, label, now),
        )
    return {
        "token": token,
        "role": role,
        "author_id": author_id,
        "group_id": group_id,
        "label": label,
        "created_at": now,
    }


def set_author_authorization(
    conn: sqlite3.Connection,
    author_id: str,
    group_id: str,
    active: bool,
) -> dict:
    group_id = group_id.strip()
    if not ID_RE.match(group_id):
        raise ValidationError("group_id 非法")
    group = conn.execute(
        "SELECT group_id, name FROM groups WHERE group_id = ?", (group_id,)
    ).fetchone()
    if group is None:
        raise NotFoundError(f"参观团不存在: {group_id}")

    active = bool(active)
    now = now_iso()
    with write_transaction(conn):
        grant = conn.execute(
            """
            SELECT * FROM author_group_grants
            WHERE author_id = ? AND group_id = ?
            """,
            (author_id, group_id),
        ).fetchone()

        changed = False
        event_seq: int | None = None
        if grant is None:
            conn.execute(
                """
                INSERT INTO author_group_grants(
                    author_id, group_id, active, granted_at, revoked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    author_id,
                    group_id,
                    1 if active else 0,
                    now,
                    None if active else now,
                    now,
                ),
            )
            changed = True
        elif bool(grant["active"]) != active:
            conn.execute(
                """
                UPDATE author_group_grants
                SET active = ?, revoked_at = ?, updated_at = ?
                WHERE author_id = ? AND group_id = ?
                """,
                (
                    1 if active else 0,
                    None if active else now,
                    now,
                    author_id,
                    group_id,
                ),
            )
            changed = True

        # 每次作者管理操作都留下事件序号；重复的幂等操作也参与全局顺序审计。
        event_type = (
            "authorization_granted" if active else "authorization_revoked"
        )
        event_seq = add_event(
            conn,
            event_type,
            group_id=group_id,
            author_id=author_id,
            detail={"active": active, "changed": changed},
        )

        current = conn.execute(
            """
            SELECT * FROM author_group_grants
            WHERE author_id = ? AND group_id = ?
            """,
            (author_id, group_id),
        ).fetchone()

    return {
        "author_id": author_id,
        "group_id": group_id,
        "group_name": group["name"],
        "active": bool(current["active"]),
        "granted_at": current["granted_at"],
        "revoked_at": current["revoked_at"],
        "updated_at": current["updated_at"],
        "changed": changed,
        "order_seq": event_seq,
    }


def extract_request_id(
    handler: BaseHTTPRequestHandler, body: dict
) -> str:
    raw = body.get("request_id")
    if not isinstance(raw, str):
        raw = handler.headers.get("X-Request-ID")
    if not raw:
        raw = handler.headers.get("Idempotency-Key")
    if not isinstance(raw, str):
        raise ValidationError(
            "每次刊发必须提供唯一 request_id（请求体 request_id 或 X-Request-ID）"
        )
    request_id = raw.strip()
    if not REQUEST_ID_RE.match(request_id):
        raise ValidationError("request_id 只能包含字母、数字、_:.- 且长度不超过 128")
    return request_id


def normalize_publish_entries(body: dict) -> list[dict]:
    raw_entries = body.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValidationError("entries 必须是非空数组")

    entries: list[dict] = []
    seen_works: set[str] = set()
    seen_numbers: set[str] = set()

    for index, raw_entry in enumerate(raw_entries, start=1):
        if not isinstance(raw_entry, dict):
            raise ValidationError(f"第 {index} 件刊发作品必须是对象")

        work_id = str(
            raw_entry.get("work_id")
            or raw_entry.get("id")
            or ""
        ).strip()
        public_number = str(
            raw_entry.get("public_number")
            or raw_entry.get("work_number")
            or raw_entry.get("number")
            or ""
        ).strip()

        if not ID_RE.match(work_id):
            raise ValidationError(f"第 {index} 件作品缺少合法 work_id")
        if not NUMBER_RE.match(public_number):
            raise ValidationError(
                f"第 {index} 件作品缺少合法公开编号 public_number"
            )
        if work_id in seen_works:
            raise ValidationError(f"同一刊发批次中作品重复: {work_id}")
        if public_number in seen_numbers:
            raise ValidationError(
                f"同一刊发批次中公开编号重复: {public_number}"
            )

        tags = tag_dicts(normalize_tags(raw_entry.get("tags", raw_entry.get("labels", []))))
        named = bool(
            raw_entry.get("named", raw_entry.get("attributed", False))
        )

        seen_works.add(work_id)
        seen_numbers.add(public_number)
        entries.append(
            {
                "work_id": work_id,
                "public_number": public_number,
                "tags": tags,
                "named": named,
                "attributed_author_id": None,
            }
        )

    return entries


def publish_catalog(
    conn: sqlite3.Connection,
    group_id: str,
    body: dict,
    request_id: str,
) -> tuple[int, dict, dict[str, str]]:
    if not ID_RE.match(group_id):
        raise ValidationError("group_id 非法")

    entries = normalize_publish_entries(body)
    canonical_request = {"group_id": group_id, "entries": entries}
    payload_hash = hashlib.sha256(
        canonical_json(canonical_request).encode("utf-8")
    ).hexdigest()

    # IMMEDIATE 让刊发事务在读取前取得 SQLite 写锁；与撤回/其他刊发形成串行顺序。
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing_request = conn.execute(
            "SELECT * FROM publication_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if existing_request is not None:
            if existing_request["payload_hash"] != payload_hash:
                raise ApiError(
                    409,
                    "REQUEST_ID_REUSED",
                    "该 request_id 已用于另一内容；已使用的请求编号不能改内容重发",
                    {
                        "request_id": request_id,
                        "previous_status": existing_request["status"],
                        "previous_http_status": existing_request["http_status"],
                    },
                )
            stored_response = json.loads(existing_request["response_json"])
            conn.execute("COMMIT")
            return (
                int(existing_request["http_status"]),
                stored_response,
                {
                    "X-Idempotent-Replay": "true",
                    "X-Request-Id": request_id,
                },
            )

        group = conn.execute(
            "SELECT * FROM groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        if group is None:
            raise NotFoundError(f"参观团不存在: {group_id}")

        exhibition = conn.execute(
            "SELECT * FROM exhibition WHERE id = 1"
        ).fetchone()
        if exhibition is None or exhibition["status"] != "open":
            raise ConflictError("展览尚未开馆，不能刊发图录")

        work_map: dict[str, sqlite3.Row] = {}
        for entry in entries:
            row = conn.execute(
                """
                SELECT w.work_id AS work_id, w.author_id AS author_id,
                       w.title AS title, a.display_name AS author_name
                FROM works w
                JOIN authors a ON a.author_id = w.author_id
                WHERE w.work_id = ?
                """,
                (entry["work_id"],),
            ).fetchone()
            if row is None:
                raise ValidationError(
                    f"作品未在开馆前登记: {entry['work_id']}",
                    {
                        "work_id": entry["work_id"],
                        "work_number": entry["public_number"],
                    },
                )
            work_map[entry["work_id"]] = row
            if entry["named"]:
                entry["attributed_author_id"] = row["author_id"]

        author_tag_rows = conn.execute(
            "SELECT author_id, tag_category, tag_value FROM author_tags"
        ).fetchall()
        author_tags: dict[str, set[tuple[str, str]]] = {}
        author_names: dict[str, str] = {}
        author_rows = conn.execute(
            "SELECT author_id, display_name FROM authors"
        ).fetchall()
        for row in author_rows:
            author_names[row["author_id"]] = row["display_name"]
            author_tags.setdefault(row["author_id"], set())
        for row in author_tag_rows:
            author_tags.setdefault(row["author_id"], set()).add(
                (row["tag_category"], row["tag_value"])
            )

        number_rows = conn.execute(
            """
            SELECT group_id, work_id, public_number
            FROM group_work_numbers
            WHERE group_id = ?
            """,
            (group_id,),
        ).fetchall()
        number_by_work = {row["work_id"]: row["public_number"] for row in number_rows}
        work_by_number = {
            row["public_number"]: row["work_id"] for row in number_rows
        }

        for entry in entries:
            work_id = entry["work_id"]
            public_number = entry["public_number"]
            old_number = number_by_work.get(work_id)
            if old_number is not None and old_number != public_number:
                raise ConflictError(
                    f"作品 {work_id} 在本团已有公开编号 {old_number}，不能改为 {public_number}",
                    {
                        "work_id": work_id,
                        "existing_work_number": old_number,
                        "requested_work_number": public_number,
                    },
                )
            owner_work = work_by_number.get(public_number)
            if owner_work is not None and owner_work != work_id:
                raise ConflictError(
                    f"公开编号 {public_number} 已分配给另一件作品",
                    {
                        "work_number": public_number,
                        "existing_work_id": owner_work,
                        "requested_work_id": work_id,
                    },
                )

        invalid_tags: list[dict] = []
        for entry in entries:
            true_author_id = work_map[entry["work_id"]]["author_id"]
            required = {
                (tag["category"], tag["value"]) for tag in entry["tags"]
            }
            missing = required - author_tags.get(true_author_id, set())
            if missing:
                invalid_tags.append(
                    {
                        "work_id": entry["work_id"],
                        "work_number": entry["public_number"],
                        "author_id": true_author_id,
                        "invalid_tags": tag_dicts(sorted(missing)),
                    }
                )
        if invalid_tags:
            raise ValidationError(
                "每件作品选择的标签必须来自该作品的真实作者",
                {"invalid_tags": invalid_tags},
            )

        authorization_failures: list[dict] = []
        for entry in entries:
            if not entry["named"]:
                continue
            author_id = entry["attributed_author_id"]
            grant = conn.execute(
                """
                SELECT active FROM author_group_grants
                WHERE author_id = ? AND group_id = ?
                """,
                (author_id, group_id),
            ).fetchone()
            if grant is None or not bool(grant["active"]):
                authorization_failures.append(
                    {
                        "work_id": entry["work_id"],
                        "work_number": entry["public_number"],
                        "author_id": author_id,
                        "reason": "NO_CURRENT_AUTHORIZATION",
                    }
                )

        facts = load_group_facts(conn, group_id)
        merge_proposed_facts(facts, entries)
        evaluation = evaluate_knowledge(
            sorted(author_names.keys()), author_tags, facts
        )

        failed_works: list[dict] = []
        for item in evaluation["works"]:
            if item["attributed"]:
                continue
            if item["possible_author_count"] < 2:
                work_id = item["work_id"]
                work_number = number_by_work.get(work_id) or sorted(
                    facts[work_id]["numbers"]
                )[0]
                failed_works.append(
                    {
                        "work_id": work_id,
                        "work_number": work_number,
                        "possible_author_count": item["possible_author_count"],
                        "possible_author_ids": item["possible_author_ids"],
                        "possible_author_names": [
                            author_names.get(author_id, author_id)
                            for author_id in item["possible_author_ids"]
                        ],
                    }
                )

        now = now_iso()

        if authorization_failures or failed_works or not evaluation["consistent"]:
            if authorization_failures:
                reason = "AUTHORIZATION_REQUIRED"
                message = (
                    "整批刊发被拒绝：指定实名的作品缺少作者对本团的当前署名授权"
                )
                failed_numbers = [
                    item["work_number"] for item in authorization_failures
                ]
            elif not evaluation["consistent"]:
                reason = "KNOWLEDGE_CONFLICT"
                message = "整批刊发被拒绝：已知事实与一对一作者分配不一致"
                failed_numbers = [item["work_number"] for item in failed_works]
            else:
                reason = "PRIVACY_CHECK_FAILED"
                message = (
                    "整批刊发被拒绝：下列已展示但从未署名的作品，"
                    "在所有相符分配中可能作者少于两位"
                )
                failed_numbers = [item["work_number"] for item in failed_works]

            order_seq = add_event(
                conn,
                "publication_rejected",
                group_id=group_id,
                request_id=request_id,
                detail={
                    "reason": reason,
                    "authorization_failures": authorization_failures,
                    "failed_works": failed_works,
                    "failed_work_numbers": failed_numbers,
                },
            )
            response = {
                "request_id": request_id,
                "status": "rejected",
                "group_id": group_id,
                "reason": reason,
                "message": message,
                "failed_work_numbers": failed_numbers,
                "authorization_failures": authorization_failures,
                "failed_works": failed_works,
                "order_seq": order_seq,
                "checked_knowledge_works": len(evaluation["works"]),
            }
            conn.execute(
                """
                INSERT INTO publication_requests(
                    request_id, group_id, payload_hash, status, http_status,
                    response_json, issue_id, created_at, updated_at
                ) VALUES (?, ?, ?, 'rejected', 422, ?, NULL, ?, ?)
                """,
                (
                    request_id,
                    group_id,
                    payload_hash,
                    json.dumps(response, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT")
            return 422, response, {"X-Request-Id": request_id}

        issue_id = new_id("issue")
        issue_number_row = conn.execute(
            "SELECT COALESCE(MAX(issue_number), 0) + 1 AS next_number "
            "FROM issues WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        issue_number = int(issue_number_row["next_number"])
        order_seq = add_event(
            conn,
            "catalog_published",
            group_id=group_id,
            request_id=request_id,
            issue_id=issue_id,
            detail={
                "issue_number": issue_number,
                "entries": entries,
                "privacy_checked_works": len(evaluation["works"]),
            },
        )

        conn.execute(
            """
            INSERT INTO issues(
                issue_id, group_id, request_id, issue_number, order_seq,
                available, created_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                issue_id,
                group_id,
                request_id,
                issue_number,
                order_seq,
                now,
                json.dumps(
                    {"request_id": request_id, "entries": entries},
                    ensure_ascii=False,
                ),
            ),
        )

        for position, entry in enumerate(entries, start=1):
            conn.execute(
                """
                INSERT INTO issue_entries(
                    issue_id, group_id, work_id, public_number, tags_json,
                    attributed, attributed_author_id, entry_position, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    issue_id,
                    group_id,
                    entry["work_id"],
                    entry["public_number"],
                    json.dumps(entry["tags"], ensure_ascii=False),
                    1 if entry["named"] else 0,
                    entry["attributed_author_id"] if entry["named"] else None,
                    position,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO group_work_numbers(
                    group_id, work_id, public_number, created_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id, work_id) DO UPDATE SET
                    public_number = excluded.public_number
                """,
                (group_id, entry["work_id"], entry["public_number"], now),
            )

        response_entries = [
            {
                "work_id": entry["work_id"],
                "work_number": entry["public_number"],
                "tags": entry["tags"],
                "named": entry["named"],
                "attributed_author_id": (
                    entry["attributed_author_id"] if entry["named"] else None
                ),
            }
            for entry in entries
        ]
        response = {
            "request_id": request_id,
            "status": "accepted",
            "group_id": group_id,
            "issue_id": issue_id,
            "issue_number": issue_number,
            "order_seq": order_seq,
            "available": True,
            "entries": response_entries,
            "message": "整批刊发成功；该团后续判断已包含本批事实。",
        }
        conn.execute(
            """
            INSERT INTO publication_requests(
                request_id, group_id, payload_hash, status, http_status,
                response_json, issue_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'accepted', 201, ?, ?, ?, ?)
            """,
            (
                request_id,
                group_id,
                payload_hash,
                json.dumps(response, ensure_ascii=False),
                issue_id,
                now,
                now,
            ),
        )
        conn.execute("COMMIT")
        return 201, response, {"X-Request-Id": request_id}

    except ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def preview_catalog(conn: sqlite3.Connection, group_id: str, body: dict) -> dict:
    """不落库的刊发前推演：返回与正式刊发相同的知识检查结果。"""
    if not ID_RE.match(group_id):
        raise ValidationError("group_id 非法")
    entries = normalize_publish_entries(body)

    group = conn.execute(
        "SELECT * FROM groups WHERE group_id = ?", (group_id,)
    ).fetchone()
    if group is None:
        raise NotFoundError(f"参观团不存在: {group_id}")
    exhibition = conn.execute(
        "SELECT * FROM exhibition WHERE id = 1"
    ).fetchone()
    if exhibition is None or exhibition["status"] != "open":
        raise ConflictError("展览尚未开馆，不能预览刊发")

    work_map: dict[str, sqlite3.Row] = {}
    for entry in entries:
        row = conn.execute(
            "SELECT w.*, a.display_name AS author_name "
            "FROM works w JOIN authors a ON a.author_id = w.author_id "
            "WHERE w.work_id = ?",
            (entry["work_id"],),
        ).fetchone()
        if row is None:
            raise ValidationError(
                f"作品未在开馆前登记: {entry['work_id']}",
                {"work_id": entry["work_id"], "work_number": entry["public_number"]},
            )
        work_map[entry["work_id"]] = row
        if entry["named"]:
            entry["attributed_author_id"] = row["author_id"]

    author_tags: dict[str, set[tuple[str, str]]] = {}
    author_names: dict[str, str] = {}
    for row in conn.execute("SELECT author_id, display_name FROM authors"):
        author_names[row["author_id"]] = row["display_name"]
        author_tags.setdefault(row["author_id"], set())
    for row in conn.execute(
        "SELECT author_id, tag_category, tag_value FROM author_tags"
    ):
        author_tags.setdefault(row["author_id"], set()).add(
            (row["tag_category"], row["tag_value"])
        )

    number_rows = conn.execute(
        "SELECT work_id, public_number FROM group_work_numbers WHERE group_id = ?",
        (group_id,),
    ).fetchall()
    number_by_work = {row["work_id"]: row["public_number"] for row in number_rows}
    for entry in entries:
        number_by_work.setdefault(entry["work_id"], entry["public_number"])

    authorization_failures: list[dict] = []
    for entry in entries:
        if not entry["named"]:
            continue
        author_id = entry["attributed_author_id"]
        grant = conn.execute(
            "SELECT active FROM author_group_grants WHERE author_id = ? AND group_id = ?",
            (author_id, group_id),
        ).fetchone()
        if grant is None or not bool(grant["active"]):
            authorization_failures.append(
                {
                    "work_id": entry["work_id"],
                    "work_number": entry["public_number"],
                    "author_id": author_id,
                    "reason": "NO_CURRENT_AUTHORIZATION",
                }
            )

    facts = load_group_facts(conn, group_id)
    merge_proposed_facts(facts, entries)
    evaluation = evaluate_knowledge(
        sorted(author_names.keys()), author_tags, facts
    )

    works_preview = []
    failed_numbers: list[str] = []
    for item in evaluation["works"]:
        work_number = number_by_work.get(item["work_id"], "")
        enriched = {
            **item,
            "work_number": work_number,
            "possible_author_names": [
                author_names.get(author_id, author_id)
                for author_id in item["possible_author_ids"]
            ],
        }
        works_preview.append(enriched)
        if (
            not item["attributed"]
            and item["possible_author_count"] < 2
            and work_number
        ):
            failed_numbers.append(work_number)

    return {
        "group_id": group_id,
        "would_accept": (
            not authorization_failures
            and not failed_numbers
            and evaluation["consistent"]
        ),
        "authorization_failures": authorization_failures,
        "failed_work_numbers": failed_numbers,
        "evaluation": {"consistent": evaluation["consistent"], "works": works_preview},
        "entries": entries,
    }


def set_issue_visibility(
    conn: sqlite3.Connection,
    group_id: str,
    issue_id: str,
    available: bool,
) -> dict:
    with write_transaction(conn):
        issue = conn.execute(
            "SELECT * FROM issues WHERE issue_id = ? AND group_id = ?",
            (issue_id, group_id),
        ).fetchone()
        if issue is None:
            raise NotFoundError(f"刊次不存在: {issue_id}")
        conn.execute(
            "UPDATE issues SET available = ? WHERE issue_id = ?",
            (1 if available else 0, issue_id),
        )
        order_seq = add_event(
            conn,
            "issue_visibility_changed",
            group_id=group_id,
            issue_id=issue_id,
            detail={"available": bool(available)},
        )
    return {
        "issue_id": issue_id,
        "group_id": group_id,
        "issue_number": issue["issue_number"],
        "available": bool(available),
        "order_seq": order_seq,
        "message": (
            "刊次已停止向团员提供；其历史标签和署名仍参与后续刊发判断。"
            if not available
            else "刊次已恢复向团员提供。"
        ),
    }


def group_roster(conn: sqlite3.Connection, group_id: str) -> dict:
    group = conn.execute(
        "SELECT * FROM groups WHERE group_id = ?", (group_id,)
    ).fetchone()
    if group is None:
        raise NotFoundError(f"参观团不存在: {group_id}")
    exhibition = conn.execute(
        "SELECT title, status FROM exhibition WHERE id = 1"
    ).fetchone()
    authors = conn.execute(
        "SELECT author_id, display_name FROM authors ORDER BY author_id"
    ).fetchall()
    roster = []
    for author in authors:
        tags = conn.execute(
            """
            SELECT tag_category, tag_value FROM author_tags
            WHERE author_id = ? ORDER BY tag_category, tag_value
            """,
            (author["author_id"],),
        ).fetchall()
        roster.append(
            {
                "author_id": author["author_id"],
                "name": author["display_name"],
                "tags": [
                    {"category": row["tag_category"], "value": row["tag_value"]}
                    for row in tags
                ],
            }
        )
    return {
        "group_id": group_id,
        "group_name": group["name"],
        "exhibition_title": exhibition["title"] if exhibition else None,
        "exhibition_status": exhibition["status"] if exhibition else None,
        "roster": roster,
        "note": "公开名册；每位作者恰好对应一件作品，但本接口不提供馆员真实对应表。",
    }


def issue_to_group_dict(conn: sqlite3.Connection, issue: sqlite3.Row) -> dict:
    entries = conn.execute(
        """
        SELECT e.public_number, e.tags_json, e.attributed,
               e.attributed_author_id, a.display_name AS author_name
        FROM issue_entries e
        LEFT JOIN authors a ON a.author_id = e.attributed_author_id
        WHERE e.issue_id = ?
        ORDER BY e.entry_position, e.id
        """,
        (issue["issue_id"],),
    ).fetchall()
    return {
        "issue_id": issue["issue_id"],
        "issue_number": issue["issue_number"],
        "published_at": issue["created_at"],
        "entries": [
            {
                "work_number": row["public_number"],
                "tags": [
                    {"category": tag["category"], "value": tag["value"]}
                    for tag in json.loads(row["tags_json"])
                ],
                "named": bool(row["attributed"]),
                "author_name": row["author_name"] if row["attributed"] else None,
            }
            for row in entries
        ],
    }


def list_group_issues(conn: sqlite3.Connection, group_id: str) -> dict:
    rows = conn.execute(
        """
        SELECT * FROM issues
        WHERE group_id = ? AND available = 1
        ORDER BY issue_number, order_seq
        """,
        (group_id,),
    ).fetchall()
    return {
        "group_id": group_id,
        "issues": [issue_to_group_dict(conn, row) for row in rows],
    }


def get_group_issue(
    conn: sqlite3.Connection, group_id: str, issue_id: str
) -> dict:
    issue = conn.execute(
        "SELECT * FROM issues WHERE issue_id = ? AND group_id = ?",
        (issue_id, group_id),
    ).fetchone()
    if issue is None or not bool(issue["available"]):
        raise NotFoundError("刊次不存在或已停止提供")
    return issue_to_group_dict(conn, issue)


def author_me(conn: sqlite3.Connection, author_id: str) -> dict:
    author = conn.execute(
        "SELECT * FROM authors WHERE author_id = ?", (author_id,)
    ).fetchone()
    if author is None:
        raise NotFoundError("作者不存在")
    tags = conn.execute(
        """
        SELECT tag_category, tag_value FROM author_tags
        WHERE author_id = ? ORDER BY tag_category, tag_value
        """,
        (author_id,),
    ).fetchall()
    grants = conn.execute(
        """
        SELECT g.group_id, g.name AS group_name, gr.active,
               gr.granted_at, gr.revoked_at, gr.updated_at
        FROM author_group_grants gr
        JOIN groups g ON g.group_id = gr.group_id
        WHERE gr.author_id = ?
        ORDER BY gr.updated_at DESC, g.group_id
        """,
        (author_id,),
    ).fetchall()
    return {
        "author_id": author["author_id"],
        "name": author["display_name"],
        "tags": [
            {"category": row["tag_category"], "value": row["tag_value"]}
            for row in tags
        ],
        "authorizations": [
            {
                "group_id": row["group_id"],
                "group_name": row["group_name"],
                "active": bool(row["active"]),
                "granted_at": row["granted_at"],
                "revoked_at": row["revoked_at"],
                "updated_at": row["updated_at"],
            }
            for row in grants
        ],
    }


def admin_exhibition(conn: sqlite3.Connection) -> dict:
    exhibition = conn.execute(
        "SELECT * FROM exhibition WHERE id = 1"
    ).fetchone()
    authors = conn.execute(
        "SELECT author_id, display_name, created_at FROM authors ORDER BY author_id"
    ).fetchall()
    author_payload = []
    for author in authors:
        tags = conn.execute(
            """
            SELECT tag_category, tag_value FROM author_tags
            WHERE author_id = ? ORDER BY tag_category, tag_value
            """,
            (author["author_id"],),
        ).fetchall()
        works = conn.execute(
            "SELECT work_id, title FROM works WHERE author_id = ?",
            (author["author_id"],),
        ).fetchall()
        author_payload.append(
            {
                "author_id": author["author_id"],
                "name": author["display_name"],
                "tags": [
                    {"category": row["tag_category"], "value": row["tag_value"]}
                    for row in tags
                ],
                "works": [dict(row) for row in works],
            }
        )
    groups = conn.execute(
        """
        SELECT g.group_id, g.name, g.created_at,
               (SELECT COUNT(*) FROM issues i WHERE i.group_id = g.group_id) AS issue_count,
               (SELECT COUNT(*) FROM issues i WHERE i.group_id = g.group_id AND i.available = 1) AS available_issue_count
        FROM groups g ORDER BY g.group_id
        """
    ).fetchall()
    all_works = conn.execute(
        """
        SELECT w.work_id, w.title, w.author_id, a.display_name AS author_name
        FROM works w JOIN authors a ON a.author_id = w.author_id
        ORDER BY w.work_id
        """
    ).fetchall()
    return {
        "exhibition": dict(exhibition) if exhibition else None,
        "roster": author_payload,
        "mapping": [dict(row) for row in all_works],
        "groups": [dict(row) for row in groups],
    }


def list_events(
    conn: sqlite3.Connection, group_id: str | None, limit: int
) -> dict:
    limit = max(1, min(limit, 500))
    if group_id:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM events WHERE group_id = ?
                ORDER BY seq DESC LIMIT ?
            ) ORDER BY seq ASC
            """,
            (group_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM events ORDER BY seq DESC LIMIT ?
            ) ORDER BY seq ASC
            """,
            (limit,),
        ).fetchall()
    events = []
    for row in rows:
        event = dict(row)
        event["detail"] = json.loads(event.pop("detail_json"))
        events.append(event)
    return {"events": events}


def get_publication_request(conn: sqlite3.Connection, request_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM publication_requests WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"请求编号不存在: {request_id}")
    result = dict(row)
    result["response"] = json.loads(result.pop("response_json"))
    return result


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class CatalogHandler(BaseHTTPRequestHandler):
    db_path: str = "catalog.db"
    protocol_version = "HTTP/1.1"

    server_version = "CatalogService/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(
            f"[{self.log_date_time_string()}] {fmt % args}\n"
        )

    def _send(
        self,
        status: int,
        payload: object,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, indent=2, default=str
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _send_api_error(self, error: ApiError) -> None:
        self._send(
            error.status,
            {
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "details": error.details,
                }
            },
        )

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise ValidationError("Content-Length 非法") from exc
        if length < 0:
            raise ValidationError("Content-Length 非法")
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "请求体过大")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("请求体必须是 UTF-8 编码的合法 JSON") from exc
        if not isinstance(data, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            conn = connect(self.db_path)
        except Exception:
            traceback.print_exc()
            self._send(
                500,
                {"error": {"code": "DATABASE_ERROR", "message": "无法打开数据库"}},
            )
            return
        try:
            self.route(conn, method, path, parse_qs(parsed.query))
        except ApiError as error:
            self._send_api_error(error)
        except Exception:
            traceback.print_exc()
            try:
                self._send(
                    500,
                    {
                        "error": {
                            "code": "INTERNAL_ERROR",
                            "message": "服务内部错误，详见服务日志",
                        }
                    },
                )
            except Exception:
                pass
        finally:
            conn.close()

    def route(
        self,
        conn: sqlite3.Connection,
        method: str,
        path: str,
        query: dict[str, list[str]],
    ) -> None:
        if method == "GET" and path == "/health":
            self._send(
                200,
                {
                    "ok": True,
                    "service": "youth-craft-catalog",
                    "time": now_iso(),
                    "sqlite": sqlite3.sqlite_version,
                },
            )
            return

        # Librarian setup and administration.
        if path == "/api/admin/exhibition/setup" and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(200, setup_exhibition(conn, body))
            return

        if path == "/api/admin/exhibition/open" and method == "POST":
            authenticate(conn, self, "librarian")
            self._read_json()
            self._send(200, open_exhibition(conn))
            return

        if path == "/api/admin/groups" and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(201, create_group(conn, body))
            return

        if path == "/api/admin/tokens" and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(201, create_token(conn, body))
            return

        if path == "/api/admin/exhibition" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, admin_exhibition(conn))
            return

        if path == "/api/admin/mapping" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, admin_exhibition(conn))
            return

        if path == "/api/admin/events" and method == "GET":
            authenticate(conn, self, "librarian")
            group_id = query.get("group_id", [None])[0]
            try:
                limit = int(query.get("limit", ["100"])[0])
            except ValueError:
                raise ValidationError("limit 必须是整数")
            self._send(200, list_events(conn, group_id, limit))
            return

        request_match = re.fullmatch(
            r"/api/admin/publication-requests/([^/]+)", path
        )
        if request_match and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(
                200,
                get_publication_request(conn, request_match.group(1)),
            )
            return

        publish_match = re.fullmatch(
            r"/api/admin/groups/([^/]+)/issues", path
        )
        if publish_match and method == "POST":
            authenticate(conn, self, "librarian")
            group_id = publish_match.group(1)
            body = self._read_json()
            request_id = extract_request_id(self, body)
            status, response, headers = publish_catalog(
                conn, group_id, body, request_id
            )
            self._send(status, response, headers)
            return

        preview_match = re.fullmatch(
            r"/api/admin/groups/([^/]+)/preview", path
        )
        if preview_match and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(
                200,
                preview_catalog(conn, preview_match.group(1), body),
            )
            return

        visibility_match = re.fullmatch(
            r"/api/admin/groups/([^/]+)/issues/([^/]+)/visibility", path
        )
        if visibility_match and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            available = bool(body.get("available", True))
            result = set_issue_visibility(
                conn,
                visibility_match.group(1),
                visibility_match.group(2),
                available,
            )
            self._send(200, result)
            return

        hide_match = re.fullmatch(
            r"/api/admin/groups/([^/]+)/issues/([^/]+)/hide", path
        )
        if hide_match and method == "POST":
            authenticate(conn, self, "librarian")
            self._read_json()
            result = set_issue_visibility(
                conn, hide_match.group(1), hide_match.group(2), False
            )
            self._send(200, result)
            return

        # Author self-service.
        if path == "/api/authors/me" and method == "GET":
            token_row = authenticate(conn, self, "author")
            self._send(200, author_me(conn, token_row["author_id"]))
            return

        if path == "/api/authors/me/authorizations" and method == "PUT":
            token_row = authenticate(conn, self, "author")
            body = self._read_json()
            group_id = str(body.get("group_id", "")).strip()
            active = bool(body.get("active", True))
            self._send(
                200,
                set_author_authorization(
                    conn, token_row["author_id"], group_id, active
                ),
            )
            return

        revoke_match = re.fullmatch(
            r"/api/authors/me/authorizations/([^/]+)/revoke", path
        )
        if revoke_match and method == "POST":
            token_row = authenticate(conn, self, "author")
            self._read_json()
            self._send(
                200,
                set_author_authorization(
                    conn, token_row["author_id"], revoke_match.group(1), False
                ),
            )
            return

        grant_match = re.fullmatch(
            r"/api/authors/me/authorizations/([^/]+)/grant", path
        )
        if grant_match and method == "POST":
            token_row = authenticate(conn, self, "author")
            self._read_json()
            self._send(
                200,
                set_author_authorization(
                    conn, token_row["author_id"], grant_match.group(1), True
                ),
            )
            return

        # Group-facing endpoints. Token group is authoritative; path has no group.
        if path == "/api/groups/me/roster" and method == "GET":
            token_row = authenticate(conn, self, "group")
            self._send(200, group_roster(conn, token_row["group_id"]))
            return

        if path == "/api/groups/me/issues" and method == "GET":
            token_row = authenticate(conn, self, "group")
            self._send(200, list_group_issues(conn, token_row["group_id"]))
            return

        group_issue_match = re.fullmatch(
            r"/api/groups/me/issues/([^/]+)", path
        )
        if group_issue_match and method == "GET":
            token_row = authenticate(conn, self, "group")
            self._send(
                200,
                get_group_issue(
                    conn, token_row["group_id"], group_issue_match.group(1)
                ),
            )
            return

        raise NotFoundError(f"未知接口: {method} {path}")


def create_server(
    db_path: str | Path,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    init_db(db_path)
    handler_type = type(
        "ConfiguredCatalogHandler",
        (CatalogHandler,),
        {"db_path": str(db_path)},
    )
    server = ThreadingHTTPServer((host, port), handler_type)
    server.daemon_threads = True
    return server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="青少年工艺联展图录刊发后端（Python + SQLite）"
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("CATALOG_DB", "catalog.db"),
        help="SQLite 数据库路径（默认 catalog.db 或 CATALOG_DB）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=8080, help="监听端口")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["serve", "init-db"],
        default="serve",
        help="serve=启动服务（默认）；init-db=仅初始化数据库",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = Path(args.db)
    init_db(db_path)

    if args.command == "init-db":
        print(f"已初始化 SQLite 数据库: {db_path.resolve()}")
        print(f"本地馆员令牌: {DEFAULT_LIBRARIAN_TOKEN}")
        return 0

    server = create_server(db_path, args.host, args.port)
    actual_host, actual_port = server.server_address[:2]
    print(
        f"青少年工艺联展图录服务已启动: http://{actual_host}:{actual_port}",
        flush=True,
    )
    print(f"数据库: {db_path.resolve()}", flush=True)
    print(f"本地馆员令牌: {DEFAULT_LIBRARIAN_TOKEN}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n收到中断信号，正在停止服务...", flush=True)
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
