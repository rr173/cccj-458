#!/usr/bin/env python3
"""入场台离线办理工具（断网可用的本地办理入口）。

每个入场台持有一个持久本地工作区（SQLite 目录）。授权包带服务端 HMAC 签名，
加载时校验「发给本站本台」；同一批授权重复加载不会增加余额。

本地只产生两类批次内流水，流水号在批次内唯一且严格递增：

* admission：登记一次散客入场人数，立即扣减可放行名额；
* return：交回任意未用余量，立即扣减相应放行资格，单据记录办理至该笔时
  已接待人数与累计交回名额；结班单交回全部余量并附完整流水号清单。

恢复联网后 sync 允许重复或乱序补传，服务端按 admission_service 的规则裁决。
另外提供 ``serve-local`` 子命令启动本地 HTTP 入口，断网期间可用 curl 办理。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

# 与服务端共享签名/哈希实现；离线工具本身不依赖服务端数据库。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from admission_service import (  # noqa: E402
    intake_event_payload_hash,
    verify_auth_payload,
)

LOCAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_batches (
    batch_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    session_name TEXT NOT NULL,
    station_id TEXT NOT NULL,
    station_name TEXT NOT NULL,
    quota INTEGER NOT NULL CHECK (quota > 0),
    signed_secret TEXT NOT NULL,
    signature TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'closed')),
    loaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES local_batches(batch_id),
    local_seq INTEGER NOT NULL,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('admission', 'return')),
    people INTEGER NOT NULL CHECK (people >= 0),
    admitted_snapshot INTEGER,
    returned_snapshot INTEGER,
    is_final INTEGER NOT NULL DEFAULT 0 CHECK (is_final IN (0, 1)),
    all_serials_json TEXT,
    payload_hash TEXT NOT NULL,
    synced_order_seq INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (batch_id, local_seq)
);
"""


class LocalError(Exception):
    def __init__(self, status: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(workspace: Path) -> sqlite3.Connection:
    workspace.mkdir(parents=True, exist_ok=True)
    db_path = workspace / "station.db"
    conn = sqlite3.connect(str(db_path), timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 20000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(LOCAL_SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init_workspace(workspace: Path, station_id: str, station_name: str) -> dict:
    conn = connect(workspace)
    try:
        with transaction(conn):
            row = conn.execute(
                "SELECT value FROM workspace_meta WHERE key = 'station_id'"
            ).fetchone()
            if row is not None and row["value"] != station_id:
                raise LocalError(
                    "CONFLICT",
                    "该工作区已绑定其他入场台",
                    {"bound_station_id": row["value"]},
                )
            conn.execute(
                "INSERT OR IGNORE INTO workspace_meta(key, value) VALUES "
                "('station_id', ?), ('station_name', ?)",
                (station_id, station_name),
            )
            conn.execute(
                "UPDATE workspace_meta SET value = ? WHERE key = 'station_name'",
                (station_name,),
            )
    finally:
        conn.close()
    return {"workspace": str(workspace.resolve()),
            "station_id": station_id, "station_name": station_name}


def _workspace_station(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM workspace_meta WHERE key = 'station_id'"
    ).fetchone()
    if row is None:
        raise LocalError("NOT_INITIALIZED", "工作区尚未初始化，请先 init")
    name_row = conn.execute(
        "SELECT value FROM workspace_meta WHERE key = 'station_name'"
    ).fetchone()
    return {"station_id": row["value"],
            "station_name": name_row["value"] if name_row else ""}


def load_batch(workspace: Path, auth_file: Path) -> dict:
    envelope = json.loads(Path(auth_file).read_text(encoding="utf-8"))
    try:
        payload = envelope["authorization"]
        secret = envelope["secret"]
        signature = envelope["signature"]
    except (KeyError, TypeError) as exc:
        raise LocalError("VALIDATION_ERROR", "授权文件结构不完整") from exc
    conn = connect(workspace)
    try:
        station = _workspace_station(conn)
        if payload.get("station_id") != station["station_id"]:
            raise LocalError(
                "FORBIDDEN",
                "授权包签发给其他入场台，本工作区不能加载",
                {"authorized_station_id": payload.get("station_id"),
                 "workspace_station_id": station["station_id"]},
            )
        if not verify_auth_payload(payload, secret, signature):
            raise LocalError("BAD_SIGNATURE", "授权包签名校验失败")
        with transaction(conn):
            existing = conn.execute(
                "SELECT * FROM local_batches WHERE batch_id = ?",
                (payload["batch_id"],),
            ).fetchone()
            if existing is not None:
                # 加载同一批授权两次不得增加余额：原样幂等返回。
                return _batch_status(conn, existing, replay=True)
            conn.execute(
                """
                INSERT INTO local_batches(
                    batch_id, session_id, session_name, station_id, station_name,
                    quota, signed_secret, signature, status, loaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    payload["batch_id"], payload["session_id"],
                    payload["session_name"], payload["station_id"],
                    payload["station_name"], int(payload["quota"]),
                    secret, signature, now_iso(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM local_batches WHERE batch_id = ?",
                (payload["batch_id"],),
            ).fetchone()
        return _batch_status(conn, row)
    finally:
        conn.close()


def _local_state(conn: sqlite3.Connection, batch_id: str) -> dict:
    rows = conn.execute(
        "SELECT * FROM local_events WHERE batch_id = ? ORDER BY local_seq",
        (batch_id,),
    ).fetchall()
    admitted = sum(int(r["people"]) for r in rows if r["event_kind"] == "admission")
    returned = max(
        (int(r["returned_snapshot"]) for r in rows if r["event_kind"] == "return"),
        default=0,
    )
    return {
        "admitted": admitted,
        "returned": returned,
        "events": rows,
    }


def _get_open_batch(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM local_batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise LocalError("NOT_FOUND", f"工作区没有该批次授权: {batch_id}")
    if row["status"] == "closed":
        raise LocalError("BATCH_CLOSED", "批次已结班，不能再办理")
    return row


def admit(workspace: Path, batch_id: str, people: int) -> dict:
    if not isinstance(people, int) or isinstance(people, bool) or people < 1:
        raise LocalError("VALIDATION_ERROR", "入场人数必须是 >= 1 的整数")
    conn = connect(workspace)
    try:
        with transaction(conn):
            batch = _get_open_batch(conn, batch_id)
            state = _local_state(conn, batch_id)
            available = int(batch["quota"]) - state["admitted"] - state["returned"]
            if people > available:
                raise LocalError(
                    "INSUFFICIENT_QUOTA",
                    "可放行名额不足",
                    {"quota": int(batch["quota"]),
                     "admitted": state["admitted"],
                     "returned": state["returned"],
                     "available": available, "requested": people},
                )
            next_seq = (
                conn.execute(
                    "SELECT COALESCE(MAX(local_seq), 0) + 1 AS nxt "
                    "FROM local_events WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()["nxt"]
            )
            event = {
                "batch_id": batch_id,
                "local_seq": int(next_seq),
                "event_kind": "admission",
                "people": people,
                "admitted_snapshot": None,
                "returned_snapshot": None,
                "is_final": False,
                "all_serials": None,
            }
            conn.execute(
                """
                INSERT INTO local_events(
                    batch_id, local_seq, event_kind, people, admitted_snapshot,
                    returned_snapshot, is_final, payload_hash, created_at
                ) VALUES (?, ?, 'admission', ?, NULL, NULL, 0, ?, ?)
                """,
                (batch_id, next_seq, people,
                 intake_event_payload_hash(event), now_iso()),
            )
        return _batch_status(
            conn,
            conn.execute(
                "SELECT * FROM local_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone(),
        )
    finally:
        conn.close()


def _record_return(
    conn: sqlite3.Connection, batch_id: str, amount: int, *, is_final: bool
) -> dict:
    batch = _get_open_batch(conn, batch_id)
    state = _local_state(conn, batch_id)
    remaining = int(batch["quota"]) - state["admitted"] - state["returned"]
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
        raise LocalError("VALIDATION_ERROR", "交回名额必须是 >= 0 的整数")
    if is_final:
        amount = remaining
    elif amount == 0:
        raise LocalError("VALIDATION_ERROR", "非结班交回单名额必须 >= 1")
    if amount > remaining:
        raise LocalError(
            "INSUFFICIENT_QUOTA",
            "未用余量不足，已用来放人的名额不能交回",
            {"remaining": remaining, "requested": amount,
             "admitted": state["admitted"]},
        )
    next_seq = conn.execute(
        "SELECT COALESCE(MAX(local_seq), 0) + 1 AS nxt "
        "FROM local_events WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()["nxt"]
    new_returned = state["returned"] + amount
    all_serials = None
    if is_final:
        # 结班单附该批截至结班的全部流水号，供馆员核对是否收齐。
        all_serials = sorted(
            int(r["local_seq"]) for r in state["events"]
        ) + [int(next_seq)]
    event = {
        "batch_id": batch_id,
        "local_seq": int(next_seq),
        "event_kind": "return",
        "people": 0,
        "admitted_snapshot": state["admitted"],
        "returned_snapshot": new_returned,
        "is_final": is_final,
        "all_serials": all_serials,
    }
    conn.execute(
        """
        INSERT INTO local_events(
            batch_id, local_seq, event_kind, people, admitted_snapshot,
            returned_snapshot, is_final, all_serials_json, payload_hash, created_at
        ) VALUES (?, ?, 'return', 0, ?, ?, ?, ?, ?, ?)
        """,
        (batch_id, next_seq, state["admitted"], new_returned,
         1 if is_final else 0,
         json.dumps(all_serials) if all_serials is not None else None,
         intake_event_payload_hash(event), now_iso()),
    )
    if is_final:
        conn.execute(
            "UPDATE local_batches SET status = 'closed' WHERE batch_id = ?",
            (batch_id,),
        )
    slip = _slip_dict(
        conn,
        conn.execute(
            "SELECT * FROM local_events WHERE batch_id = ? AND local_seq = ?",
            (batch_id, next_seq),
        ).fetchone(),
        batch,
    )
    return slip


def return_quota(workspace: Path, batch_id: str, amount: int) -> dict:
    conn = connect(workspace)
    try:
        with transaction(conn):
            slip = _record_return(conn, batch_id, amount, is_final=False)
        return slip
    finally:
        conn.close()


def close_batch(workspace: Path, batch_id: str) -> dict:
    conn = connect(workspace)
    try:
        with transaction(conn):
            slip = _record_return(conn, batch_id, 0, is_final=True)
        return slip
    finally:
        conn.close()


def _slip_dict(conn: sqlite3.Connection, event: sqlite3.Row,
               batch: sqlite3.Row) -> dict:
    if event["all_serials_json"]:
        complete_serials = json.loads(event["all_serials_json"])
    else:
        complete_serials = [
            int(r["local_seq"])
            for r in conn.execute(
                "SELECT local_seq FROM local_events WHERE batch_id = ? "
                "ORDER BY local_seq",
                (event["batch_id"],),
            ).fetchall()
        ]
    return {
        "slip_kind": "final_return" if event["is_final"] else "return",
        "batch_id": event["batch_id"],
        "session_id": batch["session_id"],
        "station_id": batch["station_id"],
        "local_seq": int(event["local_seq"]),
        "admitted_to_this_point": int(event["admitted_snapshot"]),
        "cumulative_returned": int(event["returned_snapshot"]),
        "quota": int(batch["quota"]),
        "serial_serials_complete": complete_serials,
        "created_at": event["created_at"],
    }


def _batch_status(conn: sqlite3.Connection, batch: sqlite3.Row,
                  *, replay: bool = False) -> dict:
    state = _local_state(conn, batch["batch_id"])
    unsynced = conn.execute(
        "SELECT COUNT(*) AS n FROM local_events "
        "WHERE batch_id = ? AND synced_order_seq IS NULL",
        (batch["batch_id"],),
    ).fetchone()["n"]
    result = {
        "batch_id": batch["batch_id"],
        "session_id": batch["session_id"],
        "station_id": batch["station_id"],
        "quota": int(batch["quota"]),
        "status": batch["status"],
        "admitted": state["admitted"],
        "cumulative_returned": state["returned"],
        "available_for_walkin": int(batch["quota"])
        - state["admitted"] - state["returned"],
        "event_count": len(state["events"]),
        "unsynced_events": int(unsynced),
    }
    if replay:
        result["idempotent_replay"] = True
    return result


def status(workspace: Path, batch_id: str | None = None) -> dict:
    conn = connect(workspace)
    try:
        station = _workspace_station(conn)
        if batch_id:
            batch = conn.execute(
                "SELECT * FROM local_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise LocalError("NOT_FOUND", f"工作区没有该批次: {batch_id}")
            batches = [_batch_status(conn, batch)]
        else:
            batches = [
                _batch_status(conn, row)
                for row in conn.execute(
                    "SELECT * FROM local_batches ORDER BY loaded_at"
                ).fetchall()
            ]
        return {"station_id": station["station_id"],
                "station_name": station["station_name"],
                "workspace": str(workspace.resolve()), "batches": batches}
    finally:
        conn.close()


def pending_events(workspace: Path) -> list[dict]:
    conn = connect(workspace)
    try:
        rows = conn.execute(
            "SELECT * FROM local_events WHERE synced_order_seq IS NULL "
            "ORDER BY batch_id, local_seq"
        ).fetchall()
        return [_event_payload(r) for r in rows]
    finally:
        conn.close()


def _event_payload(row: sqlite3.Row) -> dict:
    return {
        "batch_id": row["batch_id"],
        "local_seq": int(row["local_seq"]),
        "event_kind": row["event_kind"],
        "people": int(row["people"]),
        "admitted_snapshot": (int(row["admitted_snapshot"])
                              if row["admitted_snapshot"] is not None else None),
        "returned_snapshot": (int(row["returned_snapshot"])
                              if row["returned_snapshot"] is not None else None),
        "is_final": bool(row["is_final"]),
        "all_serials": (json.loads(row["all_serials_json"])
                        if row["all_serials_json"] else None),
    }


def mark_synced(workspace: Path, batch_id: str, local_seq: int,
                order_seq: int) -> None:
    conn = connect(workspace)
    try:
        with transaction(conn):
            conn.execute(
                """
                UPDATE local_events SET synced_order_seq = ?
                WHERE batch_id = ? AND local_seq = ?
                """,
                (order_seq, batch_id, local_seq),
            )
    finally:
        conn.close()


def sync(workspace: Path, server_url: str, token: str,
         *, stop_on_reject: bool = True) -> dict:
    """把全部未同步流水补传到中心服务，允许乱序与重复。

    服务端拒绝某笔（同号改内容、超量、互斥）时记录原因并按策略停止；
    已被服务端接受的更早/更晚流水不受影响，本地保留全部原始流水。
    """
    events = pending_events(workspace)
    results = []
    accepted = 0
    rejected = []
    # 与中心服务/演示客户端保持一致：忽略环境代理，直连本地服务。
    opener = build_opener(ProxyHandler({}))
    for event in events:
        request = Request(
            server_url.rstrip("/") + "/api/stations/me/events",
            data=json.dumps(event, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        try:
            with opener.open(request, timeout=30) as response:
                body = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = json.loads(error.read().decode("utf-8"))
            rejected.append({"event": event, "http_status": error.code,
                             "error": detail.get("error", {})})
            if stop_on_reject:
                break
            continue
        order_seq = body.get("order_seq")
        if order_seq is not None:
            mark_synced(workspace, event["batch_id"], event["local_seq"],
                        int(order_seq))
        accepted += 1
        results.append({"batch_id": event["batch_id"],
                        "local_seq": event["local_seq"],
                        "idempotent_replay": body.get("idempotent_replay", False),
                        "order_seq": order_seq})
    return {"submitted": len(events), "accepted_now": accepted,
            "rejected": rejected, "accepted_events": results,
            "remaining_unsynced": len(pending_events(workspace))}


# ---------------------------------------------------------------------------
# 本地 HTTP 入口（断网期间同样可用；sync 仍需联网到中心服务）
# ---------------------------------------------------------------------------
class LocalStationHandler(BaseHTTPRequestHandler):
    workspace: Path = Path(".")
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[local] {fmt % args}\n")

    def _send(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise LocalError("VALIDATION_ERROR", "请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/local/status":
                self._send(200, status(self.workspace))
                return
            if path == "/local/pending":
                self._send(200, {"events": pending_events(self.workspace)})
                return
            self._send(404, {"error": {"code": "NOT_FOUND", "message": path}})
        except LocalError as error:
            self._send(500, {"error": {"code": error.status,
                                       "message": error.message}})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json()
            if path == "/local/admit":
                self._send(201, admit(
                    self.workspace, body["batch_id"], int(body["people"])))
            elif path == "/local/return":
                self._send(201, return_quota(
                    self.workspace, body["batch_id"], int(body["amount"])))
            elif path == "/local/close":
                self._send(201, close_batch(self.workspace, body["batch_id"]))
            else:
                self._send(404, {"error": {"code": "NOT_FOUND", "message": path}})
        except LocalError as error:
            http_status = 409 if error.status in (
                "INSUFFICIENT_QUOTA", "BATCH_CLOSED", "CONFLICT") else 400
            if error.status == "NOT_FOUND":
                http_status = 404
            self._send(http_status,
                       {"error": {"code": error.status, "message": error.message,
                                  "details": error.details}})
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"error": {"code": "VALIDATION_ERROR",
                                       "message": str(exc)}})


def serve_local(workspace: Path, host: str, port: int) -> None:
    handler = type("ConfiguredLocalHandler", (LocalStationHandler,),
                   {"workspace": Path(workspace)})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    actual_host, actual_port = server.server_address[:2]
    print(f"入场台本地办理入口: http://{actual_host}:{actual_port}", flush=True)
    print(f"工作区: {Path(workspace).resolve()}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="入场台离线办理工具")
    parser.add_argument("--workspace", required=True, type=Path,
                        help="持久本地工作区目录")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化并绑定本台工作区")
    p_init.add_argument("--station-id", required=True)
    p_init.add_argument("--station-name", required=True)

    p_load = sub.add_parser("load-batch", help="校验并加载一批授权（重复加载幂等）")
    p_load.add_argument("--auth-file", required=True, type=Path)

    p_admit = sub.add_parser("admit", help="登记一次散客入场")
    p_admit.add_argument("--batch", required=True)
    p_admit.add_argument("--people", required=True, type=int)

    p_return = sub.add_parser("return", help="交回任意未用余量")
    p_return.add_argument("--batch", required=True)
    p_return.add_argument("--amount", required=True, type=int)

    p_close = sub.add_parser("close", help="结班：交回全部余量并封批")
    p_close.add_argument("--batch", required=True)

    p_status = sub.add_parser("status", help="查看工作区各批余额与同步情况")
    p_status.add_argument("--batch", help="只查看指定批次")
    sub.add_parser("pending", help="列出尚未补传的流水")

    p_serve = sub.add_parser("serve-local", help="启动断网本地 HTTP 办理入口")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8091)

    p_sync = sub.add_parser("sync", help="恢复联网后补传全部未同步流水")
    p_sync.add_argument("--server", required=True, help="中心服务地址，如 http://127.0.0.1:8080")
    p_sync.add_argument("--token", required=True, help="本入场台办理令牌")
    p_sync.add_argument("--continue-on-reject", action="store_true",
                        help="遇到拒绝仍继续补传后续流水")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            result = init_workspace(args.workspace, args.station_id,
                                    args.station_name)
        elif args.command == "load-batch":
            result = load_batch(args.workspace, args.auth_file)
        elif args.command == "admit":
            result = admit(args.workspace, args.batch, args.people)
        elif args.command == "return":
            result = return_quota(args.workspace, args.batch, args.amount)
        elif args.command == "close":
            result = close_batch(args.workspace, args.batch)
        elif args.command == "status":
            result = status(args.workspace, args.batch)
        elif args.command == "pending":
            result = {"events": pending_events(args.workspace)}
        elif args.command == "sync":
            result = sync(args.workspace, args.server, args.token,
                          stop_on_reject=not args.continue_on_reject)
        elif args.command == "serve-local":
            serve_local(args.workspace, args.host, args.port)
            return 0
        else:  # pragma: no cover
            raise LocalError("VALIDATION_ERROR", f"未知命令: {args.command}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except LocalError as error:
        print(json.dumps({"error": {"code": error.status,
                                    "message": error.message,
                                    "details": error.details}},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    except FileNotFoundError as error:
        print(json.dumps({"error": {"code": "NOT_FOUND", "message": str(error)}},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    except json.JSONDecodeError as error:
        print(json.dumps({"error": {"code": "VALIDATION_ERROR",
                                    "message": f"授权文件不是合法 JSON: {error}"}},
                         ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
