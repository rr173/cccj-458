#!/usr/bin/env python3
"""联展入场域：场次容量、参观团整团预约、入场台分批授权与断网放行补传。

仅依赖 Python 标准库与 SQLite，并复用 catalog_service 的令牌体系、事件顺序和
写事务约定。核心容量规则：

* 馆员开设场次并设定总人数上限；一批授权从签发起即占用名额，覆盖
  「已接待散客」与「仍能放行的人数」两部分。
* 线上已确认预约人数 + 所有授权批次仍占用名额 <= 场次上限。
* 批次仍占用名额 = 授权名额 - 已累计交回名额；交回只能交回未用名额，
  已经用来放人的名额不能再交回，因此任何时刻 已入场 + 累计交回 <= 授权名额。
* 可信入场台补交交回单时，按单据确认的累计交回数立即释放名额，
  即使更早的入场明细尚未传齐；旧单迟到不会再次释放、也不会加回额度。
* 同号不同内容、超量、与已收单据无法同时成立的记录一律拒绝，
  原有有效记录照常保留。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from catalog_service import (
    ApiError,
    ConflictError,
    NotFoundError,
    ValidationError,
    add_event,
    canonical_json,
    check_id,
    new_id,
    now_iso,
    write_transaction,
)

# 入场域写入 events 表的类型前缀，便于审计区分。
ADMISSION_SCHEMA = """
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

-- 馆员把场次名额分批授权给指定入场台。授权从签发起占用名额；
-- 交回报文只能减少「仍占用」，已入场名额不可释放。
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

-- 参观团预约。一笔预约整团确认；取消后人数立即释放。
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

-- 入场台补传的流水（入场明细 / 交回单 / 结班单）。
-- 同批本地流水号唯一；原样重放幂等，同号改内容拒绝。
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


# ---------------------------------------------------------------------------
# 授权包签名：离线台凭签名验证授权确实由服务端发给本台本批。
# ---------------------------------------------------------------------------
def _auth_payload(
    batch: dict[str, Any], session_name: str, station_name: str
) -> dict[str, Any]:
    return {
        "batch_id": batch["batch_id"],
        "session_id": batch["session_id"],
        "session_name": session_name,
        "station_id": batch["station_id"],
        "station_name": station_name,
        "quota": int(batch["quota"]),
        "issued_at": batch["created_at"],
    }


def sign_auth_payload(payload: dict[str, Any], secret: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        canonical_json(payload).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest


def verify_auth_payload(payload: dict[str, Any], secret: str, signature: str) -> bool:
    expected = sign_auth_payload(payload, secret)
    return hmac.compare_digest(expected, signature)


# ---------------------------------------------------------------------------
# 小工具与派生状态
# ---------------------------------------------------------------------------
def _require_int(body: dict, field: str, *, minimum: int = 1) -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} 必须是整数")
    if value < minimum:
        raise ValidationError(f"{field} 必须 >= {minimum}")
    return value


def _get_session(conn, session_id: str):
    row = conn.execute(
        "SELECT * FROM adm_sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"场次不存在: {session_id}")
    return row


def _get_station(conn, station_id: str):
    row = conn.execute(
        "SELECT * FROM adm_stations WHERE station_id = ?", (station_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"入场台不存在: {station_id}")
    return row


def _get_batch(conn, batch_id: str):
    row = conn.execute(
        "SELECT * FROM adm_batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"授权批次不存在: {batch_id}")
    return row


def station_id_from_token(conn, token_row) -> str:
    """把 venue 角色令牌解析成入场台身份；非入场台令牌拒绝。"""
    mapping = conn.execute(
        "SELECT station_id FROM adm_station_tokens WHERE token = ?",
        (token_row["token"],),
    ).fetchone()
    if mapping is None:
        raise ApiError(
            403,
            "FORBIDDEN",
            "该场馆令牌不是入场台办理令牌，不能访问入场接口",
            {"code": "NOT_ADMISSION_STATION"},
        )
    return mapping["station_id"]


def _batch_aggregate(conn, batch_id: str) -> dict[str, int]:
    """汇总一批已收流水。返回值全部可由原始流水重新推导。"""
    rows = conn.execute(
        """
        SELECT event_kind, people, admitted_snapshot, returned_snapshot, is_final
        FROM adm_station_events
        WHERE batch_id = ?
        """,
        (batch_id,),
    ).fetchall()
    admitted = sum(int(r["people"]) for r in rows if r["event_kind"] == "admission")
    # 交回报文允许乱序；累计交回以收到过的最大快照为准，旧单迟到不再释放。
    max_returned = 0
    has_final = 0
    for row in rows:
        if row["event_kind"] != "return":
            continue
        max_returned = max(max_returned, int(row["returned_snapshot"]))
        if row["is_final"]:
            has_final = 1
    return {
        "admitted": admitted,
        "returned": max_returned,
        "has_final": has_final,
        "event_count": len(rows),
    }


def _session_totals(conn, session_id: str) -> dict[str, int]:
    booking_row = conn.execute(
        """
        SELECT COALESCE(SUM(party_size), 0) AS booked
        FROM adm_bookings
        WHERE session_id = ? AND status = 'confirmed'
        """,
        (session_id,),
    ).fetchone()
    booked = int(booking_row["booked"])
    batch_rows = conn.execute(
        "SELECT batch_id, quota FROM adm_batches WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    authorized = 0
    still_held = 0
    reported_admitted = 0
    for row in batch_rows:
        agg = _batch_aggregate(conn, row["batch_id"])
        authorized += int(row["quota"])
        still_held += int(row["quota"]) - agg["returned"]
        reported_admitted += agg["admitted"]
    return {
        "booked": booked,
        "authorized": authorized,
        "still_held": still_held,
        "reported_admitted": reported_admitted,
        "available": 0,  # 由调用方用 capacity 计算
    }


# ---------------------------------------------------------------------------
# 馆员：场次、入场台、分批授权
# ---------------------------------------------------------------------------
def create_session(conn, body: dict) -> dict:
    session_id = check_id(body.get("session_id"), "session_id")
    name = str(body.get("name", "")).strip()
    if not name:
        raise ValidationError("name 不能为空")
    capacity = _require_int(body, "capacity")
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT 1 FROM adm_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if existing:
            raise ConflictError(f"场次已存在: {session_id}")
        seq = add_event(
            conn,
            "adm.session_created",
            detail={"session_id": session_id, "name": name, "capacity": capacity},
        )
        conn.execute(
            """
            INSERT INTO adm_sessions(session_id, name, capacity, created_at, order_seq)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, name, capacity, now_iso(), seq),
        )
    session = _get_session(conn, session_id)
    return {"session_id": session_id, "name": name, "capacity": capacity,
            "created_at": session["created_at"]}


def register_station(conn, body: dict, *, issue_token: bool = True) -> dict:
    station_id = check_id(body.get("station_id"), "station_id")
    name = str(body.get("name", "")).strip()
    if not name:
        raise ValidationError("name 不能为空")
    token = secrets.token_urlsafe(24) if issue_token else None
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT 1 FROM adm_stations WHERE station_id = ?", (station_id,)
        ).fetchone()
        if existing:
            raise ConflictError(f"入场台已登记: {station_id}")
        seq = add_event(
            conn,
            "adm.station_registered",
            detail={"station_id": station_id, "name": name},
        )
        conn.execute(
            """
            INSERT INTO adm_stations(station_id, name, created_at, order_seq)
            VALUES (?, ?, ?, ?)
            """,
            (station_id, name, now_iso(), seq),
        )
        if token:
            conn.execute(
                """
                INSERT INTO tokens(token, role, label, created_at)
                VALUES (?, 'venue', ?, ?)
                """,
                (token, f"入场台 {station_id}", now_iso()),
            )
            conn.execute(
                """
                INSERT INTO adm_station_tokens(token, station_id, created_at)
                VALUES (?, ?, ?)
                """,
                (token, station_id, now_iso()),
            )
    result = {"station_id": station_id, "name": name}
    if token:
        result["token"] = token
    return result


def authorize_batch(conn, body: dict) -> dict:
    session_id = check_id(body.get("session_id"), "session_id")
    station_id = check_id(body.get("station_id"), "station_id")
    quota = _require_int(body, "quota")
    batch_id = body.get("batch_id")
    batch_id = check_id(batch_id, "batch_id") if batch_id else new_id("batch")
    with write_transaction(conn):
        session = _get_session(conn, session_id)
        _get_station(conn, station_id)
        if conn.execute(
            "SELECT 1 FROM adm_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone():
            raise ConflictError(f"批次号已存在: {batch_id}")
        totals = _session_totals(conn, session_id)
        # 新批从签发起整批占用；写锁内重算，预约/授权并发也不会超发。
        if totals["booked"] + totals["still_held"] + quota > session["capacity"]:
            raise ConflictError(
                "授权后线上预约与各批占用之和将超过场次上限",
                {
                    "code": "SESSION_CAPACITY_EXCEEDED",
                    "capacity": session["capacity"],
                    "booked": totals["booked"],
                    "currently_held": totals["still_held"],
                    "requested_quota": quota,
                },
            )
        secret = secrets.token_urlsafe(32)
        seq = add_event(
            conn,
            "adm.batch_authorized",
            detail={
                "batch_id": batch_id,
                "session_id": session_id,
                "station_id": station_id,
                "quota": quota,
            },
        )
        conn.execute(
            """
            INSERT INTO adm_batches(
                batch_id, session_id, station_id, quota, signed_secret,
                status, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (batch_id, session_id, station_id, quota, secret, now_iso(), seq),
        )
        batch_row = _get_batch(conn, batch_id)
        station = _get_station(conn, station_id)
        payload = _auth_payload(dict(batch_row), session["name"], station["name"])
        signature = sign_auth_payload(payload, secret)
    return {
        "authorization": payload,
        "secret": secret,
        "signature": signature,
    }


def list_station_batches(conn, station_id: str) -> dict:
    _get_station(conn, station_id)
    rows = conn.execute(
        """
        SELECT b.*, s.name AS session_name, st.name AS station_name
        FROM adm_batches b
        JOIN adm_sessions s ON s.session_id = b.session_id
        JOIN adm_stations st ON st.station_id = b.station_id
        WHERE b.station_id = ?
        ORDER BY b.order_seq
        """,
        (station_id,),
    ).fetchall()
    batches = []
    for row in rows:
        agg = _batch_aggregate(conn, row["batch_id"])
        payload = _auth_payload(dict(row), row["session_name"], row["station_name"])
        batches.append(
            {
                "authorization": payload,
                "secret": row["signed_secret"],
                "signature": sign_auth_payload(payload, row["signed_secret"]),
                "server_state": {
                    "status": row["status"],
                    "reported_admitted": agg["admitted"],
                    "returned": agg["returned"],
                    "still_held": int(row["quota"]) - agg["returned"],
                    "received_event_count": agg["event_count"],
                },
            }
        )
    return {"station_id": station_id, "batches": batches}


# ---------------------------------------------------------------------------
# 参观团：整团预约、取消、只查本团
# ---------------------------------------------------------------------------
def create_booking(conn, group_id: str, body: dict) -> dict:
    session_id = check_id(body.get("session_id"), "session_id")
    party_size = _require_int(body, "party_size")
    request_id = body.get("request_id")
    if request_id is not None:
        request_id = check_id(request_id, "request_id")
    with write_transaction(conn):
        session = _get_session(conn, session_id)
        if request_id is not None:
            idem = conn.execute(
                "SELECT * FROM adm_bookings WHERE request_id = ?", (request_id,)
            ).fetchone()
            if idem is not None:
                if idem["group_id"] != group_id or idem["party_size"] != party_size \
                        or idem["session_id"] != session_id:
                    raise ConflictError(
                        "同一 request_id 搭配了不同预约内容",
                        {"code": "REQUEST_ID_REUSED"},
                    )
                return _booking_dict(idem, replay=True)
        totals = _session_totals(conn, session_id)
        if totals["booked"] + totals["still_held"] + party_size > session["capacity"]:
            raise ConflictError(
                "可预约名额不足",
                {
                    "code": "SESSION_CAPACITY_EXCEEDED",
                    "capacity": session["capacity"],
                    "booked": totals["booked"],
                    "held_by_batches": totals["still_held"],
                    "requested": party_size,
                    "available": session["capacity"]
                    - totals["booked"] - totals["still_held"],
                },
            )
        booking_id = new_id("bk")
        seq = add_event(
            conn,
            "adm.booking_confirmed",
            group_id=group_id,
            detail={
                "booking_id": booking_id,
                "session_id": session_id,
                "party_size": party_size,
                "request_id": request_id,
            },
        )
        conn.execute(
            """
            INSERT INTO adm_bookings(
                booking_id, session_id, group_id, party_size, status,
                request_id, created_at, confirmed_seq
            ) VALUES (?, ?, ?, ?, 'confirmed', ?, ?, ?)
            """,
            (booking_id, session_id, group_id, party_size, request_id,
             now_iso(), seq),
        )
        row = conn.execute(
            "SELECT * FROM adm_bookings WHERE booking_id = ?", (booking_id,)
        ).fetchone()
        return _booking_dict(row)


def cancel_booking(conn, group_id: str, booking_id: str) -> dict:
    with write_transaction(conn):
        row = conn.execute(
            "SELECT * FROM adm_bookings WHERE booking_id = ?", (booking_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"预约不存在: {booking_id}")
        if row["group_id"] != group_id:
            # 团员只能查办本团预约：跨团访问按不存在处理。
            raise NotFoundError(f"预约不存在: {booking_id}")
        if row["status"] == "cancelled":
            return _booking_dict(row, replay=True)
        seq = add_event(
            conn,
            "adm.booking_cancelled",
            group_id=group_id,
            detail={"booking_id": booking_id, "session_id": row["session_id"],
                    "party_size": row["party_size"]},
        )
        conn.execute(
            """
            UPDATE adm_bookings
            SET status = 'cancelled', cancelled_seq = ?
            WHERE booking_id = ?
            """,
            (seq, booking_id),
        )
        row = conn.execute(
            "SELECT * FROM adm_bookings WHERE booking_id = ?", (booking_id,)
        ).fetchone()
        return _booking_dict(row)


def list_group_bookings(conn, group_id: str) -> dict:
    rows = conn.execute(
        """
        SELECT * FROM adm_bookings
        WHERE group_id = ?
        ORDER BY confirmed_seq
        """,
        (group_id,),
    ).fetchall()
    return {"group_id": group_id, "bookings": [_booking_dict(r) for r in rows]}


def _booking_dict(row, *, replay: bool = False) -> dict:
    result = {
        "booking_id": row["booking_id"],
        "session_id": row["session_id"],
        "group_id": row["group_id"],
        "party_size": row["party_size"],
        "status": row["status"],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
    }
    if replay:
        result["idempotent_replay"] = True
    return result


# ---------------------------------------------------------------------------
# 入场台补传：允许重复、乱序；拒绝同号改内容、超量与互斥记录
# ---------------------------------------------------------------------------
def intake_event_payload_hash(payload: dict) -> str:
    canonical = canonical_json(
        {
            "batch_id": payload.get("batch_id"),
            "local_seq": payload.get("local_seq"),
            "event_kind": payload.get("event_kind"),
            "people": payload.get("people"),
            "admitted_snapshot": payload.get("admitted_snapshot"),
            "returned_snapshot": payload.get("returned_snapshot"),
            "is_final": bool(payload.get("is_final", False)),
            "all_serials": payload.get("all_serials"),
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def submit_station_event(conn, station_id: str, body: dict) -> dict:
    batch_id = check_id(body.get("batch_id"), "batch_id")
    kind = body.get("event_kind")
    if kind not in ("admission", "return"):
        raise ValidationError("event_kind 必须是 admission 或 return")
    local_seq = body.get("local_seq")
    if isinstance(local_seq, bool) or not isinstance(local_seq, int) or local_seq < 1:
        raise ValidationError("local_seq 必须是 >= 1 的整数")
    people = body.get("people")
    if isinstance(people, bool) or not isinstance(people, int) or people < 0:
        raise ValidationError("people 必须是 >= 0 的整数")
    admitted_snapshot = body.get("admitted_snapshot")
    returned_snapshot = body.get("returned_snapshot")
    is_final = bool(body.get("is_final", False))
    all_serials = body.get("all_serials")
    if is_final:
        if not isinstance(all_serials, list) or not all_serials:
            raise ValidationError(
                "结班单必须携带 all_serials（该批全部本地流水号清单）"
            )
        cleaned_serials: list[int] = []
        for value in all_serials:
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValidationError("all_serials 必须是 >= 1 的整数数组")
            cleaned_serials.append(value)
        if len(set(cleaned_serials)) != len(cleaned_serials):
            raise ValidationError("all_serials 不能有重复流水号")
        all_serials = sorted(cleaned_serials)
    elif all_serials is not None:
        raise ValidationError("只有结班单可以携带 all_serials")
    if kind == "admission":
        if people < 1:
            raise ValidationError("入场明细 people 必须 >= 1")
        if admitted_snapshot is not None or returned_snapshot is not None:
            raise ValidationError("入场明细不应携带交回快照字段")
        admitted_snapshot = None
        returned_snapshot = None
    else:
        for name, value in (
            ("admitted_snapshot", admitted_snapshot),
            ("returned_snapshot", returned_snapshot),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValidationError(f"{name} 必须是 >= 0 的整数")
        # 交回单的人数以快照表达；people 固定为 0，避免两套口径。
        if people != 0:
            raise ValidationError("交回单 people 固定为 0，人数写在快照中")
    payload = {
        "batch_id": batch_id,
        "local_seq": local_seq,
        "event_kind": kind,
        "people": people,
        "admitted_snapshot": admitted_snapshot,
        "returned_snapshot": returned_snapshot,
        "is_final": is_final,
        "all_serials": all_serials,
    }
    payload_hash = intake_event_payload_hash(payload)

    with write_transaction(conn):
        batch = _get_batch(conn, batch_id)
        if batch["station_id"] != station_id:
            # 入场台只能取得和上报发给本站本台的授权。
            raise ApiError(
                403,
                "FORBIDDEN",
                "该批次不属于本入场台",
                {"code": "BATCH_NOT_FOR_STATION"},
            )
        # 同号原样补传幂等；同号不同内容拒绝，原记录保留。
        existing = conn.execute(
            """
            SELECT * FROM adm_station_events
            WHERE batch_id = ? AND local_seq = ?
            """,
            (batch_id, local_seq),
        ).fetchone()
        if existing is not None:
            if existing["payload_hash"] != payload_hash:
                raise ConflictError(
                    "同一批次流水号已存在但内容不同",
                    {"code": "EVENT_SEQ_REUSED",
                     "batch_id": batch_id, "local_seq": local_seq},
                )
            return _event_dict(existing, replay=True)

        if batch["status"] == "closed":
            # 结班后该批不能再放人、不能再有交回；但结班单清单内尚缺的
            # 较早入场明细允许照实补齐（一致性由 _validate_against_accepted 把关：
            # 流水号必须在结班清单内、不得晚于结班单、合计不得违背结班快照）。
            if kind != "admission":
                raise ConflictError(
                    "批次已结班，不能再补传交回或结班流水",
                    {"code": "BATCH_ALREADY_CLOSED"},
                )

        rows = conn.execute(
            """
            SELECT local_seq, event_kind, people, admitted_snapshot,
                   returned_snapshot, is_final, all_serials_json AS all_serials
            FROM adm_station_events WHERE batch_id = ?
            """,
            (batch_id,),
        ).fetchall()
        accepted = []
        for row in rows:
            item = dict(row)
            item["all_serials"] = (
                json.loads(item["all_serials"]) if item["all_serials"] else None
            )
            item["is_final"] = bool(item["is_final"])
            accepted.append(item)
        _validate_against_accepted(
            accepted, payload, int(batch["quota"])
        )

        seq = add_event(
            conn,
            "adm.station_event_intake",
            detail={**payload, "payload_hash": payload_hash},
        )
        conn.execute(
            """
            INSERT INTO adm_station_events(
                batch_id, station_id, local_seq, event_kind, people,
                admitted_snapshot, returned_snapshot, is_final, all_serials_json,
                payload_hash, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id, station_id, local_seq, kind, people,
                admitted_snapshot, returned_snapshot, 1 if is_final else 0,
                json.dumps(all_serials) if all_serials is not None else None,
                payload_hash, now_iso(), seq,
            ),
        )
        if is_final:
            conn.execute(
                "UPDATE adm_batches SET status = 'closed', closed_seq = ? "
                "WHERE batch_id = ?",
                (seq, batch_id),
            )
        saved = conn.execute(
            "SELECT * FROM adm_station_events WHERE id = last_insert_rowid()"
        ).fetchone()
        agg = _batch_aggregate(conn, batch_id)
        result = _event_dict(saved)
        result["batch_state_after"] = {
            "quota": int(batch["quota"]),
            "reported_admitted": agg["admitted"],
            "returned": agg["returned"],
            "still_held": int(batch["quota"]) - agg["returned"],
            "status": "closed" if is_final else batch["status"],
        }
        return result


def _validate_against_accepted(
    accepted: list[dict], candidate: dict, quota: int
) -> None:
    """把候选流水与全部已收流水放在一起做全局一致性检查。

    已收流水此前已通过同一套检查，因此这里只需验证候选加入后不变量仍成立，
    乱序、迟到、重复补传都走同一条路径。
    """
    kind = candidate["event_kind"]
    # 结班后不允许任何更大流水号的新记录（同号重放已在前面处理）。
    for row in accepted:
        if row["is_final"] and candidate["local_seq"] > row["local_seq"]:
            raise ConflictError(
                "批次已有结班单，不能再收录更晚流水",
                {"code": "AFTER_FINAL_SLIP",
                 "final_local_seq": row["local_seq"]},
            )
    if kind == "admission" and candidate["is_final"]:
        raise ValidationError("入场明细不能标记 is_final")

    combined = accepted + [candidate]
    admitted_total = sum(
        r["people"] for r in combined if r["event_kind"] == "admission"
    )
    returns = [r for r in combined if r["event_kind"] == "return"]
    max_returned = max((int(r["returned_snapshot"]) for r in returns), default=0)

    # 交回只能释放未用名额：已入场 + 累计交回 永远不得超过授权名额。
    # 这同时挡住超量入场与超量交回。
    if admitted_total + max_returned > quota:
        raise ConflictError(
            "记录与已收流水合计后超出本批授权名额",
            {"code": "BATCH_QUOTA_EXCEEDED", "quota": quota,
             "admitted_total": admitted_total,
             "returned_total": max_returned},
        )

    # 交回单快照必须与已收录的入场明细相容，且两张交回单之间单调。
    for row in returns:
        seq = row["local_seq"]
        known_admitted = sum(
            r["people"]
            for r in combined
            if r["event_kind"] == "admission" and r["local_seq"] <= seq
        )
        if int(row["admitted_snapshot"]) < known_admitted:
            raise ConflictError(
                "交回单确认的已接待人数少于已收录的入场明细",
                {"code": "ADMITTED_SNAPSHOT_CONFLICT",
                 "local_seq": seq,
                 "snapshot": row["admitted_snapshot"],
                 "known_admitted": known_admitted},
            )
        if int(row["returned_snapshot"]) < 0:
            raise ValidationError("累计交回快照不能为负")
    ordered_returns = sorted(returns, key=lambda r: r["local_seq"])
    for earlier, later in zip(ordered_returns, ordered_returns[1:]):
        if int(later["returned_snapshot"]) < int(earlier["returned_snapshot"]):
            raise ConflictError(
                "后一笔交回单的累计交回数少于更早交回单，额度不能加回",
                {"code": "RETURN_SNAPSHOT_REGRESSED",
                 "earlier_seq": earlier["local_seq"],
                 "later_seq": later["local_seq"]},
            )

    # 结班单必须把整批名额交代清楚：单据确认的已接待人数 + 累计交回 = 授权名额。
    # 注意此时部分入场明细可能尚未传齐，因此以结班单自身快照为准，
    # 「快照 >= 已收录入场合计」由上面的交回单相容性检查保证。
    finals = [r for r in combined if r["event_kind"] == "return" and r["is_final"]]
    if len(finals) > 1:
        raise ConflictError(
            "一批只能有一张结班单", {"code": "DUPLICATE_FINAL_SLIP"}
        )
    if finals:
        final = finals[0]
        final_admitted = int(final["admitted_snapshot"])
        final_returned = int(final["returned_snapshot"])
        if final_admitted + final_returned != quota:
            raise ConflictError(
                "结班单必须交回全部未用余量：已接待 + 累计交回 应等于授权名额",
                {"code": "FINAL_SLIP_AMOUNT_MISMATCH",
                 "quota": quota,
                 "slip_admitted": final_admitted,
                 "slip_returned": final_returned},
            )
        if final_admitted < admitted_total:
            raise ConflictError(
                "结班单确认的已接待人数少于已收录的入场明细",
                {"code": "FINAL_ADMITTED_MISMATCH",
                 "known_admitted": admitted_total,
                 "slip_admitted": final_admitted},
            )
        # 结班单自带的完整流水号清单必须自洽：包含自身、不含已收之外的未知号，
        # 且已收录的每个流水号都在清单内。馆员据此确认流水是否收齐。
        declared = list(final.get("all_serials") or [])
        known_seqs = {int(r["local_seq"]) for r in combined}
        declared_set = set(declared)
        if int(final["local_seq"]) not in declared_set:
            raise ConflictError(
                "结班单流水清单必须包含结班单自身流水号",
                {"code": "FINAL_SERIALS_INCOMPLETE"},
            )
        if not known_seqs.issubset(declared_set):
            raise ConflictError(
                "结班单流水清单遗漏了已收录的流水号",
                {"code": "FINAL_SERIALS_INCOMPLETE",
                 "missing_from_slip": sorted(known_seqs - declared_set)},
            )


def _event_dict(row, *, replay: bool = False) -> dict:
    result = {
        "batch_id": row["batch_id"],
        "local_seq": row["local_seq"],
        "event_kind": row["event_kind"],
        "people": row["people"],
        "admitted_snapshot": row["admitted_snapshot"],
        "returned_snapshot": row["returned_snapshot"],
        "is_final": bool(row["is_final"]),
        "all_serials": (
            json.loads(row["all_serials_json"])
            if row["all_serials_json"] else None
        ),
        "received_at": row["created_at"],
        "order_seq": row["order_seq"],
    }
    if replay:
        result["idempotent_replay"] = True
    return result


# ---------------------------------------------------------------------------
# 馆员视图：场次总览、批次明细（含结班缺流水提示）
# ---------------------------------------------------------------------------
def session_overview(conn, session_id: str) -> dict:
    session = _get_session(conn, session_id)
    totals = _session_totals(conn, session_id)
    capacity = int(session["capacity"])
    available = capacity - totals["booked"] - totals["still_held"]
    batch_rows = conn.execute(
        "SELECT * FROM adm_batches WHERE session_id = ? ORDER BY order_seq",
        (session_id,),
    ).fetchall()
    batches = []
    closed_missing = []
    for row in batch_rows:
        agg = _batch_aggregate(conn, row["batch_id"])
        event_rows = conn.execute(
            "SELECT local_seq FROM adm_station_events WHERE batch_id = ?",
            (row["batch_id"],),
        ).fetchall()
        received_seqs = sorted(int(r["local_seq"]) for r in event_rows)
        missing_serials = []
        if row["status"] == "closed":
            # 结班单自带的完整流水号清单是权威集合；馆员据此确认是否收齐。
            final_row = conn.execute(
                """
                SELECT all_serials_json FROM adm_station_events
                WHERE batch_id = ? AND is_final = 1
                """,
                (row["batch_id"],),
            ).fetchone()
            declared = (
                json.loads(final_row["all_serials_json"])
                if final_row is not None and final_row["all_serials_json"]
                else []
            )
            present = set(received_seqs)
            missing_serials = sorted(set(declared) - present)
            if missing_serials:
                closed_missing.append(
                    {"batch_id": row["batch_id"],
                     "station_id": row["station_id"],
                     "declared_serials": sorted(declared),
                     "missing_local_seqs": missing_serials}
                )
        batches.append(
            {
                "batch_id": row["batch_id"],
                "station_id": row["station_id"],
                "quota": int(row["quota"]),
                "status": row["status"],
                "reported_admitted": agg["admitted"],
                "returned": agg["returned"],
                "still_held": int(row["quota"]) - agg["returned"],
                "received_event_count": agg["event_count"],
                "received_local_seqs": received_seqs,
                "missing_local_seqs": missing_serials,
            }
        )
    return {
        "session_id": session_id,
        "name": session["name"],
        "capacity": capacity,
        "online_booked": totals["booked"],
        "authorized_total": totals["authorized"],
        "batch_still_held": totals["still_held"],
        "reported_admitted": totals["reported_admitted"],
        "available_for_booking": available,
        "batches": batches,
        "closed_batches_missing_serials": closed_missing,
    }


def list_sessions(conn) -> dict:
    rows = conn.execute(
        "SELECT session_id, name, capacity FROM adm_sessions ORDER BY order_seq"
    ).fetchall()
    return {"sessions": [dict(r) for r in rows]}
