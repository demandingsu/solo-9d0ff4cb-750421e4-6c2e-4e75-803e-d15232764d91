"""内置示例证明：等腰三角形两底角相等。

元组为 ``(步骤正文, 用到的前提步骤的 1 基位置编号)``。
依赖构成一条适合演示“缺前提拦截 / 级联收起 / 重新揭开”的有向无环图。
"""
from __future__ import annotations

import sqlite3
from typing import List, Tuple

SampleStep = Tuple[str, List[int]]

SAMPLE_PROOF: List[SampleStep] = [
    (
        "题目：在 △ABC 中，已知 AB = AC，求证 ∠B = ∠C。",
        [],
    ),
    (
        "作 ∠BAC 的平分线 AD，交 BC 于点 D。",
        [1],
    ),
    (
        "根据角平分线的定义，∠BAD = ∠CAD。",
        [2],
    ),
    (
        "AD = AD（公共边）。",
        [],
    ),
    (
        "在 △ABD 与 △ACD 中：AB = AC（已知），∠BAD = ∠CAD（已证），"
        "AD = AD（公共边），所以 △ABD ≅ △ACD（SAS）。",
        [1, 3, 4],
    ),
    (
        "全等三角形的对应角相等，因此 ∠B = ∠C。证毕。",
        [5],
    ),
]


def seed_sample(conn: sqlite3.Connection, classroom_code: str) -> None:
    """按 SAMPLE_PROOF 插入步骤与依赖；调用方负责提交事务。"""
    id_by_pos: dict[int, int] = {}
    for pos, (content, _prereqs) in enumerate(SAMPLE_PROOF, start=1):
        cur = conn.execute(
            "INSERT INTO steps(classroom_code, pos, content, state) "
            "VALUES (?, ?, ?, 'hidden')",
            (classroom_code, pos, content),
        )
        id_by_pos[pos] = int(cur.lastrowid)

    for pos, (_content, prereq_poses) in enumerate(SAMPLE_PROOF, start=1):
        for prereq_pos in prereq_poses:
            conn.execute(
                "INSERT OR IGNORE INTO dependencies(step_id, prereq_id) "
                "VALUES (?, ?)",
                (id_by_pos[pos], id_by_pos[prereq_pos]),
            )
