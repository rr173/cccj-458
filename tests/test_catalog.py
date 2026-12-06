#!/usr/bin/env python3
"""catalog_service 的 HTTP 与知识推理测试。

运行：
    python3 -I -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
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

LIB_TOKEN = cs.DEFAULT_LIBRARIAN_TOKEN
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SETUP_PAYLOAD = {
    "title": "测试联展",
    "authors": [
        {
            "author_id": "a-lin",
            "name": "林一",
            "tags": [
                {"category": "年级", "value": "初一"},
                {"category": "工坊", "value": "陶艺"},
            ],
        },
        {
            "author_id": "a-chen",
            "name": "陈二",
            "tags": [
                {"category": "年级", "value": "初一"},
                {"category": "工坊", "value": "木工"},
            ],
        },
        {
            "author_id": "a-wang",
            "name": "王三",
            "tags": [
                {"category": "年级", "value": "初二"},
                {"category": "工坊", "value": "陶艺"},
            ],
        },
        {
            "author_id": "a-zhao",
            "name": "赵四",
            "tags": [
                {"category": "年级", "value": "初二"},
                {"category": "工坊", "value": "木工"},
            ],
        },
    ],
    "works": [
        {"work_id": "w-lin", "author_id": "a-lin", "title": "青釉盏"},
        {"work_id": "w-chen", "author_id": "a-chen", "title": "榫卯盒"},
        {"work_id": "w-wang", "author_id": "a-wang", "title": "陶埙"},
        {"work_id": "w-zhao", "author_id": "a-zhao", "title": "木匙"},
    ],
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


def name_lin_request(request_id: str, public_number: str) -> dict:
    return {
        "request_id": request_id,
        "entries": [
            {
                "work_id": "w-lin",
                "public_number": public_number,
                "tags": [],
                "named": True,
            }
        ],
    }


class KnowledgeAlgorithmTests(unittest.TestCase):
    def test_naming_one_work_can_force_another(self):
        author_ids = ["a-lin", "a-chen", "a-wang"]
        author_tags = {
            "a-lin": {("年级", "初一")},
            "a-chen": {("年级", "初一")},
            "a-wang": {("年级", "初二")},
        }
        facts = {
            "w-lin": {
                "numbers": {"N1"},
                "tags": set(),
                "attributed_author": "a-lin",
            },
            "w-chen": {
                "numbers": {"N2"},
                "tags": {("年级", "初一")},
                "attributed_author": None,
            },
        }
        result = cs.evaluate_knowledge(author_ids, author_tags, facts)
        self.assertTrue(result["consistent"])
        chen = next(w for w in result["works"] if w["work_id"] == "w-chen")
        self.assertEqual(chen["possible_author_ids"], ["a-chen"])
        self.assertLess(chen["possible_author_count"], 2)

    def test_sparse_history_leaves_three_possible(self):
        author_ids = ["a-lin", "a-chen", "a-wang", "a-zhao"]
        author_tags = {
            "a-lin": {("年级", "初一")},
            "a-chen": {("年级", "初一")},
            "a-wang": {("年级", "初二")},
            "a-zhao": {("年级", "初二")},
        }
        facts = {
            "w-lin": {
                "numbers": {"N1"},
                "tags": set(),
                "attributed_author": "a-lin",
            },
            "w-chen": {
                "numbers": {"N2"},
                "tags": set(),
                "attributed_author": None,
            },
        }
        result = cs.evaluate_knowledge(author_ids, author_tags, facts)
        chen = next(w for w in result["works"] if w["work_id"] == "w-chen")
        self.assertEqual(
            set(chen["possible_author_ids"]),
            {"a-chen", "a-wang", "a-zhao"},
        )
        self.assertGreaterEqual(chen["possible_author_count"], 2)

    def test_bijection_can_force_via_multiple_constraints(self):
        # 两件无标签作品和两件有互斥标签作品；匹配唯一性也必须参与判断。
        author_ids = ["a", "b", "c", "d"]
        author_tags = {
            "a": {("k", "x")},
            "b": {("k", "x")},
            "c": {("k", "y")},
            "d": {("k", "y")},
        }
        facts = {
            "wx": {"numbers": {"X"}, "tags": {("k", "x")}, "attributed_author": None},
            "wy": {"numbers": {"Y"}, "tags": {("k", "y")}, "attributed_author": None},
            "wa": {"numbers": {"A"}, "tags": set(), "attributed_author": "a"},
            "wc": {"numbers": {"C"}, "tags": set(), "attributed_author": "c"},
        }
        result = cs.evaluate_knowledge(author_ids, author_tags, facts)
        self.assertTrue(result["consistent"])
        wx = next(w for w in result["works"] if w["work_id"] == "wx")
        wy = next(w for w in result["works"] if w["work_id"] == "wy")
        # a/c 已被署名作品占用；wx 的 x 标签只剩 b，wy 的 y 标签只剩 d。
        self.assertEqual(wx["possible_author_ids"], ["b"])
        self.assertEqual(wy["possible_author_ids"], ["d"])


class HttpServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "test-catalog.db"
        cls.httpd = cs.create_server(cls.db_path, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.server_thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.server_thread.start()

        status, _, body = http_request(
            cls.base, "POST", "/api/admin/exhibition/setup", LIB_TOKEN, SETUP_PAYLOAD
        )
        assert status == 200, body
        status, _, body = http_request(
            cls.base, "POST", "/api/admin/exhibition/open", LIB_TOKEN, {}
        )
        assert status == 200, body

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.server_thread.join(timeout=5)
        cls.temp_dir.cleanup()

    def call(self, method, path, token=None, payload=None):
        return http_request(self.base, method, path, token, payload)

    def create_group(self, group_id: str, name: str | None = None) -> str:
        status, _, body = self.call(
            "POST",
            "/api/admin/groups",
            LIB_TOKEN,
            {"group_id": group_id, "name": name or group_id},
        )
        self.assertEqual(status, 201, body)
        return body["token"]

    def author_token(self, author_id: str) -> str:
        status, _, body = self.call(
            "POST",
            "/api/admin/tokens",
            LIB_TOKEN,
            {"role": "author", "author_id": author_id, "label": "test token"},
        )
        self.assertEqual(status, 201, body)
        return body["token"]

    def grant(self, author_token: str, group_id: str, active: bool = True):
        return self.call(
            "PUT",
            "/api/authors/me/authorizations",
            author_token,
            {"group_id": group_id, "active": active},
        )

    def publish(self, group_id: str, payload: dict, token: str = LIB_TOKEN):
        return self.call(
            "POST", f"/api/admin/groups/{group_id}/issues", token, payload
        )

    def test_01_inference_idempotency_and_group_boundaries(self):
        g1_token = self.create_group("test-g1")
        g2_token = self.create_group("test-g2")
        lin_token = self.author_token("a-lin")
        self.grant(lin_token, "test-g1")
        self.grant(lin_token, "test-g2")

        g1_prior = {
            "request_id": "test-g1-prior",
            "entries": [
                {
                    "work_id": "w-chen",
                    "public_number": "T-G1-02",
                    "tags": [{"category": "年级", "value": "初一"}],
                    "named": False,
                }
            ],
        }
        status, _, body = self.publish("test-g1", g1_prior)
        self.assertEqual(status, 201, body)
        prior_issue_id = body["issue_id"]

        g2_prior = {
            "request_id": "test-g2-prior",
            "entries": [
                {
                    "work_id": "w-chen",
                    "public_number": "T-G2-02",
                    "tags": [],
                    "named": False,
                }
            ],
        }
        status, _, body = self.publish("test-g2", g2_prior)
        self.assertEqual(status, 201, body)

        g1_name = name_lin_request("test-g1-name", "T-G1-01")
        status, _, rejected = self.publish("test-g1", g1_name)
        self.assertEqual(status, 422, rejected)
        self.assertEqual(rejected["failed_work_numbers"], ["T-G1-02"])
        self.assertEqual(
            rejected["failed_works"][0]["possible_author_ids"], ["a-chen"]
        )

        g2_name = name_lin_request("test-g2-name", "T-G2-01")
        status, _, accepted = self.publish("test-g2", g2_name)
        self.assertEqual(status, 201, accepted)
        issue_id = accepted["issue_id"]

        # 成功请求原样重放。
        status, headers, replay = self.publish("test-g2", g2_name)
        self.assertEqual(status, 201, replay)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(replay["issue_id"], issue_id)

        # 同号改内容必须拒绝。
        changed = copy.deepcopy(g2_name)
        changed["entries"][0]["tags"] = [
            {"category": "工坊", "value": "陶艺"}
        ]
        status, _, changed_body = self.publish("test-g2", changed)
        self.assertEqual(status, 409, changed_body)
        self.assertEqual(changed_body["error"]["code"], "REQUEST_ID_REUSED")

        # 被拒绝请求的原样重放也返回原拒绝。
        status, headers, replay_reject = self.publish("test-g1", g1_name)
        self.assertEqual(status, 422, replay_reject)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(replay_reject["failed_work_numbers"], ["T-G1-02"])

        # 团令牌只能访问本团刊次和公开名册。
        status, _, issues = self.call("GET", "/api/groups/me/issues", g1_token)
        self.assertEqual(status, 200)
        self.assertEqual([item["issue_id"] for item in issues["issues"]], [prior_issue_id])

        status, _, roster = self.call("GET", "/api/groups/me/roster", g1_token)
        self.assertEqual(status, 200)
        self.assertEqual(len(roster["roster"]), 4)
        self.assertNotIn("mapping", roster)

        status, _, forbidden = self.call("GET", "/api/admin/mapping", g1_token)
        self.assertEqual(status, 403, forbidden)

        status, _, cross_issue = self.call(
            "GET", f"/api/groups/me/issues/{prior_issue_id}", g2_token
        )
        self.assertEqual(status, 404, cross_issue)

        status, _, no_token = self.call("GET", "/api/admin/mapping")
        self.assertEqual(status, 401, no_token)

    def test_02_hidden_issue_still_counts_in_later_checks(self):
        group_token = self.create_group("test-hide")
        lin_token = self.author_token("a-lin")
        self.grant(lin_token, "test-hide")

        prior = {
            "request_id": "test-hide-prior",
            "entries": [
                {
                    "work_id": "w-chen",
                    "public_number": "H-02",
                    "tags": [{"category": "年级", "value": "初一"}],
                    "named": False,
                }
            ],
        }
        status, _, published = self.publish("test-hide", prior)
        self.assertEqual(status, 201, published)
        issue_id = published["issue_id"]

        status, _, hidden = self.call(
            "POST",
            f"/api/admin/groups/test-hide/issues/{issue_id}/visibility",
            LIB_TOKEN,
            {"available": False},
        )
        self.assertEqual(status, 200, hidden)
        self.assertFalse(hidden["available"])

        status, _, issues = self.call("GET", "/api/groups/me/issues", group_token)
        self.assertEqual(status, 200)
        self.assertEqual(issues["issues"], [])

        status, _, detail = self.call(
            "GET", f"/api/groups/me/issues/{issue_id}", group_token
        )
        self.assertEqual(status, 404, detail)

        new_name = name_lin_request("test-hide-name-after-hidden", "H-01")
        status, _, rejected = self.publish("test-hide", new_name)
        self.assertEqual(status, 422, rejected)
        self.assertEqual(rejected["failed_work_numbers"], ["H-02"])

    def test_03_revocation_blocks_new_name_but_keeps_old_fact(self):
        group_token = self.create_group("test-revoke")
        lin_token = self.author_token("a-lin")
        self.grant(lin_token, "test-revoke")

        accepted_name = name_lin_request("test-revoke-accepted", "R-01")
        status, _, accepted = self.publish("test-revoke", accepted_name)
        self.assertEqual(status, 201, accepted)
        issue_id = accepted["issue_id"]

        status, _, revoked = self.call(
            "POST",
            "/api/authors/me/authorizations/test-revoke/revoke",
            lin_token,
            {},
        )
        self.assertEqual(status, 200, revoked)
        self.assertFalse(revoked["active"])

        new_name = name_lin_request("test-revoke-new-attempt", "R-01")
        status, _, rejected = self.publish("test-revoke", new_name)
        self.assertEqual(status, 422, rejected)
        self.assertEqual(rejected["reason"], "AUTHORIZATION_REQUIRED")
        self.assertEqual(rejected["failed_work_numbers"], ["R-01"])

        status, _, old_issue = self.call(
            "GET", f"/api/groups/me/issues/{issue_id}", group_token
        )
        self.assertEqual(status, 200, old_issue)
        entry = old_issue["entries"][0]
        self.assertTrue(entry["named"])
        self.assertEqual(entry["author_name"], "林一")

        status, _, me = self.call("GET", "/api/authors/me", lin_token)
        self.assertEqual(status, 200)
        grant = next(
            item for item in me["authorizations"] if item["group_id"] == "test-revoke"
        )
        self.assertFalse(grant["active"])

    def test_04_invalid_tag_and_missing_authorization(self):
        self.create_group("test-invalid-tag")
        bad_tag_payload = {
            "request_id": "test-bad-tag",
            "entries": [
                {
                    "work_id": "w-lin",
                    "public_number": "BAD-01",
                    "tags": [{"category": "年级", "value": "初二"}],
                    "named": False,
                }
            ],
        }
        status, _, body = self.publish("test-invalid-tag", bad_tag_payload)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")
        self.assertIn("invalid_tags", body["error"]["details"])

        self.create_group("test-no-grant")
        no_grant_name = name_lin_request("test-no-grant-name", "NO-01")
        status, _, body = self.publish("test-no-grant", no_grant_name)
        self.assertEqual(status, 422, body)
        self.assertEqual(body["reason"], "AUTHORIZATION_REQUIRED")
        self.assertEqual(body["failed_work_numbers"], ["NO-01"])

    def test_05_concurrent_revoke_and_publish_have_linear_order(self):
        group_token = self.create_group("test-race")
        chen_token = self.author_token("a-chen")

        for round_index in range(3):
            self.grant(chen_token, "test-race", True)
            payload = {
                "request_id": f"test-race-{round_index}",
                "entries": [
                    {
                        "work_id": "w-chen",
                        "public_number": "RACE-CHEN",
                        "tags": [],
                        "named": True,
                    }
                ],
            }
            barrier = threading.Barrier(2)
            outcomes: dict[str, tuple] = {}

            def publish_race():
                barrier.wait(timeout=10)
                outcomes["publish"] = self.publish("test-race", payload)

            def revoke_race():
                barrier.wait(timeout=10)
                outcomes["revoke"] = self.call(
                    "POST",
                    "/api/authors/me/authorizations/test-race/revoke",
                    chen_token,
                    {},
                )

            threads = [
                threading.Thread(target=publish_race),
                threading.Thread(target=revoke_race),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=35)

            self.assertIn("publish", outcomes)
            self.assertIn("revoke", outcomes)
            publish_status, _, publish_body = outcomes["publish"]
            revoke_status, _, revoke_body = outcomes["revoke"]
            self.assertEqual(revoke_status, 200)
            self.assertFalse(revoke_body["active"])

            if publish_status == 201:
                self.assertEqual(publish_body["status"], "accepted")
                self.assertLess(publish_body["order_seq"], revoke_body["order_seq"])
                status, _, issue = self.call(
                    "GET",
                    f"/api/groups/me/issues/{publish_body['issue_id']}",
                    group_token,
                )
                self.assertEqual(status, 200)
                self.assertEqual(issue["entries"][0]["author_name"], "陈二")
            else:
                self.assertEqual(publish_status, 422)
                self.assertEqual(
                    publish_body["reason"], "AUTHORIZATION_REQUIRED"
                )
                self.assertGreater(
                    publish_body["order_seq"], revoke_body["order_seq"]
                )

    def test_06_concurrent_distinct_publishes_get_serial_issue_numbers(self):
        self.create_group("test-publish-race")
        payloads = [
            {
                "request_id": "test-concurrent-wang",
                "entries": [
                    {
                        "work_id": "w-wang",
                        "public_number": "PCR-W3",
                        "tags": [{"category": "工坊", "value": "陶艺"}],
                        "named": False,
                    }
                ],
            },
            {
                "request_id": "test-concurrent-zhao",
                "entries": [
                    {
                        "work_id": "w-zhao",
                        "public_number": "PCR-Z4",
                        "tags": [{"category": "工坊", "value": "木工"}],
                        "named": False,
                    }
                ],
            },
        ]
        barrier = threading.Barrier(2)
        outcomes: list[tuple] = []
        lock = threading.Lock()

        def worker(payload):
            barrier.wait(timeout=10)
            result = self.publish("test-publish-race", payload)
            with lock:
                outcomes.append(result)

        threads = [
            threading.Thread(target=worker, args=(payload,)) for payload in payloads
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)

        self.assertEqual(len(outcomes), 2)
        for status, _, body in outcomes:
            self.assertEqual(status, 201, body)
        self.assertEqual(
            sorted(body["issue_number"] for _, _, body in outcomes), [1, 2]
        )
        self.assertEqual(
            len({body["order_seq"] for _, _, body in outcomes}), 2
        )

    def test_07_same_request_id_concurrent_is_idempotent(self):
        group_token = self.create_group("test-same-request-race")
        lin_token = self.author_token("a-lin")
        self.grant(lin_token, "test-same-request-race")
        payload = name_lin_request("test-same-request-id", "SAME-01")
        barrier = threading.Barrier(5)
        outcomes: list[tuple] = []
        lock = threading.Lock()

        def worker():
            barrier.wait(timeout=10)
            result = self.publish("test-same-request-race", payload)
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)

        self.assertEqual(len(outcomes), 5)
        self.assertTrue(all(status == 201 for status, _, _ in outcomes))
        self.assertEqual(
            len({body["issue_id"] for _, _, body in outcomes}), 1
        )
        self.assertTrue(
            any(headers.get("X-Idempotent-Replay") == "true" for _, headers, _ in outcomes)
        )

        status, _, issues = self.call("GET", "/api/groups/me/issues", group_token)
        self.assertEqual(status, 200)
        self.assertEqual(len(issues["issues"]), 1)

    def test_08_existing_database_can_serve_and_replay(self):
        group_id = "test-restart-persistence"
        group_token = self.create_group(group_id)
        lin_token = self.author_token("a-lin")
        self.grant(lin_token, group_id)
        payload = name_lin_request("test-restart-request", "REST-01")
        status, _, published = self.publish(group_id, payload)
        self.assertEqual(status, 201, published)
        issue_id = published["issue_id"]

        restarted = cs.create_server(self.db_path, "127.0.0.1", 0)
        port = restarted.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=restarted.serve_forever, daemon=True)
        thread.start()
        try:
            deadline = threading.Event()
            # 简单等待健康检查。
            for _ in range(50):
                status, _, health = http_request(base, "GET", "/health")
                if status == 200 and health.get("ok"):
                    break
                threading.Event().wait(0.1)
            status, headers, replay = http_request(
                base, "POST", f"/api/admin/groups/{group_id}/issues",
                LIB_TOKEN, payload,
            )
            self.assertEqual(status, 201, replay)
            self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
            self.assertEqual(replay["issue_id"], issue_id)

            status, _, issues = http_request(
                base, "GET", "/api/groups/me/issues", group_token
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(issues["issues"]), 1)
        finally:
            restarted.shutdown()
            restarted.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
