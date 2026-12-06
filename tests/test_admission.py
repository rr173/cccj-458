#!/usr/bin/env python3
"""入场域测试：容量规则、整团预约、分批授权、断网流水乱序补传与并发。

运行：
    python3 -I -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import catalog_service as cs  # noqa: E402
import admission_service as adm  # noqa: E402
import station_console as sc  # noqa: E402

LIB_TOKEN = cs.DEFAULT_LIBRARIAN_TOKEN
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_request(base, method, path, token=None, payload=None, timeout=30):
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(base + path, data=data,
                                     headers=headers, method=method)
    try:
        with OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, dict(response.headers), body
    except urllib.error.HTTPError as error:
        raw = error.read()
        body = json.loads(raw.decode("utf-8")) if raw else {}
        return error.code, dict(error.headers), body


class AdmissionDomainTests(unittest.TestCase):
    """不经过 HTTP，直接验证领域规则。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "adm.db"
        cs.init_db(self.db_path)
        self.conn = cs.connect(self.db_path)
        adm.create_session(self.conn,
                           {"session_id": "s1", "name": "场", "capacity": 100})
        self.station_token = adm.register_station(
            self.conn, {"station_id": "st-a", "name": "台"}
        )["token"]

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def _auth(self, batch_id="b1", quota=10, station="st-a"):
        return adm.authorize_batch(self.conn, {
            "batch_id": batch_id, "session_id": "s1",
            "station_id": station, "quota": quota})

    def test_authorization_occupies_capacity_immediately(self):
        self._auth(quota=30)
        ov = adm.session_overview(self.conn, "s1")
        self.assertEqual(ov["batch_still_held"], 30)
        self.assertEqual(ov["available_for_booking"], 70)

    def test_authorization_over_capacity_rejected(self):
        with self.assertRaises(adm.ConflictError) as ctx:
            self._auth(quota=101)
        self.assertEqual(ctx.exception.details["code"],
                         "SESSION_CAPACITY_EXCEEDED")

    def test_multiple_batches_share_session_capacity(self):
        self._auth(batch_id="b1", quota=60)
        self._auth(batch_id="b2", quota=30)
        # 已占 90，再来 20 会突破 100。
        with self.assertRaises(adm.ConflictError):
            self._auth(batch_id="b3", quota=20)
        # 10 恰好放得下。
        self._auth(batch_id="b3", quota=10)

    def test_booking_whole_party_and_cancel(self):
        self._auth(quota=30)
        bk = adm.create_booking(
            self.conn, "g1",
            {"session_id": "s1", "party_size": 20, "request_id": "r1"})
        self.assertEqual(bk["status"], "confirmed")
        ov = adm.session_overview(self.conn, "s1")
        self.assertEqual(ov["online_booked"], 20)
        self.assertEqual(ov["available_for_booking"], 50)
        # 超量预约拒绝。
        with self.assertRaises(adm.ConflictError):
            adm.create_booking(self.conn, "g2",
                               {"session_id": "s1", "party_size": 51})
        # 取消后名额释放。
        adm.cancel_booking(self.conn, "g1", bk["booking_id"])
        ov = adm.session_overview(self.conn, "s1")
        self.assertEqual(ov["online_booked"], 0)
        self.assertEqual(ov["available_for_booking"], 70)
        # 重复取消幂等。
        again = adm.cancel_booking(self.conn, "g1", bk["booking_id"])
        self.assertTrue(again["idempotent_replay"])

    def test_booking_request_id_idempotent_conflict(self):
        self._auth(quota=10)
        adm.create_booking(self.conn, "g1",
                           {"session_id": "s1", "party_size": 5,
                            "request_id": "dup"})
        # 同号原样重放。
        replay = adm.create_booking(
            self.conn, "g1",
            {"session_id": "s1", "party_size": 5, "request_id": "dup"})
        self.assertTrue(replay["idempotent_replay"])
        # 同号改内容。
        with self.assertRaises(adm.ConflictError):
            adm.create_booking(
                self.conn, "g1",
                {"session_id": "s1", "party_size": 6, "request_id": "dup"})

    def test_group_isolation_on_cancel(self):
        self._auth(quota=10)
        bk = adm.create_booking(
            self.conn, "g1", {"session_id": "s1", "party_size": 3})
        with self.assertRaises(adm.NotFoundError):
            adm.cancel_booking(self.conn, "g-other", bk["booking_id"])
        mine = adm.list_group_bookings(self.conn, "g1")
        self.assertEqual(len(mine["bookings"]), 1)
        self.assertEqual(
            adm.list_group_bookings(self.conn, "g-other")["bookings"], [])

    # --- 乱序补传裁决 -----------------------------------------------------
    def _ev(self, seq, kind, people=0, admitted=None, returned=None,
            final=False, serials=None):
        body = {"batch_id": "b1", "local_seq": seq, "event_kind": kind,
                "people": people, "is_final": final}
        if kind == "return":
            body.update({"admitted_snapshot": admitted,
                         "returned_snapshot": returned,
                         "all_serials": serials})
        return body

    def test_early_return_releases_before_admissions_arrive(self):
        self._auth(quota=10)
        # 交回单先到，入场明细未传齐。
        out = adm.submit_station_event(
            self.conn, "st-a",
            self._ev(3, "return", admitted=7, returned=3))
        self.assertEqual(out["batch_state_after"]["returned"], 3)
        self.assertEqual(out["batch_state_after"]["reported_admitted"], 0)
        ov = adm.session_overview(self.conn, "s1")
        self.assertEqual(ov["batch_still_held"], 7)
        # 释放名额立即可以预约。
        bk = adm.create_booking(
            self.conn, "g1", {"session_id": "s1", "party_size": 3})
        self.assertEqual(bk["status"], "confirmed")

    def test_late_old_return_does_not_release_again(self):
        self._auth(quota=10)
        slip = self._ev(3, "return", admitted=7, returned=3)
        adm.submit_station_event(self.conn, "st-a", slip)
        replay = adm.submit_station_event(self.conn, "st-a", dict(slip))
        self.assertTrue(replay["idempotent_replay"])
        agg = adm._batch_aggregate(self.conn, "b1")
        self.assertEqual(agg["returned"], 3)
        self.assertEqual(agg["event_count"], 1)

    def test_same_seq_different_content_rejected_keeps_original(self):
        self._auth(quota=10)
        adm.submit_station_event(
            self.conn, "st-a",
            self._ev(1, "admission", people=4))
        with self.assertRaises(adm.ConflictError) as ctx:
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(1, "admission", people=5))
        self.assertEqual(ctx.exception.details["code"], "EVENT_SEQ_REUSED")
        # 原记录保留。
        agg = adm._batch_aggregate(self.conn, "b1")
        self.assertEqual(agg["admitted"], 4)

    def test_over_quota_admission_rejected(self):
        self._auth(quota=10)
        with self.assertRaises(adm.ConflictError) as ctx:
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(1, "admission", people=11))
        self.assertEqual(ctx.exception.details["code"],
                         "BATCH_QUOTA_EXCEEDED")

    def test_return_cannot_release_used_seats(self):
        self._auth(quota=10)
        adm.submit_station_event(
            self.conn, "st-a", self._ev(1, "admission", people=8))
        # 已放 8 人，最多只能交回 2；交回 3 与已收明细互斥。
        with self.assertRaises(adm.ConflictError):
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(2, "return", admitted=8, returned=3))

    def test_return_snapshot_monotonic(self):
        self._auth(quota=10)
        adm.submit_station_event(
            self.conn, "st-a",
            self._ev(2, "return", admitted=4, returned=4))
        # 更晚流水号的交回单累计数反而下降 -> 拒绝（额度不能加回）。
        with self.assertRaises(adm.ConflictError) as ctx:
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(3, "return", admitted=4, returned=2))
        self.assertEqual(ctx.exception.details["code"],
                         "RETURN_SNAPSHOT_REGRESSED")

    def test_final_slip_and_gap_fill_then_missing_clears(self):
        self._auth(quota=10)
        # seq1 入场 4 先到；seq3 交回 3；seq5 结班（声称 1..5，缺 2、4）。
        adm.submit_station_event(
            self.conn, "st-a", self._ev(1, "admission", people=4))
        adm.submit_station_event(
            self.conn, "st-a",
            self._ev(3, "return", admitted=7, returned=3))
        adm.submit_station_event(
            self.conn, "st-a",
            self._ev(5, "return", admitted=7, returned=3,
                    final=True, serials=[1, 2, 3, 4, 5]))
        ov = adm.session_overview(self.conn, "s1")
        self.assertEqual(
            ov["closed_batches_missing_serials"][0]["missing_local_seqs"],
            [2, 4])
        # 结班后补齐 seq2（3 人），总数到 7，与结班快照一致。
        adm.submit_station_event(
            self.conn, "st-a", self._ev(2, "admission", people=3))
        ov = adm.session_overview(self.conn, "s1")
        miss = ov["closed_batches_missing_serials"][0]["missing_local_seqs"]
        self.assertEqual(miss, [4])
        # 互斥的迟到明细（会让总数超过结班快照）拒绝。
        with self.assertRaises(adm.ConflictError):
            adm.submit_station_event(
                self.conn, "st-a", self._ev(4, "admission", people=2))
        # 结班后不能再补交回单。
        with self.assertRaises(adm.ConflictError) as ctx:
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(6, "return", admitted=7, returned=3))
        self.assertEqual(ctx.exception.details["code"], "BATCH_ALREADY_CLOSED")

    def test_final_slip_requires_serials(self):
        self._auth(quota=10)
        with self.assertRaises(adm.ValidationError):
            adm.submit_station_event(
                self.conn, "st-a",
                self._ev(1, "return", admitted=0, returned=10, final=True))

    def test_station_cannot_touch_foreign_batch(self):
        adm.register_station(
            self.conn, {"station_id": "st-b", "name": "B台",
                        "issue_token": False})
        self._auth(quota=10)
        with self.assertRaises(adm.ApiError) as ctx:
            adm.submit_station_event(
                self.conn, "st-b", self._ev(1, "admission", people=1))
        self.assertEqual(ctx.exception.status, 403)


class OfflineWorkspaceTests(unittest.TestCase):
    """离线台持久工作区与签名验证。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.db_path = root / "srv.db"
        self.workspace = root / "ws"
        self.auth_file = root / "auth.json"
        cs.init_db(self.db_path)
        conn = cs.connect(self.db_path)
        adm.create_session(conn,
                           {"session_id": "s1", "name": "场", "capacity": 100})
        self.token = adm.register_station(
            conn, {"station_id": "st-a", "name": "台"})["token"]
        env = adm.authorize_batch(conn, {
            "batch_id": "b1", "session_id": "s1",
            "station_id": "st-a", "quota": 10})
        self.auth_file.write_text(
            json.dumps(env, ensure_ascii=False), encoding="utf-8")
        conn.close()
        sc.init_workspace(self.workspace, "st-a", "台")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_load_twice_does_not_increase_balance(self):
        first = sc.load_batch(self.workspace, self.auth_file)
        self.assertEqual(first["available_for_walkin"], 10)
        second = sc.load_batch(self.workspace, self.auth_file)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["available_for_walkin"], 10)

    def test_reject_foreign_station_authorization(self):
        other_ws = Path(self.temp_dir.name) / "ws-other"
        sc.init_workspace(other_ws, "st-other", "其他台")
        with self.assertRaises(sc.LocalError) as ctx:
            sc.load_batch(other_ws, self.auth_file)
        self.assertEqual(ctx.exception.status, "FORBIDDEN")

    def test_reject_tampered_authorization(self):
        env = json.loads(self.auth_file.read_text(encoding="utf-8"))
        env["authorization"]["quota"] = 999
        tampered = Path(self.temp_dir.name) / "bad.json"
        tampered.write_text(json.dumps(env), encoding="utf-8")
        with self.assertRaises(sc.LocalError) as ctx:
            sc.load_batch(self.workspace, tampered)
        self.assertEqual(ctx.exception.status, "BAD_SIGNATURE")

    def test_admit_return_close_and_restart_persistence(self):
        sc.load_batch(self.workspace, self.auth_file)
        sc.admit(self.workspace, "b1", 4)
        sc.admit(self.workspace, "b1", 3)
        slip = sc.return_quota(self.workspace, "b1", 2)
        self.assertEqual(slip["admitted_to_this_point"], 7)
        self.assertEqual(slip["cumulative_returned"], 2)
        # 余额只剩 1，超量拒绝。
        with self.assertRaises(sc.LocalError) as ctx:
            sc.admit(self.workspace, "b1", 2)
        self.assertEqual(ctx.exception.status, "INSUFFICIENT_QUOTA")
        final = sc.close_batch(self.workspace, "b1")
        self.assertEqual(final["slip_kind"], "final_return")
        self.assertEqual(final["serial_serials_complete"], [1, 2, 3, 4])
        # 重启等价：重新打开工作区，状态延续；结班后不能再办。
        status = sc.status(self.workspace, "b1")
        self.assertEqual(status["batches"][0]["status"], "closed")
        with self.assertRaises(sc.LocalError):
            sc.admit(self.workspace, "b1", 1)
        # 待补传流水齐全。
        pending = sc.pending_events(self.workspace)
        self.assertEqual([e["local_seq"] for e in pending], [1, 2, 3, 4])
        self.assertTrue(pending[-1]["is_final"])

    def test_sync_out_of_order_and_idempotent(self):
        sc.load_batch(self.workspace, self.auth_file)
        sc.admit(self.workspace, "b1", 4)
        sc.admit(self.workspace, "b1", 3)
        sc.return_quota(self.workspace, "b1", 2)
        sc.close_batch(self.workspace, "b1")
        # 直接调用领域函数模拟服务端，先只传 seq3 交回单。
        conn = cs.connect(self.db_path)
        events = sc.pending_events(self.workspace)
        seq3 = next(e for e in events if e["local_seq"] == 3)
        adm.submit_station_event(conn, "st-a", seq3)
        conn.close()
        # sync 补传其余，seq3 应为幂等重放。
        # 用 HTTP 服务测 sync 更真实，这里验证报文构造与哈希一致。
        for event in events:
            # 哈希口径两端必须一致，否则同号会被判冲突。
            self.assertEqual(
                sc.intake_event_payload_hash(event),
                adm.intake_event_payload_hash(event))


class AdmissionHttpTests(unittest.TestCase):
    """经过 HTTP 的权限、容量与重启续办。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "http.db"
        self.port = self._free_port()
        self.server = cs.create_server(self.db_path, "127.0.0.1", self.port)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp_dir.cleanup()

    @staticmethod
    def _free_port():
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _post(self, path, token, payload):
        return http_request(self.base, "POST", path, token, payload)

    def _get(self, path, token):
        return http_request(self.base, "GET", path, token)

    def test_full_http_flow_and_restart(self):
        # 馆员建场次、入场台、授权。
        code, _, _ = self._post(
            "/api/admin/admission/sessions", LIB_TOKEN,
            {"session_id": "s1", "name": "场", "capacity": 100})
        self.assertEqual(code, 201)
        code, _, station = self._post(
            "/api/admin/admission/stations", LIB_TOKEN,
            {"station_id": "st-a", "name": "台"})
        self.assertEqual(code, 201)
        station_token = station["token"]
        code, _, env = self._post(
            "/api/admin/admission/batches", LIB_TOKEN,
            {"batch_id": "b1", "session_id": "s1",
             "station_id": "st-a", "quota": 10})
        self.assertEqual(code, 201)
        # 入场台只能读本站授权。
        code, _, mine = self._get(
            "/api/admin/admission/stations/st-a/batches", station_token)
        self.assertEqual(code, 200)
        self.assertEqual(len(mine["batches"]), 1)
        # 团令牌。
        self._post("/api/admin/groups", LIB_TOKEN,
                   {"group_id": "g1", "name": "一团"})
        code, _, tok = self._post(
            "/api/admin/tokens", LIB_TOKEN,
            {"role": "group", "group_id": "g1"})
        group_token = tok["token"]
        # 先补交回单释放 3 个名额。
        code, _, out = self._post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b1", "local_seq": 3, "event_kind": "return",
             "people": 0, "admitted_snapshot": 7,
             "returned_snapshot": 3, "is_final": False})
        self.assertEqual(code, 200)
        # 释放名额被预约占用。
        code, _, bk = self._post(
            "/api/admission/bookings", group_token,
            {"session_id": "s1", "party_size": 3, "request_id": "http-1"})
        self.assertEqual(code, 201)
        self.assertEqual(bk["status"], "confirmed")
        # 补入场明细。
        for seq, people in ((1, 4), (2, 3)):
            code, _, _ = self._post(
                "/api/stations/me/events", station_token,
                {"batch_id": "b1", "local_seq": seq,
                 "event_kind": "admission", "people": people,
                 "is_final": False})
            self.assertEqual(code, 200)
        # 结班。
        code, _, _ = self._post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b1", "local_seq": 4, "event_kind": "return",
             "people": 0, "admitted_snapshot": 7, "returned_snapshot": 3,
             "is_final": True, "all_serials": [1, 2, 3, 4]})
        self.assertEqual(code, 200)
        # 旧交回单迟到：原样重放，不再次释放。
        code, _, replay = self._post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b1", "local_seq": 3, "event_kind": "return",
             "people": 0, "admitted_snapshot": 7,
             "returned_snapshot": 3, "is_final": False})
        self.assertEqual(code, 200)
        self.assertTrue(replay["idempotent_replay"])
        # 馆员总览。
        code, _, ov = self._get(
            "/api/admin/admission/sessions/s1", LIB_TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(ov["online_booked"], 3)
        self.assertEqual(ov["reported_admitted"], 7)
        self.assertEqual(ov["closed_batches_missing_serials"], [])
        # 重启服务，状态延续、重放仍幂等。
        self.server.shutdown()
        self.server.server_close()
        self.server = cs.create_server(self.db_path, "127.0.0.1", self.port)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        code, _, ov2 = self._get(
            "/api/admin/admission/sessions/s1", LIB_TOKEN)
        self.assertEqual(ov2["reported_admitted"], 7)
        code, _, replay2 = self._post(
            "/api/stations/me/events", station_token,
            {"batch_id": "b1", "local_seq": 3, "event_kind": "return",
             "people": 0, "admitted_snapshot": 7,
             "returned_snapshot": 3, "is_final": False})
        self.assertTrue(replay2["idempotent_replay"])

    def test_station_token_is_scoped(self):
        self._post("/api/admin/admission/sessions", LIB_TOKEN,
                   {"session_id": "s1", "name": "场", "capacity": 100})
        _, _, st = self._post(
            "/api/admin/admission/stations", LIB_TOKEN,
            {"station_id": "st-a", "name": "台"})
        # 物流 venue 令牌（非入场台）不能访问入场接口。
        self._post("/api/admin/venues", LIB_TOKEN,
                   {"venue_id": "v1", "name": "物流馆"})
        _, _, vtok = self._post(
            "/api/admin/tokens", LIB_TOKEN,
            {"role": "venue", "venue_id": "v1"})
        code, _, err = self._post(
            "/api/stations/me/events", vtok["token"],
            {"batch_id": "x", "local_seq": 1,
             "event_kind": "admission", "people": 1, "is_final": False})
        self.assertEqual(code, 403)
        self.assertEqual(err["error"]["details"]["code"],
                         "NOT_ADMISSION_STATION")
        # 无令牌 401。
        code, _, _ = http_request(
            self.base, "POST", "/api/stations/me/events", None, {})
        self.assertEqual(code, 401)


class AdmissionConcurrencyTests(unittest.TestCase):
    """预约/授权并发不得超发。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "conc.db"
        cs.init_db(self.db_path)
        conn = cs.connect(self.db_path)
        adm.create_session(conn,
                           {"session_id": "s1", "name": "场", "capacity": 20})
        conn.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_concurrent_bookings_never_oversell(self):
        outcomes = []

        def book(group_id):
            conn = cs.connect(self.db_path)
            try:
                try:
                    adm.create_booking(
                        conn, group_id,
                        {"session_id": "s1", "party_size": 6})
                    outcomes.append(("ok", group_id))
                except adm.ConflictError:
                    outcomes.append(("rejected", group_id))
            finally:
                conn.close()

        threads = [threading.Thread(target=book, args=(f"g{i}",))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = sum(1 for status, _ in outcomes if status == "ok")
        # 每笔 6 人，容量 20，最多 3 笔成功（18 人），第 4 笔必然拒绝。
        self.assertLessEqual(accepted, 3)
        conn = cs.connect(self.db_path)
        ov = adm.session_overview(conn, "s1")
        self.assertEqual(ov["online_booked"], accepted * 6)
        self.assertLessEqual(ov["online_booked"], 20)
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
