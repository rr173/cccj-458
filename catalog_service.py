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

# 以脚本方式（python3 /path/catalog_service.py）启动时，本模块名是 __main__；
# 而 admission_service 通过 `import catalog_service` 导入会得到另一份模块对象，
# 造成两个 ApiError 类身份不同、异常无法被 except 捕获。这里登记别名，
# 让两种导入路径指向同一个已加载模块。
if __name__ == "__main__":
    sys.modules.setdefault("catalog_service", sys.modules[__name__])

# 以脚本方式启动时，sys.path[0] 是脚本所在目录；再显式补一次，
# 保证同目录的 admission_service 可被懒加载导入。
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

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
    role TEXT NOT NULL CHECK (role IN ('librarian', 'author', 'group', 'venue')),
    author_id TEXT REFERENCES authors(author_id),
    group_id TEXT REFERENCES groups(group_id),
    venue_id TEXT REFERENCES venues(venue_id),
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

-- ---------------------------------------------------------------------------
-- 巡展物流：场馆、作品登记、纸单交接上报、争议裁决、外运放行凭据
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS venues (
    venue_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 参加巡展的作品登记：物流编号、起始场馆、起始入库单号。
CREATE TABLE IF NOT EXISTS tour_works (
    work_id TEXT PRIMARY KEY REFERENCES works(work_id),
    logistics_number TEXT NOT NULL UNIQUE,
    start_venue_id TEXT NOT NULL REFERENCES venues(venue_id),
    intake_number TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

-- 各场馆对纸单交接的原始上报。交接以 (发出场馆, 纸单号) 共同识别；
-- 同一场馆就同一编号原样补报返回原凭据，改内容重报被唯一约束下的哈希比对拒绝。
CREATE TABLE IF NOT EXISTS handoff_reports (
    report_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    reporter_venue_id TEXT NOT NULL REFERENCES venues(venue_id),
    sender_venue_id TEXT NOT NULL REFERENCES venues(venue_id),
    paper_number TEXT NOT NULL,
    destination_venue_id TEXT NOT NULL REFERENCES venues(venue_id),
    predecessor_ref TEXT,
    report_kind TEXT NOT NULL CHECK (report_kind IN ('sender', 'receiver')),
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL,
    UNIQUE (reporter_venue_id, sender_venue_id, paper_number)
);

CREATE INDEX IF NOT EXISTS idx_handoff_work ON handoff_reports(work_id);
CREATE INDEX IF NOT EXISTS idx_handoff_work_paper
    ON handoff_reports(work_id, paper_number);
CREATE INDEX IF NOT EXISTS idx_handoff_reporter ON handoff_reports(reporter_venue_id);

-- 争议裁决：在某个前序节点下只承认选中的纸单去向。
CREATE TABLE IF NOT EXISTS handoff_adjudications (
    adjudication_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    node_ref TEXT NOT NULL,
    chosen_paper_number TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL,
    UNIQUE (work_id, node_ref)
);

-- 外运放行凭据。active=待用；路径变化或进入争议立即置 voided 且不恢复；
-- redeemed 为已核销事实，永久保留。
CREATE TABLE IF NOT EXISTS release_permits (
    permit_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    custodian_venue_id TEXT NOT NULL REFERENCES venues(venue_id),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'voided', 'redeemed')),
    path_fingerprint TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    issued_seq INTEGER NOT NULL,
    voided_at TEXT,
    voided_seq INTEGER,
    void_reason TEXT,
    redeemed_at TEXT,
    redeemed_seq INTEGER
);

CREATE INDEX IF NOT EXISTS idx_permits_work ON release_permits(work_id, status);
CREATE INDEX IF NOT EXISTS idx_permits_venue ON release_permits(custodian_venue_id);

-- ---------------------------------------------------------------------------
-- 受潮隔离：确定受潮记录、衬垫转用记录（含时间范围订正历史）、检查干燥记录
-- 领域推理见 moisture_service.py；所有时间均为 UTC 整数分钟。
-- ---------------------------------------------------------------------------

-- 确定受潮事实：作品在某个精确分钟被确认受潮。
CREATE TABLE IF NOT EXISTS moisture_damp_records (
    record_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    minute INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_moisture_damp_work
    ON moisture_damp_records(work_id, minute);

-- 衬垫转用记录：一条记录只描述一次转用；时间为首尾均包含的分钟范围。
-- original_* 永久保留首次登记范围；current_* 为最新订正后的有效范围。
CREATE TABLE IF NOT EXISTS padding_transfers (
    transfer_id TEXT PRIMARY KEY,
    source_work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    target_work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    range_start INTEGER NOT NULL,
    range_end INTEGER NOT NULL,
    original_start INTEGER NOT NULL,
    original_end INTEGER NOT NULL,
    current_start INTEGER NOT NULL,
    current_end INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL,
    CHECK (range_start <= range_end),
    CHECK (current_start <= current_end)
);

CREATE INDEX IF NOT EXISTS idx_padding_transfers_source
    ON padding_transfers(source_work_id);
CREATE INDEX IF NOT EXISTS idx_padding_transfers_target
    ON padding_transfers(target_work_id);

-- 转用范围订正：每条订正有独立唯一编号，只能把当前范围收窄；全部版本可核查。
CREATE TABLE IF NOT EXISTS padding_transfer_corrections (
    correction_id TEXT PRIMARY KEY,
    transfer_id TEXT NOT NULL REFERENCES padding_transfers(transfer_id),
    new_start INTEGER NOT NULL,
    new_end INTEGER NOT NULL,
    previous_start INTEGER NOT NULL,
    previous_end INTEGER NOT NULL,
    reason TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL,
    CHECK (new_start <= new_end)
);

CREATE INDEX IF NOT EXISTS idx_padding_corrections_transfer
    ON padding_transfer_corrections(transfer_id, order_seq);

-- 检查与干燥处理完成事实：作品在某个精确分钟完成干燥，解除当时已存在的受潮。
CREATE TABLE IF NOT EXISTS moisture_dry_records (
    record_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES tour_works(work_id),
    minute INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_moisture_dry_work
    ON moisture_dry_records(work_id, minute);

-- ---------------------------------------------------------------------------
-- 入场域：场次、参观团整团预约、入场台分批授权与断网流水补传
-- （表结构与领域逻辑见 admission_service.py）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS adm_sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS adm_stations (
    station_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

-- 入场台办理令牌。复用 tokens 的 venue 角色承载认证，但 tokens.venue_id
-- 外键指向物流 venues 表，入场台身份另由本表映射。
CREATE TABLE IF NOT EXISTS adm_station_tokens (
    token TEXT PRIMARY KEY,
    station_id TEXT NOT NULL REFERENCES adm_stations(station_id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS adm_batches (
    batch_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES adm_sessions(session_id),
    station_id TEXT NOT NULL REFERENCES adm_stations(station_id),
    quota INTEGER NOT NULL CHECK (quota > 0),
    signed_secret TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'closed')),
    closed_seq INTEGER,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_adm_batches_session ON adm_batches(session_id);
CREATE INDEX IF NOT EXISTS idx_adm_batches_station ON adm_batches(station_id);

CREATE TABLE IF NOT EXISTS adm_bookings (
    booking_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES adm_sessions(session_id),
    group_id TEXT NOT NULL,
    party_size INTEGER NOT NULL CHECK (party_size > 0),
    status TEXT NOT NULL CHECK (status IN ('confirmed', 'cancelled')),
    request_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    confirmed_seq INTEGER NOT NULL,
    cancelled_seq INTEGER
);

CREATE INDEX IF NOT EXISTS idx_adm_bookings_session
    ON adm_bookings(session_id, status);
CREATE INDEX IF NOT EXISTS idx_adm_bookings_group
    ON adm_bookings(group_id, status);

CREATE TABLE IF NOT EXISTS adm_station_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES adm_batches(batch_id),
    station_id TEXT NOT NULL,
    local_seq INTEGER NOT NULL,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('admission', 'return')),
    people INTEGER NOT NULL CHECK (people >= 0),
    admitted_snapshot INTEGER,
    returned_snapshot INTEGER,
    is_final INTEGER NOT NULL DEFAULT 0 CHECK (is_final IN (0, 1)),
    all_serials_json TEXT,
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_seq INTEGER NOT NULL,
    UNIQUE (batch_id, local_seq)
);

CREATE INDEX IF NOT EXISTS idx_adm_events_batch ON adm_station_events(batch_id);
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
        # 老版本 tokens 表没有 venue 角色和 venue_id 列；在空引用下重建即可，
        # tokens 不被任何外键引用，无需关闭 foreign_keys。
        token_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(tokens)").fetchall()
        }
        need_token_migration = bool(token_columns) and "venue_id" not in token_columns
        if need_token_migration:
            conn.executescript(
                """
                ALTER TABLE tokens RENAME TO tokens_legacy;
                CREATE TABLE tokens (
                    token TEXT PRIMARY KEY,
                    role TEXT NOT NULL
                        CHECK (role IN ('librarian', 'author', 'group', 'venue')),
                    author_id TEXT REFERENCES authors(author_id),
                    group_id TEXT REFERENCES groups(group_id),
                    venue_id TEXT REFERENCES venues(venue_id),
                    label TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                INSERT INTO tokens(token, role, author_id, group_id, venue_id,
                                   label, created_at)
                SELECT token, role, author_id, group_id, NULL, label, created_at
                FROM tokens_legacy;
                DROP TABLE tokens_legacy;
                """
            )
        conn.executescript(SCHEMA)
        # 入场域结班单完整流水号清单是后加列，旧库手动补齐。
        adm_event_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(adm_station_events)"
            ).fetchall()
        }
        if adm_event_columns and "all_serials_json" not in adm_event_columns:
            conn.execute(
                "ALTER TABLE adm_station_events ADD COLUMN all_serials_json TEXT"
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO tokens(token, role, label, created_at)
            VALUES (?, 'librarian', '本地演示馆员令牌', ?)
            """,
            (DEFAULT_LIBRARIAN_TOKEN, now_iso()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '3')"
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


def _authenticate_any(
    handler: BaseHTTPRequestHandler,
    conn: sqlite3.Connection,
    roles: tuple[str, ...],
) -> sqlite3.Row:
    token = bearer_token(handler)
    if not token:
        raise ApiError(401, "UNAUTHENTICATED", "缺少 Bearer 访问令牌")
    row = conn.execute(
        "SELECT * FROM tokens WHERE token = ?", (token,)
    ).fetchone()
    if row is None:
        raise ApiError(401, "INVALID_TOKEN", "访问令牌无效")
    if row["role"] not in roles:
        raise ApiError(
            403,
            "FORBIDDEN",
            f"该接口需要以下角色之一: {', '.join(roles)}",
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
    if role not in ("librarian", "author", "group", "venue"):
        raise ValidationError("role 必须是 librarian、author、group 或 venue")
    author_id = str(body.get("author_id", "")).strip() or None
    group_id = str(body.get("group_id", "")).strip() or None
    venue_id = str(body.get("venue_id", "")).strip() or None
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
    if role == "venue":
        if not venue_id:
            raise ValidationError("venue 令牌需要 venue_id")
        venue = conn.execute(
            "SELECT 1 FROM venues WHERE venue_id = ?", (venue_id,)
        ).fetchone()
        if venue is None:
            raise NotFoundError(f"场馆不存在: {venue_id}")

    token = f"{role[:3]}_" + secrets.token_urlsafe(24)
    now = now_iso()
    with write_transaction(conn):
        conn.execute(
            """
            INSERT INTO tokens(token, role, author_id, group_id, venue_id,
                               label, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (token, role, author_id, group_id, venue_id, label, now),
        )
    return {
        "token": token,
        "role": role,
        "author_id": author_id,
        "group_id": group_id,
        "venue_id": venue_id,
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
# 巡展物流：场馆登记、纸单交接、保管推理、争议裁决、外运放行
# ---------------------------------------------------------------------------


INTAKE_PREFIX = "intake:"
HANDOFF_PREFIX = "handoff:"


def intake_node_ref(intake_number: str) -> str:
    return f"{INTAKE_PREFIX}{intake_number}"


def handoff_node_ref(paper_number: str) -> str:
    return f"{HANDOFF_PREFIX}{paper_number}"


def check_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not ID_RE.match(text):
        raise ValidationError(f"{field} 非法或缺失")
    return text


def check_number(value: object, field: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValidationError(f"{field} 不能为空")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise ValidationError(f"{field} 不能为空")
        return None
    if not NUMBER_RE.match(text):
        raise ValidationError(f"{field} 编号格式非法")
    return text


def venue_exists(conn: sqlite3.Connection, venue_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM venues WHERE venue_id = ?", (venue_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"场馆不存在: {venue_id}")
    return row


def register_venue(conn: sqlite3.Connection, body: dict) -> dict:
    venue_id = check_id(body.get("venue_id"), "venue_id")
    name = str(body.get("name") or venue_id).strip()
    if not name:
        raise ValidationError("场馆名称不能为空")
    issue_token = bool(body.get("issue_token", True))

    with write_transaction(conn):
        exists = conn.execute(
            "SELECT 1 FROM venues WHERE venue_id = ?", (venue_id,)
        ).fetchone()
        if exists:
            raise ConflictError(f"场馆已登记: {venue_id}")
        now = now_iso()
        conn.execute(
            "INSERT INTO venues(venue_id, name, created_at) VALUES (?, ?, ?)",
            (venue_id, name, now),
        )
        token = None
        if issue_token:
            token = "ven_" + secrets.token_urlsafe(24)
            conn.execute(
                """
                INSERT INTO tokens(token, role, venue_id, label, created_at)
                VALUES (?, 'venue', ?, ?, ?)
                """,
                (token, venue_id, f"场馆办理身份令牌：{name}", now),
            )
        add_event(
            conn,
            "venue_registered",
            detail={"venue_id": venue_id, "name": name, "token_issued": token is not None},
        )
    return {
        "venue_id": venue_id,
        "name": name,
        "token": token,
        "token_role": "venue" if token else None,
        "message": "场馆办理身份已登记；场馆令牌只可办理本站参与的物流单据。",
    }


def list_venues(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """
        SELECT v.venue_id, v.name, v.created_at,
               (SELECT COUNT(*) FROM tour_works t WHERE t.start_venue_id = v.venue_id)
                   AS registered_work_count,
               (SELECT COUNT(*) FROM release_permits p
                 WHERE p.custodian_venue_id = v.venue_id) AS permit_count
        FROM venues v ORDER BY v.venue_id
        """
    ).fetchall()
    return {"venues": [dict(row) for row in rows]}


def register_tour_work(conn: sqlite3.Connection, body: dict) -> dict:
    work_id = check_id(body.get("work_id"), "work_id")
    logistics_number = check_number(body.get("logistics_number"), "logistics_number")
    start_venue_id = check_id(body.get("start_venue_id"), "start_venue_id")
    intake_number = check_number(body.get("intake_number"), "intake_number")

    with write_transaction(conn):
        work = conn.execute(
            "SELECT work_id, title FROM works WHERE work_id = ?", (work_id,)
        ).fetchone()
        if work is None:
            raise NotFoundError(f"作品未在开馆前登记: {work_id}")
        venue_exists(conn, start_venue_id)
        already = conn.execute(
            "SELECT 1 FROM tour_works WHERE work_id = ?", (work_id,)
        ).fetchone()
        if already:
            raise ConflictError(f"作品已登记巡展物流: {work_id}")
        dup_logistics = conn.execute(
            "SELECT work_id FROM tour_works WHERE logistics_number = ?",
            (logistics_number,),
        ).fetchone()
        if dup_logistics:
            raise ConflictError(
                "物流编号已被另一件作品占用",
                {"logistics_number": logistics_number, "work_id": dup_logistics["work_id"]},
            )
        dup_intake = conn.execute(
            "SELECT 1 FROM tour_works WHERE intake_number = ?",
            (intake_number,),
        ).fetchone()
        if dup_intake:
            raise ConflictError(f"入库单号已存在: {intake_number}")
        now = now_iso()
        order_seq = add_event(
            conn,
            "tour_work_registered",
            detail={
                "work_id": work_id,
                "logistics_number": logistics_number,
                "start_venue_id": start_venue_id,
                "intake_number": intake_number,
            },
        )
        conn.execute(
            """
            INSERT INTO tour_works(
                work_id, logistics_number, start_venue_id, intake_number,
                registered_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (work_id, logistics_number, start_venue_id, intake_number, now, order_seq),
        )
    return {
        "work_id": work_id,
        "logistics_number": logistics_number,
        "start_venue_id": start_venue_id,
        "intake_number": intake_number,
        "intake_node_ref": intake_node_ref(intake_number),
        "custodian_venue_id": start_venue_id,
        "state": "undisputed",
        "message": "巡展物流已登记；起始入库节点即当前保管方。",
    }


def _load_tour_work(conn: sqlite3.Connection, work_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tour_works WHERE work_id = ?", (work_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"作品未登记巡展物流: {work_id}")
    return row


def _handoff_canonical(
    work_id: str,
    sender_venue_id: str,
    paper_number: str,
    destination_venue_id: str,
    predecessor_ref: str | None,
) -> str:
    return hashlib.sha256(
        canonical_json(
            {
                "work_id": work_id,
                "sender_venue_id": sender_venue_id,
                "paper_number": paper_number,
                "destination_venue_id": destination_venue_id,
                "predecessor_ref": predecessor_ref,
            }
        ).encode("utf-8")
    ).hexdigest()


def _build_handoff_matches(
    conn: sqlite3.Connection, tour_work: sqlite3.Row
) -> list[dict]:
    """把同 (发出场馆, 纸单号) 的双方上报配对，判定 match_state。"""
    rows = conn.execute(
        """
        SELECT * FROM handoff_reports
        WHERE work_id = ?
        ORDER BY order_seq, report_id
        """,
        (tour_work["work_id"],),
    ).fetchall()

    groups: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (row["sender_venue_id"], row["paper_number"])
        group = groups.setdefault(
            key,
            {
                "paper_number": row["paper_number"],
                "sender_venue_id": row["sender_venue_id"],
                "node_ref": handoff_node_ref(row["paper_number"]),
                "reports": [],
                "sender_reports": [],
                "receiver_reports": [],
            },
        )
        report = dict(row)
        group["reports"].append(report)
        if row["report_kind"] == "sender":
            group["sender_reports"].append(report)
        else:
            group["receiver_reports"].append(report)

    intake_number = tour_work["intake_number"]
    matches: list[dict] = []
    for group in groups.values():
        senders = group["sender_reports"]
        receivers = group["receiver_reports"]
        if len(senders) > 1:
            match_state = "duplicate_sender"
        elif len(receivers) > 1:
            match_state = "duplicate_receiver"
        elif senders and receivers:
            sender = senders[0]
            receiver = receivers[0]
            same_destination = (
                sender["destination_venue_id"] == receiver["destination_venue_id"]
            )
            same_predecessor = (
                (sender["predecessor_ref"] or None)
                == (receiver["predecessor_ref"] or None)
            )
            match_state = (
                "matched" if same_destination and same_predecessor else "content_conflict"
            )
        elif senders:
            match_state = "sender_only"
        else:
            match_state = "receiver_only"

        # 配对成功时以发出方纸单内容为准。
        primary = senders[0] if senders else receivers[0]
        predecessor_raw = (primary["predecessor_ref"] or "").strip() or None
        if predecessor_raw in (None, intake_number):
            predecessor_node = intake_node_ref(intake_number)
            predecessor_resolve_state = "resolved"
        else:
            same_paper = [
                other
                for other in groups.values()
                if other["paper_number"] == predecessor_raw
            ]
            if len(same_paper) > 1:
                predecessor_node = None
                predecessor_resolve_state = "ambiguous_predecessor_paper"
            elif len(same_paper) == 1:
                predecessor_node = handoff_node_ref(predecessor_raw)
                predecessor_resolve_state = "resolved"
            else:
                predecessor_node = None
                predecessor_resolve_state = "missing_predecessor"

        group.update(
            {
                "match_state": match_state,
                "destination_venue_id": primary["destination_venue_id"],
                "predecessor_ref": predecessor_raw,
                "predecessor_node_ref": predecessor_node,
                "predecessor_resolve_state": predecessor_resolve_state,
            }
        )
        matches.append(group)

    matches.sort(key=lambda item: (item["sender_venue_id"], item["paper_number"]))
    return matches


def compute_work_logistics(conn: sqlite3.Connection, work_id: str) -> dict:
    """沿入库和合格交接计算保管方、争议、有效路径与放行指纹。

    合格条件（不动点）：
      * 入库根节点始终合格；
      * 交接节点合格，当且仅当双方上报相符，且其有效前序节点合格并把保管
        交给该交接的发出方。
    某节点有两张及以上合格后继时进入争议；裁决后只沿选中后继继续，
    其余分支保留供核查。
    """
    tour_work = _load_tour_work(conn, work_id)
    root_ref = intake_node_ref(tour_work["intake_number"])
    root = {
        "node_ref": root_ref,
        "kind": "intake",
        "venue_id": tour_work["start_venue_id"],
        "paper_number": None,
    }
    matches = _build_handoff_matches(conn, tour_work)
    match_by_node = {group["node_ref"]: group for group in matches}

    # 候选后继图：只收录双方相符、前序可解析的配对。
    successors: dict[str, list[dict]] = {root_ref: []}
    for group in matches:
        successors.setdefault(group["node_ref"], [])
        group["qualified"] = False
        if group["match_state"] != "matched":
            group["qualified_reason"] = f"match_state={group['match_state']}"
            continue
        if group["predecessor_resolve_state"] != "resolved":
            group["qualified_reason"] = group["predecessor_resolve_state"]
            continue
        successors.setdefault(group["predecessor_node_ref"], []).append(group)

    # 合格性不动点：前序合格，后继才合格。
    qualified: dict[str, bool] = {root_ref: True}
    changed = True
    while changed:
        changed = False
        for predecessor_ref, children in successors.items():
            if not qualified.get(predecessor_ref):
                for child in children:
                    if qualified.get(child["node_ref"]):
                        qualified[child["node_ref"]] = False
                        child["qualified"] = False
                        child["qualified_reason"] = "predecessor_not_qualified"
                        changed = True
                continue
            for child in children:
                if not qualified.get(child["node_ref"]):
                    qualified[child["node_ref"]] = True
                    child["qualified"] = True
                    child["qualified_reason"] = "qualified"
                    changed = True

    adjudication_rows = conn.execute(
        """
        SELECT * FROM handoff_adjudications
        WHERE work_id = ? ORDER BY order_seq
        """,
        (work_id,),
    ).fetchall()
    adjudications = {
        row["node_ref"]: dict(row) for row in adjudication_rows
    }

    # 沿有效规则从根节点遍历，记录争议与裁决后的唯一去向。
    path_nodes: list[dict] = [root]
    effective_node_refs = {root_ref}
    disputes: list[dict] = []
    state = "undisputed"
    current_ref = root_ref
    current_venue = tour_work["start_venue_id"]

    while True:
        eligible = [
            child
            for child in successors.get(current_ref, [])
            if child.get("qualified")
        ]
        chosen_ref: str | None = None
        adjudication = adjudications.get(current_ref)
        if adjudication is not None:
            chosen_ref = handoff_node_ref(adjudication["chosen_paper_number"])
            eligible = [
                child for child in eligible if child["node_ref"] == chosen_ref
            ]

        if not eligible:
            break

        if len(eligible) >= 2 and adjudication is None:
            state = "disputed"
            disputes.append(
                {
                    "node_ref": current_ref,
                    "custodian_venue_id": current_venue,
                    "eligible_paper_numbers": sorted(
                        child["paper_number"] for child in eligible
                    ),
                    "eligible_destinations": [
                        {
                            "paper_number": child["paper_number"],
                            "destination_venue_id": child["destination_venue_id"],
                            "node_ref": child["node_ref"],
                        }
                        for child in eligible
                    ],
                    "adjudication": None,
                }
            )
            break

        chosen = eligible[0]
        if adjudication is not None:
            disputes.append(
                {
                    "node_ref": current_ref,
                    "custodian_venue_id": current_venue,
                    "eligible_paper_numbers": sorted(
                        child["paper_number"]
                        for child in successors.get(current_ref, [])
                        if child.get("qualified")
                    ),
                    "eligible_destinations": [
                        {
                            "paper_number": child["paper_number"],
                            "destination_venue_id": child["destination_venue_id"],
                            "node_ref": child["node_ref"],
                        }
                        for child in successors.get(current_ref, [])
                        if child.get("qualified")
                    ],
                    "adjudication": {
                        "adjudication_id": adjudication["adjudication_id"],
                        "chosen_paper_number": adjudication["chosen_paper_number"],
                        "reason": adjudication["reason"],
                        "created_at": adjudication["created_at"],
                        "order_seq": adjudication["order_seq"],
                    },
                }
            )
        path_nodes.append(
            {
                "node_ref": chosen["node_ref"],
                "kind": "handoff",
                "venue_id": chosen["destination_venue_id"],
                "paper_number": chosen["paper_number"],
            }
        )
        effective_node_refs.add(chosen["node_ref"])
        current_ref = chosen["node_ref"]
        current_venue = chosen["destination_venue_id"]

    # 合格但不在有效路径上的节点：争议中未被选中的分支，保留供核查。
    for group in matches:
        group["on_active_path"] = group["node_ref"] in effective_node_refs
        group["on_deselected_branch"] = (
            group.get("qualified", False)
            and group["node_ref"] not in effective_node_refs
        )

    fingerprint = canonical_json(
        [
            {"node_ref": node["node_ref"], "venue_id": node["venue_id"]}
            for node in path_nodes
        ]
    )

    return {
        "work_id": work_id,
        "logistics_number": tour_work["logistics_number"],
        "start_venue_id": tour_work["start_venue_id"],
        "intake_number": tour_work["intake_number"],
        "root_node_ref": root_ref,
        "state": state,
        "custodian_venue_id": current_venue,
        "custodian_node_ref": current_ref,
        "last_undisputed_custodian_venue_id": (
            disputes[-1]["custodian_venue_id"] if disputes else current_venue
        ),
        "path": path_nodes,
        "path_fingerprint": fingerprint,
        "disputes": disputes,
        "matches": matches,
        "adjudications": [adjudications[key] for key in sorted(adjudications)],
    }


def _void_active_permits(
    conn: sqlite3.Connection, logistics: dict, reason: str
) -> list[str]:
    """路径变化或进入争议时，立即作废尚未核销的放行凭据；不随裁决恢复。"""
    active_rows = conn.execute(
        """
        SELECT * FROM release_permits
        WHERE work_id = ? AND status = 'active'
        """,
        (logistics["work_id"],),
    ).fetchall()
    voided_ids: list[str] = []
    now = now_iso()
    for row in active_rows:
        must_void = (
            logistics["state"] == "disputed"
            or row["path_fingerprint"] != logistics["path_fingerprint"]
        )
        if not must_void:
            continue
        if logistics["state"] == "disputed":
            detail_reason = "DISPUTE_OPENED"
        else:
            detail_reason = reason
        seq = add_event(
            conn,
            "release_permit_voided",
            detail={
                "permit_id": row["permit_id"],
                "work_id": logistics["work_id"],
                "reason": detail_reason,
                "issued_fingerprint": row["path_fingerprint"],
                "current_fingerprint": logistics["path_fingerprint"],
                "state": logistics["state"],
            },
        )
        conn.execute(
            """
            UPDATE release_permits
            SET status = 'voided', voided_at = ?, voided_seq = ?, void_reason = ?
            WHERE permit_id = ?
            """,
            (now, seq, detail_reason, row["permit_id"]),
        )
        voided_ids.append(row["permit_id"])
    return voided_ids


def submit_handoff_report(
    conn: sqlite3.Connection, reporter_venue_id: str, body: dict
) -> tuple[int, dict, dict[str, str]]:
    work_id = check_id(body.get("work_id"), "work_id")
    paper_number = check_number(body.get("paper_number"), "paper_number")
    sender_venue_id = check_id(body.get("sender_venue_id"), "sender_venue_id")
    destination_venue_id = check_id(
        body.get("destination_venue_id"), "destination_venue_id"
    )
    predecessor_ref = check_number(
        body.get("predecessor_ref"), "predecessor_ref", required=False
    )

    if sender_venue_id == destination_venue_id:
        raise ValidationError("发出场馆与目的场馆不能相同")
    # 上报者必须是本张纸单（按本次上报内容）的发出方或其指定接收方。
    # 双方内容是否相符由后续配对判定，冲突单据仍要原样保留供核查。
    if reporter_venue_id not in (sender_venue_id, destination_venue_id):
        raise ApiError(
            403,
            "FORBIDDEN",
            "只有交接的发出方或其指定接收方可以上报该纸单",
            {
                "reporter_venue_id": reporter_venue_id,
                "sender_venue_id": sender_venue_id,
                "destination_venue_id": destination_venue_id,
            },
        )
    report_kind = (
        "sender" if reporter_venue_id == sender_venue_id else "receiver"
    )
    payload_hash = _handoff_canonical(
        work_id,
        sender_venue_id,
        paper_number,
        destination_venue_id,
        predecessor_ref,
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        tour_work = _load_tour_work(conn, work_id)
        venue_exists(conn, sender_venue_id)
        venue_exists(conn, destination_venue_id)
        if predecessor_ref is not None and predecessor_ref == tour_work["intake_number"]:
            pass  # 指向起始入库单，合法。

        existing = conn.execute(
            """
            SELECT * FROM handoff_reports
            WHERE reporter_venue_id = ? AND sender_venue_id = ? AND paper_number = ?
            """,
            (reporter_venue_id, sender_venue_id, paper_number),
        ).fetchone()
        if existing is not None:
            if existing["payload_hash"] != payload_hash:
                raise ApiError(
                    409,
                    "HANDOFF_REPORT_REUSED",
                    "本馆已就该发出场馆和纸单号上报过不同内容；编号不能改内容重报",
                    {
                        "report_id": existing["report_id"],
                        "reporter_venue_id": reporter_venue_id,
                        "sender_venue_id": sender_venue_id,
                        "paper_number": paper_number,
                    },
                )
            logistics = compute_work_logistics(conn, work_id)
            match = next(
                (
                    group
                    for group in logistics["matches"]
                    if group["paper_number"] == paper_number
                    and group["sender_venue_id"] == sender_venue_id
                ),
                None,
            )
            response = _report_response(existing, match)
            conn.execute("COMMIT")
            return (
                200,
                response,
                {
                    "X-Idempotent-Replay": "true",
                    "X-Report-Id": existing["report_id"],
                },
            )

        report_id = new_id("hrep")
        now = now_iso()
        order_seq = add_event(
            conn,
            "handoff_report_recorded",
            detail={
                "report_id": report_id,
                "work_id": work_id,
                "reporter_venue_id": reporter_venue_id,
                "sender_venue_id": sender_venue_id,
                "paper_number": paper_number,
                "destination_venue_id": destination_venue_id,
                "predecessor_ref": predecessor_ref,
                "report_kind": report_kind,
            },
        )
        conn.execute(
            """
            INSERT INTO handoff_reports(
                report_id, work_id, reporter_venue_id, sender_venue_id,
                paper_number, destination_venue_id, predecessor_ref,
                report_kind, payload_hash, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                work_id,
                reporter_venue_id,
                sender_venue_id,
                paper_number,
                destination_venue_id,
                predecessor_ref,
                report_kind,
                payload_hash,
                now,
                order_seq,
            ),
        )
        logistics = compute_work_logistics(conn, work_id)
        voided_ids = _void_active_permits(conn, logistics, "PATH_CHANGED")
        match = next(
            group
            for group in logistics["matches"]
            if group["paper_number"] == paper_number
            and group["sender_venue_id"] == sender_venue_id
        )
        stored = conn.execute(
            "SELECT * FROM handoff_reports WHERE report_id = ?", (report_id,)
        ).fetchone()
        response = _report_response(stored, match)
        response["voided_permit_ids"] = voided_ids
        conn.execute("COMMIT")
        return 201, response, {"X-Report-Id": report_id}
    except ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _report_response(row: sqlite3.Row, match: dict | None) -> dict:
    result = dict(row)
    result.pop("payload_hash", None)
    result["node_ref"] = handoff_node_ref(row["paper_number"])
    if match is not None:
        result["match_state"] = match["match_state"]
        result["qualified"] = bool(match.get("qualified"))
        result["qualified_reason"] = match.get("qualified_reason")
        result["on_active_path"] = bool(match.get("on_active_path"))
        result["on_deselected_branch"] = bool(match.get("on_deselected_branch"))
    else:
        result["match_state"] = None
        result["qualified"] = False
        result["on_active_path"] = False
        result["on_deselected_branch"] = False
    return result


def _permit_dict(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["active"] = row["status"] == "active"
    result["redeemed"] = row["status"] == "redeemed"
    result["voided"] = row["status"] == "voided"
    return result


def work_logistics_detail(conn: sqlite3.Connection, work_id: str) -> dict:
    logistics = compute_work_logistics(conn, work_id)
    reports = conn.execute(
        "SELECT * FROM handoff_reports WHERE work_id = ? ORDER BY order_seq",
        (work_id,),
    ).fetchall()
    report_payload = []
    for row in reports:
        match = next(
            (
                group
                for group in logistics["matches"]
                if group["paper_number"] == row["paper_number"]
                and group["sender_venue_id"] == row["sender_venue_id"]
            ),
            None,
        )
        report_payload.append(_report_response(row, match))

    matches_payload = []
    for group in logistics["matches"]:
        matches_payload.append(
            {
                "paper_number": group["paper_number"],
                "node_ref": group["node_ref"],
                "sender_venue_id": group["sender_venue_id"],
                "destination_venue_id": group["destination_venue_id"],
                "predecessor_ref": group["predecessor_ref"],
                "predecessor_node_ref": group["predecessor_node_ref"],
                "predecessor_resolve_state": group["predecessor_resolve_state"],
                "match_state": group["match_state"],
                "qualified": bool(group.get("qualified")),
                "qualified_reason": group.get("qualified_reason"),
                "on_active_path": bool(group.get("on_active_path")),
                "on_deselected_branch": bool(group.get("on_deselected_branch")),
                "reports": [
                    {
                        "report_id": report["report_id"],
                        "reporter_venue_id": report["reporter_venue_id"],
                        "report_kind": report["report_kind"],
                        "order_seq": report["order_seq"],
                        "created_at": report["created_at"],
                    }
                    for report in group["reports"]
                ],
            }
        )

    permits = conn.execute(
        "SELECT * FROM release_permits WHERE work_id = ? ORDER BY issued_seq",
        (work_id,),
    ).fetchall()
    import moisture_service as moisture

    quarantine = moisture.evaluate_quarantine(conn)
    return {
        **{key: logistics[key] for key in (
            "work_id",
            "logistics_number",
            "start_venue_id",
            "intake_number",
            "root_node_ref",
            "state",
            "custodian_venue_id",
            "custodian_node_ref",
            "last_undisputed_custodian_venue_id",
            "path",
            "path_fingerprint",
            "disputes",
            "adjudications",
        )},
        "handoffs": matches_payload,
        "reports": report_payload,
        "release_permits": [_permit_dict(row) for row in permits],
        "moisture_quarantine": {
            "quarantined": bool(quarantine["quarantined"].get(work_id)),
            "chain": quarantine["chains"].get(work_id),
        },
    }


def list_tour_works(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT work_id FROM tour_works ORDER BY registered_at, work_id"
    ).fetchall()
    import moisture_service as moisture

    quarantine = moisture.evaluate_quarantine(conn)
    works = []
    for row in rows:
        logistics = compute_work_logistics(conn, row["work_id"])
        works.append(
            {
                "work_id": logistics["work_id"],
                "logistics_number": logistics["logistics_number"],
                "start_venue_id": logistics["start_venue_id"],
                "intake_number": logistics["intake_number"],
                "state": logistics["state"],
                "custodian_venue_id": logistics["custodian_venue_id"],
                "custodian_node_ref": logistics["custodian_node_ref"],
                "last_undisputed_custodian_venue_id":
                    logistics["last_undisputed_custodian_venue_id"],
                "dispute_count": len(logistics["disputes"]),
                "moisture_quarantined": bool(
                    quarantine["quarantined"].get(logistics["work_id"])
                ),
            }
        )
    return {"works": works}


def adjudicate_handoff(
    conn: sqlite3.Connection, work_id: str, node_ref: str, body: dict
) -> dict:
    work_id = check_id(work_id, "work_id")
    if not (node_ref.startswith(INTAKE_PREFIX) or node_ref.startswith(HANDOFF_PREFIX)):
        raise ValidationError("node_ref 必须是 intake:<入库单号> 或 handoff:<纸单号>")
    chosen_paper_number = check_number(
        body.get("chosen_paper_number"), "chosen_paper_number"
    )
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise ValidationError("裁决必须记下原因 reason")

    with write_transaction(conn):
        logistics = compute_work_logistics(conn, work_id)
        known_refs = {logistics["root_node_ref"]}
        known_refs.update(group["node_ref"] for group in logistics["matches"])
        if node_ref not in known_refs:
            raise NotFoundError(f"前序节点不存在: {node_ref}")

        existing = conn.execute(
            "SELECT 1 FROM handoff_adjudications WHERE work_id = ? AND node_ref = ?",
            (work_id, node_ref),
        ).fetchone()
        if existing:
            raise ConflictError(
                "该前序节点已有裁决；裁决记录保留，不能改判",
                {"work_id": work_id, "node_ref": node_ref},
            )

        eligible = [
            group
            for group in logistics["matches"]
            if group.get("qualified")
            and group["predecessor_node_ref"] == node_ref
        ]
        if len(eligible) < 2:
            raise ConflictError(
                "该节点当前没有两张及以上合格后继，无需裁决",
                {
                    "node_ref": node_ref,
                    "eligible_paper_numbers": [
                        group["paper_number"] for group in eligible
                    ],
                },
            )
        chosen = next(
            (
                group
                for group in eligible
                if group["paper_number"] == chosen_paper_number
            ),
            None,
        )
        if chosen is None:
            raise ValidationError(
                "选中的纸单不是该节点下的合格后继",
                {
                    "node_ref": node_ref,
                    "eligible_paper_numbers": [
                        group["paper_number"] for group in eligible
                    ],
                },
            )

        adjudication_id = new_id("adjd")
        now = now_iso()
        order_seq = add_event(
            conn,
            "handoff_adjudicated",
            detail={
                "adjudication_id": adjudication_id,
                "work_id": work_id,
                "node_ref": node_ref,
                "chosen_paper_number": chosen_paper_number,
                "reason": reason,
            },
        )
        conn.execute(
            """
            INSERT INTO handoff_adjudications(
                adjudication_id, work_id, node_ref, chosen_paper_number,
                reason, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                adjudication_id,
                work_id,
                node_ref,
                chosen_paper_number,
                reason,
                now,
                order_seq,
            ),
        )
        logistics_after = compute_work_logistics(conn, work_id)
        voided_ids = _void_active_permits(conn, logistics_after, "PATH_CHANGED")

    return {
        "adjudication_id": adjudication_id,
        "work_id": work_id,
        "node_ref": node_ref,
        "chosen_paper_number": chosen_paper_number,
        "chosen_node_ref": handoff_node_ref(chosen_paper_number),
        "reason": reason,
        "state_after": logistics_after["state"],
        "custodian_venue_id_after": logistics_after["custodian_venue_id"],
        "voided_permit_ids": voided_ids,
        "order_seq": order_seq,
        "message": "裁决后该前序单下只承认选中去向；其他去向及其后续单据保留供核查。",
    }


def issue_release_permit(conn: sqlite3.Connection, work_id: str) -> dict:
    work_id = check_id(work_id, "work_id")
    with write_transaction(conn):
        logistics = compute_work_logistics(conn, work_id)
        if logistics["state"] != "undisputed":
            raise ConflictError(
                "作品存在未裁决争议，不能签发外运放行凭据",
                {
                    "work_id": work_id,
                    "state": logistics["state"],
                    "disputes": logistics["disputes"],
                },
            )
        # 受潮隔离中的作品不能新领外运放行凭据；隔离不改变保管归属。
        import moisture_service as moisture

        quarantine = moisture.evaluate_quarantine(conn)
        chain = quarantine["chains"].get(work_id)
        if quarantine["quarantined"].get(work_id):
            raise ApiError(
                409,
                "WORK_MOISTURE_QUARANTINED",
                "作品处于受潮隔离中，不能签发外运放行凭据；解除隔离后可重新申领",
                {
                    "work_id": work_id,
                    "quarantine_chain": chain,
                },
            )
        active = conn.execute(
            "SELECT permit_id FROM release_permits WHERE work_id = ? AND status = 'active'",
            (work_id,),
        ).fetchall()
        if active:
            raise ApiError(
                409,
                "PERMIT_ALREADY_ACTIVE",
                "同一作品同一时刻只能有一张待用放行凭据",
                {"work_id": work_id, "active_permit_ids": [row["permit_id"] for row in active]},
            )
        permit_id = new_id("perm")
        now = now_iso()
        order_seq = add_event(
            conn,
            "release_permit_issued",
            detail={
                "permit_id": permit_id,
                "work_id": work_id,
                "custodian_venue_id": logistics["custodian_venue_id"],
                "path_fingerprint": logistics["path_fingerprint"],
            },
        )
        conn.execute(
            """
            INSERT INTO release_permits(
                permit_id, work_id, custodian_venue_id, status,
                path_fingerprint, issued_at, issued_seq
            ) VALUES (?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                permit_id,
                work_id,
                logistics["custodian_venue_id"],
                logistics["path_fingerprint"],
                now,
                order_seq,
            ),
        )
        row = conn.execute(
            "SELECT * FROM release_permits WHERE permit_id = ?", (permit_id,)
        ).fetchone()
    return _permit_dict(row)


def redeem_release_permit(
    conn: sqlite3.Connection, venue_id: str, permit_id: str
) -> dict:
    with write_transaction(conn):
        row = conn.execute(
            "SELECT * FROM release_permits WHERE permit_id = ?", (permit_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"放行凭据不存在: {permit_id}")
        if row["custodian_venue_id"] != venue_id:
            raise ApiError(
                403,
                "FORBIDDEN",
                "只有凭据上的保管场馆可以核销",
                {"permit_id": permit_id, "custodian_venue_id": row["custodian_venue_id"]},
            )
        if row["status"] == "redeemed":
            raise ConflictError(
                "该凭据已核销，不能重复核销",
                {"permit_id": permit_id, "redeemed_at": row["redeemed_at"]},
            )
        # 隔离中的作品不能核销放行凭据。正常情况下作品进入隔离时，其待用凭据
        # 已在同一写事务中被置为 voided(MOISTURE_QUARANTINE)；这里再做一次
        # 串行点上的权威判定，覆盖签发/核销与受潮录入的任意竞争顺序。
        # 注意：核销接口是场馆身份，受潮链与记录原因仅供馆员查看，
        # 因此这里只返回判定码，不携带链详情。
        import moisture_service as moisture

        quarantine = moisture.evaluate_quarantine(conn)
        if quarantine["quarantined"].get(row["work_id"]):
            raise ApiError(
                409,
                "WORK_MOISTURE_QUARANTINED",
                "作品处于受潮隔离中，不能核销外运放行凭据",
                {
                    "permit_id": permit_id,
                    "work_id": row["work_id"],
                    "void_reason": "MOISTURE_QUARANTINE",
                },
            )
        if row["status"] == "voided":
            raise ConflictError(
                "该凭据已因保管路径变化失效，不能核销",
                {"permit_id": permit_id, "void_reason": row["void_reason"]},
            )
        now = now_iso()
        order_seq = add_event(
            conn,
            "release_permit_redeemed",
            detail={
                "permit_id": permit_id,
                "work_id": row["work_id"],
                "venue_id": venue_id,
            },
        )
        conn.execute(
            """
            UPDATE release_permits
            SET status = 'redeemed', redeemed_at = ?, redeemed_seq = ?
            WHERE permit_id = ?
            """,
            (now, order_seq, permit_id),
        )
        row = conn.execute(
            "SELECT * FROM release_permits WHERE permit_id = ?", (permit_id,)
        ).fetchone()
    return _permit_dict(row)


def venue_handoffs(conn: sqlite3.Connection, venue_id: str) -> dict:
    rows = conn.execute(
        """
        SELECT DISTINCT work_id FROM handoff_reports
        WHERE reporter_venue_id = ? OR sender_venue_id = ? OR destination_venue_id = ?
        ORDER BY work_id
        """,
        (venue_id, venue_id, venue_id),
    ).fetchall()
    handoffs: list[dict] = []
    for row in rows:
        logistics = compute_work_logistics(conn, row["work_id"])
        for report in conn.execute(
            """
            SELECT * FROM handoff_reports
            WHERE work_id = ?
              AND (reporter_venue_id = ? OR sender_venue_id = ? OR destination_venue_id = ?)
            ORDER BY order_seq
            """,
            (row["work_id"], venue_id, venue_id, venue_id),
        ):
            match = next(
                (
                    group
                    for group in logistics["matches"]
                    if group["paper_number"] == report["paper_number"]
                    and group["sender_venue_id"] == report["sender_venue_id"]
                ),
                None,
            )
            item = _report_response(report, match)
            item["logistics_number"] = logistics["logistics_number"]
            handoffs.append(item)
    return {"venue_id": venue_id, "handoffs": handoffs}


def venue_custody(conn: sqlite3.Connection, venue_id: str) -> dict:
    rows = conn.execute(
        "SELECT work_id FROM tour_works ORDER BY registered_at, work_id"
    ).fetchall()
    custody = []
    for row in rows:
        logistics = compute_work_logistics(conn, row["work_id"])
        if (
            logistics["state"] == "undisputed"
            and logistics["custodian_venue_id"] == venue_id
        ):
            custody.append(
                {
                    "work_id": logistics["work_id"],
                    "logistics_number": logistics["logistics_number"],
                    "custodian_venue_id": logistics["custodian_venue_id"],
                    "custodian_node_ref": logistics["custodian_node_ref"],
                    "path_length": len(logistics["path"]),
                }
            )
    return {"venue_id": venue_id, "works_in_custody": custody}


def venue_permits(conn: sqlite3.Connection, venue_id: str) -> dict:
    rows = conn.execute(
        """
        SELECT * FROM release_permits
        WHERE custodian_venue_id = ?
        ORDER BY issued_seq
        """,
        (venue_id,),
    ).fetchall()
    return {
        "venue_id": venue_id,
        "release_permits": [_permit_dict(row) for row in rows],
    }


def admin_list_permits(
    conn: sqlite3.Connection, work_id: str | None, venue_id: str | None
) -> dict:
    sql = "SELECT * FROM release_permits WHERE 1 = 1"
    params: list[str] = []
    if work_id:
        sql += " AND work_id = ?"
        params.append(work_id)
    if venue_id:
        sql += " AND custodian_venue_id = ?"
        params.append(venue_id)
    sql += " ORDER BY issued_seq"
    rows = conn.execute(sql, params).fetchall()
    return {"release_permits": [_permit_dict(row) for row in rows]}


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

        # ------------------------------------------------------------------
        # 巡展物流：馆员接口
        # ------------------------------------------------------------------
        if path == "/api/admin/venues" and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(201, register_venue(conn, body))
            return

        if path == "/api/admin/venues" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, list_venues(conn))
            return

        if path == "/api/admin/tour-works" and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(201, register_tour_work(conn, body))
            return

        if path == "/api/admin/tour-works" and method == "GET":
            authenticate(conn, self, "librarian")
            work_id = query.get("work_id", [None])[0]
            if work_id:
                self._send(200, work_logistics_detail(conn, work_id))
            else:
                self._send(200, list_tour_works(conn))
            return

        tour_work_match = re.fullmatch(
            r"/api/admin/tour-works/([^/]+)", path
        )
        if tour_work_match and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(
                200, work_logistics_detail(conn, tour_work_match.group(1))
            )
            return

        adjudicate_match = re.fullmatch(
            r"/api/admin/tour-works/([^/]+)/adjudications/([^/]+)", path
        )
        if adjudicate_match and method == "POST":
            authenticate(conn, self, "librarian")
            body = self._read_json()
            self._send(
                201,
                adjudicate_handoff(
                    conn,
                    adjudicate_match.group(1),
                    adjudicate_match.group(2),
                    body,
                ),
            )
            return

        permit_issue_match = re.fullmatch(
            r"/api/admin/tour-works/([^/]+)/release-permits", path
        )
        if permit_issue_match and method == "POST":
            authenticate(conn, self, "librarian")
            self._read_json()
            self._send(
                201, issue_release_permit(conn, permit_issue_match.group(1))
            )
            return

        if path == "/api/admin/release-permits" and method == "GET":
            authenticate(conn, self, "librarian")
            work_id = query.get("work_id", [None])[0]
            venue_id = query.get("venue_id", [None])[0]
            self._send(200, admin_list_permits(conn, work_id, venue_id))
            return

        # ------------------------------------------------------------------
        # 巡展物流：场馆自身办理接口（令牌决定场馆身份）
        # ------------------------------------------------------------------
        if path == "/api/venues/me/handoff-reports" and method == "POST":
            token_row = authenticate(conn, self, "venue")
            body = self._read_json()
            status, response, headers = submit_handoff_report(
                conn, token_row["venue_id"], body
            )
            self._send(status, response, headers)
            return

        if path == "/api/venues/me/handoffs" and method == "GET":
            token_row = authenticate(conn, self, "venue")
            self._send(200, venue_handoffs(conn, token_row["venue_id"]))
            return

        if path == "/api/venues/me/custody" and method == "GET":
            token_row = authenticate(conn, self, "venue")
            self._send(200, venue_custody(conn, token_row["venue_id"]))
            return

        if path == "/api/venues/me/release-permits" and method == "GET":
            token_row = authenticate(conn, self, "venue")
            self._send(200, venue_permits(conn, token_row["venue_id"]))
            return

        redeem_match = re.fullmatch(
            r"/api/venues/me/release-permits/([^/]+)/redeem", path
        )
        if redeem_match and method == "POST":
            token_row = authenticate(conn, self, "venue")
            self._read_json()
            self._send(
                200,
                redeem_release_permit(
                    conn, token_row["venue_id"], redeem_match.group(1)
                ),
            )
            return

        if self._route_moisture(conn, method, path):
            return

        if self._route_admission(conn, method, path):
            return

        raise NotFoundError(f"未知接口: {method} {path}")

    def _route_moisture(
        self, conn: sqlite3.Connection, method: str, path: str
    ) -> bool:
        """受潮隔离域路由（仅馆员）。领域逻辑见 moisture_service.py。"""
        import moisture_service as moisture

        # 三类事实录入。
        if path == "/api/admin/moisture/damp-records" and method == "POST":
            authenticate(conn, self, "librarian")
            status, response, headers = moisture.record_damp(
                conn, self._read_json()
            )
            self._send(status, response, headers)
            return True

        if path == "/api/admin/moisture/dry-records" and method == "POST":
            authenticate(conn, self, "librarian")
            status, response, headers = moisture.record_dry(
                conn, self._read_json()
            )
            self._send(status, response, headers)
            return True

        if path == "/api/admin/moisture/transfers" and method == "POST":
            authenticate(conn, self, "librarian")
            status, response, headers = moisture.record_transfer(
                conn, self._read_json()
            )
            self._send(status, response, headers)
            return True

        correction_match = re.fullmatch(
            r"/api/admin/moisture/transfers/([^/]+)/corrections", path
        )
        if correction_match and method == "POST":
            authenticate(conn, self, "librarian")
            status, response, headers = moisture.correct_transfer_range(
                conn, correction_match.group(1), self._read_json()
            )
            self._send(status, response, headers)
            return True

        # 查询：隔离总览（含每条隔离作品的可行受潮链）。
        if path == "/api/admin/moisture/quarantine" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, moisture.quarantine_overview(conn))
            return True

        # 全部原始记录与订正历史（原来和订正后的范围均可核查）。
        if path == "/api/admin/moisture/records" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, moisture.list_moisture_records(conn))
            return True

        transfer_detail_match = re.fullmatch(
            r"/api/admin/moisture/transfers/([^/]+)", path
        )
        if transfer_detail_match and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(
                200,
                moisture.get_transfer_detail(
                    conn, transfer_detail_match.group(1)
                ),
            )
            return True

        work_quarantine_match = re.fullmatch(
            r"/api/admin/moisture/works/([^/]+)/quarantine", path
        )
        if work_quarantine_match and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(
                200,
                moisture.work_quarantine_status(
                    conn, work_quarantine_match.group(1)
                ),
            )
            return True

        return False

    def _route_admission(self, conn, method: str, path: str) -> bool:
        """入场域路由。懒加载 admission_service，避免模块循环导入。"""
        import admission_service as adm

        # 馆员：场次、入场台、分批授权、总览
        if path == "/api/admin/admission/sessions" and method == "POST":
            authenticate(conn, self, "librarian")
            self._send(201, adm.create_session(conn, self._read_json()))
            return True

        if path == "/api/admin/admission/sessions" and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(200, adm.list_sessions(conn))
            return True

        overview_match = re.fullmatch(
            r"/api/admin/admission/sessions/([^/]+)", path
        )
        if overview_match and method == "GET":
            authenticate(conn, self, "librarian")
            self._send(
                200,
                adm.session_overview(conn, overview_match.group(1)),
            )
            return True

        if path == "/api/admin/admission/stations" and method == "POST":
            authenticate(conn, self, "librarian")
            self._send(201, adm.register_station(conn, self._read_json()))
            return True

        if path == "/api/admin/admission/batches" and method == "POST":
            authenticate(conn, self, "librarian")
            self._send(201, adm.authorize_batch(conn, self._read_json()))
            return True

        station_batches_match = re.fullmatch(
            r"/api/admin/admission/stations/([^/]+)/batches", path
        )
        if station_batches_match and method == "GET":
            # 馆员或该入场台自身均可读取（离线台据此取得带签名授权包）。
            token_row = _authenticate_any(self, conn, ("librarian", "venue"))
            if token_row["role"] == "venue":
                station_id = adm.station_id_from_token(conn, token_row)
                if station_id != station_batches_match.group(1):
                    raise ApiError(403, "FORBIDDEN", "只能读取本站的授权批次")
            self._send(
                200,
                adm.list_station_batches(conn, station_batches_match.group(1)),
            )
            return True

        # 参观团：整团预约、取消、只查本团
        if path == "/api/admission/bookings" and method == "POST":
            token_row = authenticate(conn, self, "group")
            self._send(
                201,
                adm.create_booking(
                    conn, token_row["group_id"], self._read_json()
                ),
            )
            return True

        if path == "/api/admission/me/bookings" and method == "GET":
            token_row = authenticate(conn, self, "group")
            self._send(
                200,
                adm.list_group_bookings(conn, token_row["group_id"]),
            )
            return True

        cancel_match = re.fullmatch(
            r"/api/admission/me/bookings/([^/]+)/cancel", path
        )
        if cancel_match and method == "POST":
            token_row = authenticate(conn, self, "group")
            self._read_json()
            self._send(
                200,
                adm.cancel_booking(
                    conn, token_row["group_id"], cancel_match.group(1)
                ),
            )
            return True

        # 入场台：补传流水（允许重复、乱序）
        if path == "/api/stations/me/events" and method == "POST":
            token_row = authenticate(conn, self, "venue")
            station_id = adm.station_id_from_token(conn, token_row)
            self._send(
                200,
                adm.submit_station_event(
                    conn, station_id, self._read_json()
                ),
            )
            return True

        return False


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
