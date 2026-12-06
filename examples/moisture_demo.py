#!/usr/bin/env python3
"""端到端复跑示例：时间不确定的衬垫转用链如何触发受潮隔离、阻止外运，
以及用新证据收窄转用范围、补录干燥完成后如何重新放行。

直接运行：

    ./examples/moisture_demo.sh
    # 或：python3 -I examples/moisture_demo.py

脚本在临时目录创建全新 SQLite 数据库并启动独立服务子进程，结束时停止服务。
时间一律使用 UTC 整数分钟（脚本用 2026-12-06 当天的真实 UTC 分钟值，
打印时换算回可读时刻）。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "catalog_service.py"
LIBRARIAN_TOKEN = "dev-librarian-token"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def utc_minute(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp() // 60
    )


def fmt_minute(value: int) -> str:
    return (
        datetime.fromtimestamp(value * 60, tz=timezone.utc)
        .strftime("%Y-%m-%d %H:%M UTC")
    )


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
    print("\n" + "=" * 90)
    print(title)
    print("=" * 90)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  ✅ {message}")


def show(value: object, limit: int = 2600) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    print(text if len(text) <= limit else text[:limit] + "\n  ...（输出已截断）")


SETUP_PAYLOAD = {
    "title": "2026 青少年工艺联展（撤场受潮隔离演示）",
    "authors": [
        {"author_id": "a-paint", "name": "林一", "tags": []},
        {"author_id": "a-scroll", "name": "陈二", "tags": []},
        {"author_id": "a-fan", "name": "王三", "tags": []},
    ],
    "works": [
        {"work_id": "w-painting", "author_id": "a-paint", "title": "绢本山水轴"},
        {"work_id": "w-scroll", "author_id": "a-scroll", "title": "卷轴人物"},
        {"work_id": "w-fan", "author_id": "a-fan", "title": "团扇花鸟"},
    ],
}

# 2026-12-06 的 UTC 整数分钟时刻。
M_DAMP = utc_minute(2026, 12, 6, 9, 0)        # 09:00 发现绢本山水受潮
M_T1_LO = M_DAMP - 60                          # 08:00
M_T1_HI = M_DAMP + 30                          # 09:30
M_T2_LO = M_DAMP                                # 09:00
M_T2_HI = M_DAMP + 60                          # 10:00
M_NARROW_HI = M_DAMP - 1                       # 08:59
M_DRY = utc_minute(2026, 12, 6, 11, 0)         # 11:00 完成检查与干燥


def main() -> int:
    demo_dir = Path(tempfile.mkdtemp(prefix="moisture-demo-"))
    db_path = demo_dir / "catalog.db"
    port = int(os.environ.get("DEMO_PORT", str(free_port())))
    server = DemoServer(db_path, port)
    client = Client(f"http://127.0.0.1:{port}")

    print("青少年工艺联展：撤场受潮隔离与外运资格联动演示")
    print(f"数据库：{db_path}")
    print(f"服务地址：http://127.0.0.1:{port}")
    print(
        "时间轴（UTC 整数分钟）：受潮发现 "
        f"{M_DAMP}（{fmt_minute(M_DAMP)}）；"
        f"MT-001 范围 [{M_T1_LO},{M_T1_HI}]（{fmt_minute(M_T1_LO)}–{fmt_minute(M_T1_HI)}）；"
        f"MT-002 范围 [{M_T2_LO},{M_T2_HI}]（{fmt_minute(M_T2_LO)}–{fmt_minute(M_T2_HI)}）；"
        f"干燥完成 {M_DRY}（{fmt_minute(M_DRY)}）"
    )

    try:
        server.start()
        status, _, health = client.get("/health")
        check(status == 200 and health.get("ok") is True, "健康检查通过")

        section("1. 沿用已登记联展作品与巡展外运流程：开馆、登记撤场场馆与三件巡展作品")
        status, _, setup = client.post(
            "/api/admin/exhibition/setup", LIBRARIAN_TOKEN, SETUP_PAYLOAD
        )
        check(status == 200 and setup["work_count"] == 3, "登记 3 位作者、3 件作品")
        client.post("/api/admin/exhibition/open", LIBRARIAN_TOKEN, {})

        status, _, venue = client.post(
            "/api/admin/venues",
            LIBRARIAN_TOKEN,
            {"venue_id": "v-return", "name": "撤场交接馆"},
        )
        check(status == 201 and venue["token"], "登记撤场交接馆并取得场馆办理令牌")
        venue_token = venue["token"]

        for work_id, number, intake in (
            ("w-painting", "LOG-M-001", "RK-M01"),
            ("w-scroll", "LOG-M-002", "RK-M02"),
            ("w-fan", "LOG-M-003", "RK-M03"),
        ):
            status, _, reg = client.post(
                "/api/admin/tour-works",
                LIBRARIAN_TOKEN,
                {
                    "work_id": work_id,
                    "logistics_number": number,
                    "start_venue_id": "v-return",
                    "intake_number": intake,
                },
            )
            check(status == 201 and reg["custodian_venue_id"] == "v-return",
                  f"{work_id} 登记巡展，撤场交接馆为保管方")

        section("2. 撤场装车前，馆员已为两件衬垫链上作品签发出运放行凭据（待用）")
        permits = {}
        for work_id in ("w-scroll", "w-fan"):
            status, _, permit = client.post(
                f"/api/admin/tour-works/{work_id}/release-permits",
                LIBRARIAN_TOKEN,
                {},
            )
            check(status == 201 and permit["status"] == "active",
                  f"{work_id} 的外运放行凭据 {permit['permit_id']} 已签发待用")
            permits[work_id] = permit["permit_id"]

        section("3. 录入确定受潮：绢本山水轴在 09:00 被确认受潮（MD-001）")
        damp_payload = {
            "record_id": "MD-001",
            "work_id": "w-painting",
            "minute": M_DAMP,
            "note": "撤场清点时发现画心右下角有水渍，衬垫有潮痕",
        }
        status, _, damp_resp = client.post(
            "/api/admin/moisture/damp-records", LIBRARIAN_TOKEN, damp_payload
        )
        show(damp_resp["quarantine"])
        check(status == 201, "受潮记录录入成功")
        check(
            damp_resp["quarantine"]["quarantined_work_ids"] == ["w-painting"],
            "起因作品 w-painting 立即进入隔离（其本身无放行凭据）",
        )

        section("4. 录入时间不确定的衬垫转用 MT-001：同一块衬垫 08:00–09:30 间"
                "从绢本山水转用到卷轴人物")
        t1_payload = {
            "transfer_id": "MT-001",
            "source_work_id": "w-painting",
            "target_work_id": "w-scroll",
            "range_start": M_T1_LO,
            "range_end": M_T1_HI,
            "note": "搬运工回忆衬垫 PAD-07 先垫山水轴、后垫卷轴；具体分钟不确定",
        }
        status, headers, t1_resp = client.post(
            "/api/admin/moisture/transfers", LIBRARIAN_TOKEN, t1_payload
        )
        check(status == 201, "转用记录 MT-001 录入成功")
        check(
            "w-scroll" in t1_resp["quarantine"]["quarantined_work_ids"],
            "保守判定：区间内存在不早于受潮时刻的安排，w-scroll 须隔离",
        )
        check(
            permits["w-scroll"] in t1_resp["voided_permit_ids"],
            f"w-scroll 进入隔离，待用凭据 {permits['w-scroll']} 立即失效",
        )
        scroll_chain = next(
            w["chain"]
            for w in t1_resp["quarantine"]["works"]
            if w["work_id"] == "w-scroll"
        )
        show(scroll_chain)
        check(
            scroll_chain["origin"]["record_id"] == "MD-001"
            and [s["transfer_id"] for s in scroll_chain["transfers"]] == ["MT-001"],
            "隔离链注明起因 MD-001 与转用记录 MT-001，并给出链上采用时刻",
        )
        adopted_t1 = scroll_chain["transfers"][0]["adopted_minute"]
        check(
            M_DAMP <= adopted_t1 <= M_T1_HI,
            f"链上采用时刻 {adopted_t1}（{fmt_minute(adopted_t1)}）落在区间且不早于受潮",
        )

        section("5. 再录入 MT-002：同一衬垫 09:00–10:00 间从卷轴转用到团扇，"
                "形成两跳不确定链")
        t2_payload = {
            "transfer_id": "MT-002",
            "source_work_id": "w-scroll",
            "target_work_id": "w-fan",
            "range_start": M_T2_LO,
            "range_end": M_T2_HI,
            "note": "PAD-07 随后用于团扇包装；交接分钟只知道在 09:00–10:00 内",
        }
        status, _, t2_resp = client.post(
            "/api/admin/moisture/transfers", LIBRARIAN_TOKEN, t2_payload
        )
        check(status == 201, "转用记录 MT-002 录入成功")
        check(
            "w-fan" in t2_resp["quarantine"]["quarantined_work_ids"],
            "两跳链成立：w-fan 在某种可行安排下结束时仍受潮，须隔离",
        )
        check(
            permits["w-fan"] in t2_resp["voided_permit_ids"],
            f"w-fan 进入隔离，待用凭据 {permits['w-fan']} 立即失效",
        )
        status, _, overview = client.get("/api/admin/moisture/quarantine", LIBRARIAN_TOKEN)
        fan_entry = next(w for w in overview["works"] if w["work_id"] == "w-fan")
        show(fan_entry["chain"])
        fan_chain = fan_entry["chain"]
        check(
            [s["transfer_id"] for s in fan_chain["transfers"]] == ["MT-001", "MT-002"],
            "w-fan 的受潮链包含 MT-001、MT-002 两条转用记录",
        )
        adopted = [s["adopted_minute"] for s in fan_chain["transfers"]]
        check(
            adopted[0] >= M_DAMP and adopted[1] > adopted[0],
            f"链上采用时刻 {adopted} 满足区间与“同分钟转用不级联”的先后约束",
        )
        check(fan_chain["simulator_verified"] is True, "举证链已经逐分钟模拟器复核")
        check(
            overview["quarantined_work_ids"] == ["w-fan", "w-painting", "w-scroll"],
            f"当前隔离清单：{overview['quarantined_work_ids']}",
        )

        section("6. 外运资格立即收紧：隔离作品不能新领或核销凭据；保管归属不变")
        status, _, body = client.post(
            "/api/admin/tour-works/w-scroll/release-permits", LIBRARIAN_TOKEN, {}
        )
        check(
            status == 409 and body["error"]["code"] == "WORK_MOISTURE_QUARANTINED",
            "馆员试图为隔离中的 w-scroll 新领凭据：409 拒绝",
        )
        status, _, body = client.post(
            f"/api/venues/me/release-permits/{permits['w-scroll']}/redeem",
            venue_token,
            {},
        )
        check(
            status == 409 and body["error"]["code"] == "WORK_MOISTURE_QUARANTINED",
            "撤场馆试图核销 w-scroll 已失效的凭据：409 拒绝",
        )
        status, _, custody = client.get("/api/venues/me/custody", venue_token)
        custody_ids = {w["work_id"] for w in custody["works_in_custody"]}
        check(
            {"w-painting", "w-scroll", "w-fan"}.issubset(custody_ids),
            "场馆保管视图仍包含三件作品——隔离不改变保管归属，场馆可继续查办",
        )
        status, _, venue_permits = client.get("/api/venues/me/release-permits", venue_token)
        status_map = {p["permit_id"]: p["status"] for p in venue_permits["release_permits"]}
        check(
            all(status_map[pid] == "voided" for pid in permits.values()),
            "场馆视角可查到两张凭据均已因 MOISTURE_QUARANTINE 失效",
        )

        section("7. 编号幂等：原样重送返回原结果；同编号改内容一律拒绝")
        status, headers, replay = client.post(
            "/api/admin/moisture/transfers", LIBRARIAN_TOKEN, t1_payload
        )
        check(
            status == 201 and headers.get("X-Idempotent-Replay") == "true"
            and replay["order_seq"] == t1_resp["order_seq"],
            "MT-001 原样重送：带重放头并返回首次结果（同一 order_seq）",
        )
        changed_t1 = dict(t1_payload, range_end=M_T1_HI + 1)
        status, _, conflict = client.post(
            "/api/admin/moisture/transfers", LIBRARIAN_TOKEN, changed_t1
        )
        check(
            status == 409
            and conflict["error"]["code"] == "MOISTURE_RECORD_ID_REUSED",
            "MT-001 同编号改范围重送：409 拒绝，原记录与原结果不变",
        )
        status, headers, damp_replay = client.post(
            "/api/admin/moisture/damp-records", LIBRARIAN_TOKEN, damp_payload
        )
        check(
            headers.get("X-Idempotent-Replay") == "true"
            and damp_replay["order_seq"] == damp_resp["order_seq"],
            "MD-001 原样重送同样返回原结果",
        )

        section("8. 关键转折：新证据把 MT-001 的范围收窄到受潮确认之前（MC-001）")
        correction_payload = {
            "correction_id": "MC-001",
            "range_start": M_T1_LO,
            "range_end": M_NARROW_HI,
            "reason": "调取衬垫 PAD-07 的周转照片与装车扫码：08:59 已将该垫从山水轴撤下，"
                      "转用发生在 09:00 确认受潮之前，不可能携带本次受潮",
        }
        status, _, corr_resp = client.post(
            "/api/admin/moisture/transfers/MT-001/corrections",
            LIBRARIAN_TOKEN,
            correction_payload,
        )
        show({
            "transfer_id": corr_resp["transfer"]["transfer_id"],
            "registered_range": corr_resp["transfer"]["registered_range"],
            "effective_range": corr_resp["transfer"]["effective_range"],
            "corrections": corr_resp["transfer"]["corrections"],
            "quarantined": corr_resp["quarantine"]["quarantined_work_ids"],
            "voided_permit_ids": corr_resp["voided_permit_ids"],
        })
        check(status == 201, "订正 MC-001 录入成功，范围收窄为 [08:00, 08:59]")
        check(
            corr_resp["quarantine"]["quarantined_work_ids"] == ["w-painting"],
            "订正后两跳链全部不成立：w-scroll、w-fan 解除隔离，仅起因作品仍隔离",
        )
        status, _, records = client.get("/api/admin/moisture/records", LIBRARIAN_TOKEN)
        mt1 = next(t for t in records["padding_transfers"] if t["transfer_id"] == "MT-001")
        check(
            mt1["registered_range"] == [M_T1_LO, M_T1_HI]
            and mt1["effective_range"] == [M_T1_LO, M_NARROW_HI]
            and len(mt1["corrections"]) == 1,
            "原始范围 [08:00,09:30] 与订正后范围 [08:00,08:59] 均保留可核查",
        )
        status, headers, corr_replay = client.post(
            "/api/admin/moisture/transfers/MT-001/corrections",
            LIBRARIAN_TOKEN,
            correction_payload,
        )
        check(
            headers.get("X-Idempotent-Replay") == "true"
            and corr_replay["order_seq"] == corr_resp["order_seq"],
            "MC-001 原样重送返回原订正结果",
        )
        status, _, corr_conflict = client.post(
            "/api/admin/moisture/transfers/MT-001/corrections",
            LIBRARIAN_TOKEN,
            {**correction_payload, "range_end": M_DAMP + 5},
        )
        check(status == 409, "MC-001 同编号改内容重送：409 拒绝")

        section("9. 补录干燥完成 DR-001：绢本山水 11:00 完成检查与干燥，起因作品解除隔离")
        dry_payload = {
            "record_id": "DR-001",
            "work_id": "w-painting",
            "minute": M_DRY,
            "note": "按馆藏处理规程完成表面清洁、除湿与干燥检查，含水率恢复正常",
        }
        status, _, dry_resp = client.post(
            "/api/admin/moisture/dry-records", LIBRARIAN_TOKEN, dry_payload
        )
        check(status == 201, "干燥完成记录 DR-001 录入成功")
        check(
            dry_resp["quarantine"]["quarantined_work_ids"] == [],
            "按“先解除当时已存在的受潮”规则，w-painting 干燥后不再隔离，全部作品可放行",
        )

        section("10. 解除隔离后按现有规则重新申领并核销外运凭据；旧凭据不复活但可查验")
        new_permits = {}
        for work_id in ("w-painting", "w-scroll", "w-fan"):
            status, _, permit = client.post(
                f"/api/admin/tour-works/{work_id}/release-permits",
                LIBRARIAN_TOKEN,
                {},
            )
            check(status == 201 and permit["status"] == "active",
                  f"{work_id} 重新签发出运凭据 {permit['permit_id']}")
            new_permits[work_id] = permit["permit_id"]
            status, _, redeemed = client.post(
                f"/api/venues/me/release-permits/{permit['permit_id']}/redeem",
                venue_token,
                {},
            )
            check(status == 200 and redeemed["status"] == "redeemed",
                  f"撤场馆核销 {work_id} 的新凭据，作品可以装车外运")

        status, _, listing = client.get("/api/admin/release-permits", LIBRARIAN_TOKEN)
        final_status = {p["permit_id"]: p["status"] for p in listing["release_permits"]}
        check(
            final_status[permits["w-scroll"]] == "voided"
            and final_status[permits["w-fan"]] == "voided",
            "隔离时失效的两张旧凭据保持 voided，不会因解除隔离而复活",
        )
        check(
            all(final_status[pid] == "redeemed" for pid in new_permits.values()),
            "三张新凭据均已核销，已核销事实照常查验",
        )

        section("11. 重启服务：记录、订正历史、隔离结论与凭据状态全部续办")
        server.restart()
        status, _, health = client.get("/health")
        check(status == 200 and health["ok"], "重启后健康检查通过")
        status, _, overview = client.get("/api/admin/moisture/quarantine", LIBRARIAN_TOKEN)
        check(overview["quarantine_count"] == 0, "重启后隔离清单仍为空")
        status, _, records = client.get("/api/admin/moisture/records", LIBRARIAN_TOKEN)
        ids = {r["record_id"] for r in records["confirmed_damp_records"]}
        ids |= {r["record_id"] for r in records["dry_completion_records"]}
        tids = {t["transfer_id"] for t in records["padding_transfers"]}
        check(
            {"MD-001", "DR-001"}.issubset(ids) and {"MT-001", "MT-002"}.issubset(tids),
            "三类受潮记录与转用记录重启后完整保留",
        )
        mt1 = next(t for t in records["padding_transfers"] if t["transfer_id"] == "MT-001")
        check(
            len(mt1["corrections"]) == 1
            and mt1["corrections"][0]["correction_id"] == "MC-001",
            "订正历史（原始范围 + MC-001 收窄）重启后仍可核查",
        )
        status, headers, replay = client.post(
            "/api/admin/moisture/transfers", LIBRARIAN_TOKEN, t1_payload
        )
        check(
            status == 201 and headers.get("X-Idempotent-Replay") == "true",
            "重启后原样重送 MT-001 仍返回原结果",
        )
        status, _, events = client.get("/api/admin/events?limit=500", LIBRARIAN_TOKEN)
        event_types = {e["event_type"] for e in events["events"]}
        check(
            {
                "moisture_damp_recorded",
                "moisture_dry_completed",
                "padding_transfer_recorded",
                "padding_transfer_range_corrected",
                "release_permit_voided",
                "release_permit_issued",
                "release_permit_redeemed",
            }.issubset(event_types),
            "录入、订正、凭据失效/签发/核销的完整先后顺序均可审计",
        )

        section("完成")
        print("所有受潮隔离演示断言通过。关键结论：")
        print("  1. 每条转用记录在其包含首尾的分钟区间内取一种可行时刻安排；")
        print("     只要存在一种安排使作品在事件结束后仍受潮，就按馆方保守判定隔离。")
        print("  2. 逐分钟顺序为 干燥解除旧受潮 → 确定受潮 → 衬垫转用传播；")
        print("     同分钟内经转用新受潮的作品下一分钟才能继续传播。")
        print("  3. 隔离立即阻止新领/核销外运凭据，并作废已签发未核销凭据；")
        print("     隔离不改变保管归属，场馆仍可查办本站凭据。")
        print("  4. 新证据把不确定范围收窄到不可能携带起因受潮的区间后，")
        print("     链不再成立、作品解除隔离，可按现有规则重新申领并核销；")
        print("     旧失效凭据不复活，原始范围与订正历史永久可核查。")
        print("  5. 所有编号原样重送返回原结果、同号改内容拒绝；")
        print("     写事务串行化竞争顺序，SQLite 落盘后重启照常办理。")
        print(f"本次数据库保留在：{db_path}")
        return 0

    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
