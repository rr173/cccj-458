#!/usr/bin/env python3
"""巡展物流（场馆交接、保管推理、争议裁决、放行凭据）测试。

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

LIB_TOKEN = cs.DEFAULT_LIBRARIAN_TOKEN
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SETUP_PAYLOAD = {
    "title": "巡展物流测试联展",
    "authors": [
        {"author_id": "a1", "name": "甲", "tags": []},
        {"author_id": "a2", "name": "乙", "tags": []},
        {"author_id": "a3", "name": "丙", "tags": []},
        {"author_id": "a4", "name": "丁", "tags": []},
        {"author_id": "a5", "name": "戊", "tags": []},
        {"author_id": "a6", "name": "己", "tags": []},
        {"author_id": "a7", "name": "庚", "tags": []},
    ],
    "works": [
        {"work_id": "w1", "author_id": "a1", "title": "作品一"},
        {"work_id": "w2", "author_id": "a2", "title": "作品二"},
        {"work_id": "w3", "author_id": "a3", "title": "作品三"},
        {"work_id": "w4", "author_id": "a4", "title": "作品四"},
        {"work_id": "w5", "author_id": "a5", "title": "作品五"},
        {"work_id": "w6", "author_id": "a6", "title": "作品六"},
        {"work_id": "w7", "author_id": "a7", "title": "作品七"},
    ],
}

VENUES = {
    "v-a": "甲馆",
    "v-b": "乙馆",
    "v-c": "丙馆",
    "v-d": "丁馆",
    "v-e": "戊馆",
    "v-f": "己馆",
}


def http_request(base, method, path, token=None, payload=None, timeout=30):
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        base + path, data=data, headers=headers, method=method
    )
    try:
        with OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, dict(response.headers), body
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return error.code, dict(error.headers), body


class LogisticsAlgorithmTests(unittest.TestCase):
    """不经过 HTTP，直接验证保管推理的边界条件。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "algo.db"
        cs.init_db(self.db_path)
        self.conn = cs.connect(self.db_path)
        cs.setup_exhibition(self.conn, SETUP_PAYLOAD)
        cs.open_exhibition(self.conn)
        for venue_id, name in VENUES.items():
            cs.register_venue(
                self.conn,
                {"venue_id": venue_id, "name": name, "issue_token": False},
            )
        cs.register_tour_work(
            self.conn,
            {
                "work_id": "w1",
                "logistics_number": "L-1",
                "start_venue_id": "v-a",
                "intake_number": "IN-1",
            },
        )

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def report(self, reporter, paper, sender, destination, predecessor):
        status, body, _ = cs.submit_handoff_report(
            self.conn,
            reporter,
            {
                "work_id": "w1",
                "paper_number": paper,
                "sender_venue_id": sender,
                "destination_venue_id": destination,
                "predecessor_ref": predecessor,
            },
        )
        self.assertIn(status, (200, 201), body)
        return body

    def test_content_conflict_and_missing_predecessor_never_qualify(self):
        # 同一张纸单，双方都承认 v-a 发出、v-b 接收，但填写的上一步编号不一致：
        # 双方内容冲突，配对不成立，原始上报均保留供核查。
        self.report("v-a", "P1", "v-a", "v-b", "IN-1")
        self.report("v-b", "P1", "v-a", "v-b", "IN-OLD")
        log = cs.compute_work_logistics(self.conn, "w1")
        match = next(g for g in log["matches"] if g["paper_number"] == "P1")
        self.assertEqual(match["match_state"], "content_conflict")
        self.assertFalse(match["qualified"])
        self.assertEqual(log["custodian_venue_id"], "v-a")

        # 未被指定参与的场馆（v-c 不是该纸单的发出方或接收方）上报会被直接拒绝。
        with self.assertRaises(cs.ApiError) as ctx:
            self.report("v-c", "P1", "v-a", "v-b", "IN-1")
        self.assertEqual(ctx.exception.status, 403)

        # 接收方先报、前序纸单尚不存在：留待核查，不改变保管。
        body = self.report("v-c", "P9", "v-b", "v-c", "GHOST")
        self.assertEqual(body["match_state"], "receiver_only")
        self.assertFalse(body["qualified"])
        log = cs.compute_work_logistics(self.conn, "w1")
        self.assertEqual(log["custodian_venue_id"], "v-a")
        ghost = next(g for g in log["matches"] if g["paper_number"] == "P9")
        self.assertEqual(ghost["predecessor_resolve_state"], "missing_predecessor")

    def test_chain_through_multiple_qualified_handoffs(self):
        self.report("v-a", "P1", "v-a", "v-b", "IN-1")
        self.report("v-b", "P1", "v-a", "v-b", "IN-1")
        # 接收方先收录。
        self.report("v-c", "P2", "v-b", "v-c", "P1")
        self.report("v-b", "P2", "v-b", "v-c", "P1")
        log = cs.compute_work_logistics(self.conn, "w1")
        self.assertEqual(log["state"], "undisputed")
        self.assertEqual(log["custodian_venue_id"], "v-c")
        self.assertEqual(
            [node["node_ref"] for node in log["path"]],
            ["intake:IN-1", "handoff:P1", "handoff:P2"],
        )

    def test_duplicate_paper_number_is_ambiguous(self):
        # 两个不同发出场馆使用同一纸单号；前序按纸单解析时存在歧义。
        self.report("v-a", "P1", "v-a", "v-b", "IN-1")
        self.report("v-b", "P1", "v-a", "v-b", "IN-1")
        self.report("v-b", "P1", "v-b", "v-c", "P1")
        self.report("v-c", "P1", "v-b", "v-c", "P1")
        log = cs.compute_work_logistics(self.conn, "w1")
        ambiguous = next(
            g
            for g in log["matches"]
            if g["sender_venue_id"] == "v-b" and g["paper_number"] == "P1"
        )
        self.assertEqual(
            ambiguous["predecessor_resolve_state"], "ambiguous_predecessor_paper"
        )
        self.assertFalse(ambiguous["qualified"])
        # 保管停在第一张合格交接。
        self.assertEqual(log["custodian_venue_id"], "v-b")

    def test_late_second_successor_opens_dispute_and_voids_permit(self):
        self.report("v-a", "P1", "v-a", "v-b", "IN-1")
        self.report("v-b", "P1", "v-a", "v-b", "IN-1")
        permit = cs.issue_release_permit(self.conn, "w1")
        self.assertTrue(permit["active"])
        # 较早只有一张合格后继 P2。
        self.report("v-b", "P2", "v-b", "v-c", "P1")
        self.report("v-c", "P2", "v-b", "v-c", "P1")
        log = cs.compute_work_logistics(self.conn, "w1")
        self.assertEqual(log["state"], "undisputed")
        # 后来补来同样合格的 P3，从 P1 这一步起列为争议。
        self.report("v-b", "P3", "v-b", "v-a", "P1")
        self.report("v-a", "P3", "v-b", "v-a", "P1")
        log = cs.compute_work_logistics(self.conn, "w1")
        self.assertEqual(log["state"], "disputed")
        self.assertEqual(log["last_undisputed_custodian_venue_id"], "v-b")
        rows = self.conn.execute(
            "SELECT status, void_reason FROM release_permits"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "voided")
        self.assertIn(rows[0]["void_reason"], ("PATH_CHANGED", "DISPUTE_OPENED"))


class LogisticsHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "logistics.db"
        cls.httpd = cs.create_server(cls.db_path, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        status, _, body = cls.call(
            "POST", "/api/admin/exhibition/setup", LIB_TOKEN, SETUP_PAYLOAD
        )
        assert status == 200, body
        status, _, body = cls.call(
            "POST", "/api/admin/exhibition/open", LIB_TOKEN, {}
        )
        assert status == 200, body
        cls.tokens = {}
        for venue_id, name in VENUES.items():
            status, _, body = cls.call(
                "POST",
                "/api/admin/venues",
                LIB_TOKEN,
                {"venue_id": venue_id, "name": name},
            )
            assert status == 201, body
            cls.tokens[venue_id] = body["token"]
        status, _, group = cls.call(
            "POST",
            "/api/admin/groups",
            LIB_TOKEN,
            {"group_id": "g-log", "name": "参观团"},
        )
        assert status == 201
        cls.group_token = group["token"]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.temp_dir.cleanup()

    @classmethod
    def call(cls, method, path, token=None, payload=None):
        return http_request(cls.base, method, path, token, payload)

    def admin(self, method, path, payload=None):
        return self.call(method, path, LIB_TOKEN, payload)

    def venue(self, venue_id, method, path, payload=None):
        return self.call(method, path, self.tokens[venue_id], payload)

    def register_work(self, work_id, start="v-a"):
        status, _, body = self.admin(
            "POST",
            "/api/admin/tour-works",
            {
                "work_id": work_id,
                "logistics_number": f"L-{work_id}",
                "start_venue_id": start,
                "intake_number": f"IN-{work_id}",
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def report(self, reporter, work_id, paper, sender, destination, predecessor):
        return self.venue(
            reporter,
            "POST",
            "/api/venues/me/handoff-reports",
            {
                "work_id": work_id,
                "paper_number": paper,
                "sender_venue_id": sender,
                "destination_venue_id": destination,
                "predecessor_ref": predecessor,
            },
        )

    def detail(self, work_id):
        status, _, body = self.admin("GET", f"/api/admin/tour-works/{work_id}")
        self.assertEqual(status, 200, body)
        return body

    def test_01_venue_registration_identity_and_roles(self):
        status, _, body = self.admin(
            "POST", "/api/admin/venues", {"venue_id": "v-a", "name": "重复"}
        )
        self.assertEqual(status, 409, body)

        status, _, body = self.admin(
            "POST",
            "/api/admin/tokens",
            {"role": "venue", "venue_id": "v-a", "label": "补签"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["role"], "venue")

        status, _, body = self.admin(
            "POST",
            "/api/admin/tokens",
            {"role": "venue", "venue_id": "v-ghost"},
        )
        self.assertEqual(status, 404, body)

        # 角色边界。
        status, _, body = self.call(
            "GET", "/api/venues/me/custody", self.group_token
        )
        self.assertEqual(status, 403)
        status, _, body = self.call("GET", "/api/venues/me/custody")
        self.assertEqual(status, 401)
        status, _, body = self.venue("v-a", "GET", "/api/admin/tour-works")
        self.assertEqual(status, 403)
        # 参观团图录接口权限保持原样。
        status, _, body = self.call(
            "GET", "/api/groups/me/roster", self.group_token
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body["roster"]), len(SETUP_PAYLOAD["authors"]))

    def test_02_handoff_matching_states_and_custody_chain(self):
        work_id = "w1"
        self.register_work(work_id)
        # 非参与场馆不能上报。
        status, _, body = self.report(
            "v-c", work_id, "P1", "v-a", "v-b", f"IN-{work_id}"
        )
        self.assertEqual(status, 403)

        status, _, sender = self.report(
            "v-a", work_id, "P1", "v-a", "v-b", f"IN-{work_id}"
        )
        self.assertEqual(status, 201)
        self.assertEqual(sender["match_state"], "sender_only")

        # 接收方先收录的单据（P2，前序 P1 尚未配对）。
        status, _, early = self.report(
            "v-c", work_id, "P2", "v-b", "v-c", "P1"
        )
        self.assertEqual(status, 201)
        self.assertEqual(early["match_state"], "receiver_only")
        self.assertFalse(early["qualified"])

        payload = {
            "work_id": work_id,
            "paper_number": "P1",
            "sender_venue_id": "v-a",
            "destination_venue_id": "v-b",
            "predecessor_ref": f"IN-{work_id}",
        }
        status, headers, receiver = self.venue(
            "v-b", "POST", "/api/venues/me/handoff-reports", payload
        )
        self.assertEqual(status, 201)
        self.assertEqual(receiver["match_state"], "matched")
        self.assertTrue(receiver["qualified"])

        # 原样补报返回原凭据。
        status, headers, replay = self.venue(
            "v-b", "POST", "/api/venues/me/handoff-reports", payload
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(replay["report_id"], receiver["report_id"])

        # 同编号改内容重报被拒绝（本馆仍是合法接收方，但前序编号被改）。
        changed = dict(payload)
        changed["predecessor_ref"] = f"IN-{work_id}-x"
        status, _, conflict = self.venue(
            "v-b", "POST", "/api/venues/me/handoff-reports", changed
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "HANDOFF_REPORT_REUSED")

        # P2 的发出方补报后，链条延伸到 v-c。
        status, _, p2 = self.report(
            "v-b", work_id, "P2", "v-b", "v-c", "P1"
        )
        self.assertEqual(status, 201)
        self.assertTrue(p2["qualified"])

        detail = self.detail(work_id)
        self.assertEqual(detail["state"], "undisputed")
        self.assertEqual(detail["custodian_venue_id"], "v-c")
        self.assertEqual(
            [node["node_ref"] for node in detail["path"]],
            [f"intake:IN-{work_id}", "handoff:P1", "handoff:P2"],
        )
        # 保留各场馆的原始上报记录（P1 两张 + P2 两张）。
        self.assertEqual(len(detail["reports"]), 4)
        reporters = {r["reporter_venue_id"] for r in detail["reports"]}
        self.assertEqual(reporters, {"v-a", "v-b", "v-c"})

    def test_03_dispute_adjudication_and_branch_retention(self):
        work_id = "w2"
        self.register_work(work_id)
        intake = f"IN-{work_id}"
        self.report("v-a", work_id, "Q1", "v-a", "v-b", intake)
        self.report("v-b", work_id, "Q1", "v-a", "v-b", intake)
        # 两条挂在 Q1 之后、同样合格的后继。
        self.report("v-b", work_id, "Q2", "v-b", "v-c", "Q1")
        self.report("v-c", work_id, "Q2", "v-b", "v-c", "Q1")
        self.report("v-b", work_id, "Q3", "v-b", "v-a", "Q1")
        self.report("v-a", work_id, "Q3", "v-b", "v-a", "Q1")

        detail = self.detail(work_id)
        self.assertEqual(detail["state"], "disputed")
        self.assertEqual(detail["custodian_venue_id"], "v-b")
        self.assertEqual(detail["last_undisputed_custodian_venue_id"], "v-b")
        dispute = detail["disputes"][0]
        self.assertEqual(dispute["node_ref"], "handoff:Q1")
        self.assertEqual(
            sorted(dispute["eligible_paper_numbers"]), ["Q2", "Q3"]
        )
        # 争议分支上的单据继续保留。
        papers = {h["paper_number"]: h for h in detail["handoffs"]}
        self.assertTrue(papers["Q2"]["qualified"])
        self.assertTrue(papers["Q3"]["qualified"])
        self.assertFalse(papers["Q2"]["on_active_path"])
        self.assertFalse(papers["Q3"]["on_active_path"])

        # 非合格后继不能裁决。
        status, _, body = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:Q1",
            {"chosen_paper_number": "Q1", "reason": "x"},
        )
        self.assertEqual(status, 400)

        # 缺少原因。
        status, _, body = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:Q1",
            {"chosen_paper_number": "Q2"},
        )
        self.assertEqual(status, 400)

        status, _, adj = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:Q1",
            {"chosen_paper_number": "Q2", "reason": "运单核对送往丙馆"},
        )
        self.assertEqual(status, 201, adj)
        self.assertEqual(adj["state_after"], "undisputed")
        self.assertEqual(adj["custodian_venue_id_after"], "v-c")

        detail = self.detail(work_id)
        papers = {h["paper_number"]: h for h in detail["handoffs"]}
        self.assertTrue(papers["Q2"]["on_active_path"])
        self.assertTrue(papers["Q3"]["on_deselected_branch"])
        self.assertEqual(
            detail["disputes"][0]["adjudication"]["chosen_paper_number"], "Q2"
        )

        # 同一节点不能二次裁决。
        status, _, body = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:Q1",
            {"chosen_paper_number": "Q3", "reason": "改判"},
        )
        self.assertEqual(status, 409)

        # 裁决后沿选中分支继续判断：再制造一个后继争议并裁决。
        self.report("v-c", work_id, "Q4", "v-c", "v-a", "Q2")
        self.report("v-a", work_id, "Q4", "v-c", "v-a", "Q2")
        self.report("v-c", work_id, "Q5", "v-c", "v-b", "Q2")
        self.report("v-b", work_id, "Q5", "v-c", "v-b", "Q2")
        detail = self.detail(work_id)
        self.assertEqual(detail["state"], "disputed")
        status, _, adj2 = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:Q2",
            {"chosen_paper_number": "Q4", "reason": "确认回甲馆"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(adj2["custodian_venue_id_after"], "v-a")

    def test_04_release_permit_lifecycle_and_invalidation(self):
        work_id = "w3"
        # 用独立场馆，避免其他用例在 v-a/v-b/v-c 上的保管数据串扰。
        self.register_work(work_id, start="v-d")
        intake = f"IN-{work_id}"
        self.report("v-d", work_id, "R1", "v-d", "v-e", intake)
        self.report("v-e", work_id, "R1", "v-d", "v-e", intake)

        # 非保管场馆视角看不到该作品的无争议保管。
        status, _, custody = self.venue("v-d", "GET", "/api/venues/me/custody")
        self.assertEqual(
            [w["work_id"] for w in custody["works_in_custody"]], []
        )
        status, _, custody = self.venue("v-e", "GET", "/api/venues/me/custody")
        self.assertIn(
            work_id, [w["work_id"] for w in custody["works_in_custody"]]
        )

        status, _, permit = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        self.assertTrue(permit["active"])
        permit_id = permit["permit_id"]

        # 同一作品同一时刻只能一张待用。
        status, _, body = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PERMIT_ALREADY_ACTIVE")

        # 只有保管场馆可核销。
        status, _, body = self.venue(
            "v-d",
            "POST",
            f"/api/venues/me/release-permits/{permit_id}/redeem",
            {},
        )
        self.assertEqual(status, 403)

        # 迟到的合格交接改变保管路径：待用凭据立即失效。
        self.report("v-e", work_id, "R2", "v-e", "v-f", "R1")
        status, _, last = self.report(
            "v-f", work_id, "R2", "v-e", "v-f", "R1"
        )
        self.assertEqual(status, 201)
        self.assertIn(permit_id, last["voided_permit_ids"])

        status, _, body = self.venue(
            "v-e",
            "POST",
            f"/api/venues/me/release-permits/{permit_id}/redeem",
            {},
        )
        self.assertEqual(status, 409)

        detail = self.detail(work_id)
        stored = next(
            p for p in detail["release_permits"] if p["permit_id"] == permit_id
        )
        self.assertEqual(stored["status"], "voided")
        self.assertIsNotNone(stored["voided_at"])

        # 旧凭据不复活；新凭据可由当前保管场馆 v-f 核销一次。
        status, _, permit2 = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        status, _, redeemed = self.venue(
            "v-f",
            "POST",
            f"/api/venues/me/release-permits/{permit2['permit_id']}/redeem",
            {},
        )
        self.assertEqual(status, 200)
        self.assertTrue(redeemed["redeemed"])
        # 已核销不能再核销，但事实继续可查。
        status, _, body = self.venue(
            "v-f",
            "POST",
            f"/api/venues/me/release-permits/{permit2['permit_id']}/redeem",
            {},
        )
        self.assertEqual(status, 409)
        status, _, listing = self.admin(
            "GET", f"/api/admin/release-permits?work_id={work_id}"
        )
        statuses = {
            p["permit_id"]: p["status"] for p in listing["release_permits"]
        }
        self.assertEqual(statuses[permit_id], "voided")
        self.assertEqual(statuses[permit2["permit_id"]], "redeemed")

        # 场馆只看本馆凭据。
        status, _, v_d_permits = self.venue(
            "v-d", "GET", "/api/venues/me/release-permits"
        )
        self.assertEqual(v_d_permits["release_permits"], [])
        status, _, v_f_permits = self.venue(
            "v-f", "GET", "/api/venues/me/release-permits"
        )
        self.assertEqual(
            [p["permit_id"] for p in v_f_permits["release_permits"]],
            [permit2["permit_id"]],
        )

    def test_05_dispute_blocks_issuance_and_recovered_path_keeps_old_void(self):
        work_id = "w4"
        self.register_work(work_id, start="v-d")
        intake = f"IN-{work_id}"
        self.report("v-d", work_id, "D0", "v-d", "v-e", intake)
        self.report("v-e", work_id, "D0", "v-d", "v-e", intake)
        status, _, permit = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        permit_id = permit["permit_id"]

        # 制造争议，待用凭据失效且不能再签发。
        self.report("v-e", work_id, "D1", "v-e", "v-d", "D0")
        self.report("v-d", work_id, "D1", "v-e", "v-d", "D0")
        self.report("v-e", work_id, "D2", "v-e", "v-f", "D0")
        self.report("v-f", work_id, "D2", "v-e", "v-f", "D0")
        detail = self.detail(work_id)
        self.assertEqual(detail["state"], "disputed")
        status, _, body = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 409)
        stored = next(
            p for p in detail["release_permits"] if p["permit_id"] == permit_id
        )
        self.assertEqual(stored["status"], "voided")

        # 裁决后即使恢复到原路径，旧凭据也不恢复。
        status, _, adj = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/handoff:D0",
            {"chosen_paper_number": "D1", "reason": "核查后回丁馆"},
        )
        self.assertEqual(status, 201)
        detail = self.detail(work_id)
        stored = next(
            p for p in detail["release_permits"] if p["permit_id"] == permit_id
        )
        self.assertEqual(stored["status"], "voided")
        # 无争议后可以签发新凭据。
        status, _, new_permit = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        self.assertNotEqual(new_permit["permit_id"], permit_id)

    def test_06_venue_views_are_scoped(self):
        work_id = "w5"
        # 独立场馆链 v-d -> v-e -> v-f，避免其他用例数据串扰。
        self.register_work(work_id, start="v-d")
        intake = f"IN-{work_id}"
        self.report("v-d", work_id, "S1", "v-d", "v-e", intake)
        self.report("v-e", work_id, "S1", "v-d", "v-e", intake)
        self.report("v-e", work_id, "S2", "v-e", "v-f", "S1")
        self.report("v-f", work_id, "S2", "v-e", "v-f", "S1")

        # v-d 只看到本站参与的单据；视图覆盖全部作品，按本站参与过滤。
        status, _, handoffs = self.venue("v-d", "GET", "/api/venues/me/handoffs")
        self.assertEqual(status, 200)
        self.assertTrue(handoffs["handoffs"])
        for item in handoffs["handoffs"]:
            self.assertTrue(
                item["reporter_venue_id"] == "v-d"
                or item["sender_venue_id"] == "v-d"
                or item["destination_venue_id"] == "v-d"
            )
        current = [
            item for item in handoffs["handoffs"] if item["work_id"] == work_id
        ]
        self.assertEqual({item["paper_number"] for item in current}, {"S1"})
        # v-f 无争议保管该作品（v-f 可能同时保管其他用例的作品，按作品过滤）。
        status, _, custody = self.venue("v-f", "GET", "/api/venues/me/custody")
        self.assertIn(
            work_id, [w["work_id"] for w in custody["works_in_custody"]]
        )
        for item in custody["works_in_custody"]:
            self.assertEqual(item["custodian_venue_id"], "v-f")
        # v-d 不再保管本作品，本馆无争议保管列表中没有它。
        status, _, custody_d = self.venue(
            "v-d", "GET", "/api/venues/me/custody"
        )
        self.assertNotIn(
            work_id, [w["work_id"] for w in custody_d["works_in_custody"]]
        )

    def test_07_concurrent_reports_and_permit_redeem_linearize(self):
        work_id = "w6"
        self.register_work(work_id, start="v-d")
        intake = f"IN-{work_id}"
        barrier = threading.Barrier(4)
        outcomes = []
        lock = threading.Lock()

        def worker(reporter, paper, sender, destination, predecessor):
            barrier.wait(timeout=10)
            result = self.report(
                reporter, work_id, paper, sender, destination, predecessor
            )
            with lock:
                outcomes.append((paper, result))

        threads = [
            threading.Thread(
                target=worker, args=("v-d", "C1", "v-d", "v-e", intake)
            ),
            threading.Thread(
                target=worker, args=("v-e", "C1", "v-d", "v-e", intake)
            ),
            threading.Thread(
                target=worker, args=("v-d", "C2", "v-d", "v-f", intake)
            ),
            threading.Thread(
                target=worker, args=("v-f", "C2", "v-d", "v-f", intake)
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)

        self.assertEqual(len(outcomes), 4)
        for paper, (status, _, body) in outcomes:
            self.assertIn(status, (200, 201), body)
        detail = self.detail(work_id)
        # C1、C2 都挂在入库根之后且合格 -> 根节点争议。
        root_dispute = next(
            d for d in detail["disputes"] if d["node_ref"] == f"intake:{intake}"
        )
        self.assertEqual(
            sorted(root_dispute["eligible_paper_numbers"]), ["C1", "C2"]
        )
        self.assertEqual(detail["state"], "disputed")

        # 裁决消除争议后才能签发。
        status, _, adj = self.admin(
            "POST",
            f"/api/admin/tour-works/{work_id}/adjudications/intake:{intake}",
            {"chosen_paper_number": "C1", "reason": "并发竞争后裁决"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(adj["custodian_venue_id_after"], "v-e")
        status, _, permit = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        permit_id = permit["permit_id"]

        # 并发核销同一张凭据只能一次成功。
        barrier2 = threading.Barrier(2)
        redeem_results = []
        lock2 = threading.Lock()

        def redeemer():
            barrier2.wait(timeout=10)
            result = self.venue(
                "v-e",
                "POST",
                f"/api/venues/me/release-permits/{permit_id}/redeem",
                {},
            )
            with lock2:
                redeem_results.append(result)

        runners = [threading.Thread(target=redeemer) for _ in range(2)]
        for thread in runners:
            thread.start()
        for thread in runners:
            thread.join(timeout=35)
        statuses = sorted(status for status, _, _ in redeem_results)
        self.assertEqual(statuses, [200, 409])

    def test_08_persistence_after_restart(self):
        work_id = "w7"
        self.register_work(work_id, start="v-d")
        intake = f"IN-{work_id}"
        self.report("v-d", work_id, "T1", "v-d", "v-e", intake)
        self.report("v-e", work_id, "T1", "v-d", "v-e", intake)
        status, _, permit = self.admin(
            "POST", f"/api/admin/tour-works/{work_id}/release-permits", {}
        )
        self.assertEqual(status, 201)
        status, _, redeemed = self.venue(
            "v-e",
            "POST",
            f"/api/venues/me/release-permits/{permit['permit_id']}/redeem",
            {},
        )
        self.assertEqual(status, 200)
        detail_before = self.detail(work_id)
        fingerprint_before = detail_before["path_fingerprint"]
        custodian_before = detail_before["custodian_venue_id"]

        restarted = cs.create_server(self.db_path, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{restarted.server_address[1]}"
        thread = threading.Thread(target=restarted.serve_forever, daemon=True)
        thread.start()
        try:
            for _ in range(50):
                status, _, health = http_request(base, "GET", "/health")
                if status == 200 and health.get("ok"):
                    break
                threading.Event().wait(0.1)
            status, _, detail = http_request(
                base,
                "GET",
                f"/api/admin/tour-works/{work_id}",
                LIB_TOKEN,
            )
            self.assertEqual(status, 200)
            self.assertEqual(detail["path_fingerprint"], fingerprint_before)
            self.assertEqual(detail["custodian_venue_id"], custodian_before)
            # 已核销凭据状态保留。
            self.assertTrue(
                any(p["status"] == "redeemed" for p in detail["release_permits"])
            )
            # 上报幂等记录保留：原样补报仍返回原凭据。
            payload = {
                "work_id": work_id,
                "paper_number": "T1",
                "sender_venue_id": "v-d",
                "destination_venue_id": "v-e",
                "predecessor_ref": intake,
            }
            status, headers, replay = http_request(
                base,
                "POST",
                "/api/venues/me/handoff-reports",
                self.tokens["v-d"],
                payload,
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        finally:
            restarted.shutdown()
            restarted.server_close()
            thread.join(timeout=5)


class SchemaMigrationTests(unittest.TestCase):
    def test_old_schema_database_migrates_with_tokens_intact(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        db_path = Path(temp_dir.name) / "legacy.db"
        service = ROOT / "catalog_service.py"
        # 先用当前代码建库，再手工把 tokens 退回旧结构，模拟 v1 数据库。
        cs.init_db(db_path)
        conn = cs.connect(db_path)
        conn.executescript(
            """
            ALTER TABLE tokens RENAME TO tokens_new;
            CREATE TABLE tokens (
                token TEXT PRIMARY KEY,
                role TEXT NOT NULL CHECK (role IN ('librarian','author','group')),
                author_id TEXT,
                group_id TEXT,
                label TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            INSERT INTO tokens(token, role, author_id, group_id, label, created_at)
            SELECT token, role, author_id, group_id, label, created_at FROM tokens_new;
            DROP TABLE tokens_new;
            """
        )
        conn.close()

        # 重新初始化应完成迁移，旧馆员令牌仍然可用。
        cs.init_db(db_path)
        conn = cs.connect(db_path)
        roles = {
            row["role"]
            for row in conn.execute("SELECT DISTINCT role FROM tokens").fetchall()
        }
        self.assertIn("librarian", roles)
        token_row = conn.execute(
            "SELECT * FROM tokens WHERE token = ?", (LIB_TOKEN,)
        ).fetchone()
        self.assertIsNotNone(token_row)
        # 新列存在且物流表已建。
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(tokens)")}
        self.assertIn("venue_id", columns)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) AS c FROM venues").fetchone()["c"],
            0,
        )
        conn.close()

        # CLI init-db 在旧库上也能成功。
        result = subprocess.run(
            [sys.executable, "-I", str(service), "init-db", "--db", str(db_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
