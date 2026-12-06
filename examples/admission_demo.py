#!/usr/bin/env python3
"""端到端复跑示例：联展入场（线上整团预约 + 断网散客放行 + 乱序补传）。

直接运行：

    python3 -I examples/admission_demo.py

脚本在临时目录创建全新 SQLite 数据库、启动中心服务子进程，并为入场台建立
持久本地工作区。重点走通题目要求的顺序：

  1. 馆员开设场次（上限 100）、登记入场台、分批授权（每批从签发起占用名额）；
  2. 入场台断网，在本地工作区登记散客入场、交回部分余量、结班；
  3. 恢复联网后【先只补交回单】，服务端立即释放名额，参观团随即预约成功；
  4. 再补齐更早的入场明细与结班单，缺流水提示从有到无；
  5. 旧单原样重放（不再次释放）、同号改内容/超量/互斥记录被拒；
  6. 重启中心服务与离线台工作区后状态延续；并发预约不超发。
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "catalog_service.py"
STATION_CLI = ROOT / "station_console.py"
LIBRARIAN_TOKEN = "dev-librarian-token"

PASS = "✅"
INFO = "ℹ️ "
WARN = "⚠️ "


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Client:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}))

    def request(self, method, path, token=None, payload=None):
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as response:
                raw = response.read()
                body = json.loads(raw.decode("utf-8")) if raw else {}
                return response.status, body
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def post(self, path, token=None, payload=None):
        return self.request("POST", path, token, payload or {})

    def get(self, path, token=None):
        return self.request("GET", path, token)


class Server:
    def __init__(self, db_path: Path, port: int) -> None:
        self.db_path = db_path
        self.port = port
        self.proc = None
        self.log = open(db_path.with_suffix(".log"), "w", encoding="utf-8")

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(SERVICE), "serve",
             "--db", str(self.db_path), "--host", "127.0.0.1",
             "--port", str(self.port)],
            stdout=self.log, stderr=subprocess.STDOUT, cwd=str(ROOT),
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), 1):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("中心服务启动超时")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        self.log.close()

    def restart(self) -> None:
        self.stop()
        self.log = open(self.db_path.with_suffix(".log"), "a",
                        encoding="utf-8")
        self.start()


def cli(workspace: Path, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-I", str(STATION_CLI),
         "--workspace", str(workspace), *args],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"离线台命令失败: {' '.join(args)}\n{proc.stderr}")
    return json.loads(proc.stdout)


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  {PASS} {message}")


def main() -> int:
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    db_path = root / "center.db"
    workspace = root / "station-east"
    auth_file = root / "batch-b1-auth.json"
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    server = Server(db_path, port)
    client = Client(base)
    try:
        server.start()
        print(f"{INFO}中心服务已启动: {base}")

        # --- 1. 馆员开设场次、登记入场台、分批授权 ----------------------
        print("\n[1] 馆员开设场次并授权入场台")
        code, _ = client.post(
            "/api/admin/admission/sessions", LIBRARIAN_TOKEN,
            {"session_id": "s1", "name": "上午接待场", "capacity": 100})
        assert_true(code == 201, "开设场次 s1，总人数上限 100")

        code, station = client.post(
            "/api/admin/admission/stations", LIBRARIAN_TOKEN,
            {"station_id": "st-east", "name": "东门入场台"})
        assert_true(code == 201, "登记入场台 st-east 并取得办理令牌")
        station_token = station["token"]

        code, env = client.post(
            "/api/admin/admission/batches", LIBRARIAN_TOKEN,
            {"batch_id": "b1", "session_id": "s1",
             "station_id": "st-east", "quota": 10})
        assert_true(code == 201, "把 10 个名额分批授权给 st-east（b1）")
        auth_file.write_text(json.dumps(env, ensure_ascii=False),
                             encoding="utf-8")

        _, overview = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        assert_true(
            overview["batch_still_held"] == 10
            and overview["available_for_booking"] == 90,
            "授权从签发起占用 10 人，可预约余量为 90")

        # 第二个团与令牌，用于后面预约。
        client.post("/api/admin/groups", LIBRARIAN_TOKEN,
                    {"group_id": "g-tour", "name": "阳光中学参观团"})
        _, tok = client.post(
            "/api/admin/tokens", LIBRARIAN_TOKEN,
            {"role": "group", "group_id": "g-tour"})
        group_token = tok["token"]

        # --- 2. 断网：入场台在持久工作区办理 ----------------------------
        print("\n[2] 入口断网，入场台在本地工作区办理散客")
        cli(workspace, "init", "--station-id", "st-east",
            "--station-name", "东门入场台")
        loaded = cli(workspace, "load-batch", "--auth-file", str(auth_file))
        assert_true(loaded["available_for_walkin"] == 10,
                    "加载授权 b1，本地可放行名额 10")
        loaded_again = cli(workspace, "load-batch",
                           "--auth-file", str(auth_file))
        assert_true(loaded_again.get("idempotent_replay") is True
                    and loaded_again["available_for_walkin"] == 10,
                    "同一批授权重复加载不增加余额")

        cli(workspace, "admit", "--batch", "b1", "--people", "4")
        cli(workspace, "admit", "--batch", "b1", "--people", "3")
        slip = cli(workspace, "return", "--batch", "b1", "--amount", "2")
        assert_true(
            slip["admitted_to_this_point"] == 7
            and slip["cumulative_returned"] == 2,
            "交回单记录办理至该笔已接待 7 人、累计交回 2 人")
        try:
            cli(workspace, "admit", "--batch", "b1", "--people", "4")
            raise AssertionError("超量放行未被拦截")
        except AssertionError as error:
            if "未被拦截" in str(error):
                raise
            print(f"  {PASS} 只剩 1 个放行名额时，4 人散客被本地拒绝")
        final = cli(workspace, "close", "--batch", "b1")
        assert_true(
            final["slip_kind"] == "final_return"
            and final["serial_serials_complete"] == [1, 2, 3, 4],
            "结班单交回全部余量并附完整流水号 [1,2,3,4]")

        # --- 3. 恢复联网：先只补交回单，立即释放，再被预约 --------------
        print("\n[3] 恢复联网，先补交回单（入场明细尚未传齐）")
        pending = cli(workspace, "pending")["events"]
        return_slip = next(e for e in pending if e["local_seq"] == 3)
        code, out = client.post("/api/stations/me/events",
                                station_token, return_slip)
        assert_true(code == 200 and out["batch_state_after"]["returned"] == 2
                    and out["batch_state_after"]["reported_admitted"] == 0,
                    "服务端先收录交回单：释放 2 人，已上报入场仍为 0")

        _, overview = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        assert_true(overview["batch_still_held"] == 8,
                    "批次仍占用降为 8（10 - 已交回 2），名额已释放")

        code, booking = client.post(
            "/api/admission/bookings", group_token,
            {"session_id": "s1", "party_size": 2, "request_id": "tour-001"})
        assert_true(code == 201 and booking["status"] == "confirmed",
                    "释放出的 2 个名额立即被参观团整团预约")

        # --- 4. 补齐较早入场明细与结班单 --------------------------------
        print("\n[4] 补齐较早入场明细与结班单（乱序补传）")
        code, sync_out = None, None
        # 用 CLI sync 补传：seq1/seq2/seq4 新收录，seq3 原样幂等重放。
        sync_result = cli(workspace, "sync", "--server", base,
                          "--token", station_token)
        replays = [e for e in sync_result["accepted_events"]
                   if e["idempotent_replay"]]
        assert_true(
            sync_result["accepted_now"] == 4 and len(replays) == 1
            and replays[0]["local_seq"] == 3,
            "sync 收录 4 笔，其中 seq3 交回单为幂等重放、未再次释放")

        _, overview = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        batch = overview["batches"][0]
        assert_true(
            batch["status"] == "closed"
            and batch["reported_admitted"] == 7
            and batch["returned"] == 3
            and overview["closed_batches_missing_serials"] == [],
            "入场明细补齐：已上报入场 7 人，结班无缺流水")

        # --- 5. 各类拒绝与原记录保留 ------------------------------------
        print("\n[5] 旧单迟到、同号改内容、超量与互斥记录的裁决")
        # 旧交回单再次原样迟到：幂等，不再次释放。
        code, replay = client.post("/api/stations/me/events",
                                   station_token, return_slip)
        assert_true(code == 200 and replay.get("idempotent_replay") is True,
                    "旧交回单迟到原样重放，名额不再次释放")
        _, before = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        before_b1 = next(b for b in before["batches"]
                         if b["batch_id"] == "b1")

        # 同号不同内容。
        tampered = dict(return_slip)
        tampered["returned_snapshot"] = 9
        code, err = client.post("/api/stations/me/events",
                                station_token, tampered)
        assert_true(
            code == 409
            and err["error"]["details"]["code"] == "EVENT_SEQ_REUSED",
            "同号不同内容被拒绝（EVENT_SEQ_REUSED）")

        # 新开一批，演示超量与互斥。
        client.post("/api/admin/admission/batches", LIBRARIAN_TOKEN,
                    {"batch_id": "b2", "session_id": "s1",
                     "station_id": "st-east", "quota": 5})
        code, err = client.post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b2", "local_seq": 1, "event_kind": "admission",
             "people": 6, "is_final": False})
        assert_true(
            code == 409
            and err["error"]["details"]["code"] == "BATCH_QUOTA_EXCEEDED",
            "超过批次授权的入场明细被拒绝")
        # 已放 3 人却想交回 5（只能交未用的 2 个）。
        client.post("/api/stations/me/events", station_token,
                    {"batch_id": "b2", "local_seq": 1, "event_kind": "admission",
                     "people": 3, "is_final": False})
        code, err = client.post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b2", "local_seq": 2, "event_kind": "return",
             "people": 0, "admitted_snapshot": 3, "returned_snapshot": 5,
             "is_final": False})
        assert_true(code == 409, "交回已用来放人的名额被拒绝")

        _, after = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        after_b1 = next(b for b in after["batches"] if b["batch_id"] == "b1")
        assert_true(
            before_b1["still_held"] == after_b1["still_held"]
            and before_b1["reported_admitted"] == after_b1["reported_admitted"]
            and before_b1["returned"] == after_b1["returned"],
            "所有被拒记录都不影响 b1 原有有效记录与已释放名额")

        # 团员只查本团。
        code, mine = client.get("/api/admission/me/bookings", group_token)
        assert_true(code == 200 and len(mine["bookings"]) == 1
                    and mine["bookings"][0]["party_size"] == 2,
                    "团员只能查办本团预约")

        # --- 6. 重启续办与并发不超发 ------------------------------------
        print("\n[6] 重启续办与并发竞争")
        server.restart()
        _, overview = client.get(
            "/api/admin/admission/sessions/s1", LIBRARIAN_TOKEN)
        # b1 已上报入场 7 人，b2 被接受的入场 3 人，全场已上报入场合计 10。
        assert_true(overview["reported_admitted"] == 10
                    and overview["online_booked"] == 2,
                    "中心服务重启后入场、交回、预约状态延续")
        # 离线台工作区重启等价：重新读取仍是结班状态、无待补传。
        st = cli(workspace, "status", "--batch", "b1")
        assert_true(st["batches"][0]["status"] == "closed"
                    and st["batches"][0]["unsynced_events"] == 0,
                    "离线工作区重开后结班状态与同步标记延续")

        # 小容量场次上并发预约。
        client.post("/api/admin/admission/sessions", LIBRARIAN_TOKEN,
                    {"session_id": "s2", "name": "小班场", "capacity": 20})
        barrier = threading.Barrier(6)
        results: list[tuple[int, str]] = []

        def concurrent_book(index: int) -> None:
            gid = f"g-c{index}"
            client.post("/api/admin/groups", LIBRARIAN_TOKEN,
                        {"group_id": gid, "name": gid})
            _, token_body = client.post(
                "/api/admin/tokens", LIBRARIAN_TOKEN,
                {"role": "group", "group_id": gid})
            barrier.wait()
            code, body = client.post(
                "/api/admission/bookings", token_body["token"],
                {"session_id": "s2", "party_size": 6,
                 "request_id": f"r-{index}"})
            results.append((code, body.get("status", "")))

        threads = [threading.Thread(target=concurrent_book, args=(i,))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = sum(1 for code, status in results if code == 201)
        _, s2 = client.get(
            "/api/admin/admission/sessions/s2", LIBRARIAN_TOKEN)
        assert_true(
            accepted <= 3 and s2["online_booked"] == accepted * 6
            and s2["online_booked"] <= 20,
            f"6 笔 6 人并发预约仅 {accepted} 笔成功，线上 {s2['online_booked']} 人未超上限 20")

        print("\n🎉 全部断言通过：先收交回单释放名额、名额被预约、再补齐入场明细，"
              "且乱序/重放/拒绝/重启/并发均符合规则。")
        return 0
    finally:
        server.stop()
        temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
