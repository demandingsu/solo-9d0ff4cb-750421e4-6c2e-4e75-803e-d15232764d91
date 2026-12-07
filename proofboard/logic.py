"""板书领域操作与依赖图逻辑。

状态机（每个步骤）：

* ``hidden``     —— 已录入但从未公开；
* ``revealed``   —— 已在学生板书上公开；
* ``collapsed``  —— 因改写某步而被级联收起，尚未重新揭开。

公开快照（学生可见内容）只包含 ``revealed`` 步骤。所有写操作在同一事务内
完成状态变更、课堂版本号自增，并追加一条带“操作后公开快照”的事件。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .seed import seed_sample

STATE_HIDDEN = "hidden"
STATE_REVEALED = "revealed"
STATE_COLLAPSED = "collapsed"

CONTENT_MAX_LEN = 4000
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# 批量揭开：batch_id 与单组规模的约束（客户端每组连点生成一个幂等键）
BATCH_ID_MIN_LEN = 8
BATCH_ID_MAX_LEN = 72
BATCH_ID_ALPHABET = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)
BATCH_MAX_STEPS = 200


class BoardError(Exception):
    """业务错误基类。"""


class RoomNotFound(BoardError):
    pass


class StepNotFound(BoardError):
    pass


class ValidationError(BoardError):
    pass


class CycleError(BoardError):
    pass


class RevealBlocked(BoardError):
    """前提未全部公开时尝试揭开。``missing`` 为缺失前提的简要信息。"""

    def __init__(self, missing: List[Dict[str, Any]]):
        self.missing = missing
        names = "、".join(f"第{m['pos']}步" for m in missing)
        super().__init__(f"前提尚未公开：{names}")


class BatchConflict(BoardError):
    """同一 batch_id 被用于内容不同的另一组请求（幂等键冲突）。"""


# ---------------------------------------------------------------------------
# 读取 / 序列化
# ---------------------------------------------------------------------------

def get_room(conn: sqlite3.Connection, code: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM classrooms WHERE code = ?", (code,)
    ).fetchone()


def require_room(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    room = get_room(conn, code)
    if room is None:
        raise RoomNotFound(f"课堂不存在：{code}")
    return room


def get_step(conn: sqlite3.Connection, step_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM steps WHERE id = ?", (step_id,)).fetchone()


def require_step(conn: sqlite3.Connection, step_id: int) -> sqlite3.Row:
    step = get_step(conn, step_id)
    if step is None:
        raise StepNotFound(f"步骤不存在：{step_id}")
    return step


def list_steps(conn: sqlite3.Connection, code: str) -> List[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM steps WHERE classroom_code = ? ORDER BY pos ASC, id ASC",
            (code,),
        ).fetchall()
    )


def dependency_map(conn: sqlite3.Connection, code: str) -> Dict[int, List[int]]:
    """返回 ``step_id -> 其前提步骤 id 列表``（按前提位置排序）。"""
    rows = conn.execute(
        """
        SELECT d.step_id AS step_id, d.prereq_id AS prereq_id
        FROM dependencies d
        JOIN steps s ON s.id = d.step_id
        WHERE s.classroom_code = ?
        ORDER BY (SELECT pos FROM steps p WHERE p.id = d.prereq_id) ASC
        """,
        (code,),
    ).fetchall()
    deps: Dict[int, List[int]] = {}
    for row in rows:
        deps.setdefault(int(row["step_id"]), []).append(int(row["prereq_id"]))
    return deps


def _brief(step: sqlite3.Row) -> Dict[str, Any]:
    content = step["content"]
    return {
        "id": int(step["id"]),
        "pos": int(step["pos"]),
        "state": step["state"],
        "content": content,
        "snippet": content[:48] + ("…" if len(content) > 48 else ""),
    }


def teacher_state(conn: sqlite3.Connection, code: str) -> Dict[str, Any]:
    """讲师页所需的完整课堂状态（含未公开步骤与依赖关系）。"""
    room = require_room(conn, code)
    steps = list_steps(conn, code)
    by_id = {int(s["id"]): s for s in steps}
    deps = dependency_map(conn, code)

    step_payloads: List[Dict[str, Any]] = []
    for s in steps:
        sid = int(s["id"])
        prereq_ids = deps.get(sid, [])
        step_payloads.append(
            {
                "id": sid,
                "pos": int(s["pos"]),
                "content": s["content"],
                "state": s["state"],
                "prereq_ids": prereq_ids,
                "prerequisites": [_brief(by_id[p]) for p in prereq_ids if p in by_id],
            }
        )

    return {
        "code": room["code"],
        "title": room["title"],
        "version": int(room["version"]),
        "steps": step_payloads,
    }


def public_snapshot(conn: sqlite3.Connection, code: str) -> Dict[str, Any]:
    """学生页可见的权威板书快照：只含当前 ``revealed`` 的步骤。"""
    room = require_room(conn, code)
    visible = [s for s in list_steps(conn, code) if s["state"] == STATE_REVEALED]
    return {
        "code": room["code"],
        "title": room["title"],
        "version": int(room["version"]),
        "steps": [
            {
                "id": int(s["id"]),
                "pos": int(s["pos"]),
                "content": s["content"],
            }
            for s in visible
        ],
    }


# ---------------------------------------------------------------------------
# 依赖图
# ---------------------------------------------------------------------------

def dependents_closure(conn: sqlite3.Connection, step_id: int) -> Set[int]:
    """返回目标步骤及其所有直接 / 间接“使用它”的步骤 id 集合。

    依赖边方向为 ``使用方 -> 前提``（S 用到 P，即 S -> P）。
    “用到 T 的步骤”是沿反向边从 T 可达的节点。
    """
    target = require_step(conn, step_id)
    code = target["classroom_code"]
    reverse: Dict[int, Set[int]] = {}
    rows = conn.execute(
        """
        SELECT d.step_id AS user_id, d.prereq_id AS prereq_id
        FROM dependencies d
        JOIN steps s ON s.id = d.step_id
        WHERE s.classroom_code = ?
        """,
        (code,),
    ).fetchall()
    for row in rows:
        reverse.setdefault(int(row["prereq_id"]), set()).add(int(row["user_id"]))

    closure: Set[int] = {int(step_id)}
    queue = deque([int(step_id)])
    while queue:
        current = queue.popleft()
        for user_id in reverse.get(current, ()):  # 直接以 current 为前提的步骤
            if user_id not in closure:
                closure.add(user_id)
                queue.append(user_id)
    return closure


def assert_acyclic(conn: sqlite3.Connection, code: str) -> None:
    """Kahn 拓扑排序检测课堂依赖图是否存在环。"""
    steps = list_steps(conn, code)
    ids = [int(s["id"]) for s in steps]
    deps = dependency_map(conn, code)

    indegree = {sid: 0 for sid in ids}
    # 边 prereq -> user（前提指向使用方），与 Kahn 的入度方向一致：
    # 对“使用方 -> 前提”的边，使用方在拓扑序中靠后。这里直接按
    # “先前提、后使用”建图：若 S 依赖 P，则 P -> S。
    adjacency: Dict[int, List[int]] = {sid: [] for sid in ids}
    for user_id, prereq_ids in deps.items():
        for prereq_id in prereq_ids:
            if prereq_id in indegree and user_id in indegree:
                adjacency[prereq_id].append(user_id)
                indegree[user_id] += 1

    queue = deque([sid for sid in ids if indegree[sid] == 0])
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for nxt in adjacency[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(ids):
        raise CycleError("前提依赖中存在循环，请调整后再保存")


# ---------------------------------------------------------------------------
# 事件 / 版本
# ---------------------------------------------------------------------------

def _record_event(
    conn: sqlite3.Connection,
    code: str,
    event_type: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """版本号 +1，写入事件，并把“操作后的公开快照”固化进事件负载。"""
    conn.execute(
        "UPDATE classrooms SET version = version + 1 WHERE code = ?", (code,)
    )
    version = int(
        conn.execute("SELECT version FROM classrooms WHERE code = ?", (code,))
        .fetchone()["version"]
    )
    payload: Dict[str, Any] = {
        "version": version,
        "type": event_type,
        "board": public_snapshot(conn, code),
    }
    if extra:
        payload.update(extra)

    cur = conn.execute(
        "INSERT INTO events(classroom_code, version, type, payload_json) "
        "VALUES (?, ?, ?, ?)",
        (code, version, event_type, json.dumps(payload, ensure_ascii=False)),
    )
    seq = int(cur.lastrowid)
    payload["seq"] = seq
    conn.execute(
        "UPDATE events SET payload_json = ? WHERE seq = ?",
        (json.dumps(payload, ensure_ascii=False), seq),
    )
    return version, payload


def _ordered_ids(conn: sqlite3.Connection, code: str, ids: Iterable[int]) -> List[int]:
    id_set = set(ids)
    return [
        int(s["id"])
        for s in list_steps(conn, code)
        if int(s["id"]) in id_set
    ]


# ---------------------------------------------------------------------------
# 课堂与步骤写入操作
# ---------------------------------------------------------------------------

def generate_room_code(conn: sqlite3.Connection) -> str:
    for _ in range(50):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if get_room(conn, code) is None:
            return code
    raise BoardError("无法生成唯一课堂码，请重试")


def create_room(
    conn: sqlite3.Connection,
    title: Optional[str] = None,
    sample: bool = False,
    code: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    room_code = code or generate_room_code(conn)
    if get_room(conn, room_code) is not None:
        raise ValidationError(f"课堂码已存在：{room_code}")
    room_title = (title or "").strip() or "几何证明课堂"
    room_title = room_title[:80]
    conn.execute(
        "INSERT INTO classrooms(code, title) VALUES (?, ?)",
        (room_code, room_title),
    )
    if sample:
        seed_sample(conn, room_code)
    _, payload = _record_event(
        conn, room_code, "room_created", {"title": room_title, "sample": sample}
    )
    return teacher_state(conn, room_code), payload


def validate_content(content: Any) -> str:
    if not isinstance(content, str):
        raise ValidationError("步骤内容必须是文本")
    text = content.strip()
    if not text:
        raise ValidationError("步骤内容不能为空")
    if len(text) > CONTENT_MAX_LEN:
        raise ValidationError(f"步骤内容不能超过 {CONTENT_MAX_LEN} 字")
    return text


def validate_prereqs(
    conn: sqlite3.Connection,
    code: str,
    prereq_ids: Optional[Sequence[Any]],
    step_id: Optional[int],
) -> List[int]:
    """校验前提 id：属于同一课堂、不重复、不能是自己。"""
    if prereq_ids is None:
        if step_id is None:
            return []
        existing = dependency_map(conn, code).get(step_id, [])
        return list(existing)

    valid_ids = {int(s["id"]) for s in list_steps(conn, code)}
    normalized: List[int] = []
    for raw in prereq_ids:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            raise ValidationError(f"非法的前提步骤编号：{raw!r}")
        if pid not in valid_ids:
            raise ValidationError(f"前提步骤不存在：{pid}")
        if step_id is not None and pid == int(step_id):
            raise ValidationError("步骤不能把自己设为前提")
        if pid not in normalized:
            normalized.append(pid)
    return normalized


def add_step(
    conn: sqlite3.Connection,
    code: str,
    content: Any,
    prereq_ids: Optional[Sequence[Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    require_room(conn, code)
    text = validate_content(content)
    pres = validate_prereqs(conn, code, prereq_ids, step_id=None)

    pos_row = conn.execute(
        "SELECT COALESCE(MAX(pos), 0) + 1 AS next_pos FROM steps "
        "WHERE classroom_code = ?",
        (code,),
    ).fetchone()
    pos = int(pos_row["next_pos"])
    cur = conn.execute(
        "INSERT INTO steps(classroom_code, pos, content, state) "
        "VALUES (?, ?, ?, 'hidden')",
        (code, pos, text),
    )
    step_id = int(cur.lastrowid)
    for pid in pres:
        conn.execute(
            "INSERT INTO dependencies(step_id, prereq_id) VALUES (?, ?)",
            (step_id, pid),
        )

    _, payload = _record_event(
        conn, code, "step_added", {"step_id": step_id, "pos": pos}
    )
    return teacher_state(conn, code), payload


def _missing_prereq_briefs(
    conn: sqlite3.Connection, code: str, step_id: int
) -> List[Dict[str, Any]]:
    """按当前事务内可见的板书状态，列出该步尚未公开的直接前提。"""
    prereq_rows = [
        get_step(conn, pid)
        for pid in dependency_map(conn, code).get(int(step_id), [])
    ]
    return [
        _brief(p) for p in prereq_rows if p is not None and p["state"] != STATE_REVEALED
    ]


def reveal_step(
    conn: sqlite3.Connection, step_id: int
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """揭开一步；前提未全部公开时抛 RevealBlocked，且不做任何写入。"""
    step = require_step(conn, step_id)
    code = step["classroom_code"]

    missing = _missing_prereq_briefs(conn, code, int(step_id))
    if missing:
        # 明确不写库：板书保持原样。
        raise RevealBlocked(missing)

    conn.execute(
        "UPDATE steps SET state = 'revealed', updated_at = datetime('now') "
        "WHERE id = ?",
        (step_id,),
    )
    _, payload = _record_event(
        conn, code, "step_revealed", {"step_id": int(step_id)}
    )
    return teacher_state(conn, code), payload


def _validate_batch_id(batch_id: Any) -> str:
    if not isinstance(batch_id, str):
        raise ValidationError("缺少批次编号 batch_id")
    bid = batch_id.strip()
    if not (BATCH_ID_MIN_LEN <= len(bid) <= BATCH_ID_MAX_LEN):
        raise ValidationError(
            f"批次编号长度须在 {BATCH_ID_MIN_LEN}–{BATCH_ID_MAX_LEN} 字符之间"
        )
    if any(ch not in BATCH_ID_ALPHABET for ch in bid):
        raise ValidationError("批次编号只能包含字母、数字、短横线与下划线")
    return bid


def _validate_batch_steps(
    conn: sqlite3.Connection, code: str, step_ids: Any
) -> List[int]:
    """校验并规范化一组步骤 id：非空、限量、属于本课堂、按点击顺序去重。"""
    if not isinstance(step_ids, (list, tuple)) or not step_ids:
        raise ValidationError("step_ids 必须是非空数组")
    if len(step_ids) > BATCH_MAX_STEPS:
        raise ValidationError(f"单组最多 {BATCH_MAX_STEPS} 步")
    valid_ids = {int(s["id"]) for s in list_steps(conn, code)}
    ordered: List[int] = []
    for raw in step_ids:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            raise ValidationError(f"非法的步骤编号：{raw!r}")
        if sid not in valid_ids:
            raise ValidationError(f"步骤不存在或不属于本课堂：{sid}")
        if sid not in ordered:
            ordered.append(sid)
    return ordered


def reveal_batch(
    conn: sqlite3.Connection, code: str, batch_id: Any, step_ids: Any
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], bool]:
    """把短时间内的多次“揭开”点击合成一组，按点击顺序逐步处理。

    * 每步都用“处理到该步时”的板书状态核对前提（同组前序揭开即时生效）；
    * 缺前提的步骤记入结果（``blocked`` + ``missing``），不中断后续步骤；
    * 每次成功揭开都单独记录一条事件（版本 +1、内嵌操作后公开快照），
      学生端仍按顺序收到每一步的公开板书；
    * ``batch_id`` 是幂等键：回包丢失后用原 batch_id 重试时，直接返回
      当时存下的处理结果与当前完整板书，不做任何写入 —— 因此已被其他
      窗口收起的步骤在重试后仍保持收起。

    返回 ``(results, teacher_state, replayed)``。
    """
    require_room(conn, code)
    bid = _validate_batch_id(batch_id)
    ordered = _validate_batch_steps(conn, code, step_ids)

    stored = conn.execute(
        "SELECT classroom_code AS code, step_ids_json AS ids, results_json AS results "
        "FROM reveal_batches WHERE batch_id = ?",
        (bid,),
    ).fetchone()
    if stored is not None:
        if stored["code"] != code or json.loads(stored["ids"]) != ordered:
            raise BatchConflict("批次编号已被另一组请求使用，请换一组重新点击")
        # 幂等重放：沿用当时的结果；板书状态以当前为准（见返回值第二项）。
        return json.loads(stored["results"]), teacher_state(conn, code), True

    pos_by_id = {int(s["id"]): int(s["pos"]) for s in list_steps(conn, code)}
    results: List[Dict[str, Any]] = []
    for sid in ordered:
        step = require_step(conn, sid)
        entry: Dict[str, Any] = {"step_id": sid, "pos": pos_by_id[sid]}
        if step["state"] == STATE_REVEALED:
            # 已公开（例如同组前序或他端已揭开）：不再产生事件。
            entry["status"] = "already_revealed"
        else:
            missing = _missing_prereq_briefs(conn, code, sid)
            if missing:
                entry["status"] = "blocked"
                entry["missing"] = missing
            else:
                conn.execute(
                    "UPDATE steps SET state = 'revealed', "
                    "updated_at = datetime('now') WHERE id = ?",
                    (sid,),
                )
                _record_event(
                    conn, code, "step_revealed",
                    {"step_id": sid, "batch_id": bid},
                )
                entry["status"] = "revealed"
        results.append(entry)

    conn.execute(
        "INSERT INTO reveal_batches(batch_id, classroom_code, step_ids_json, "
        "results_json) VALUES (?, ?, ?, ?)",
        (
            bid,
            code,
            json.dumps(ordered, ensure_ascii=False),
            json.dumps(results, ensure_ascii=False),
        ),
    )
    return results, teacher_state(conn, code), False


def collapse_for_rewrite(
    conn: sqlite3.Connection, step_id: int
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """改写前的级联收起：目标步骤 + 所有直接/间接使用它的步骤全部收起。

    与该步骤无依赖关系的步骤（包括它的前提）保持原状态。
    """
    step = require_step(conn, step_id)
    code = step["classroom_code"]
    closure = dependents_closure(conn, int(step_id))
    ordered = _ordered_ids(conn, code, closure)

    placeholders = ",".join("?" for _ in ordered)
    conn.execute(
        f"UPDATE steps SET state = 'collapsed', updated_at = datetime('now') "
        f"WHERE id IN ({placeholders})",
        ordered,
    )
    _, payload = _record_event(
        conn,
        code,
        "steps_collapsed",
        {"step_id": int(step_id), "collapsed_ids": ordered},
    )
    return teacher_state(conn, code), payload


def update_step(
    conn: sqlite3.Connection,
    step_id: int,
    content: Any,
    prereq_ids: Optional[Sequence[Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """保存改写后的步骤正文（可同时调整前提）。

    服务端再次强制执行级联收起不变量：无论客户端是否先调用过收起接口，
    保存改写后目标步骤及其全部依赖方都不得继续停留在公开状态。
    """
    step = require_step(conn, step_id)
    code = step["classroom_code"]
    text = validate_content(content)
    new_pres = validate_prereqs(conn, code, prereq_ids, step_id=int(step_id))

    conn.execute(
        "UPDATE steps SET content = ?, updated_at = datetime('now') WHERE id = ?",
        (text, step_id),
    )
    conn.execute("DELETE FROM dependencies WHERE step_id = ?", (step_id,))
    for pid in new_pres:
        conn.execute(
            "INSERT INTO dependencies(step_id, prereq_id) VALUES (?, ?)",
            (step_id, pid),
        )

    # 新依赖图必须无环，否则整体回滚（由路由层 rollback）。
    assert_acyclic(conn, code)

    closure = dependents_closure(conn, int(step_id))
    ordered = _ordered_ids(conn, code, closure)
    placeholders = ",".join("?" for _ in ordered)
    conn.execute(
        f"UPDATE steps SET state = 'collapsed', updated_at = datetime('now') "
        f"WHERE id IN ({placeholders})",
        ordered,
    )

    _, payload = _record_event(
        conn,
        code,
        "step_updated",
        {
            "step_id": int(step_id),
            "prereq_ids": new_pres,
            "collapsed_ids": ordered,
        },
    )
    return teacher_state(conn, code), payload


def reset_room(conn: sqlite3.Connection, code: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """把课堂所有步骤收回为未揭开（内容与依赖保留），便于重新讲一遍。"""
    require_room(conn, code)
    conn.execute(
        "UPDATE steps SET state = 'hidden', updated_at = datetime('now') "
        "WHERE classroom_code = ?",
        (code,),
    )
    _, payload = _record_event(conn, code, "board_reset", {})
    return teacher_state(conn, code), payload
