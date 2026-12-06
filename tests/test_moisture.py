#!/usr/bin/env python3
"""受潮隔离测试：保守时刻安排推理、受潮链举证、幂等/订正、放行凭据联动、
HTTP 权限边界、并发完整顺序与重启续办。

运行：
    python3 -I -m unittest tests.test_moisture -v
"""

from __future__ import annotations

import json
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
import moisture_service as ms  # noqa: E402

LIB_TOKEN = cs.DEFAULT_LIBRARIAN_TOKEN
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SETUP_PAYLOAD = {
    "title": "受潮隔离测试联展",
    "authors": [
        {"author_id": f"a{i}", "name": f"作者{i}", "tags": []}
        for i in range(8)
    ],
    "works": [
        {"work_id": f"w{i}", "author_id": f"a{i}", "title": f"作品{i}"}
        for i in range(8)
    ],
}

VENUES = {
    "v-a": "甲馆",
    "v-b": "乙馆",
    "v-c": "丙馆",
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


class MoistureAlgorithmTests(unittest.TestCase):
    """不经 HTTP，直接验证逐分钟顺序与保守存在性判定。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "moisture.db"
        cs.init_db(self.db_path)
        self.conn = cs.connect(self.db_path)
        cs.setup_exhibition(self.conn, SETUP_PAYLOAD)
        cs.open_exhibition(self.conn)
        for venue_id, name in VENUES.items():
            cs.register_venue(
                self.conn,
                {"venue_id": venue_id, "name": name, "issue_token": False},
            )
        for i in range(8):
            cs.register_tour_work(
                self.conn,
                {
                    "work_id": f"w{i}",
                    "logistics_number": f"L-{i}",
                    "start_venue_id": "v-a",
                    "intake_number": f"IN-{i}",
                },
            )

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def damp(self, rid, work, minute, note=""):
        status, body, _ = ms.record_damp(
            self.conn,
            {"record_id": rid, "work_id": work, "minute": minute, "note": note},
        )
        self.assertEqual(status, 201, body)
        return body

    def dry(self, rid, work, minute):
        status, body, _ = ms.record_dry(
            self.conn, {"record_id": rid, "work_id": work, "minute": minute}
        )
        self.assertEqual(status, 201, body)
        return body

    def transfer(self, tid, source, target, lo, hi):
        status, body, _ = ms.record_transfer(
            self.conn,
            {
                "transfer_id": tid,
                "source_work_id": source,
                "target_work_id": target,
                "range_start": lo,
                "range_end": hi,
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def correction(self, cid, tid, lo, hi, reason="新证据收窄"):
        status, body, _ = ms.correct_transfer_range(
            self.conn,
            tid,
            {
                "correction_id": cid,
                "range_start": lo,
                "range_end": hi,
                "reason": reason,
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def q(self):
        return ms.evaluate_quarantine(self.conn)

    def test_01_exact_minute_chain_and_same_minute_no_cascade(self):
        # 情形 A：确定受潮与转用同在一分钟——确认先于转用，可传播一跳。
        self.damp("D1", "w0", 100)
        self.transfer("T1", "w0", "w1", 100, 100)
        q = self.q()
        self.assertIn("w1", q["quarantined_work_ids"])
        chain = q["chains"]["w1"]
        self.assertEqual(chain["origin"]["record_id"], "D1")
        self.assertEqual([s["transfer_id"] for s in chain["transfers"]], ["T1"])
        self.assertEqual(chain["transfers"][0]["adopted_minute"], 100)
        self.assertTrue(chain["simulator_verified"])

        # 情形 B：w2 在第 200 分钟确定受潮；T5 同分钟把受潮传给 w3；
        # T6 试图让 w3 在同一分钟再传给 w4——同分钟转用级联被禁止，w4 不隔离。
        self.damp("D2", "w2", 200)
        self.transfer("T5", "w2", "w3", 200, 200)
        self.transfer("T6", "w3", "w4", 200, 200)
        q = self.q()
        self.assertIn("w3", q["quarantined_work_ids"])
        self.assertNotIn("w4", q["quarantined_work_ids"])

        # 下一分钟 w3 即可继续传播给 w5，链上时刻严格递增。
        self.transfer("T7", "w3", "w5", 201, 201)
        q = self.q()
        self.assertIn("w5", q["quarantined_work_ids"])
        chain5 = q["chains"]["w5"]
        self.assertEqual(
            [s["transfer_id"] for s in chain5["transfers"]], ["T5", "T7"]
        )
        self.assertEqual(
            [s["adopted_minute"] for s in chain5["transfers"]], [200, 201]
        )
        self.assertEqual(chain5["origin"]["record_id"], "D2")

        # 情形 C：若第二跳的范围放宽到 [200,201]，保守安排可把它放在 201，
        # w4 因而可能受潮；这正是“存在一种可行安排即隔离”。
        self.transfer("T8", "w3", "w4", 200, 201)
        q = self.q()
        self.assertIn("w4", q["quarantined_work_ids"])
        chain4 = q["chains"]["w4"]
        self.assertEqual(
            [s["transfer_id"] for s in chain4["transfers"]], ["T5", "T8"]
        )
        self.assertEqual(
            [s["adopted_minute"] for s in chain4["transfers"]], [200, 201]
        )

    def test_02_drying_clears_and_same_minute_ordering(self):
        self.damp("D1", "w0", 10)
        # 源作品 w0 在第 20 分钟干燥；转用范围 [15,25] 只能选 15..19
        # 才能把起因受潮带出（链搜索会采用最早可行的 15）。
        self.dry("R0", "w0", 20)
        self.transfer("T1", "w0", "w1", 15, 25)
        q = self.q()
        self.assertIn("w1", q["quarantined_work_ids"])
        self.assertEqual(q["chains"]["w1"]["transfers"][0]["adopted_minute"], 15)

        # 目标 w1 在第 18 分钟完成干燥：干燥先于该分钟的转用，
        # 若链采用 t=18，转用在干燥之后重新使 w1 受潮，仍隔离。
        self.dry("R1", "w1", 18)
        q = self.q()
        self.assertIn("w1", q["quarantined_work_ids"])
        self.assertEqual(q["chains"]["w1"]["transfers"][0]["adopted_minute"], 18)

        # 更晚的干燥（第 20 分钟）落在所有可行转用时刻之后，最终解除。
        self.dry("R2", "w1", 20)
        q = self.q()
        self.assertNotIn("w1", q["quarantined_work_ids"])

    def test_03_dried_work_can_be_redamped_and_effects_independent(self):
        self.damp("D1", "w0", 10)
        self.dry("R0", "w0", 20)
        # 第一次转用发生在干燥之前，影响已传给 w1；w0 后来干燥不影响 w1。
        self.transfer("T1", "w0", "w1", 15, 15)
        q = self.q()
        self.assertIn("w1", q["quarantined_work_ids"])
        self.assertNotIn("w0", q["quarantined_work_ids"])

        # w0 在第 25 分钟再次被确认受潮，并经新转用传给 w2。
        self.damp("D2", "w0", 25)
        self.transfer("T2", "w0", "w2", 25, 30)
        q = self.q()
        self.assertIn("w2", q["quarantined_work_ids"])
        chain2 = q["chains"]["w2"]
        self.assertEqual(chain2["origin"]["record_id"], "D2")
        self.assertEqual([s["transfer_id"] for s in chain2["transfers"]], ["T2"])
        # 此前传给 w1 的影响仍独立成立。
        self.assertIn("w1", q["quarantined_work_ids"])

    def test_04_uncertain_range_conservative_then_narrow_releases(self):
        self.damp("D1", "w0", 100)
        self.transfer("T1", "w0", "w1", 90, 120)
        q = self.q()
        self.assertEqual(q["quarantined_work_ids"], ["w0", "w1"])
        chain = q["chains"]["w1"]
        self.assertEqual(chain["transfers"][0]["registered_range"], [90, 120])
        self.assertEqual(chain["transfers"][0]["effective_range"], [90, 120])
        # 可行安排必须让转用不早于起因时刻 100；举证采用 100。
        self.assertEqual(chain["transfers"][0]["adopted_minute"], 100)

        # 新证据把范围收窄到起因之前：不存在任何可成立安排，w1 解除。
        self.correction("C1", "T1", 90, 99, "签收影像证明转用发生在受潮发现之前")
        q = self.q()
        self.assertEqual(q["quarantined_work_ids"], ["w0"])
        self.assertNotIn("w1", q["chains"])

        # 原始范围与订正范围都可核查。
        records = ms.list_moisture_records(self.conn)
        transfer = next(t for t in records["padding_transfers"] if t["transfer_id"] == "T1")
        self.assertEqual(transfer["registered_range"], [90, 120])
        self.assertEqual(transfer["effective_range"], [90, 99])
        self.assertEqual(
            [c["corrected_range"] for c in transfer["corrections"]], [[90, 99]]
        )
        detail = ms.get_transfer_detail(self.conn, "T1")
        self.assertEqual(detail["transfer"]["corrections"][0]["correction_id"], "C1")

        # 试图借订正拓宽范围被拒，当前范围保持收窄结果。
        with self.assertRaises(cs.ApiError) as ctx:
            self.correction("C2", "T1", 101, 120, "试图拓宽")
        self.assertEqual(ctx.exception.status, 400)
        q = self.q()
        self.assertEqual(q["quarantined_work_ids"], ["w0"])

    def test_05_idempotent_ids_replay_and_changed_content_rejected(self):
        body = {
            "record_id": "DUP-D",
            "work_id": "w0",
            "minute": 100,
            "note": "首次",
        }
        status1, resp1, headers1 = ms.record_damp(self.conn, body)
        self.assertEqual(status1, 201)
        status2, resp2, headers2 = ms.record_damp(self.conn, dict(body))
        self.assertEqual(status2, 201)  # 返回首次保存的状态码与原结果
        self.assertEqual(headers2.get("X-Idempotent-Replay"), "true")
        self.assertEqual(resp2["order_seq"], resp1["order_seq"])
        self.assertEqual(resp2["record"]["note"], "首次")

        changed = dict(body, note="改内容")
        with self.assertRaises(cs.ApiError) as ctx:
            ms.record_damp(self.conn, changed)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "MOISTURE_RECORD_ID_REUSED")
        self.assertEqual(ctx.exception.details.get("record_id"), "DUP-D")

        # 转用记录同号原样重放返回原结果；改范围被拒。
        tbody = {
            "transfer_id": "DUP-T",
            "source_work_id": "w0",
            "target_work_id": "w1",
            "range_start": 10,
            "range_end": 20,
        }
        _, tresp1, _ = ms.record_transfer(self.conn, tbody)
        st, tresp2, th = ms.record_transfer(self.conn, dict(tbody))
        self.assertEqual(st, 201)
        self.assertEqual(th.get("X-Idempotent-Replay"), "true")
        self.assertEqual(tresp2["order_seq"], tresp1["order_seq"])
        with self.assertRaises(cs.ApiError) as ctx:
            ms.record_transfer(
                self.conn, {**tbody, "range_end": 21}
            )
        self.assertEqual(ctx.exception.status, 409)

        # 订正编号同样幂等。
        cbody = {"correction_id": "DUP-C", "range_start": 12, "range_end": 18,
                 "reason": "证据"}
        _, cresp1, _ = ms.correct_transfer_range(self.conn, "DUP-T", cbody)
        st, cresp2, ch = ms.correct_transfer_range(self.conn, "DUP-T", dict(cbody))
        self.assertEqual(st, 201)
        self.assertEqual(ch.get("X-Idempotent-Replay"), "true")
        self.assertEqual(cresp2["order_seq"], cresp1["order_seq"])
        with self.assertRaises(cs.ApiError):
            ms.correct_transfer_range(
                self.conn, "DUP-T",
                {**cbody, "range_end": 19},
            )

    def test_06_validation_and_tour_work_requirement(self):
        # 浮点/字符串分钟拒绝。
        with self.assertRaises(cs.ValidationError):
            ms.record_damp(self.conn, {"record_id": "BAD1", "work_id": "w0", "minute": 1.5})
        with self.assertRaises(cs.ValidationError):
            ms.record_damp(self.conn, {"record_id": "BAD2", "work_id": "w0", "minute": "100"})
        with self.assertRaises(cs.ValidationError):
            ms.record_damp(self.conn, {"record_id": "BAD3", "work_id": "w0", "minute": True})
        # 未登记巡展的作品不能引用。
        with self.assertRaises(cs.NotFoundError):
            ms.record_damp(self.conn, {"record_id": "BAD4", "work_id": "ghost", "minute": 1})
        # 源目标相同、范围倒置、订正缺原因。
        with self.assertRaises(cs.ValidationError):
            ms.record_transfer(self.conn, {
                "transfer_id": "BADT", "source_work_id": "w0",
                "target_work_id": "w0", "range_start": 1, "range_end": 2})
        with self.assertRaises(cs.ValidationError):
            ms.record_transfer(self.conn, {
                "transfer_id": "BADT2", "source_work_id": "w0",
                "target_work_id": "w1", "range_start": 9, "range_end": 2})
        self.damp("DOK", "w0", 1)
        self.transfer("TOK", "w0", "w1", 1, 2)
        with self.assertRaises(cs.ValidationError):
            ms.correct_transfer_range(self.conn, "TOK", {
                "correction_id": "BADC", "range_start": 1, "range_end": 1,
                "reason": ""})
        with self.assertRaises(cs.NotFoundError):
            ms.correct_transfer_range(self.conn, "NO-SUCH-T", {
                "correction_id": "C", "range_start": 1, "range_end": 1,
                "reason": "x"})

    def test_07_random_instances_match_exhaustive_enumeration(self):
        import itertools
        import random

        rng = random.Random(424242)
        for trial in range(60):
            for table in (
                "moisture_damp_records",
                "moisture_dry_records",
                "padding_transfer_corrections",
                "padding_transfers",
            ):
                self.conn.execute(f"DELETE FROM {table}")
            pool = list(range(0, 7))
            for j in range(rng.randint(0, 3)):
                self.damp(f"RD{trial}-{j}", f"w{rng.randrange(8)}", rng.choice(pool))
            for j in range(rng.randint(0, 3)):
                self.dry(f"RR{trial}-{j}", f"w{rng.randrange(8)}", rng.choice(pool))
            transfers = []
            for j in range(rng.randint(0, 5)):
                s = rng.randrange(8)
                t = rng.randrange(8)
                if t == s:
                    t = (t + 1) % 8
                lo = rng.randint(0, 5)
                hi = rng.randint(lo, min(6, lo + rng.randint(0, 2)))
                tid = f"RT{trial}-{j}"
                self.transfer(tid, f"w{s}", f"w{t}", lo, hi)
                transfers.append((tid, lo, hi))
            data = ms.load_moisture_data(self.conn)
            space = 1
            for _, lo, hi in transfers:
                space *= hi - lo + 1
            if space > 5000:
                continue
            expected = set()
            for combo in itertools.product(*[range(lo, hi + 1) for _, lo, hi in transfers]):
                assignment = {tid: m for (tid, _, _), m in zip(transfers, combo)}
                state, _ = ms.simulate_assignment(data, assignment)
                expected.update(w for w, damp in state.items() if damp)
            actual = set(self.q()["quarantined_work_ids"])
            self.assertEqual(
                actual, expected,
                f"trial {trial}: damp={[(d['record_id'], d['work_id'], d['minute']) for d in data['damp']]} "
                f"dry={[(d['record_id'], d['work_id'], d['minute']) for d in data['dry']]} "
                f"tr={[(t['transfer_id'], t['source'], t['target'], t['lo'], t['hi']) for t in data['transfers']]}",
            )


class MoistureHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "moisture_http.db"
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
        for i in range(8):
            status, _, body = cls.call(
                "POST",
                "/api/admin/tour-works",
                LIB_TOKEN,
                {
                    "work_id": f"w{i}",
                    "logistics_number": f"L-HTTP-{i}",
                    "start_venue_id": "v-a",
                    "intake_number": f"IN-HTTP-{i}",
                },
            )
            assert status == 201, body
        status, _, group = cls.call(
            "POST",
            "/api/admin/groups",
            LIB_TOKEN,
            {"group_id": "g-moist", "name": "受潮测试团"},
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

    def test_01_auth_and_validation_boundaries(self):
        status, _, body = self.call("GET", "/api/admin/moisture/quarantine")
        self.assertEqual(status, 401, body)
        status, _, body = self.call(
            "POST",
            "/api/admin/moisture/damp-records",
            self.group_token,
            {"record_id": "X", "work_id": "w0", "minute": 1},
        )
        self.assertEqual(status, 403, body)
        status, _, body = self.venue(
            "v-a",
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "X", "work_id": "w0", "minute": 1},
        )
        self.assertEqual(status, 403, body)
        # 馆员可查。
        status, _, overview = self.admin("GET", "/api/admin/moisture/quarantine")
        self.assertEqual(status, 200, overview)
        self.assertEqual(overview["quarantine_count"], 0)
        # 非法分钟 / 未知作品。
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "BV1", "work_id": "w0", "minute": "100"},
        )
        self.assertEqual(status, 400, body)
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "BV2", "work_id": "ghost", "minute": 100},
        )
        self.assertEqual(status, 404, body)
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/transfers",
            {
                "transfer_id": "BT1", "source_work_id": "w0",
                "target_work_id": "w0", "range_start": 1, "range_end": 2,
            },
        )
        self.assertEqual(status, 400, body)
        # 未知转用记录订正 -> 404。
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/transfers/missing/corrections",
            {"correction_id": "BC", "range_start": 1, "range_end": 1, "reason": "x"},
        )
        self.assertEqual(status, 404, body)

    def test_02_uncertain_chain_blocks_permit_then_correction_releases(self):
        # w1 是链的目标作品，保管在 v-a；先给它一张待用凭据。
        status, _, permit = self.admin(
            "POST", "/api/admin/tour-works/w1/release-permits", {}
        )
        self.assertEqual(status, 201, permit)
        permit_id = permit["permit_id"]

        # 起因：w0 在第 100 分钟确定受潮。
        status, _, damp_resp = self.admin(
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "HTTP-D1", "work_id": "w0", "minute": 100,
             "note": "撤场清点发现水渍"},
        )
        self.assertEqual(status, 201, damp_resp)
        self.assertIn("w0", damp_resp["quarantine"]["quarantined_work_ids"])

        # 时间不确定的衬垫转用 w0 -> w1，范围 [90,120] 包含起因时刻。
        status, headers, transfer_resp = self.admin(
            "POST",
            "/api/admin/moisture/transfers",
            {
                "transfer_id": "HTTP-T1",
                "source_work_id": "w0",
                "target_work_id": "w1",
                "range_start": 90,
                "range_end": 120,
                "note": "同一块搬运衬垫先垫 w0 再垫 w1",
            },
        )
        self.assertEqual(status, 201, transfer_resp)
        self.assertEqual(headers.get("X-Record-Id"), "HTTP-T1")
        self.assertIn("w1", transfer_resp["quarantine"]["quarantined_work_ids"])
        self.assertIn(permit_id, transfer_resp["voided_permit_ids"])

        # 隔离总览与链。
        status, _, overview = self.admin("GET", "/api/admin/moisture/quarantine")
        self.assertEqual(status, 200)
        q1 = next(w for w in overview["works"] if w["work_id"] == "w1")
        self.assertTrue(q1["quarantined"])
        chain = q1["chain"]
        self.assertEqual(chain["origin"]["record_id"], "HTTP-D1")
        self.assertEqual(chain["origin"]["minute"], 100)
        self.assertEqual(
            [t["transfer_id"] for t in chain["transfers"]], ["HTTP-T1"]
        )
        adopted = chain["transfers"][0]["adopted_minute"]
        self.assertIn(adopted, range(90, 121))
        self.assertGreaterEqual(adopted, 100)
        self.assertTrue(chain["simulator_verified"])

        # 既有凭据已失效且原因明确；不能新领、不能核销。
        status, _, body = self.admin(
            "POST", "/api/admin/tour-works/w1/release-permits", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "WORK_MOISTURE_QUARANTINED")
        self.assertEqual(
            body["error"]["details"]["quarantine_chain"]["transfers"][0]["transfer_id"],
            "HTTP-T1",
        )
        status, _, body = self.venue(
            "v-a",
            "POST",
            f"/api/venues/me/release-permits/{permit_id}/redeem",
            {},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "WORK_MOISTURE_QUARANTINED")
        # 场馆身份的错误响应不得携带仅供馆员查看的受潮链/记录细节。
        self.assertNotIn("quarantine_chain", body["error"]["details"])
        self.assertNotIn("origin", json.dumps(body))

        # 场馆仍可查办本站凭据；保管归属没有因隔离改变。
        status, _, venue_permits = self.venue(
            "v-a", "GET", "/api/venues/me/release-permits"
        )
        stored = next(
            p for p in venue_permits["release_permits"] if p["permit_id"] == permit_id
        )
        self.assertEqual(stored["status"], "voided")
        self.assertEqual(stored["void_reason"], "MOISTURE_QUARANTINE")
        status, _, custody = self.venue("v-a", "GET", "/api/venues/me/custody")
        self.assertIn(
            "w1", [w["work_id"] for w in custody["works_in_custody"]],
            "隔离不得改变作品保管归属",
        )

        # 巡展作品详情与列表都能看到隔离状态和链。
        status, _, detail = self.admin("GET", "/api/admin/tour-works/w1")
        self.assertEqual(status, 200)
        self.assertTrue(detail["moisture_quarantine"]["quarantined"])
        self.assertEqual(
            detail["moisture_quarantine"]["chain"]["origin"]["record_id"], "HTTP-D1"
        )
        status, _, listing = self.admin("GET", "/api/admin/tour-works")
        row = next(w for w in listing["works"] if w["work_id"] == "w1")
        self.assertTrue(row["moisture_quarantined"])

        # 同编号原样重送返回原结果（带重放头）；改内容同号拒绝。
        tpayload = {
            "transfer_id": "HTTP-T1",
            "source_work_id": "w0",
            "target_work_id": "w1",
            "range_start": 90,
            "range_end": 120,
            "note": "同一块搬运衬垫先垫 w0 再垫 w1",
        }
        status, headers, replay = self.admin(
            "POST", "/api/admin/moisture/transfers", tpayload
        )
        self.assertEqual(status, 201)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(replay["order_seq"], transfer_resp["order_seq"])
        changed = dict(tpayload, range_end=119)
        status, _, conflict = self.admin(
            "POST", "/api/admin/moisture/transfers", changed
        )
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["code"], "MOISTURE_RECORD_ID_REUSED"
        )
        self.assertEqual(
            conflict["error"]["details"]["record_id"], "HTTP-T1"
        )

        # 订正：新证据把范围收窄到起因时刻之前 -> 链不再成立，w1 解除隔离。
        status, _, corr = self.admin(
            "POST",
            "/api/admin/moisture/transfers/HTTP-T1/corrections",
            {
                "correction_id": "HTTP-C1",
                "range_start": 90,
                "range_end": 99,
                "reason": "复核衬垫流转签收时间，转用发生在 w0 受潮确认之前",
            },
        )
        self.assertEqual(status, 201, corr)
        self.assertEqual(
            corr["transfer"]["effective_range"], [90, 99]
        )
        self.assertNotIn("w1", corr["quarantine"]["quarantined_work_ids"])
        self.assertIn("w0", corr["quarantine"]["quarantined_work_ids"])

        status, _, overview = self.admin("GET", "/api/admin/moisture/quarantine")
        q1 = next(w for w in overview["works"] if w["work_id"] == "w1")
        self.assertFalse(q1["quarantined"])
        self.assertIsNone(q1["chain"])

        # 订正原样重放返回原结果；订正历史与原始范围仍可核查。
        cpayload = {
            "correction_id": "HTTP-C1",
            "range_start": 90,
            "range_end": 99,
            "reason": "复核衬垫流转签收时间，转用发生在 w0 受潮确认之前",
        }
        status, headers, creplay = self.admin(
            "POST",
            "/api/admin/moisture/transfers/HTTP-T1/corrections",
            cpayload,
        )
        self.assertEqual(status, 201)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(creplay["order_seq"], corr["order_seq"])
        status, _, records = self.admin("GET", "/api/admin/moisture/records")
        tr = next(t for t in records["padding_transfers"] if t["transfer_id"] == "HTTP-T1")
        self.assertEqual(tr["registered_range"], [90, 120])
        self.assertEqual(tr["effective_range"], [90, 99])
        self.assertEqual(len(tr["corrections"]), 1)

        # 解除隔离后按现有规则重新申领并由保管场馆核销；旧凭据不复活。
        status, _, new_permit = self.admin(
            "POST", "/api/admin/tour-works/w1/release-permits", {}
        )
        self.assertEqual(status, 201, new_permit)
        self.assertEqual(new_permit["status"], "active")
        new_id = new_permit["permit_id"]
        self.assertNotEqual(new_id, permit_id)
        status, _, redeemed = self.venue(
            "v-a",
            "POST",
            f"/api/venues/me/release-permits/{new_id}/redeem",
            {},
        )
        self.assertEqual(status, 200, redeemed)
        self.assertEqual(redeemed["status"], "redeemed")
        # 旧的隔离失效凭据仍可查验且不会恢复。
        status, _, listing = self.admin(
            "GET", "/api/admin/release-permits?work_id=w1"
        )
        status_map = {p["permit_id"]: p["status"] for p in listing["release_permits"]}
        self.assertEqual(status_map[permit_id], "voided")
        self.assertEqual(status_map[new_id], "redeemed")

    def test_03_concurrency_moisture_vs_permit_operations(self):
        # 竞争一：w2 已有待用凭据；受潮录入与两次核销竞争。
        status, _, permit = self.admin(
            "POST", "/api/admin/tour-works/w2/release-permits", {}
        )
        self.assertEqual(status, 201, permit)
        pid = permit["permit_id"]
        barrier = threading.Barrier(3)
        outcomes = []
        lock = threading.Lock()

        def damp_write():
            barrier.wait(timeout=10)
            result = self.admin(
                "POST",
                "/api/admin/moisture/damp-records",
                {"record_id": "RACE-D1", "work_id": "w2", "minute": 900},
            )
            with lock:
                outcomes.append(("damp", result))

        def redeem():
            barrier.wait(timeout=10)
            result = self.venue(
                "v-a", "POST",
                f"/api/venues/me/release-permits/{pid}/redeem", {},
            )
            with lock:
                outcomes.append(("redeem", result))

        threads = [
            threading.Thread(target=damp_write),
            threading.Thread(target=redeem),
            threading.Thread(target=redeem),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=35)
        self.assertEqual(len(outcomes), 3)
        damp_status = next(s for kind, (s, _, _) in outcomes if kind == "damp")
        redeem_statuses = sorted(
            s for kind, (s, _, _) in outcomes if kind == "redeem"
        )
        self.assertEqual(damp_status, 201)
        status, _, detail = self.admin("GET", "/api/admin/tour-works/w2")
        stored = next(p for p in detail["release_permits"] if p["permit_id"] == pid)
        if stored["status"] == "redeemed":
            # 核销先提交：一次成功、一次重复核销；受潮随后只影响隔离状态。
            self.assertEqual(redeem_statuses, [200, 409])
            self.assertTrue(detail["moisture_quarantine"]["quarantined"])
        else:
            # 受潮先提交：凭据立即失效，两次核销都被拒。
            self.assertEqual(stored["status"], "voided")
            self.assertEqual(stored["void_reason"], "MOISTURE_QUARANTINE")
            self.assertEqual(redeem_statuses, [409, 409])

        # 竞争二：w3 无凭据；受潮录入与签发竞争，两种完整顺序之一。
        barrier2 = threading.Barrier(2)
        race2 = []
        lock2 = threading.Lock()

        def damp_w3():
            barrier2.wait(timeout=10)
            result = self.admin(
                "POST",
                "/api/admin/moisture/damp-records",
                {"record_id": "RACE-D2", "work_id": "w3", "minute": 901},
            )
            with lock2:
                race2.append(("damp", result))

        def issue_w3():
            barrier2.wait(timeout=10)
            result = self.admin(
                "POST", "/api/admin/tour-works/w3/release-permits", {}
            )
            with lock2:
                race2.append(("issue", result))

        ts = [threading.Thread(target=damp_w3), threading.Thread(target=issue_w3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=35)
        self.assertEqual(len(race2), 2)
        damp_result = next(r for kind, r in race2 if kind == "damp")
        issue_result = next(r for kind, r in race2 if kind == "issue")
        self.assertEqual(damp_result[0], 201)
        status, _, listing = self.admin(
            "GET", "/api/admin/release-permits?work_id=w3"
        )
        permits = listing["release_permits"]
        if issue_result[0] == 201:
            # 签发先提交：凭据曾生效，受潮事务随后将其作废。
            self.assertEqual(len(permits), 1)
            self.assertEqual(permits[0]["status"], "voided")
            self.assertEqual(permits[0]["void_reason"], "MOISTURE_QUARANTINE")
        else:
            # 受潮先提交：签发被隔离规则拒绝，不存在任何凭据。
            self.assertEqual(issue_result[0], 409)
            self.assertEqual(issue_result[2]["error"]["code"],
                             "WORK_MOISTURE_QUARANTINED")
            self.assertEqual(permits, [])

    def test_04_persistence_across_restart(self):
        self.admin(
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "RESTART-D", "work_id": "w4", "minute": 5000},
        )
        self.admin(
            "POST",
            "/api/admin/moisture/transfers",
            {
                "transfer_id": "RESTART-T",
                "source_work_id": "w4",
                "target_work_id": "w5",
                "range_start": 4990,
                "range_end": 5010,
            },
        )
        before = self.admin("GET", "/api/admin/moisture/quarantine")[2]
        self.assertIn("w5", before["quarantined_work_ids"])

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
            status, _, overview = http_request(
                base, "GET", "/api/admin/moisture/quarantine", LIB_TOKEN
            )
            self.assertEqual(status, 200)
            self.assertIn("w5", overview["quarantined_work_ids"])
            chain = next(
                w["chain"] for w in overview["works"] if w["work_id"] == "w5"
            )
            self.assertEqual(chain["origin"]["record_id"], "RESTART-D")
            self.assertEqual(chain["transfers"][0]["transfer_id"], "RESTART-T")
            # 幂等重放跨重启仍返回原结果。
            status, headers, replay = http_request(
                base,
                "POST",
                "/api/admin/moisture/transfers",
                LIB_TOKEN,
                {
                    "transfer_id": "RESTART-T",
                    "source_work_id": "w4",
                    "target_work_id": "w5",
                    "range_start": 4990,
                    "range_end": 5010,
                },
            )
            self.assertEqual(status, 201)
            self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
            # 事件顺序可审计。
            status, _, events = http_request(
                base, "GET", "/api/admin/events?limit=500", LIB_TOKEN
            )
            types_ = {e["event_type"] for e in events["events"]}
            self.assertIn("moisture_damp_recorded", types_)
            self.assertIn("padding_transfer_recorded", types_)
        finally:
            restarted.shutdown()
            restarted.server_close()
            thread.join(timeout=5)

    def test_05_correction_vs_permit_issuance_race(self):
        # w6 在 2000 分钟受潮；宽范围转用 w6 -> w7 使 w7 隔离，签发被拒。
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/damp-records",
            {"record_id": "RACE3-D", "work_id": "w6", "minute": 2000},
        )
        self.assertEqual(status, 201, body)
        status, _, body = self.admin(
            "POST",
            "/api/admin/moisture/transfers",
            {
                "transfer_id": "RACE3-T",
                "source_work_id": "w6",
                "target_work_id": "w7",
                "range_start": 1990,
                "range_end": 2010,
            },
        )
        self.assertEqual(status, 201, body)
        status, _, body = self.admin(
            "POST", "/api/admin/tour-works/w7/release-permits", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "WORK_MOISTURE_QUARANTINED")

        # 竞争：订正把范围收窄到受潮之前（解除 w7 隔离）与签发凭据同时到达。
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def correct():
            barrier.wait(timeout=10)
            result = self.admin(
                "POST",
                "/api/admin/moisture/transfers/RACE3-T/corrections",
                {
                    "correction_id": "RACE3-C",
                    "range_start": 1990,
                    "range_end": 1999,
                    "reason": "竞争场景下的新证据",
                },
            )
            with lock:
                outcomes.append(("correct", result))

        def issue():
            barrier.wait(timeout=10)
            result = self.admin(
                "POST", "/api/admin/tour-works/w7/release-permits", {}
            )
            with lock:
                outcomes.append(("issue", result))

        threads = [threading.Thread(target=correct), threading.Thread(target=issue)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)
        self.assertEqual(len(outcomes), 2)
        correct_result = next(r for kind, r in outcomes if kind == "correct")
        issue_result = next(r for kind, r in outcomes if kind == "issue")
        self.assertEqual(correct_result[0], 201, correct_result)

        # 订正最终一定生效：w7 不再隔离。
        status, _, q = self.admin("GET", "/api/admin/moisture/quarantine")
        w7 = next(w for w in q["works"] if w["work_id"] == "w7")
        self.assertFalse(w7["quarantined"])

        status, _, listing = self.admin(
            "GET", "/api/admin/release-permits?work_id=w7"
        )
        if issue_result[0] == 201:
            # 订正先提交：签发在解除隔离后成功，恰有一张待用凭据。
            self.assertEqual(len(listing["release_permits"]), 1)
            self.assertEqual(listing["release_permits"][0]["status"], "active")
        else:
            # 签发先提交（读到隔离）：被拒；订正随后解除，且没有凭据产生。
            self.assertEqual(issue_result[0], 409)
            self.assertEqual(
                issue_result[2]["error"]["code"], "WORK_MOISTURE_QUARANTINED"
            )
            self.assertEqual(listing["release_permits"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
