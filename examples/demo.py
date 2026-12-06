#!/usr/bin/env python3
"""端到端复跑示例：启动服务、演示推断、团间隔离、幂等、重启、撤回与并发顺序。

直接运行：

    python3 -I examples/demo.py

脚本会在临时目录创建 SQLite 数据库并启动独立服务子进程；结束时停止服务。
也可以设置 DEMO_PORT 指定端口。
"""

from __future__ import annotations

import copy
import json
import os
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
LIBRARIAN_TOKEN = "dev-librarian-token"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Client:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        token: str | None = None,
        payload: dict | None = None,
        timeout: float = 30,
    ):
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"

        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                body = json.loads(raw.decode("utf-8")) if raw else {}
                return response.status, response.headers, body
        except urllib.error.HTTPError as error:
            raw = error.read()
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError:
                body = {"raw": raw.decode("utf-8", errors="replace")}
            return error.code, error.headers, body

    def get(self, path: str, token: str | None = None, timeout: float = 30):
        return self.request("GET", path, token=token, timeout=timeout)

    def post(
        self,
        path: str,
        token: str | None = None,
        payload: dict | None = None,
        timeout: float = 30,
    ):
        return self.request("POST", path, token=token, payload=payload or {}, timeout=timeout)

    def put(
        self,
        path: str,
        token: str | None = None,
        payload: dict | None = None,
        timeout: float = 30,
    ):
        return self.request("PUT", path, token=token, payload=payload or {}, timeout=timeout)


class DemoServer:
    def __init__(self, db_path: Path, port: int) -> None:
        self.db_path = db_path
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.log_file = None
        self.log_path = db_path.with_suffix(".server.log")

    def start(self) -> None:
        self.log_file = self.log_path.open("w", encoding="utf-8")
        command = [
            sys.executable,
            "-I",
            str(SERVICE),
            "serve",
            "--db",
            str(self.db_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
        ]
        self.proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )
        client = Client(f"http://127.0.0.1:{self.port}")
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.log_file.flush()
                raise RuntimeError(
                    "服务子进程提前退出，日志：\n"
                    + self.log_path.read_text(encoding="utf-8", errors="replace")
                )
            try:
                status, _, body = client.request("GET", "/health", timeout=2)
                if status == 200 and body.get("ok") is True:
                    return
            except Exception:
                time.sleep(0.2)
        self.stop()
        raise RuntimeError("等待服务健康检查超时")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        if self.log_file is not None:
            self.log_file.close()
            self.log_file = None

    def restart(self) -> None:
        self.stop()
        self.start()


def section(title: str) -> None:
    print("\n" + "=" * 86)
    print(title)
    print("=" * 86)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  ✅ {message}")


def compact_json(value: object, limit: int = 1800) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n  ...（输出已截断）"


SETUP_PAYLOAD = {
    "title": "2026 青少年工艺联展（端到端演示）",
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


def name_lin_payload(request_id: str, public_number: str) -> dict:
    """同一份“实名林一的作品”刊发意图；编号按团保持各自稳定。"""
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


def main() -> int:
    demo_dir = Path(tempfile.mkdtemp(prefix="catalog-demo-"))
    db_path = demo_dir / "catalog.db"
    port = int(os.environ.get("DEMO_PORT", str(free_port())))
    server = DemoServer(db_path, port)
    client = Client(f"http://127.0.0.1:{port}")

    print("青少年工艺联展图录后端：端到端复跑示例")
    print(f"数据库：{db_path}")
    print(f"服务地址：http://127.0.0.1:{port}")
    print(f"服务日志：{db_path.with_suffix('.server.log')}")

    try:
        server.start()
        status, _, health = client.get("/health")
        check(status == 200 and health["ok"], "健康检查通过")

        section("1. 开馆前登记公开名册、标签和馆员掌握的真实对应关系")
        status, _, setup = client.post(
            "/api/admin/exhibition/setup", LIBRARIAN_TOKEN, SETUP_PAYLOAD
        )
        print(compact_json(setup))
        check(status == 200 and setup["author_count"] == 4, "已登记 4 位作者和 4 件作品")

        status, _, opened = client.post(
            "/api/admin/exhibition/open", LIBRARIAN_TOKEN, {}
        )
        print(compact_json(opened))
        check(status == 200 and opened["status"] == "open", "展览已开馆，名册与对应关系固定")

        status, _, mapping = client.get("/api/admin/mapping", LIBRARIAN_TOKEN)
        check(
            status == 200
            and {item["work_id"]: item["author_id"] for item in mapping["mapping"]}[
                "w-chen"
            ]
            == "a-chen",
            "馆员接口仍可查看真实对应表",
        )

        section("2. 创建两个参观团和作者令牌，并取得林一对两团的署名授权")
        status, _, g1 = client.post(
            "/api/admin/groups",
            LIBRARIAN_TOKEN,
            {"group_id": "g1-informed", "name": "第一团：已看过带年级标签的旧图录"},
        )
        check(status == 201, "创建知情较多的第一团")
        g1_token = g1["token"]

        status, _, g2 = client.post(
            "/api/admin/groups",
            LIBRARIAN_TOKEN,
            {"group_id": "g2-sparse", "name": "第二团：只看过无标签编号"},
        )
        check(status == 201, "创建只见过较少图录的第二团")
        g2_token = g2["token"]

        status, _, lin_token_resp = client.post(
            "/api/admin/tokens",
            LIBRARIAN_TOKEN,
            {"role": "author", "author_id": "a-lin", "label": "林一演示令牌"},
        )
        check(status == 201, "签发林一的作者令牌")
        lin_token = lin_token_resp["token"]

        status, _, chen_token_resp = client.post(
            "/api/admin/tokens",
            LIBRARIAN_TOKEN,
            {"role": "author", "author_id": "a-chen", "label": "陈二演示令牌"},
        )
        chen_token = chen_token_resp["token"]

        for group_id in ("g1-informed", "g2-sparse"):
            status, _, grant = client.put(
                "/api/authors/me/authorizations",
                lin_token,
                {"group_id": group_id, "active": True},
            )
            check(status == 200 and grant["active"] is True, f"林一授权 {group_id} 署名")

        section("3. 第一团旧刊已给 G1-02 展示“初一”标签；第二团旧刊只有编号")
        g1_prior = {
            "request_id": "demo-g1-prior-001",
            "entries": [
                {
                    "work_id": "w-chen",
                    "public_number": "G1-02",
                    "tags": [{"category": "年级", "value": "初一"}],
                    "named": False,
                }
            ],
        }
        status, _, g1_prior_resp = client.post(
            "/api/admin/groups/g1-informed/issues", LIBRARIAN_TOKEN, g1_prior
        )
        print(compact_json(g1_prior_resp))
        check(status == 201 and g1_prior_resp["status"] == "accepted", "第一团旧刊刊发成功")
        g1_prior_issue_id = g1_prior_resp["issue_id"]

        g2_prior = {
            "request_id": "demo-g2-prior-001",
            "entries": [
                {
                    "work_id": "w-chen",
                    "public_number": "G2-02",
                    "tags": [],
                    "named": False,
                }
            ],
        }
        status, _, g2_prior_resp = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, g2_prior
        )
        check(status == 201 and g2_prior_resp["status"] == "accepted", "第二团旧刊刊发成功")

        section("4. 同一份“实名林一作品”的刊发意图：先预览两团的候选作者")
        g1_name = name_lin_payload("demo-g1-name-lin-001", "G1-01")
        g2_name = name_lin_payload("demo-g2-name-lin-001", "G2-01")

        status, _, preview_g1 = client.post(
            "/api/admin/groups/g1-informed/preview", LIBRARIAN_TOKEN, g1_name
        )
        print("第一团预览中 G1-02 的推理结果：")
        g1_chen_preview = next(
            item
            for item in preview_g1["evaluation"]["works"]
            if item["work_number"] == "G1-02"
        )
        print(compact_json(g1_chen_preview))
        check(preview_g1["would_accept"] is False, "第一团预览判定不能通过")
        check(
            g1_chen_preview["possible_author_ids"] == ["a-chen"],
            "第一团中 G1-02 被唯一推断为陈二",
        )

        status, _, preview_g2 = client.post(
            "/api/admin/groups/g2-sparse/preview", LIBRARIAN_TOKEN, g2_name
        )
        g2_chen_preview = next(
            item
            for item in preview_g2["evaluation"]["works"]
            if item["work_number"] == "G2-02"
        )
        print("第二团预览中 G2-02 的推理结果：")
        print(compact_json(g2_chen_preview))
        check(preview_g2["would_accept"] is True, "第二团预览判定可以通过")
        check(
            g2_chen_preview["possible_author_count"] == 3
            and set(g2_chen_preview["possible_author_ids"])
            == {"a-chen", "a-wang", "a-zhao"},
            "第二团中 G2-02 仍有三位可能作者",
        )

        print(
            "推理说明：第一团名册里“初一”只有林一、陈二；旧刊把 G1-02 标为初一，"
            "新刊又把 G1-01 实名给林一。每人恰好一件作品，林一已占用 G1-01，"
            "于是 G1-02 只能是陈二。第二团从未见过 G2-02 的年级标签，"
            "所以排除林一后仍有陈二、王三、赵四三种可能。"
        )

        section("5. 正式刊发：第一团整批拒绝并返回未通过编号；第二团成功")
        status, headers, rejected_g1 = client.post(
            "/api/admin/groups/g1-informed/issues", LIBRARIAN_TOKEN, g1_name
        )
        print(compact_json(rejected_g1))
        check(status == 422, "第一团刊发返回 422")
        check(rejected_g1["status"] == "rejected", "第一团整批拒绝")
        check(
            rejected_g1["failed_work_numbers"] == ["G1-02"],
            "馆员看到未通过的是受旧知识影响的旧作品 G1-02",
        )
        check(
            rejected_g1["failed_works"][0]["possible_author_names"] == ["陈二"],
            "拒绝详情显示 G1-02 的唯一可能作者为陈二",
        )

        status, headers, accepted_g2 = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, g2_name
        )
        print(compact_json(accepted_g2))
        check(status == 201 and accepted_g2["status"] == "accepted", "第二团同名署请求整批通过")
        g2_name_issue_id = accepted_g2["issue_id"]
        g2_name_order_seq = accepted_g2["order_seq"]

        section("6. 幂等：成功请求原样重放得到同一刊次；同号改内容被拒绝")
        status, headers, replay_g2 = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, g2_name
        )
        check(status == 201, "原样重放仍返回成功状态")
        check(headers.get("X-Idempotent-Replay") == "true", "响应标记为幂等重放")
        check(
            replay_g2["issue_id"] == g2_name_issue_id,
            "原样重放得到同一个 issue_id 和原结果",
        )

        changed_g2 = copy.deepcopy(g2_name)
        changed_g2["entries"][0]["tags"] = [
            {"category": "工坊", "value": "陶艺"}
        ]
        status, _, changed_response = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, changed_g2
        )
        print(compact_json(changed_response))
        check(status == 409, "使用已成功 request_id 改内容返回 409")
        check(
            changed_response["error"]["code"] == "REQUEST_ID_REUSED",
            "错误码为 REQUEST_ID_REUSED",
        )

        status, headers, replay_rejected_g1 = client.post(
            "/api/admin/groups/g1-informed/issues", LIBRARIAN_TOKEN, g1_name
        )
        check(status == 422, "被拒绝请求原样重放也返回同一拒绝结果")
        check(
            replay_rejected_g1["failed_work_numbers"] == ["G1-02"],
            "重放拒绝结果仍包含 G1-02",
        )

        section("7. 访问边界：团令牌只能读本团刊次和公开名册，不能取对应表")
        status, _, g1_issues = client.get("/api/groups/me/issues", g1_token)
        check(status == 200 and len(g1_issues["issues"]) == 1, "第一团只能看到本团当前提供的 1 个刊次")
        check(
            g1_issues["issues"][0]["issue_id"] == g1_prior_issue_id,
            "第一团列表中的刊次正确",
        )

        status, _, g2_issues = client.get("/api/groups/me/issues", g2_token)
        check(len(g2_issues["issues"]) == 2, "第二团看到旧编号刊次和署名刊次共 2 个")

        status, _, roster = client.get("/api/groups/me/roster", g1_token)
        check(status == 200 and len(roster["roster"]) == 4, "团令牌可获取公开名册")
        check("mapping" not in roster and "works" not in roster, "公开名册响应不含馆员对应表")

        status, _, forbidden = client.get("/api/admin/mapping", g1_token)
        check(status == 403, "团令牌访问馆员对应表被拒绝")

        status, _, cross_issue = client.get(
            f"/api/groups/me/issues/{g1_prior_issue_id}", g2_token
        )
        check(status == 404, "第二团令牌无法读取第一团刊次")

        section("8. 下架第一团旧刊：团员列表消失，但旧标签仍阻止新署名批")
        status, _, hidden = client.post(
            f"/api/admin/groups/g1-informed/issues/{g1_prior_issue_id}/visibility",
            LIBRARIAN_TOKEN,
            {"available": False},
        )
        check(status == 200 and hidden["available"] is False, "馆员停止提供第一团旧刊")

        status, _, g1_issues_after_hide = client.get("/api/groups/me/issues", g1_token)
        check(len(g1_issues_after_hide["issues"]) == 0, "第一团当前刊次列表已为空")

        status, _, hidden_detail = client.get(
            f"/api/groups/me/issues/{g1_prior_issue_id}", g1_token
        )
        check(status == 404, "已下架刊次不能再被团员读取")

        g1_after_hide = name_lin_payload("demo-g1-after-hide-001", "G1-01")
        status, _, reject_after_hide = client.post(
            "/api/admin/groups/g1-informed/issues", LIBRARIAN_TOKEN, g1_after_hide
        )
        print(compact_json(reject_after_hide))
        check(status == 422, "下架后再次刊发仍被拒绝")
        check(
            reject_after_hide["failed_work_numbers"] == ["G1-02"],
            "下架不能抹去旧标签；G1-02 仍导致唯一作者推断",
        )

        section("9. 重启服务：SQLite 中全部已刊信息和幂等记录继续生效")
        server.restart()
        status, _, health = client.get("/health")
        check(status == 200 and health["ok"], "服务重启后健康检查通过")

        status, headers, replay_after_restart = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, g2_name
        )
        check(status == 201, "重启后重放成功请求仍返回成功")
        check(headers.get("X-Idempotent-Replay") == "true", "重启后仍识别幂等重放")
        check(
            replay_after_restart["issue_id"] == g2_name_issue_id,
            "重启后重放得到同一 issue_id",
        )

        status, _, g2_issues_after_restart = client.get(
            "/api/groups/me/issues", g2_token
        )
        check(
            len(g2_issues_after_restart["issues"]) == 2,
            "重启后第二团全部已刊刊次仍可读取",
        )

        status, _, events = client.get(
            "/api/admin/events?group_id=g1-informed&limit=100", LIBRARIAN_TOKEN
        )
        event_types = [event["event_type"] for event in events["events"]]
        check(
            "catalog_published" in event_types
            and "issue_visibility_changed" in event_types
            and "publication_rejected" in event_types,
            "重启后事件顺序和拒绝/下架记录均可查询",
        )

        section("10. 作者撤回授权：新刊次不能再署名；已刊署名仍是事实")
        status, _, lin_me_before = client.get("/api/authors/me", lin_token)
        check(
            any(
                item["group_id"] == "g2-sparse" and item["active"] is True
                for item in lin_me_before["authorizations"]
            ),
            "林一可查看自己对第二团的有效授权",
        )

        status, _, revoke_g2 = client.post(
            "/api/authors/me/authorizations/g2-sparse/revoke", lin_token, {}
        )
        print(compact_json(revoke_g2))
        check(status == 200 and revoke_g2["active"] is False, "林一撤回对第二团的授权")
        check(
            g2_name_order_seq < revoke_g2["order_seq"],
            "已成功刊发的顺序早于撤回：刊发→撤回构成完整先后",
        )

        g2_after_revoke = name_lin_payload("demo-g2-after-revoke-001", "G2-01")
        status, _, reject_after_revoke = client.post(
            "/api/admin/groups/g2-sparse/issues", LIBRARIAN_TOKEN, g2_after_revoke
        )
        print(compact_json(reject_after_revoke))
        check(status == 422, "撤回后新的署名刊发被拒绝")
        check(
            reject_after_revoke["reason"] == "AUTHORIZATION_REQUIRED",
            "拒绝原因是缺少当前署名授权",
        )
        check(
            reject_after_revoke["failed_work_numbers"] == ["G2-01"],
            "未通过作品编号为请求实名的 G2-01",
        )
        check(
            revoke_g2["order_seq"] < reject_after_revoke["order_seq"],
            "撤回→拒绝刊发也构成完整先后顺序",
        )

        status, _, old_named_issue = client.get(
            f"/api/groups/me/issues/{g2_name_issue_id}", g2_token
        )
        old_entry = old_named_issue["entries"][0]
        check(
            old_entry["named"] is True and old_entry["author_name"] == "林一",
            "撤回不删除此前已刊出的林一署名，团员仍可见该事实",
        )

        section("11. 并发：撤回与刊发同时发生，每轮结果都与一个串行顺序一致")
        status, _, g3 = client.post(
            "/api/admin/groups",
            LIBRARIAN_TOKEN,
            {"group_id": "g3-race", "name": "并发撤回顺序团"},
        )
        check(status == 201, "创建并发测试团")
        g3_token = g3["token"]

        race_publish_first = 0
        race_revoke_first = 0
        for round_index in range(1, 7):
            status, _, grant = client.put(
                "/api/authors/me/authorizations",
                chen_token,
                {"group_id": "g3-race", "active": True},
            )
            check(status == 200 and grant["active"] is True, f"第 {round_index} 轮重新授予陈二授权")

            race_payload = {
                "request_id": f"demo-race-chen-{round_index:02d}",
                "entries": [
                    {
                        "work_id": "w-chen",
                        "public_number": "R3-CHEN",
                        "tags": [],
                        "named": True,
                    }
                ],
            }
            barrier = threading.Barrier(2)
            outcomes: dict[str, tuple] = {}

            def publish_race() -> None:
                barrier.wait(timeout=10)
                outcomes["publish"] = client.post(
                    "/api/admin/groups/g3-race/issues",
                    LIBRARIAN_TOKEN,
                    race_payload,
                    timeout=30,
                )

            def revoke_race() -> None:
                barrier.wait(timeout=10)
                outcomes["revoke"] = client.post(
                    "/api/authors/me/authorizations/g3-race/revoke",
                    chen_token,
                    {},
                    timeout=30,
                )

            threads = [
                threading.Thread(target=publish_race, daemon=True),
                threading.Thread(target=revoke_race, daemon=True),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=35)

            publish_status, publish_headers, publish_body = outcomes["publish"]
            revoke_status, _, revoke_body = outcomes["revoke"]
            check(revoke_status == 200 and revoke_body["active"] is False, f"第 {round_index} 轮撤回完成")
            revoke_seq = revoke_body["order_seq"]

            if publish_status == 201:
                race_publish_first += 1
                check(publish_body["status"] == "accepted", f"第 {round_index} 轮刊发先提交并成功")
                check(
                    publish_body["order_seq"] < revoke_seq,
                    f"第 {round_index} 轮顺序为 刊发#{publish_body['order_seq']} → 撤回#{revoke_seq}",
                )
                status, _, published_issue = client.get(
                    f"/api/groups/me/issues/{publish_body['issue_id']}", g3_token
                )
                check(
                    status == 200
                    and published_issue["entries"][0]["author_name"] == "陈二",
                    "刊发先成功时，署名作为已刊事实保留",
                )
            else:
                race_revoke_first += 1
                check(publish_status == 422, f"第 {round_index} 轮刊发被拒绝")
                check(
                    publish_body.get("reason") == "AUTHORIZATION_REQUIRED",
                    f"第 {round_index} 轮撤回先提交，刊发看到授权已失效",
                )
                check(
                    publish_body["order_seq"] > revoke_seq,
                    f"第 {round_index} 轮顺序为 撤回#{revoke_seq} → 拒绝刊发#{publish_body['order_seq']}",
                )

        print(
            f"并发轮次统计：刊发先串行提交 {race_publish_first} 次，"
            f"撤回先串行提交 {race_revoke_first} 次；所有结果均满足对应顺序。"
        )

        section("12. 并发：两次刊发竞争同一数据库，写事务给出确定的刊次顺序")
        status, _, g4 = client.post(
            "/api/admin/groups",
            LIBRARIAN_TOKEN,
            {"group_id": "g4-publish-race", "name": "两次刊发竞争团"},
        )
        g4_token = g4["token"]
        concurrent_payloads = [
            {
                "request_id": "demo-concurrent-wang",
                "entries": [
                    {
                        "work_id": "w-wang",
                        "public_number": "G4-W3",
                        "tags": [{"category": "工坊", "value": "陶艺"}],
                        "named": False,
                    }
                ],
            },
            {
                "request_id": "demo-concurrent-zhao",
                "entries": [
                    {
                        "work_id": "w-zhao",
                        "public_number": "G4-Z4",
                        "tags": [{"category": "工坊", "value": "木工"}],
                        "named": False,
                    }
                ],
            },
        ]
        barrier = threading.Barrier(2)
        publish_outcomes: list[tuple] = []
        outcome_lock = threading.Lock()

        def concurrent_publish(payload: dict) -> None:
            barrier.wait(timeout=10)
            result = client.post(
                "/api/admin/groups/g4-publish-race/issues",
                LIBRARIAN_TOKEN,
                payload,
                timeout=30,
            )
            with outcome_lock:
                publish_outcomes.append(result)

        threads = [
            threading.Thread(target=concurrent_publish, args=(payload,), daemon=True)
            for payload in concurrent_payloads
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)

        check(len(publish_outcomes) == 2, "两个并发刊发请求都返回")
        for status_code, _, body in publish_outcomes:
            check(status_code == 201 and body["status"] == "accepted", "两个竞争刊发均通过隐私检查")
        sequences = sorted(body["order_seq"] for _, _, body in publish_outcomes)
        issue_numbers = sorted(body["issue_number"] for _, _, body in publish_outcomes)
        check(len(set(sequences)) == 2, "两次刊发获得不同全局顺序号")
        check(issue_numbers == [1, 2], "团内刊次号按串行提交顺序成为 1 和 2")

        status, _, g4_issues = client.get("/api/groups/me/issues", g4_token)
        check(len(g4_issues["issues"]) == 2, "竞争后该团共有两个刊次")

        section("完成")
        print("所有端到端断言通过。")
        print("关键结论：")
        print("  1. 一次林一署名，结合第一团旧标签，可唯一推出 G1-02 是陈二，因此整批拒绝。")
        print("  2. 第二团缺少旧标签事实，同一署名请求仍给 G2-02 保留 3 位可能作者，因此通过。")
        print("  3. 下架、重启、幂等重放、撤回和并发顺序均按 SQLite 已提交事实正确处理。")
        print(f"可重复运行：python3 -I {Path(__file__).name}")
        print(f"本次数据库保留在：{db_path}")
        return 0

    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
