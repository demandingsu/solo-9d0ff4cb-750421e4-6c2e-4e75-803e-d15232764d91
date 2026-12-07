"""关键功能的自动化测试：领域规则 + Flask 路由 + SSE 首帧。

运行：
    PYTHONPATH=/workspace python3 -m unittest discover -s tests -v
（若 Flask 装在自定义前缀，先 export PYTHONPATH 指向其 site-packages。）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from proofboard import db  # noqa: E402
from server import create_app  # noqa: E402


class ProofBoardTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="proofboard-test-")
        self.db_path = os.path.join(self._tmp.name, "board.db")
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- 辅助 -----------------------------------------------------------

    def create_room(self, title: str = "测试课堂", sample: bool = False) -> str:
        res = self.client.post(
            "/api/rooms", json={"title": title, "sample": sample}
        )
        self.assertEqual(res.status_code, 201, res.get_data(as_text=True))
        return res.get_json()["state"]["code"]

    def add_step(self, code: str, content: str, prereq_ids=None):
        res = self.client.post(
            f"/api/rooms/{code}/steps",
            json={"content": content, "prereq_ids": prereq_ids or []},
        )
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()["state"]["steps"][-1]

    def reveal(self, step_id: int):
        return self.client.post(f"/api/steps/{step_id}/reveal")

    def board_ids(self, code: str):
        res = self.client.get(f"/api/boards/{code}")
        self.assertEqual(res.status_code, 200)
        return [s["id"] for s in res.get_json()["steps"]]

    def teacher_states(self, code: str):
        res = self.client.get(f"/api/rooms/{code}")
        self.assertEqual(res.status_code, 200)
        return {s["id"]: s for s in res.get_json()["state"]["steps"]}


class SeedAndPagesTests(ProofBoardTestBase):
    def test_demo_room_seeded_with_six_steps_all_hidden(self):
        res = self.client.get("/api/rooms/demo")
        self.assertEqual(res.status_code, 200)
        state = res.get_json()["state"]
        self.assertEqual(len(state["steps"]), 6)
        self.assertTrue(all(s["state"] == "hidden" for s in state["steps"]))
        self.assertEqual(self.board_ids("demo"), [])

        # 页面路由可渲染
        for path in ("/", "/teacher/demo", "/student/demo"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertIn("text/html", page.headers["Content-Type"])

    def test_unknown_room_404(self):
        self.assertEqual(self.client.get("/api/rooms/nope").status_code, 404)
        self.assertEqual(self.client.get("/api/boards/nope").status_code, 404)
        self.assertEqual(self.client.get("/api/stream/nope").status_code, 404)


class RevealGatingTests(ProofBoardTestBase):
    def test_blocked_reveal_reports_missing_and_keeps_board(self):
        code = self.create_room()
        a = self.add_step(code, "第一步：已知条件")
        b = self.add_step(code, "第二步：用到第一步", [a["id"]])
        c = self.add_step(code, "第三步：用到第二步", [b["id"]])

        # 直接揭开第三步：缺第二步（第二步又缺第一步）
        res = self.reveal(c["id"])
        self.assertEqual(res.status_code, 409)
        body = res.get_json()
        self.assertEqual(body["error"], "reveal_blocked")
        missing_pos = [m["pos"] for m in body["missing"]]
        self.assertIn(2, missing_pos)  # 直接前提第 2 步
        self.assertEqual(self.board_ids(code), [])  # 板书照旧，没有任何公开

        # 揭开第二步同样被拦，缺第一步
        res = self.reveal(b["id"])
        self.assertEqual(res.status_code, 409)
        self.assertEqual([m["pos"] for m in res.get_json()["missing"]], [1])
        self.assertEqual(self.board_ids(code), [])

        # 按顺序揭开
        self.assertEqual(self.reveal(a["id"]).status_code, 200)
        self.assertEqual(self.board_ids(code), [a["id"]])
        self.assertEqual(self.reveal(b["id"]).status_code, 200)
        self.assertEqual(self.board_ids(code), [a["id"], b["id"]])
        self.assertEqual(self.reveal(c["id"]).status_code, 200)
        self.assertEqual(self.board_ids(code), [a["id"], b["id"], c["id"]])

        # 学生快照只含公开文字
        board = self.client.get(f"/api/boards/{code}").get_json()
        self.assertEqual([s["content"] for s in board["steps"]],
                         ["第一步：已知条件", "第二步：用到第一步", "第三步：用到第二步"])
        self.assertGreaterEqual(board["version"], 4)

    def test_independent_step_can_reveal_anytime(self):
        code = self.create_room()
        a = self.add_step(code, "独立前提")
        self.assertEqual(self.reveal(a["id"]).status_code, 200)
        self.assertEqual(self.board_ids(code), [a["id"]])


class CascadeRewriteTests(ProofBoardTestBase):
    def _build_chain_with_branch(self):
        code = self.create_room()
        a = self.add_step(code, "A 已知")
        b = self.add_step(code, "B 推导，用 A", [a["id"]])
        c = self.add_step(code, "C 推导，用 B", [b["id"]])
        d = self.add_step(code, "D 无关的独立事实")
        e = self.add_step(code, "E 同时用 C 与 D", [c["id"], d["id"]])
        for s in (a, b, c, d, e):
            self.assertEqual(self.reveal(s["id"]).status_code, 200)
        return code, {"a": a, "b": b, "c": c, "d": d, "e": e}

    def test_collapse_closure_keeps_unrelated(self):
        code, ids = self._build_chain_with_branch()
        b_id = ids["b"]["id"]

        res = self.client.post(f"/api/steps/{b_id}/collapse")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        payload = res.get_json()["event"]
        # B 的直接/间接使用方：C（直接）、E（经 C）；B 自身也要收起。
        self.assertEqual(set(payload["collapsed_ids"]),
                         {ids["b"]["id"], ids["c"]["id"], ids["e"]["id"]})

        states = self.teacher_states(code)
        self.assertEqual(states[ids["b"]["id"]]["state"], "collapsed")
        self.assertEqual(states[ids["c"]["id"]]["state"], "collapsed")
        self.assertEqual(states[ids["e"]["id"]]["state"], "collapsed")
        # 前提 A 与无关分支 D 保持公开
        self.assertEqual(states[ids["a"]["id"]]["state"], "revealed")
        self.assertEqual(states[ids["d"]["id"]]["state"], "revealed")

        # 学生板书只剩 A、D（按 pos 顺序），B/C/E 的文字全部消失
        self.assertEqual(self.board_ids(code), [ids["a"]["id"], ids["d"]["id"]])
        board = self.client.get(f"/api/boards/{code}").get_json()
        joined = json.dumps(board, ensure_ascii=False)
        self.assertNotIn("B 推导", joined)
        self.assertNotIn("C 推导", joined)
        self.assertNotIn("E 同时", joined)
        self.assertIn("A 已知", joined)
        self.assertIn("D 无关", joined)

    def test_rewrite_save_then_re_reveal_in_order(self):
        code, ids = self._build_chain_with_branch()
        b_id = ids["b"]["id"]

        # 两步式流程：先收起
        self.assertEqual(self.client.post(f"/api/steps/{b_id}/collapse").status_code, 200)

        # 保存改写（正文 + 不变的前提 A）；PUT 本身也保证级联收起
        res = self.client.put(
            f"/api/steps/{b_id}",
            json={"content": "B 改写后的新推导", "prereq_ids": [ids["a"]["id"]]},
        )
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertEqual(set(res.get_json()["event"]["collapsed_ids"]),
                         {ids["b"]["id"], ids["c"]["id"], ids["e"]["id"]})

        # 改写内容此刻仍不公开
        board = self.client.get(f"/api/boards/{code}").get_json()
        self.assertNotIn("B 改写后的新推导", json.dumps(board, ensure_ascii=False))

        # 顺序未恢复前，C 仍不能揭开（其前提 B 是 collapsed）
        blocked = self.reveal(ids["c"]["id"])
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual([m["pos"] for m in blocked.get_json()["missing"]], [2])

        # 重新逐步揭开：B（前提 A 仍公开）-> C -> E（还需 D，D 一直公开）
        self.assertEqual(self.reveal(b_id).status_code, 200)
        board = self.client.get(f"/api/boards/{code}").get_json()
        self.assertIn("B 改写后的新推导", json.dumps(board, ensure_ascii=False))
        self.assertEqual(self.reveal(ids["c"]["id"]).status_code, 200)
        # E 依赖 C 和 D；D 已公开，C 刚公开 -> 可揭开
        self.assertEqual(self.reveal(ids["e"]["id"]).status_code, 200)
        # 板书始终按录入序号 pos 排列（而非揭开先后）
        self.assertEqual(
            self.board_ids(code),
            [ids["a"]["id"], b_id, ids["c"]["id"], ids["d"]["id"], ids["e"]["id"]],
        )

    def test_cycle_rejected_and_state_unchanged(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 依赖 A", [a["id"]])

        # 试图把 A 的前提改成 B -> A<->B 环
        res = self.client.put(
            f"/api/steps/{a['id']}",
            json={"content": "A 被改", "prereq_ids": [b["id"]]},
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["error"], "cycle")

        states = self.teacher_states(code)
        self.assertEqual(states[a["id"]]["content"], "A")  # 回滚
        self.assertEqual(states[a["id"]]["prereq_ids"], [])
        self.assertEqual(states[b["id"]]["prereq_ids"], [a["id"]])

    def test_self_prerequisite_and_empty_content_rejected(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        res = self.client.put(
            f"/api/steps/{a['id']}",
            json={"content": "A", "prereq_ids": [a["id"]]},
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["error"], "validation")

        res = self.client.post(f"/api/rooms/{code}/steps", json={"content": "   "})
        self.assertEqual(res.status_code, 400)


class BatchRevealTests(ProofBoardTestBase):
    """连点合发：批量揭开接口的顺序处理、拦截续行、幂等重试。"""

    _counter = 0

    def batch(self, code: str, step_ids, batch_id: str | None = None):
        if batch_id is None:
            BatchRevealTests._counter += 1
            batch_id = f"test-batch-{BatchRevealTests._counter:04d}"
        return self.client.post(
            f"/api/rooms/{code}/reveal-batch",
            json={"batch_id": batch_id, "step_ids": step_ids},
        )

    def ok_batch(self, code: str, step_ids, batch_id: str | None = None):
        res = self.batch(code, step_ids, batch_id)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def events(self, code: str):
        conn = db.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT seq, version, type, payload_json FROM events "
                "WHERE classroom_code = ? ORDER BY seq",
                (code,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "seq": r["seq"],
                "version": r["version"],
                "type": r["type"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    def test_batch_processes_in_click_order_against_evolving_board(self):
        code = self.create_room()
        a = self.add_step(code, "A 已知")
        b = self.add_step(code, "B 用 A", [a["id"]])
        c = self.add_step(code, "C 用 B", [b["id"]])

        before = len(self.events(code))
        body = self.ok_batch(code, [a["id"], b["id"], c["id"]])
        self.assertFalse(body["replayed"])
        self.assertEqual(
            [r["status"] for r in body["results"]],
            ["revealed", "revealed", "revealed"],
        )
        # 整组只返回一份完整讲师板书
        self.assertEqual(
            [s["state"] for s in body["state"]["steps"]],
            ["revealed", "revealed", "revealed"],
        )
        self.assertEqual(self.board_ids(code), [a["id"], b["id"], c["id"]])

        # 每次成功揭开各产生一条事件，版本单调，内嵌快照逐步增长（学生端按序收帧）
        new_events = self.events(code)[before:]
        self.assertEqual([e["type"] for e in new_events], ["step_revealed"] * 3)
        versions = [e["version"] for e in new_events]
        self.assertEqual(versions, sorted(versions))
        self.assertEqual(len(set(versions)), 3)
        self.assertEqual(
            [[s["id"] for s in e["payload"]["board"]["steps"]] for e in new_events],
            [[a["id"]], [a["id"], b["id"]], [a["id"], b["id"], c["id"]]],
        )
        self.assertTrue(all(e["payload"]["batch_id"] == body["batch_id"] for e in new_events))

    def test_batch_blocked_steps_reported_and_later_clicks_continue(self):
        code = self.create_room()
        a = self.add_step(code, "A 已知")
        b = self.add_step(code, "B 用 A", [a["id"]])
        c = self.add_step(code, "C 用 B", [b["id"]])

        # 倒序连点 C、B、A：C、B 被拦并指出缺哪步，A 照常揭开
        body = self.ok_batch(code, [c["id"], b["id"], a["id"]])
        statuses = {r["step_id"]: r for r in body["results"]}
        self.assertEqual(statuses[c["id"]]["status"], "blocked")
        self.assertEqual([m["pos"] for m in statuses[c["id"]]["missing"]], [2])
        self.assertEqual(statuses[b["id"]]["status"], "blocked")
        self.assertEqual([m["pos"] for m in statuses[b["id"]]["missing"]], [1])
        self.assertEqual(statuses[a["id"]]["status"], "revealed")
        self.assertEqual(self.board_ids(code), [a["id"]])

        # 后续一组按顺序揭开 B、C
        body2 = self.ok_batch(code, [b["id"], c["id"]])
        self.assertEqual([r["status"] for r in body2["results"]], ["revealed", "revealed"])
        self.assertEqual(self.board_ids(code), [a["id"], b["id"], c["id"]])

    def test_batch_replay_is_idempotent(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 用 A", [a["id"]])
        bid = "replay-batch-0001"

        first = self.ok_batch(code, [a["id"], b["id"]], batch_id=bid)
        events_after_first = self.events(code)
        version_after_first = self.client.get(f"/api/boards/{code}").get_json()["version"]

        # 回包丢失后的原样重试：沿用当时结果，不产生任何新事件
        second = self.ok_batch(code, [a["id"], b["id"]], batch_id=bid)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["results"], first["results"])
        self.assertEqual(self.events(code), events_after_first)
        self.assertEqual(
            self.client.get(f"/api/boards/{code}").get_json()["version"],
            version_after_first,
        )
        # 讲师板书以当前状态为准
        self.assertEqual(
            [s["state"] for s in second["state"]["steps"]], ["revealed", "revealed"]
        )

    def test_batch_replay_after_other_window_collapsed_keeps_collapsed(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 用 A", [a["id"]])
        bid = "replay-batch-0002"

        first = self.ok_batch(code, [a["id"], b["id"]], batch_id=bid)
        self.assertEqual([r["status"] for r in first["results"]], ["revealed", "revealed"])

        # 另一窗口将 B 级联收起
        self.assertEqual(self.client.post(f"/api/steps/{b['id']}/collapse").status_code, 200)

        # 重试原组：B 仍保持收起；结果沿用当时（revealed），板书是当前状态
        second = self.ok_batch(code, [a["id"], b["id"]], batch_id=bid)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["results"], first["results"])
        states = {s["id"]: s["state"] for s in second["state"]["steps"]}
        self.assertEqual(states[b["id"]], "collapsed")
        self.assertEqual(states[a["id"]], "revealed")
        self.assertEqual(self.board_ids(code), [a["id"]])

    def test_batch_id_conflict_on_different_payload(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B")
        bid = "conflict-batch-01"
        self.ok_batch(code, [a["id"]], batch_id=bid)
        res = self.batch(code, [b["id"]], batch_id=bid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["error"], "batch_conflict")
        # 不同课堂复用同一 batch_id 也算冲突
        code2 = self.create_room()
        x = self.add_step(code2, "X")
        res2 = self.batch(code2, [x["id"]], batch_id=bid)
        self.assertEqual(res2.status_code, 409)

    def test_batch_validation_errors(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        # 缺 batch_id / 太短 / 非法字符
        self.assertEqual(
            self.client.post(
                f"/api/rooms/{code}/reveal-batch", json={"step_ids": [a["id"]]}
            ).status_code,
            400,
        )
        self.assertEqual(self.batch(code, [a["id"]], batch_id="short").status_code, 400)
        self.assertEqual(
            self.batch(code, [a["id"]], batch_id="bad batch id!").status_code, 400
        )
        # 空数组 / 未知步骤 / 其他课堂的步骤
        self.assertEqual(self.batch(code, []).status_code, 400)
        self.assertEqual(self.batch(code, [999999]).status_code, 400)
        other = self.create_room()
        x = self.add_step(other, "X")
        self.assertEqual(self.batch(code, [x["id"]]).status_code, 400)
        # 未知课堂
        self.assertEqual(self.batch("nope", [a["id"]]).status_code, 404)
        # 板书未被部分写入
        self.assertEqual(self.board_ids(code), [])

    def test_batch_already_revealed_emits_no_duplicate_event(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 用 A", [a["id"]])
        self.assertEqual(self.reveal(a["id"]).status_code, 200)
        before = len(self.events(code))

        body = self.ok_batch(code, [a["id"], b["id"]])
        self.assertEqual(
            [r["status"] for r in body["results"]], ["already_revealed", "revealed"]
        )
        new_events = self.events(code)[before:]
        self.assertEqual(len(new_events), 1)
        self.assertEqual(new_events[0]["payload"]["step_id"], b["id"])

    def test_batch_dedupes_repeated_ids_keeping_click_order(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 用 A", [a["id"]])
        body = self.ok_batch(code, [b["id"], a["id"], b["id"], a["id"]])
        # 去重后按点击顺序：B 先被拦（A 未公开），随后 A 揭开
        self.assertEqual([r["step_id"] for r in body["results"]], [b["id"], a["id"]])
        self.assertEqual(
            [r["status"] for r in body["results"]], ["blocked", "revealed"]
        )


class ResetAndEventsTests(ProofBoardTestBase):
    def test_reset_hides_all_but_keeps_content(self):
        code = self.create_room()
        a = self.add_step(code, "保留的内容")
        self.assertEqual(self.reveal(a["id"]).status_code, 200)
        self.assertEqual(self.board_ids(code), [a["id"]])

        res = self.client.post(f"/api/rooms/{code}/reset")
        self.assertEqual(res.status_code, 200)
        state = res.get_json()["state"]
        self.assertEqual(state["steps"][0]["state"], "hidden")
        self.assertEqual(state["steps"][0]["content"], "保留的内容")
        self.assertEqual(self.board_ids(code), [])

    def test_events_carry_monotonic_versions_and_post_op_snapshot(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        b = self.add_step(code, "B 用 A", [a["id"]])
        self.reveal(b["id"])  # 被拦
        self.reveal(a["id"])
        self.reveal(b["id"])
        self.client.post(f"/api/steps/{b['id']}/collapse")

        conn = db.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT seq, version, type, payload_json FROM events "
                "WHERE classroom_code = ? ORDER BY seq", (code,)
            ).fetchall()
        finally:
            conn.close()

        self.assertGreaterEqual(len(rows), 5)  # room_created + 2 add + 2 reveal + collapse
        versions = [r["version"] for r in rows]
        self.assertEqual(versions, sorted(versions))
        self.assertEqual(len(set(versions)), len(versions))  # 严格单调

        collapse_row = rows[-1]
        self.assertEqual(collapse_row["type"], "steps_collapsed")
        payload = json.loads(collapse_row["payload_json"])
        # 事件内嵌的就是“本次操作后”的公开快照：A 仍在，B 已收起
        self.assertEqual([s["id"] for s in payload["board"]["steps"]], [a["id"]])
        self.assertEqual(payload["version"], collapse_row["version"])

    def test_sse_first_frame_is_current_snapshot(self):
        code = self.create_room()
        a = self.add_step(code, "A")
        self.reveal(a["id"])

        resp = self.client.get(f"/api/stream/{code}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["Content-Type"])
        iterator = resp.response
        first_chunk = next(iterator)
        if isinstance(first_chunk, bytes):
            first_chunk = first_chunk.decode("utf-8")
        self.assertIn("event: snapshot", first_chunk)
        self.assertIn('"type": "snapshot"', first_chunk)
        self.assertIn("A", first_chunk)
        iterator.close()
        resp.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
