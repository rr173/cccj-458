#!/usr/bin/env python3
"""端到端复跑示例：巡展物流、乱序补报、争议裁决与外运放行凭据失效。

直接运行：

    python3 -I examples/logistics_demo.py

脚本在临时目录创建全新 SQLite 数据库并启动独立服务子进程，结束时停止服务。
重点演示：一张已签发、待用的外运放行凭据，如何因为一张迟到的合格交接单据
改变有效保管路径（进而进入争议）而立即失效，且事后裁决恢复原路径也不复活。
"""

from __future__ import annotations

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

    def request(self, method, path, token=None, payload=None, timeout=30):
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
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

    def get(self, path, token=None):
        return self.request("GET", path, token=token)

    def post(self, path, token=None, payload=None):
        return self.request("POST", path, token=token, payload=payload or {})


class DemoServer:
    def __init__(self, db_path: Path, port: int) -> None:
        self.db_path = db_path
        self.port = port
        self.proc = None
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


def compact_json(value: object, limit: int = 2200) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n  ...（输出已截断）"


SETUP_PAYLOAD = {
    "title": "2026 青少年工艺联展（物流演示）",
    "authors": [
        {"author_id": "a1", "name": "甲", "tags": []},
        {"author_id": "a2", "name": "乙", "tags": []},
    ],
    "works": [
        {"work_id": "w-lantern", "author_id": "a1", "title": "折纸灯笼"},
        {"work_id": "w-kite", "author_id": "a2", "title": "竹骨风筝"},
    ],
}


def main() -> int:
    demo_dir = Path(tempfile.mkdtemp(prefix="logistics-demo-"))
    db_path = demo_dir / "catalog.db"
    port = int(os.environ.get("DEMO_PORT", str(free_port())))
    server = DemoServer(db_path, port)
    client = Client(f"http://127.0.0.1:{port}")

    print("青少年工艺联展：巡展物流乱序补报与放行凭据失效演示")
    print(f"数据库：{db_path}")
    print(f"服务地址：http://127.0.0.1:{port}")

    try:
        server.start()
        status, _, health = client.get("/health")
        check(status == 200 and health["ok"], "健康检查通过")

        section("1. 开馆、登记三家场馆的办理身份和巡展作品")
        status, _, setup = client.post(
            "/api/admin/exhibition/setup", LIBRARIAN_TOKEN, SETUP_PAYLOAD
        )
        check(status == 200 and setup["work_count"] == 2, "登记 2 位作者和 2 件作品")
        client.post("/api/admin/exhibition/open", LIBRARIAN_TOKEN, {})

        venue_tokens = {}
        for venue_id, name in (
            ("v-center", "中心馆"),
            ("v-east", "东馆"),
            ("v-west", "西馆"),
        ):
            status, _, body = client.post(
                "/api/admin/venues",
                LIBRARIAN_TOKEN,
                {"venue_id": venue_id, "name": name},
            )
            check(status == 201, f"登记场馆 {name} 并签发办理令牌")
            venue_tokens[venue_id] = body["token"]

        status, _, reg = client.post(
            "/api/admin/tour-works",
            LIBRARIAN_TOKEN,
            {
                "work_id": "w-lantern",
                "logistics_number": "LOG-2026-0001",
                "start_venue_id": "v-center",
                "intake_number": "RK-100",
            },
        )
        print(compact_json(reg))
        check(
            status == 201 and reg["custodian_venue_id"] == "v-center",
            "折纸灯笼登记巡展：起始入库单 RK-100，中心馆为当前保管方",
        )

        section("2. 断网场景：接收方先收录，发出方补报后才形成合格交接")
        # 东馆先在纸上签收，复网后先把“我收到了”录进去，此时还没有发出方记录。
        receiver_first = {
            "work_id": "w-lantern",
            "paper_number": "ZD-201",
            "sender_venue_id": "v-center",
            "destination_venue_id": "v-east",
            "predecessor_ref": "RK-100",
        }
        status, _, body = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            receiver_first,
        )
        print(compact_json(body))
        check(
            status == 201 and body["match_state"] == "receiver_only",
            "东馆先收录接收记录：receiver_only，暂不改变保管",
        )

        status, _, detail = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        check(
            detail["custodian_venue_id"] == "v-center",
            "只有单方记录时保管仍在中心馆",
        )

        # 中心馆复网后补报发出方记录。
        status, _, body = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            receiver_first,
        )
        print(compact_json(body))
        check(
            status == 201 and body["match_state"] == "matched" and body["qualified"],
            "中心馆补报后双方相符：matched 且合格，保管移交东馆",
        )
        status, _, detail = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        check(
            detail["custodian_venue_id"] == "v-east"
            and detail["state"] == "undisputed",
            "有效路径：中心馆(RK-100) → 东馆(ZD-201)",
        )

        section("3. 同馆同编号：原样补报返回原凭据，改内容重报被拒绝")
        status, headers, replay = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            receiver_first,
        )
        check(
            status == 200 and headers.get("X-Idempotent-Replay") == "true",
            "东馆原样补报 ZD-201：返回原收录凭据（幂等）",
        )
        changed = dict(receiver_first)
        changed["predecessor_ref"] = "RK-999"
        status, _, conflict = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            changed,
        )
        print(compact_json(conflict))
        check(
            status == 409 and conflict["error"]["code"] == "HANDOFF_REPORT_REUSED",
            "东馆就同一编号改内容重报：409 拒绝，原凭据不变",
        )

        section("4. 东馆作为当前保管方，拿到一张待用外运放行凭据")
        status, _, permit = client.post(
            "/api/admin/tour-works/w-lantern/release-permits", LIBRARIAN_TOKEN, {}
        )
        print(compact_json(permit))
        permit_id = permit["permit_id"]
        check(
            status == 201 and permit["status"] == "active",
            f"签发放行凭据 {permit_id}，待用中",
        )
        status, _, body = client.post(
            "/api/admin/tour-works/w-lantern/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(
            status == 409 and body["error"]["code"] == "PERMIT_ALREADY_ACTIVE",
            "同一作品同一时刻只能有一张待用凭据",
        )

        section("5. 关键场景：一张迟到的合格单据让路径分叉，待用凭据立即失效")
        # 东馆其实还向西馆发出过一张纸单 ZD-258，断网期间一直没录入；
        # 双方复网后集中补报。它与后续 ZD-307 都挂在 ZD-201 之后。
        late_west = {
            "work_id": "w-lantern",
            "paper_number": "ZD-258",
            "sender_venue_id": "v-east",
            "destination_venue_id": "v-west",
            "predecessor_ref": "ZD-201",
        }
        status, _, west_recv = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-west"],
            late_west,
        )
        check(status == 201 and west_recv["match_state"] == "receiver_only",
              "西馆先补录 ZD-258 接收记录")
        status, _, west_send = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            late_west,
        )
        print(compact_json(west_send))
        check(
            status == 201 and west_send["match_state"] == "matched",
            "东馆补报 ZD-258 发出记录后，该单合格，保管路径指向西馆",
        )
        check(
            permit_id in west_send["voided_permit_ids"],
            "响应明确告知：原待用放行凭据已因路径变化失效",
        )

        # 东馆向南（此处仍记为东馆→中心馆回流）另有一张同样挂 ZD-201 的合格单，
        # 于是 ZD-201 这一步出现两张合格后继，正式列为争议。
        back_center = {
            "work_id": "w-lantern",
            "paper_number": "ZD-307",
            "sender_venue_id": "v-east",
            "destination_venue_id": "v-center",
            "predecessor_ref": "ZD-201",
        }
        client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            back_center,
        )
        status, _, center_send = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            back_center,
        )
        check(status == 201, compact_json(center_send))

        status, _, detail = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        print(compact_json({
            "state": detail["state"],
            "custodian_venue_id": detail["custodian_venue_id"],
            "last_undisputed_custodian_venue_id":
                detail["last_undisputed_custodian_venue_id"],
            "disputes": detail["disputes"],
        }))
        check(detail["state"] == "disputed", "作品进入争议状态")
        check(
            detail["last_undisputed_custodian_venue_id"] == "v-east",
            "显示最后一处无争议保管场馆：东馆",
        )
        dispute = detail["disputes"][0]
        check(
            sorted(dispute["eligible_paper_numbers"]) == ["ZD-258", "ZD-307"],
            "争议节点 ZD-201 下有两张同样合格的后继纸单",
        )
        # 争议分支上的后续单据继续保留。
        papers = {h["paper_number"]: h for h in detail["handoffs"]}
        check(
            all(papers[p]["qualified"] for p in ("ZD-258", "ZD-307")),
            "两个争议分支的单据都保留且可核查",
        )

        stored_permit = next(
            p for p in detail["release_permits"] if p["permit_id"] == permit_id
        )
        print(compact_json(stored_permit))
        check(
            stored_permit["status"] == "voided" and stored_permit["voided_at"],
            f"原凭据 {permit_id} 已失效，记录失效时间和原因",
        )
        status, _, body = client.post(
            f"/api/venues/me/release-permits/{permit_id}/redeem",
            venue_tokens["v-east"],
            {},
        )
        check(status == 409, "失效凭据不能核销")
        status, _, body = client.post(
            "/api/admin/tour-works/w-lantern/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(status == 409, "争议期间不能签发新的放行凭据")

        section("6. 馆员裁决：选择西馆去向，另一分支保留供核查")
        status, _, adj = client.post(
            "/api/admin/tour-works/w-lantern/adjudications/handoff:ZD-201",
            LIBRARIAN_TOKEN,
            {
                "chosen_paper_number": "ZD-258",
                "reason": "核对运输公司签收影像，作品实际送往西馆入库",
            },
        )
        print(compact_json(adj))
        check(
            status == 201 and adj["custodian_venue_id_after"] == "v-west",
            "裁决后只承认 ZD-258，保管方确定为西馆",
        )
        status, _, detail = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        papers = {h["paper_number"]: h for h in detail["handoffs"]}
        check(papers["ZD-258"]["on_active_path"], "选中分支在有效路径上")
        check(
            papers["ZD-307"]["on_deselected_branch"],
            "未选中的 ZD-307 标记为 deselected，但原始单据仍保留",
        )
        stored_permit = next(
            p for p in detail["release_permits"] if p["permit_id"] == permit_id
        )
        check(
            stored_permit["status"] == "voided",
            "即使裁决后的路径与失效时一致，旧凭据也不会恢复",
        )
        status, _, body = client.post(
            "/api/admin/tour-works/w-lantern/adjudications/handoff:ZD-201",
            LIBRARIAN_TOKEN,
            {"chosen_paper_number": "ZD-307", "reason": "试图改判"},
        )
        check(status == 409, "同一前序节点的裁决不可更改，审计轨迹保留")

        section("7. 裁决后沿选中去向继续判断：西馆再移交中心馆")
        next_handoff = {
            "work_id": "w-lantern",
            "paper_number": "ZD-410",
            "sender_venue_id": "v-west",
            "destination_venue_id": "v-center",
            "predecessor_ref": "ZD-258",
        }
        client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            next_handoff,
        )
        status, _, body = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-west"],
            next_handoff,
        )
        check(status == 201 and body["qualified"], "ZD-410 沿裁决后的有效链合格")
        status, _, detail = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        check(
            detail["state"] == "undisputed"
            and detail["custodian_venue_id"] == "v-center",
            "当前无争议保管方回到中心馆",
        )

        section("8. 新凭据的正常生命周期：签发一次、只准保管场馆核销一次")
        status, _, permit2 = client.post(
            "/api/admin/tour-works/w-lantern/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(status == 201 and permit2["status"] == "active", "签发新的待用凭据")
        status, _, body = client.post(
            f"/api/venues/me/release-permits/{permit2['permit_id']}/redeem",
            venue_tokens["v-west"],
            {},
        )
        check(status == 403, "非保管场馆（西馆）不能核销中心馆的凭据")
        status, _, redeemed = client.post(
            f"/api/venues/me/release-permits/{permit2['permit_id']}/redeem",
            venue_tokens["v-center"],
            {},
        )
        print(compact_json(redeemed))
        check(status == 200 and redeemed["status"] == "redeemed", "中心馆核销成功")
        status, _, body = client.post(
            f"/api/venues/me/release-permits/{permit2['permit_id']}/redeem",
            venue_tokens["v-center"],
            {},
        )
        check(status == 409, "同一张凭据只能核销一次")
        status, _, listing = client.get(
            "/api/admin/release-permits?work_id=w-lantern", LIBRARIAN_TOKEN
        )
        summary = {p["permit_id"]: p["status"] for p in listing["release_permits"]}
        print(compact_json(summary))
        check(
            summary[permit_id] == "voided"
            and summary[permit2["permit_id"]] == "redeemed",
            "已失效与已核销事实都继续可查",
        )

        section("9. 场馆视角：只看本站参与的单据、本站无争议保管和本馆凭据")
        status, _, east_view = client.get(
            "/api/venues/me/handoffs", venue_tokens["v-east"]
        )
        east_papers = {item["paper_number"] for item in east_view["handoffs"]}
        check(
            east_papers == {"ZD-201", "ZD-258", "ZD-307"},
            f"东馆只看本站参与的单据：{sorted(east_papers)}",
        )
        status, _, west_custody = client.get(
            "/api/venues/me/custody", venue_tokens["v-west"]
        )
        check(
            west_custody["works_in_custody"] == [],
            "西馆当前无无争议保管作品（作品已回中心馆）",
        )
        status, _, center_custody = client.get(
            "/api/venues/me/custody", venue_tokens["v-center"]
        )
        check(
            any(w["work_id"] == "w-lantern" for w in center_custody["works_in_custody"]),
            "中心馆视角包含其无争议保管的折纸灯笼",
        )
        status, _, west_permits = client.get(
            "/api/venues/me/release-permits", venue_tokens["v-west"]
        )
        check(
            west_permits["release_permits"] == [],
            "西馆看不到中心馆的放行凭据",
        )

        section("10. 补报、裁决、签发与核销竞争：每个结果对应一个完整先后顺序")
        # SQLite 写事务把所有写操作串行化，因此竞争结果只能对应两种完整顺序。
        # 先用第二件作品把两种顺序分别确定性地演示出来，再跑一次自然并发竞争。
        client.post(
            "/api/admin/tour-works",
            LIBRARIAN_TOKEN,
            {
                "work_id": "w-kite",
                "logistics_number": "LOG-2026-0002",
                "start_venue_id": "v-center",
                "intake_number": "RK-200",
            },
        )
        kite_handoff = {
            "work_id": "w-kite",
            "paper_number": "ZD-501",
            "sender_venue_id": "v-center",
            "destination_venue_id": "v-east",
            "predecessor_ref": "RK-200",
        }

        # ---- 顺序 A：先核销，后交接。凭据核销成功，交接随后正常改变保管。 ----
        status, _, kite_permit = client.post(
            "/api/admin/tour-works/w-kite/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(status == 201, "竹骨风筝在中心馆拿到待用凭据（顺序 A）")
        kite_permit_a = kite_permit["permit_id"]
        status, _, redeemed_a = client.post(
            f"/api/venues/me/release-permits/{kite_permit_a}/redeem",
            venue_tokens["v-center"],
            {},
        )
        check(
            status == 200 and redeemed_a["status"] == "redeemed",
            "顺序 A：核销先提交，凭据成为已核销事实",
        )
        client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            kite_handoff,
        )
        status, _, body = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-east"],
            kite_handoff,
        )
        check(status == 201 and body["qualified"], "顺序 A：交接随后合格，保管移交东馆")
        status, _, again = client.post(
            f"/api/venues/me/release-permits/{kite_permit_a}/redeem",
            venue_tokens["v-center"],
            {},
        )
        check(
            status == 409,
            "顺序 A：已核销凭据不会被后续交接改变，重复核销仍被拒绝",
        )

        # ---- 顺序 B：先交接，后核销。路径先变化，待用凭据立即失效，核销被拒。 ----
        # w-lantern 第 8 节的凭据已核销，先签发一张新的待用凭据。
        status, _, lantern_permit = client.post(
            "/api/admin/tour-works/w-lantern/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(status == 201, "折纸灯笼在中心馆再拿到一张待用凭据（顺序 B）")
        lantern_permit_id = lantern_permit["permit_id"]
        b_handoff = {
            "work_id": "w-lantern",
            "paper_number": "ZD-601",
            "sender_venue_id": "v-center",
            "destination_venue_id": "v-west",
            "predecessor_ref": "ZD-410",
        }
        client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            b_handoff,
        )
        status, _, body = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-west"],
            b_handoff,
        )
        check(
            status == 201 and lantern_permit_id in body["voided_permit_ids"],
            "顺序 B：交接先提交，待用凭据随路径变化立即失效",
        )
        status, _, body = client.post(
            f"/api/venues/me/release-permits/{lantern_permit_id}/redeem",
            venue_tokens["v-center"],
            {},
        )
        check(
            status == 409,
            "顺序 B：核销到达时凭据已失效，拒绝核销；即使路径回来也不复活",
        )

        # ---- 自然并发：四张单据同时到达，结果仍只对应上面两种顺序之一。 ----
        # w-kite 已登记，当前由东馆无争议保管，用新纸单发起一次交接竞争。
        race_handoff = {
            "work_id": "w-kite",
            "paper_number": "ZD-701",
            "sender_venue_id": "v-east",
            "destination_venue_id": "v-west",
            "predecessor_ref": "ZD-501",
        }
        # w-kite 当前由东馆无争议保管。
        status, _, race_permit = client.post(
            "/api/admin/tour-works/w-kite/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(status == 201, "竹骨风筝在东馆拿到待用凭据（自然竞争）")
        race_permit_id = race_permit["permit_id"]
        barrier = threading.Barrier(4)
        outcomes = []
        lock = threading.Lock()

        def record(venue_id, payload):
            barrier.wait(timeout=10)
            result = client.post(
                "/api/venues/me/handoff-reports",
                venue_tokens[venue_id],
                payload,
            )
            with lock:
                outcomes.append(("report", result))

        def redeem():
            barrier.wait(timeout=10)
            result = client.post(
                f"/api/venues/me/release-permits/{race_permit_id}/redeem",
                venue_tokens["v-east"],
                {},
            )
            with lock:
                outcomes.append(("redeem", result))

        threads = [
            threading.Thread(target=record, args=("v-east", race_handoff)),
            threading.Thread(target=record, args=("v-west", race_handoff)),
            threading.Thread(target=redeem),
            threading.Thread(target=redeem),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=35)

        redeem_statuses = sorted(
            status for kind, (status, _, _) in outcomes if kind == "redeem"
        )
        print("自然竞争的核销状态组合：", redeem_statuses)
        status, _, race_detail = client.get(
            "/api/admin/tour-works/w-kite", LIBRARIAN_TOKEN
        )
        race_state = next(
            p["status"]
            for p in race_detail["release_permits"]
            if p["permit_id"] == race_permit_id
        )
        if race_state == "redeemed":
            check(
                redeem_statuses == [200, 409],
                "自然竞争命中顺序 A：一次核销成功、一次重复核销",
            )
        else:
            check(
                race_state == "voided" and redeem_statuses == [409, 409],
                "自然竞争命中顺序 B：交接先作废凭据，两次核销均被拒",
            )
        print(
            f"自然竞争观察到顺序 {'A（核销先）' if race_state == 'redeemed' else 'B（交接先）'}，"
            "与确定性演示的两种完整顺序之一完全一致。"
        )

        section("11. 重启服务：上报凭据、裁决、保管路径和凭据状态全部延续")
        status, _, before_restart = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        fingerprint_before = before_restart["path_fingerprint"]
        custodian_before = before_restart["custodian_venue_id"]
        server.restart()
        status, _, health = client.get("/health")
        check(status == 200 and health["ok"], "重启后健康检查通过")
        status, _, after = client.get(
            "/api/admin/tour-works/w-lantern", LIBRARIAN_TOKEN
        )
        check(
            after["path_fingerprint"] == fingerprint_before,
            "重启后有效保管路径与路径指纹不变",
        )
        check(
            after["custodian_venue_id"] == custodian_before,
            f"重启后保管方仍为 {custodian_before}",
        )
        status, headers, replay = client.post(
            "/api/venues/me/handoff-reports",
            venue_tokens["v-center"],
            next_handoff,
        )
        check(
            status == 200 and headers.get("X-Idempotent-Replay") == "true",
            "重启后原样补报仍返回原收录凭据",
        )
        status, _, events = client.get(
            "/api/admin/events?limit=500", LIBRARIAN_TOKEN
        )
        event_types = {event["event_type"] for event in events["events"]}
        check(
            {
                "venue_registered",
                "tour_work_registered",
                "handoff_report_recorded",
                "handoff_adjudicated",
                "release_permit_issued",
                "release_permit_voided",
                "release_permit_redeemed",
            }.issubset(event_types),
            "重启后完整事件顺序仍可审计",
        )

        section("完成")
        print("所有物流演示断言通过。关键结论：")
        print("  1. 接收方先收录、发出方后补报的单据在双方相符后才改变保管归属。")
        print("  2. 同馆同编号原样补报返回原凭据，改内容重报被拒绝；所有原始上报保留。")
        print(
            "  3. 一张待用放行凭据会在迟到合格单据改变有效路径（或进入争议）时立即失效，"
        )
        print("     即使后来裁决恢复原路径，旧凭据也不恢复；已核销事实永久可查。")
        print("  4. 争议节点可裁决唯一去向，未选中分支及其后续单据保留供核查。")
        print("  5. 所有写操作经 SQLite 写事务串行化，重启后状态与顺序不变。")
        print(f"本次数据库保留在：{db_path}")
        return 0

    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
