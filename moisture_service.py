#!/usr/bin/env python3
"""受潮隔离域：不确定转用时刻下的保守判定与受潮链举证。

仅依赖 Python 标准库与 SQLite，复用 catalog_service 的令牌体系、事件顺序、
写事务与错误类型。

领域规则（馆方保守判定）
------------------------
时间一律为 UTC 整数分钟。每一分钟按固定顺序处理：

1. 完成检查与干燥的作品解除「当时已存在」的受潮（干燥记录时刻精确）；
2. 处理确定受潮记录（时刻精确），作品在该分钟转为受潮；
3. 处理该分钟内发生的衬垫转用：若源作品在干燥/确认之后的转用快照中受潮，
   则目标作品在本分钟末受潮。同一分钟内经衬垫新受潮的作品，最早下一分钟
   才能再向外传播（同分钟转用不级联）。

每条衬垫转用记录只对应一次转用，其真实发生分钟落在登记（或订正后）的
首尾均包含的整数分钟区间内；单分钟区间即精确时刻。不同记录可同在一分钟。

保守判定：对每件巡展作品，只要存在**至少一种**与全部现有记录相符的转用
时刻安排，使它在所有事件结束后仍受潮，就必须隔离；隔离时给出一条在某一
可行安排下成立的受潮链（起因确定受潮记录、链上转用记录及各自采用时刻）。
不同作品的链可以来自不同安排。

算法：把一条候选受潮链写成「起因受潮记录 + 有序转用记录」，用区间集合
增量传播每个链上事件可能采用的分钟；区间像元由干燥时刻切分，精确刻画
「干燥会清掉此前到达的受潮、但同一分钟内干燥先于转用」的顺序。随后用
逆推选出一组具体时刻，并用与服务端同一份逐分钟语义的模拟器复核整条链。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Any

from catalog_service import (
    ApiError,
    NotFoundError,
    ValidationError,
    add_event,
    canonical_json,
    check_id,
    now_iso,
    write_transaction,
)

RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_:.\-一-鿿]{1,128}$")

QUARANTINE_VOID_REASON = "MOISTURE_QUARANTINE"

REPLAY_HEADERS = {"X-Idempotent-Replay": "true"}


# ---------------------------------------------------------------------------
# 输入规范化
# ---------------------------------------------------------------------------


def check_record_id(value: object, field: str = "record_id") -> str:
    text = str(value or "").strip()
    if not RECORD_ID_RE.match(text):
        raise ValidationError(f"{field} 非法或缺失（1-128 位字母、数字或 _:.- 与中文）")
    return text


def check_minute(value: object, field: str) -> int:
    # 时间必须是 UTC 整数分钟：拒绝布尔、浮点和字符串。
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} 必须是 UTC 整数分钟（整数）")
    return value


def check_range(value_start: object, value_end: object) -> tuple[int, int]:
    start = check_minute(value_start, "range_start")
    end = check_minute(value_end, "range_end")
    if start > end:
        raise ValidationError("转用时间范围要求 range_start <= range_end（首尾均包含）")
    return start, end


def normalize_damp_body(body: dict) -> dict:
    record_id = check_record_id(body.get("record_id"))
    work_id = check_id(body.get("work_id"), "work_id")
    minute = check_minute(body.get("minute"), "minute")
    note = str(body.get("note") or "").strip()[:500]
    return {
        "record_id": record_id,
        "work_id": work_id,
        "minute": minute,
        "note": note,
    }


def normalize_dry_body(body: dict) -> dict:
    record_id = check_record_id(body.get("record_id"))
    work_id = check_id(body.get("work_id"), "work_id")
    minute = check_minute(body.get("minute"), "minute")
    note = str(body.get("note") or "").strip()[:500]
    return {
        "record_id": record_id,
        "work_id": work_id,
        "minute": minute,
        "note": note,
    }


def normalize_transfer_body(body: dict) -> dict:
    transfer_id = check_record_id(body.get("transfer_id") or body.get("record_id"), "transfer_id")
    source = check_id(
        body.get("source_work_id") or body.get("source"), "source_work_id"
    )
    target = check_id(
        body.get("target_work_id") or body.get("target"), "target_work_id"
    )
    if source == target:
        raise ValidationError("衬垫转用的源作品与目标作品不能相同")
    start, end = check_range(body.get("range_start"), body.get("range_end"))
    note = str(body.get("note") or "").strip()[:500]
    return {
        "transfer_id": transfer_id,
        "source_work_id": source,
        "target_work_id": target,
        "range_start": start,
        "range_end": end,
        "note": note,
    }


def normalize_correction_body(body: dict, transfer_id: str) -> dict:
    correction_id = check_record_id(
        body.get("correction_id") or body.get("record_id"), "correction_id"
    )
    start, end = check_range(body.get("range_start"), body.get("range_end"))
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise ValidationError("订正转用范围必须记录 reason（新证据说明）")
    reason = reason[:500]
    return {
        "correction_id": correction_id,
        "transfer_id": transfer_id,
        "range_start": start,
        "range_end": end,
        "reason": reason,
    }


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def require_tour_work(conn, work_id: str) -> None:
    row = conn.execute(
        "SELECT work_id FROM tour_works WHERE work_id = ?", (work_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"作品未登记巡展物流，受潮记录只能引用已登记巡展作品: {work_id}")


# ---------------------------------------------------------------------------
# 记录装载
# ---------------------------------------------------------------------------


def load_moisture_data(conn) -> dict[str, Any]:
    damp_rows = conn.execute(
        """
        SELECT record_id, work_id, minute, note, order_seq
        FROM moisture_damp_records
        ORDER BY order_seq, record_id
        """
    ).fetchall()
    dry_rows = conn.execute(
        """
        SELECT record_id, work_id, minute, note, order_seq
        FROM moisture_dry_records
        ORDER BY order_seq, record_id
        """
    ).fetchall()
    transfer_rows = conn.execute(
        """
        SELECT * FROM padding_transfers
        ORDER BY order_seq, transfer_id
        """
    ).fetchall()

    damp = [dict(r) for r in damp_rows]
    dry = [dict(r) for r in dry_rows]

    transfers: list[dict] = []
    for row in transfer_rows:
        corrections = [
            dict(c)
            for c in conn.execute(
                """
                SELECT correction_id, transfer_id, new_start, new_end,
                       previous_start, previous_end, reason, order_seq, created_at
                FROM padding_transfer_corrections
                WHERE transfer_id = ?
                ORDER BY order_seq, correction_id
                """,
                (row["transfer_id"],),
            ).fetchall()
        ]
        transfers.append(
            {
                "transfer_id": row["transfer_id"],
                "source": row["source_work_id"],
                "target": row["target_work_id"],
                "lo": int(row["current_start"]),
                "hi": int(row["current_end"]),
                "original_lo": int(row["original_start"]),
                "original_hi": int(row["original_end"]),
                "note": row["note"],
                "created_at": row["created_at"],
                "order_seq": row["order_seq"],
                "corrections": corrections,
            }
        )

    dry_minutes: dict[str, list[int]] = defaultdict(set)
    for record in dry:
        dry_minutes[record["work_id"]].add(int(record["minute"]))
    dry_minutes_sorted = {
        work_id: sorted(minutes) for work_id, minutes in dry_minutes.items()
    }

    tour_work_ids = [
        r["work_id"]
        for r in conn.execute(
            "SELECT work_id FROM tour_works ORDER BY registered_at, work_id"
        ).fetchall()
    ]
    return {
        "damp": damp,
        "dry": dry,
        "transfers": transfers,
        "dry_minutes": dry_minutes_sorted,
        "tour_work_ids": tour_work_ids,
    }


# ---------------------------------------------------------------------------
# 区间运算：链上时刻的可行集
# ---------------------------------------------------------------------------

Interval = list[int]  # [l, r]，整数分钟闭区间


def merge_intervals(intervals: list[Interval]) -> list[Interval]:
    cleaned = [(int(l), int(r)) for l, r in intervals if l <= r]
    if not cleaned:
        return []
    cleaned.sort(key=lambda iv: (iv[0], iv[1]))
    merged: list[Interval] = []
    for l, r in cleaned:
        if not merged or l > merged[-1][1] + 1:
            merged.append([l, r])
        elif r > merged[-1][1]:
            merged[-1][1] = r
    return merged


def image_intervals(
    source_intervals: list[Interval],
    ready_offset: int,
    lo: int,
    hi: int,
    source_dry_minutes: list[int],
) -> list[Interval]:
    """给定源作品当前受潮剧集的可能起始分钟集合 S，求本次转用可采用的分钟集。

    对转用时刻 t：需要 t ∈ [lo, hi]；若源剧集由确定受潮记录建立（同分钟
    可传播），ready_offset=0（t >= a）；若由上一条转用建立（同分钟不得
    级联），ready_offset=1（t >= a+1）。此外，源作品在 (a, t] 内的干燥
    记录会先于转用清除受潮，等价于 a >= max{dry minute d <= t}。

    按 t 域内的干燥分钟切点分段，每段内“不晚于 t 的最后一次干燥”为常数，
    像元是一个闭区间。
    """
    if not source_intervals or lo > hi:
        return []

    breakpoints = {int(lo), int(hi) + 1}
    for dry_minute in source_dry_minutes:
        if lo <= dry_minute <= hi:
            breakpoints.add(int(dry_minute))
    points = sorted(breakpoints)

    result: list[Interval] = []
    for index, segment_start in enumerate(points[:-1]):
        segment_end = points[index + 1] - 1
        if segment_start > segment_end:
            continue
        # 该段内 F(t) = 不晚于 segment_start 的最后一个干燥分钟（常数）。
        floor_dry: int | None = None
        for dry_minute in source_dry_minutes:
            if dry_minute <= segment_start:
                floor_dry = dry_minute
            else:
                break
        # S 中满足 a >= floor_dry 的最小 a。
        a_min: int | None = None
        for left, right in source_intervals:  # 已按左端点排序合并
            candidate = left if floor_dry is None else max(left, floor_dry)
            if candidate <= right:
                a_min = candidate
                break
        if a_min is None:
            continue
        lower = max(segment_start, a_min + ready_offset, lo)
        upper = min(segment_end, hi)
        if lower <= upper:
            result.append([lower, upper])
    return merge_intervals(result)


def final_survival_intervals(
    episode_intervals: list[Interval], work_id: str, dry_minutes: dict[str, list[int]]
) -> list[Interval]:
    """链末剧集在所有事件结束后仍受潮的时刻子集。

    末集起始分钟 t（末条转用时刻或起因确认分钟）之后若还有干燥记录则被
    清除；因此要求 t >= 该作品最后一次干燥分钟（同一分钟的干燥先于确认/
    转用，不清除该分钟后建立的受潮）。
    """
    last_dry = dry_minutes.get(work_id)
    if not last_dry:
        return merge_intervals([list(iv) for iv in episode_intervals])
    threshold = last_dry[-1]
    clipped: list[Interval] = []
    for left, right in episode_intervals:
        if right >= threshold:
            clipped.append([max(left, threshold), right])
    return merge_intervals(clipped)


def pick_value(intervals: list[Interval], low: int | None, high: int | None) -> int | None:
    """在合并区间集合中取第一个落在 [low, high]（None 表示无界）内的整数。"""
    for left, right in intervals:
        candidate_left = left if low is None else max(left, low)
        candidate_right = right if high is None else min(right, high)
        if candidate_left <= candidate_right:
            return candidate_left
    return None


# ---------------------------------------------------------------------------
# 逐分钟模拟器：与判定算法同一份语义，用于复核见证链与暴力对照
# ---------------------------------------------------------------------------


def simulate_assignment(
    data: dict[str, Any], assignment: dict[str, int]
) -> tuple[dict[str, bool], dict[str, dict | None]]:
    """按固定转用时刻安排跑完整逐分钟规则，返回最终受潮状态与溯源链。

    assignment 必须为每条当前有效转用记录给出一个区间内分钟。
    """
    dry_by_minute: dict[int, list[dict]] = defaultdict(list)
    damp_by_minute: dict[int, list[dict]] = defaultdict(list)
    for record in data["dry"]:
        dry_by_minute[int(record["minute"])].append(record)
    for record in data["damp"]:
        damp_by_minute[int(record["minute"])].append(record)

    transfers_by_minute: dict[int, list[dict]] = defaultdict(list)
    for transfer in data["transfers"]:
        minute = assignment[transfer["transfer_id"]]
        if not (transfer["lo"] <= minute <= transfer["hi"]):
            raise ValueError(f"转用 {transfer['transfer_id']} 采用时刻越界")
        transfers_by_minute[minute].append(transfer)

    minutes = sorted(
        {int(r["minute"]) for r in data["dry"]}
        | {int(r["minute"]) for r in data["damp"]}
        | set(assignment.values())
    )

    damp_state: dict[str, bool] = {}
    provenance: dict[str, dict | None] = {}

    def chain_from_seed(record: dict) -> dict:
        return {
            "origin_record_id": record["record_id"],
            "origin_work_id": record["work_id"],
            "origin_minute": int(record["minute"]),
            "hops": [],
        }

    for minute in minutes:
        # 1) 干燥：解除当时已存在的受潮。
        for record in dry_by_minute.get(minute, []):
            damp_state[record["work_id"]] = False
            provenance[record["work_id"]] = None
        # 2) 确定受潮。
        for record in damp_by_minute.get(minute, []):
            damp_state[record["work_id"]] = True
            provenance[record["work_id"]] = chain_from_seed(record)
        # 3) 转用：源状态取干燥/确认之后、转用之前的快照；
        #    同分钟内经转用新受潮的作品不参与本分钟后续转用。
        snapshot_state = dict(damp_state)
        snapshot_prov = dict(provenance)
        for transfer in sorted(
            transfers_by_minute.get(minute, []), key=lambda e: e["transfer_id"]
        ):
            source = transfer["source"]
            target = transfer["target"]
            if snapshot_state.get(source, False):
                damp_state[target] = True
                source_chain = snapshot_prov.get(source)
                if source_chain is not None:
                    new_chain = {
                        **source_chain,
                        "hops": source_chain["hops"]
                        + [
                            {
                                "transfer_id": transfer["transfer_id"],
                                "source_work_id": source,
                                "target_work_id": target,
                                "adopted_minute": minute,
                            }
                        ],
                    }
                    provenance[target] = new_chain
                else:
                    provenance[target] = {
                        "origin_record_id": None,
                        "origin_work_id": source,
                        "origin_minute": None,
                        "hops": [
                            {
                                "transfer_id": transfer["transfer_id"],
                                "source_work_id": source,
                                "target_work_id": target,
                                "adopted_minute": minute,
                            }
                        ],
                    }
    return damp_state, provenance


# ---------------------------------------------------------------------------
# 受潮链搜索（区间增量 + 逆推时刻 + 模拟复核）
# ---------------------------------------------------------------------------


def _reconstruct_times(
    seed: dict,
    hops: list[dict],
    history: list[list[Interval]],
    final_set: list[Interval],
    dry_minutes: dict[str, list[int]],
) -> list[int] | None:
    """沿链逆推一组具体采用分钟；失败返回 None。无转用的起因链返回空列表。"""
    k = len(hops)
    if k == 0:
        return [] if final_set else None
    times: list[int | None] = [None] * k
    last_t = pick_value(final_set, None, None)
    if last_t is None:
        return None
    times[k - 1] = last_t

    for i in range(k, 0, -1):
        edge = hops[i - 1]
        t_i = times[i - 1]
        assert t_i is not None
        if i == 1:
            # 首跳的前驱是起因确定受潮记录，时刻固定为 seed.minute，c=0。
            a = int(seed["minute"])
            if t_i < a:
                return None
            blocking = [d for d in dry_minutes.get(seed["work_id"], []) if a < d <= t_i]
            if blocking:
                return None
            if not (edge["lo"] <= t_i <= edge["hi"]):
                return None
            times[0] = t_i
            continue

        # 第 i 跳的前驱是第 i-1 条转用建立的剧集，到达分钟 a = times[i-2]，
        # 同分钟不得级联 => a <= t_i - 1。
        source_work = edge["source"]
        floor_dry: int | None = None
        for dry_minute in dry_minutes.get(source_work, []):
            if dry_minute <= t_i:
                floor_dry = dry_minute
            else:
                break
        low = floor_dry
        high = t_i - 1
        a = pick_value(history[i - 1], low, high)
        if a is None:
            return None
        if not (edge["lo"] <= t_i <= edge["hi"]):
            return None
        times[i - 2] = a

    return [int(t) for t in times]


def _chain_payload(
    target_work: str,
    seed: dict,
    hops: list[dict],
    times: list[int],
    verified: bool,
) -> dict:
    transfer_steps = []
    assignment: dict[str, int] = {}
    for index, edge in enumerate(hops):
        adopted = times[index]
        assignment[edge["transfer_id"]] = adopted
        latest_correction = edge["corrections"][-1] if edge["corrections"] else None
        transfer_steps.append(
            {
                "transfer_id": edge["transfer_id"],
                "source_work_id": edge["source"],
                "target_work_id": edge["target"],
                "registered_range": [edge["original_lo"], edge["original_hi"]],
                "effective_range": [edge["lo"], edge["hi"]],
                "adopted_minute": adopted,
                "correction_id": latest_correction["correction_id"]
                if latest_correction
                else None,
                "correction_reason": latest_correction["reason"]
                if latest_correction
                else None,
            }
        )
    return {
        "work_id": target_work,
        "quarantined": True,
        "decision": "CONSERVATIVE_EXISTS_FEASIBLE_CHAIN",
        "meaning": "存在一种与全部现有记录相符的转用时刻安排，使该作品在所有事件结束后仍受潮",
        "origin": {
            "record_id": seed["record_id"],
            "record_kind": "confirmed_damp",
            "work_id": seed["work_id"],
            "minute": int(seed["minute"]),
            "note": seed.get("note", ""),
        },
        "transfers": transfer_steps,
        "adopted_assignment": assignment,
        "simulator_verified": verified,
    }


def find_witnesses(data: dict[str, Any]) -> dict[str, dict]:
    """枚举所有简单转用记录链，返回每件作品的第一条可成立受潮链。

    链中不重复使用同一条转用记录（一条记录只对应一次转用、一个时刻），
    因此搜索必然终止；区间 DP 在每条前缀上精确剪枝。
    """
    out_edges: dict[str, list[dict]] = defaultdict(list)
    for edge in data["transfers"]:
        out_edges[edge["source"]].append(edge)
    for edges in out_edges.values():
        edges.sort(key=lambda e: e["transfer_id"])

    witnesses: dict[str, dict] = {}
    seeds = sorted(data["damp"], key=lambda d: (int(d["minute"]), d["record_id"]))

    for seed in seeds:
        seed_minute = int(seed["minute"])
        initial_s: list[Interval] = [[seed_minute, seed_minute]]
        stack: list[dict] = [
            {
                "cur": seed["work_id"],
                "seed": seed,
                "hops": [],
                "history": [initial_s],
                "S": initial_s,
                "used": frozenset(),
            }
        ]
        while stack:
            state = stack.pop()
            cur = state["cur"]
            final_set = final_survival_intervals(
                state["S"], cur, data["dry_minutes"]
            )
            if final_set and cur not in witnesses:
                times = _reconstruct_times(
                    state["seed"],
                    state["hops"],
                    state["history"],
                    final_set,
                    data["dry_minutes"],
                )
                if times is not None:
                    assignment = {
                        edge["transfer_id"]: times[i]
                        for i, edge in enumerate(state["hops"])
                    }
                    # 其余转用任意取当前范围起点；它们只会增加受潮，不会破坏链。
                    full_assignment = {
                        edge["transfer_id"]: edge["lo"]
                        for edge in data["transfers"]
                    }
                    full_assignment.update(assignment)
                    verified = False
                    try:
                        final_state, _prov = simulate_assignment(data, full_assignment)
                        verified = bool(final_state.get(cur, False))
                    except Exception:  # 复核失败不应产出不可信链
                        verified = False
                    if verified:
                        witnesses[cur] = _chain_payload(
                            cur, state["seed"], state["hops"], times, True
                        )

            next_offset = 0 if not state["hops"] else 1
            for edge in out_edges.get(cur, ()):
                if edge["transfer_id"] in state["used"]:
                    continue
                image = image_intervals(
                    state["S"],
                    next_offset,
                    edge["lo"],
                    edge["hi"],
                    data["dry_minutes"].get(cur, []),
                )
                if not image:
                    continue
                stack.append(
                    {
                        "cur": edge["target"],
                        "seed": state["seed"],
                        "hops": state["hops"] + [edge],
                        "history": state["history"] + [image],
                        "S": image,
                        "used": state["used"] | {edge["transfer_id"]},
                    }
                )
    return witnesses


def evaluate_quarantine(conn) -> dict[str, Any]:
    """汇总全部记录并给出每件巡展作品的隔离状态与举证链。"""
    data = load_moisture_data(conn)
    witnesses = find_witnesses(data)
    works: dict[str, dict] = {}
    for work_id in data["tour_work_ids"]:
        chain = witnesses.get(work_id)
        works[work_id] = {
            "work_id": work_id,
            "quarantined": chain is not None,
            "chain": chain,
        }
    return {
        "quarantined": {wid: True for wid in witnesses},
        "quarantined_work_ids": sorted(witnesses),
        "works": works,
        "chains": witnesses,
        "record_counts": {
            "confirmed_damp": len(data["damp"]),
            "dry_completions": len(data["dry"]),
            "transfer_records": len(data["transfers"]),
            "corrections": sum(len(t["corrections"]) for t in data["transfers"]),
        },
    }


# ---------------------------------------------------------------------------
# 查询视图
# ---------------------------------------------------------------------------


def quarantine_overview(conn) -> dict:
    evaluation = evaluate_quarantine(conn)
    return {
        "time_unit": "UTC_INTEGER_MINUTES",
        "policy": "CONSERVATIVE_EXISTS_FEASIBLE_ARRANGEMENT",
        "quarantined_work_ids": evaluation["quarantined_work_ids"],
        "quarantine_count": len(evaluation["quarantined_work_ids"]),
        "works": [evaluation["works"][wid] for wid in evaluation["works"]],
        "record_counts": evaluation["record_counts"],
        "note": "隔离只影响外运放行凭据的新领与核销，不改变作品保管归属；受潮记录与链仅供馆员查看。",
    }


def work_quarantine_status(conn, work_id: str) -> dict:
    check_id(work_id, "work_id")
    require_tour_work(conn, work_id)
    evaluation = evaluate_quarantine(conn)
    return evaluation["works"][work_id]


def _transfer_record_dict(row: dict, corrections: list[dict]) -> dict:
    return {
        "transfer_id": row["transfer_id"],
        "source_work_id": row["source"],
        "target_work_id": row["target"],
        "registered_range": [row["original_lo"], row["original_hi"]],
        "effective_range": [row["lo"], row["hi"]],
        "note": row.get("note", ""),
        "created_at": row.get("created_at"),
        "order_seq": row.get("order_seq"),
        "corrections": [
            {
                "correction_id": c["correction_id"],
                "previous_range": [c["previous_start"], c["previous_end"]],
                "corrected_range": [c["new_start"], c["new_end"]],
                "reason": c["reason"],
                "created_at": c.get("created_at"),
                "order_seq": c["order_seq"],
            }
            for c in corrections
        ],
    }


def list_moisture_records(conn) -> dict:
    data = load_moisture_data(conn)
    return {
        "time_unit": "UTC_INTEGER_MINUTES",
        "confirmed_damp_records": [
            {
                "record_id": r["record_id"],
                "work_id": r["work_id"],
                "minute": int(r["minute"]),
                "note": r.get("note", ""),
                "order_seq": r["order_seq"],
            }
            for r in data["damp"]
        ],
        "dry_completion_records": [
            {
                "record_id": r["record_id"],
                "work_id": r["work_id"],
                "minute": int(r["minute"]),
                "note": r.get("note", ""),
                "order_seq": r["order_seq"],
            }
            for r in data["dry"]
        ],
        "padding_transfers": [
            _transfer_record_dict(t, t["corrections"]) for t in data["transfers"]
        ],
    }


def get_transfer_detail(conn, transfer_id: str) -> dict:
    check_record_id(transfer_id, "transfer_id")
    row = conn.execute(
        "SELECT * FROM padding_transfers WHERE transfer_id = ?", (transfer_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"衬垫转用记录不存在: {transfer_id}")
    data = load_moisture_data(conn)
    transfer = next(t for t in data["transfers"] if t["transfer_id"] == transfer_id)
    evaluation = evaluate_quarantine(conn)
    return {
        "transfer": _transfer_record_dict(transfer, transfer["corrections"]),
        "source_quarantine": evaluation["works"].get(transfer["source"]),
        "target_quarantine": evaluation["works"].get(transfer["target"]),
    }


# ---------------------------------------------------------------------------
# 进入隔离时立即作废待用放行凭据
# ---------------------------------------------------------------------------


def void_quarantine_permits(conn, work_ids: list[str], trigger: dict) -> list[str]:
    voided_ids: list[str] = []
    now = now_iso()
    for work_id in sorted(set(work_ids)):
        rows = conn.execute(
            """
            SELECT * FROM release_permits
            WHERE work_id = ? AND status = 'active'
            ORDER BY issued_seq
            """,
            (work_id,),
        ).fetchall()
        for row in rows:
            seq = add_event(
                conn,
                "release_permit_voided",
                detail={
                    "permit_id": row["permit_id"],
                    "work_id": work_id,
                    "reason": QUARANTINE_VOID_REASON,
                    "trigger": trigger,
                },
            )
            conn.execute(
                """
                UPDATE release_permits
                SET status = 'voided', voided_at = ?, voided_seq = ?,
                    void_reason = ?
                WHERE permit_id = ?
                """,
                (now, seq, QUARANTINE_VOID_REASON, row["permit_id"]),
            )
            voided_ids.append(row["permit_id"])
    return voided_ids


def _quarantine_snapshot(evaluation: dict) -> dict:
    return {
        "quarantined_work_ids": evaluation["quarantined_work_ids"],
        "quarantine_count": len(evaluation["quarantined_work_ids"]),
        "works": [evaluation["works"][wid] for wid in evaluation["works"]],
    }


# ---------------------------------------------------------------------------
# 录入 / 订正（幂等编号、同号改内容拒绝）
# ---------------------------------------------------------------------------


def _replay_or_conflict(
    conn, table: str, id_column: str, record_id: str, payload_hash_value: str
) -> tuple[int, dict, dict] | None:
    row = conn.execute(
        f"SELECT payload_hash, http_status, response_json FROM {table} "
        f"WHERE {id_column} = ?",
        (record_id,),
    ).fetchone()
    if row is None:
        return None
    if row["payload_hash"] != payload_hash_value:
        raise ApiError(
            409,
            "MOISTURE_RECORD_ID_REUSED",
            "该编号已用于另一内容；每条录入或订正的唯一编号不能改内容重送",
            {
                "record_id": record_id,
                "table": table,
            },
        )
    return (
        int(row["http_status"]),
        json.loads(row["response_json"]),
        {"X-Idempotent-Replay": "true", "X-Record-Id": record_id},
    )


def record_damp(conn, body: dict) -> tuple[int, dict, dict[str, str]]:
    record = normalize_damp_body(body)
    content_hash = payload_hash(record)
    with write_transaction(conn):
        require_tour_work(conn, record["work_id"])
        replay = _replay_or_conflict(
            conn, "moisture_damp_records", "record_id",
            record["record_id"], content_hash,
        )
        if replay is not None:
            return replay

        before = evaluate_quarantine(conn)
        order_seq = add_event(
            conn,
            "moisture_damp_recorded",
            detail={
                "record_id": record["record_id"],
                "work_id": record["work_id"],
                "minute": record["minute"],
                "note": record["note"],
            },
        )
        now = now_iso()
        conn.execute(
            """
            INSERT INTO moisture_damp_records(
                record_id, work_id, minute, note, payload_hash,
                http_status, response_json, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, 201, '{}', ?, ?)
            """,
            (
                record["record_id"],
                record["work_id"],
                record["minute"],
                record["note"],
                content_hash,
                now,
                order_seq,
            ),
        )
        after = evaluate_quarantine(conn)
        newly = [
            wid
            for wid in after["quarantined"]
            if wid not in before["quarantined"]
        ]
        voided = void_quarantine_permits(
            conn,
            newly,
            {"kind": "confirmed_damp", "record_id": record["record_id"]},
        )
        response = {
            "status": "recorded",
            "record_kind": "confirmed_damp",
            "record": record,
            "order_seq": order_seq,
            "entered_quarantine_work_ids": newly,
            "voided_permit_ids": voided,
            "quarantine": _quarantine_snapshot(after),
            "message": "确定受潮记录已录入并立即参与保守隔离判定；进入隔离的作品其待用放行凭据已失效。",
        }
        conn.execute(
            "UPDATE moisture_damp_records SET response_json = ? WHERE record_id = ?",
            (json.dumps(response, ensure_ascii=False), record["record_id"]),
        )
    return 201, response, {"X-Record-Id": record["record_id"]}


def record_dry(conn, body: dict) -> tuple[int, dict, dict[str, str]]:
    record = normalize_dry_body(body)
    content_hash = payload_hash(record)
    with write_transaction(conn):
        require_tour_work(conn, record["work_id"])
        replay = _replay_or_conflict(
            conn, "moisture_dry_records", "record_id",
            record["record_id"], content_hash,
        )
        if replay is not None:
            return replay

        before = evaluate_quarantine(conn)
        order_seq = add_event(
            conn,
            "moisture_dry_completed",
            detail={
                "record_id": record["record_id"],
                "work_id": record["work_id"],
                "minute": record["minute"],
                "note": record["note"],
            },
        )
        now = now_iso()
        conn.execute(
            """
            INSERT INTO moisture_dry_records(
                record_id, work_id, minute, note, payload_hash,
                http_status, response_json, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, 201, '{}', ?, ?)
            """,
            (
                record["record_id"],
                record["work_id"],
                record["minute"],
                record["note"],
                content_hash,
                now,
                order_seq,
            ),
        )
        after = evaluate_quarantine(conn)
        newly = [
            wid
            for wid in after["quarantined"]
            if wid not in before["quarantined"]
        ]
        voided = void_quarantine_permits(
            conn,
            newly,
            {"kind": "dry_completion", "record_id": record["record_id"]},
        )
        response = {
            "status": "recorded",
            "record_kind": "dry_completion",
            "record": record,
            "order_seq": order_seq,
            "entered_quarantine_work_ids": newly,
            "voided_permit_ids": voided,
            "quarantine": _quarantine_snapshot(after),
            "message": "检查与干燥完成记录已录入；该分钟先解除当时已存在的受潮，再参与后续顺序判定。",
        }
        conn.execute(
            "UPDATE moisture_dry_records SET response_json = ? WHERE record_id = ?",
            (json.dumps(response, ensure_ascii=False), record["record_id"]),
        )
    return 201, response, {"X-Record-Id": record["record_id"]}


def record_transfer(conn, body: dict) -> tuple[int, dict, dict[str, str]]:
    record = normalize_transfer_body(body)
    content_hash = payload_hash(record)
    with write_transaction(conn):
        require_tour_work(conn, record["source_work_id"])
        require_tour_work(conn, record["target_work_id"])
        replay = _replay_or_conflict(
            conn, "padding_transfers", "transfer_id",
            record["transfer_id"], content_hash,
        )
        if replay is not None:
            return replay

        before = evaluate_quarantine(conn)
        order_seq = add_event(
            conn,
            "padding_transfer_recorded",
            detail=record,
        )
        now = now_iso()
        conn.execute(
            """
            INSERT INTO padding_transfers(
                transfer_id, source_work_id, target_work_id,
                range_start, range_end,
                original_start, original_end, current_start, current_end,
                note, payload_hash, http_status, response_json,
                created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 201, '{}', ?, ?)
            """,
            (
                record["transfer_id"],
                record["source_work_id"],
                record["target_work_id"],
                record["range_start"],
                record["range_end"],
                record["range_start"],
                record["range_end"],
                record["range_start"],
                record["range_end"],
                record["note"],
                content_hash,
                now,
                order_seq,
            ),
        )
        after = evaluate_quarantine(conn)
        newly = [
            wid
            for wid in after["quarantined"]
            if wid not in before["quarantined"]
        ]
        voided = void_quarantine_permits(
            conn,
            newly,
            {"kind": "padding_transfer", "transfer_id": record["transfer_id"]},
        )
        response = {
            "status": "recorded",
            "record_kind": "padding_transfer",
            "record": record,
            "order_seq": order_seq,
            "entered_quarantine_work_ids": newly,
            "voided_permit_ids": voided,
            "quarantine": _quarantine_snapshot(after),
            "message": "衬垫转用记录已录入；保守判定会在区间内为每条转用寻找可行时刻安排。",
        }
        conn.execute(
            "UPDATE padding_transfers SET response_json = ? WHERE transfer_id = ?",
            (json.dumps(response, ensure_ascii=False), record["transfer_id"]),
        )
    return 201, response, {"X-Record-Id": record["transfer_id"]}


def correct_transfer_range(
    conn, transfer_id: str, body: dict
) -> tuple[int, dict, dict[str, str]]:
    correction = normalize_correction_body(body, transfer_id)
    content_hash = payload_hash(correction)
    with write_transaction(conn):
        transfer = conn.execute(
            "SELECT * FROM padding_transfers WHERE transfer_id = ?",
            (transfer_id,),
        ).fetchone()
        if transfer is None:
            raise NotFoundError(f"衬垫转用记录不存在: {transfer_id}")

        replay = _replay_or_conflict(
            conn,
            "padding_transfer_corrections",
            "correction_id",
            correction["correction_id"],
            content_hash,
        )
        if replay is not None:
            return replay

        current_start = int(transfer["current_start"])
        current_end = int(transfer["current_end"])
        new_start = correction["range_start"]
        new_end = correction["range_end"]
        if not (new_start >= current_start and new_end <= current_end):
            raise ValidationError(
                "订正范围必须是当前有效范围的收窄子区间",
                {
                    "transfer_id": transfer_id,
                    "current_range": [current_start, current_end],
                    "requested_range": [new_start, new_end],
                },
            )

        before = evaluate_quarantine(conn)
        order_seq = add_event(
            conn,
            "padding_transfer_range_corrected",
            detail={
                "correction_id": correction["correction_id"],
                "transfer_id": transfer_id,
                "previous_range": [current_start, current_end],
                "new_range": [new_start, new_end],
                "reason": correction["reason"],
            },
        )
        now = now_iso()
        conn.execute(
            """
            INSERT INTO padding_transfer_corrections(
                correction_id, transfer_id, new_start, new_end,
                previous_start, previous_end, reason, payload_hash,
                http_status, response_json, created_at, order_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 201, '{}', ?, ?)
            """,
            (
                correction["correction_id"],
                transfer_id,
                new_start,
                new_end,
                current_start,
                current_end,
                correction["reason"],
                content_hash,
                now,
                order_seq,
            ),
        )
        conn.execute(
            "UPDATE padding_transfers SET current_start = ?, current_end = ? "
            "WHERE transfer_id = ?",
            (new_start, new_end, transfer_id),
        )
        after = evaluate_quarantine(conn)
        newly = [
            wid
            for wid in after["quarantined"]
            if wid not in before["quarantined"]
        ]
        voided = void_quarantine_permits(
            conn,
            newly,
            {
                "kind": "transfer_correction",
                "correction_id": correction["correction_id"],
                "transfer_id": transfer_id,
            },
        )
        transfer_after = conn.execute(
            "SELECT * FROM padding_transfers WHERE transfer_id = ?",
            (transfer_id,),
        ).fetchone()
        corrections = [
            dict(c)
            for c in conn.execute(
                """
                SELECT correction_id, transfer_id, new_start, new_end,
                       previous_start, previous_end, reason, order_seq, created_at
                FROM padding_transfer_corrections
                WHERE transfer_id = ? ORDER BY order_seq, correction_id
                """,
                (transfer_id,),
            ).fetchall()
        ]
        response = {
            "status": "corrected",
            "record_kind": "padding_transfer_correction",
            "correction": correction,
            "order_seq": order_seq,
            "transfer": _transfer_record_dict(
                {
                    "transfer_id": transfer_after["transfer_id"],
                    "source": transfer_after["source_work_id"],
                    "target": transfer_after["target_work_id"],
                    "original_lo": transfer_after["original_start"],
                    "original_hi": transfer_after["original_end"],
                    "lo": transfer_after["current_start"],
                    "hi": transfer_after["current_end"],
                    "note": transfer_after["note"],
                    "created_at": transfer_after["created_at"],
                    "order_seq": transfer_after["order_seq"],
                },
                corrections,
            ),
            "entered_quarantine_work_ids": newly,
            "voided_permit_ids": voided,
            "quarantine": _quarantine_snapshot(after),
            "message": "转用范围已收窄；原始范围与全部订正范围均保留可核查，隔离判定已按新范围重算。",
        }
        conn.execute(
            "UPDATE padding_transfer_corrections SET response_json = ? "
            "WHERE correction_id = ?",
            (json.dumps(response, ensure_ascii=False), correction["correction_id"]),
        )
    return 201, response, {"X-Record-Id": correction["correction_id"]}
