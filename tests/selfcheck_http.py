#!/usr/bin/env python3
"""对正在运行的 Proof Board 服务做端到端关键功能自检（仅用 Python 标准库）。

用法：
    python3 tests/selfcheck_http.py [--base http://127.0.0.1:8000] [--demo-flow]

脚本会新建随机课堂，完整走查：
  健康检查 -> 录入步骤/前提 -> 缺前提拦截且板书不变 -> 按序揭开 ->
  SSE 逐操作收帧（版本单调、快照只含公开文字）-> 级联收起且无关步骤保留 ->
  改写保存 -> 拦截重揭 -> 按序恢复 -> 循环依赖拒绝 -> 重置 ->
  断线重连快照追上 ->
  连点合发（一组一请求、逐步事件帧、被拦续行）-> 丢回包后原组重试（幂等）。
加 --demo-flow 还会对固定示例课堂 demo 走一遍完整揭开并重置（会清空 demo 板书）。
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPConnection
from typing import Any, Dict, List, Optional, Tuple


class CheckRunner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[str] = []

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed.append(f"{name} {detail}".strip())
            print(f"  FAIL  {name}  {detail}")

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")

    def summary(self) -> int:
        print(f"\n结果：{self.passed} 通过，{len(self.failed)} 失败")
        for f in self.failed:
            print("  - " + f)
        return 1 if self.failed else 0


class HttpClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        if "://" not in self.base:
            self.base = "http://" + self.base

    def request(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Any]:
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return resp.status, (json.loads(raw) if raw else None)
                return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
            if "application/json" in ctype:
                try:
                    return exc.code, json.loads(raw)
                except json.JSONDecodeError:
                    return exc.code, {"raw": raw}
            return exc.code, raw

    def drop_reply(self, path: str, body: Dict[str, Any]) -> None:
        """把请求完整发出后立刻断开连接、不读回包 —— 模拟“回包丢失”。

        服务器（gunicorn 线程 worker）会照常把请求处理并提交完，
        只在写响应时发现客户端已走；客户端侧则完全不知道结果。
        """
        from urllib.parse import urlparse

        parsed = urlparse(self.base)
        conn = http.client.HTTPConnection(
            parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=15
        )
        try:
            conn.request(
                "POST",
                path,
                body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        finally:
            conn.close()  # 不调用 getresponse()：回包丢失


class SSEReader(threading.Thread):
    """后台读取 SSE 流，按事件帧解析 JSON。"""

    def __init__(self, base: str, path: str) -> None:
        super().__init__(daemon=True)
        from urllib.parse import urlparse

        parsed = urlparse(base)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        self.path = path
        self.events: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.status: Optional[int] = None
        self._conn: Optional[HTTPConnection] = None
        self._stop_evt = threading.Event()
        self.started = threading.Event()

    def run(self) -> None:
        try:
            self._conn = HTTPConnection(self.host, self.port, timeout=None)
            self._conn.request("GET", self.path, headers={"Accept": "text/event-stream"})
            resp = self._conn.getresponse()
            self.status = resp.status
            self.started.set()
            event_name: Optional[str] = None
            data_lines: List[str] = []
            event_id: Optional[str] = None

            def flush() -> None:
                nonlocal event_name, data_lines, event_id
                if data_lines:
                    try:
                        data = json.loads("\n".join(data_lines))
                    except json.JSONDecodeError:
                        data = {"_raw": "\n".join(data_lines)}
                    with self.lock:
                        self.events.append(
                            {"event": event_name, "id": event_id, "data": data}
                        )
                event_name = None
                data_lines = []
                event_id = None

            while not self._stop_evt.is_set():
                try:
                    line = resp.readline()
                except (socket.timeout, OSError):
                    break
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if text == "":
                    flush()
                elif text.startswith(":"):
                    continue  # 心跳注释
                elif text.startswith("event:"):
                    event_name = text[6:].strip()
                elif text.startswith("id:"):
                    event_id = text[3:].strip()
                elif text.startswith("data:"):
                    data_lines.append(text[5:].lstrip())
        except Exception as exc:  # 连接异常不应让自检线程崩溃
            with self.lock:
                self.events.append({"event": "_error", "data": {"message": str(exc)}})
        finally:
            self.started.set()
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass

    def stop_reader(self) -> None:
        self._stop_evt.set()
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self.join(timeout=5)

    def snapshot_event(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            for ev in self.events:
                if ev["event"] == "snapshot":
                    return ev
        return None

    def wait_event(
        self, predicate, timeout: float = 12.0
    ) -> Optional[Dict[str, Any]]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                for ev in self.events:
                    if predicate(ev):
                        return ev
            time.sleep(0.1)
        return None

    def update_events(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [e for e in self.events if e["event"] == "update"]


def wait_for(reader: SSEReader, predicate, timeout: float = 12.0):
    return reader.wait_event(predicate, timeout)


def run(base: str, demo_flow: bool) -> int:
    r = CheckRunner()
    cli = HttpClient(base)
    ts = str(int(time.time()))

    r.section("0. 健康检查与首页")
    status, health = cli.request("GET", "/api/health")
    r.check("GET /api/health 200", status == 200 and health.get("ok") is True,
            f"status={status} body={health}")
    status, _ = cli.request("GET", "/")
    r.check("首页可访问", status == 200, f"status={status}")
    status, demo = cli.request("GET", "/api/rooms/demo")
    r.check("内置 demo 课堂存在且有 6 个示例步骤",
            status == 200 and len(demo["state"]["steps"]) == 6,
            f"status={status}")

    r.section("1. 创建随机自检课堂")
    code = f"SC{ts[-6:]}"
    status, created = cli.request("POST", "/api/rooms",
                                  {"title": "自检课堂 " + ts, "sample": False})
    r.check("创建课堂 201", status == 201 and created.get("ok"), f"status={status} body={created}")
    code = created["state"]["code"]
    r.check("课堂码非空", bool(code))

    r.section("2. 录入步骤与前提")
    _, a = cli.request("POST", f"/api/rooms/{code}/steps",
                       {"content": "A 已知条件（自检）", "prereq_ids": []})
    a_step = a["state"]["steps"][-1]
    _, b = cli.request("POST", f"/api/rooms/{code}/steps",
                       {"content": "B 推导，用到 A（自检）", "prereq_ids": [a_step["id"]]})
    b_step = b["state"]["steps"][-1]
    _, c = cli.request("POST", f"/api/rooms/{code}/steps",
                       {"content": "C 推导，用到 B（自检）", "prereq_ids": [b_step["id"]]})
    c_step = c["state"]["steps"][-1]
    _, d = cli.request("POST", f"/api/rooms/{code}/steps",
                       {"content": "D 无关独立事实（自检）", "prereq_ids": []})
    d_step = d["state"]["steps"][-1]
    r.check("录入 4 个步骤", len(d["state"]["steps"]) == 4,
            f"实际 {len(d['state']['steps'])} 步")

    status, bad = cli.request("POST", f"/api/rooms/{code}/steps",
                              {"content": "坏前提", "prereq_ids": [999999]})
    r.check("不存在的前提被 400 拒绝", status == 400 and bad.get("error") == "validation",
            f"status={status} body={bad}")

    r.section("3. 缺前提拦截：提示缺哪步，板书照旧")
    status, blocked_c = cli.request("POST", f"/api/steps/{c_step['id']}/reveal")
    r.check("揭开 C（缺 B）返回 409", status == 409 and blocked_c.get("error") == "reveal_blocked",
            f"status={status} body={blocked_c}")
    missing_pos = [m["pos"] for m in blocked_c.get("missing", [])]
    r.check("missing 列出第 2 步 B", missing_pos == [2], f"missing={missing_pos}")

    status, blocked_b = cli.request("POST", f"/api/steps/{b_step['id']}/reveal")
    r.check("揭开 B（缺 A）返回 409 且列出第 1 步",
            status == 409 and [m["pos"] for m in blocked_b.get("missing", [])] == [1],
            f"body={blocked_b}")

    _, board0 = cli.request("GET", f"/api/boards/{code}")
    r.check("拦截后公开板书仍为空", board0["steps"] == [], f"steps={board0['steps']}")

    r.section("4. 按顺序揭开 + SSE 逐操作跟进")
    reader = SSEReader(base, f"/api/stream/{code}")
    reader.start()
    snap = wait_for(reader, lambda e: e["event"] == "snapshot", timeout=10)
    r.check("SSE 连接首帧为 snapshot", snap is not None and snap["data"]["board"]["code"] == code,
            f"status={reader.status}")
    if snap:
        r.check("首帧快照为当前板书（空）", snap["data"]["board"]["steps"] == [])

    for sid, name in ((a_step["id"], "A"), (b_step["id"], "B"), (c_step["id"], "C"), (d_step["id"], "D")):
        status, _ = cli.request("POST", f"/api/steps/{sid}/reveal")
        r.check(f"揭开 {name} 成功", status == 200, f"status={status}")
        time.sleep(0.55)  # 等待服务器 0.25s 轮询把事件推出来

    updates = reader.update_events()
    r.check("SSE 收到至少 4 条 update", len(updates) >= 4, f"收到 {len(updates)} 条")
    versions = [u["data"].get("version") for u in updates]
    r.check("update 版本号单调递增", versions == sorted(versions) and len(set(versions)) == len(versions),
            f"versions={versions}")
    last_board = updates[-1]["data"]["board"] if updates else None
    r.check("最后一帧板书含全部 4 步且只有公开文字",
            last_board is not None and [s["id"] for s in last_board["steps"]]
            == [a_step["id"], b_step["id"], c_step["id"], d_step["id"]],
            f"board={[s['id'] for s in (last_board or {}).get('steps', [])]}")
    r.check("每帧内嵌快照版本与帧版本一致",
            all(u["data"]["board"]["version"] == u["data"]["version"] for u in updates))

    r.section("5. 改写 B：级联收起 B、C、E 类下游，无关 A/D 保留")
    status, col = cli.request("POST", f"/api/steps/{b_step['id']}/collapse")
    r.check("collapse 接口 200", status == 200, f"status={status} body={col}")
    collapsed = set(col["event"]["collapsed_ids"])
    r.check("收起集合 = {B, C}（C 直接用 B）",
            collapsed == {b_step["id"], c_step["id"]}, f"collapsed={collapsed}")

    ev = wait_for(reader, lambda e: e["event"] == "update"
                  and e["data"].get("type") == "steps_collapsed", timeout=10)
    r.check("SSE 推送 steps_collapsed 事件", ev is not None)
    if ev:
        ids_after = [s["id"] for s in ev["data"]["board"]["steps"]]
        r.check("收起事件快照只剩 A、D", ids_after == [a_step["id"], d_step["id"]],
                f"ids={ids_after}")
        text = json.dumps(ev["data"]["board"], ensure_ascii=False)
        r.check("收起事件快照不含 B/C 旧文字", "B 推导" not in text and "C 推导" not in text)

    _, board_after = cli.request("GET", f"/api/boards/{code}")
    r.check("REST 权威板书同样只剩 A、D",
            [s["id"] for s in board_after["steps"]] == [a_step["id"], d_step["id"]])

    r.section("6. 保存改写（含依赖调整）与循环拒绝")
    status, upd = cli.request("PUT", f"/api/steps/{b_step['id']}",
                              {"content": "B 改写后的新推导（自检）",
                               "prereq_ids": [a_step["id"]]})
    r.check("保存改写 200", status == 200, f"status={status} body={upd}")
    r.check("保存后 B/C 仍为收起状态",
            set(upd["event"]["collapsed_ids"]) == {b_step["id"], c_step["id"]})

    status, cyc = cli.request("PUT", f"/api/steps/{a_step['id']}",
                              {"content": "A 被改成环", "prereq_ids": [c_step["id"]]})
    r.check("制造循环依赖被 400 拒绝", status == 400 and cyc.get("error") == "cycle",
            f"status={status} body={cyc}")
    _, state_a = cli.request("GET", f"/api/rooms/{code}")
    a_now = next(s for s in state_a["state"]["steps"] if s["id"] == a_step["id"])
    r.check("循环拒绝后 A 内容/依赖回滚", a_now["content"] == "A 已知条件（自检）"
            and a_now["prereq_ids"] == [], f"a={a_now}")

    r.section("7. 重新逐步揭开：先拦 C，再 B，再 C")
    status, blocked_c2 = cli.request("POST", f"/api/steps/{c_step['id']}/reveal")
    r.check("B 收起时揭开 C 仍被拦且缺第 2 步",
            status == 409 and [m["pos"] for m in blocked_c2.get("missing", [])] == [2],
            f"body={blocked_c2}")
    status, _ = cli.request("POST", f"/api/steps/{b_step['id']}/reveal")
    r.check("重新揭开改写后的 B 成功（前提 A 一直公开）", status == 200, f"status={status}")
    _, board_b_new = cli.request("GET", f"/api/boards/{code}")
    r.check("学生板书出现 B 的新文字",
            any("B 改写后的新推导" in s["content"] for s in board_b_new["steps"]))
    status, _ = cli.request("POST", f"/api/steps/{c_step['id']}/reveal")
    r.check("随后揭开 C 成功", status == 200, f"status={status}")
    _, board_final = cli.request("GET", f"/api/boards/{code}")
    r.check("最终板书按序号顺序为 A,B(新文),C,D",
            [s["id"] for s in board_final["steps"]]
            == [a_step["id"], b_step["id"], c_step["id"], d_step["id"]],
            f"ids={[s['id'] for s in board_final['steps']]}")

    r.section("8. 断线重连追上当前板书")
    reader.stop_reader()
    reconnect = SSEReader(base, f"/api/stream/{code}")
    reconnect.start()
    rsnap = wait_for(reconnect, lambda e: e["event"] == "snapshot", timeout=10)
    r.check("新 SSE 连接立即收到 snapshot", rsnap is not None)
    if rsnap:
        r.check("重连快照版本等于当前 REST 版本",
                rsnap["data"]["version"] == board_final["version"],
                f"sse_v={rsnap['data']['version']} rest_v={board_final['version']}")
        r.check("重连快照与当前权威板书一致",
                [s["id"] for s in rsnap["data"]["board"]["steps"]]
                == [s["id"] for s in board_final["steps"]])
    reconnect.stop_reader()

    r.section("9. 重置整板")
    status, reset = cli.request("POST", f"/api/rooms/{code}/reset")
    r.check("reset 200", status == 200, f"status={status}")
    _, board_reset = cli.request("GET", f"/api/boards/{code}")
    r.check("重置后公开板书为空", board_reset["steps"] == [])
    states = {s["id"]: s["state"] for s in reset["state"]["steps"]}
    r.check("所有步骤状态为 hidden", all(v == "hidden" for v in states.values()), f"states={states}")

    r.section("10. 连点合发：一组一请求、逐步事件帧、被拦续行")
    status, created_b = cli.request("POST", "/api/rooms", {"title": "批量自检 " + ts})
    bcode = created_b["state"]["code"]
    bids: Dict[str, int] = {}
    _, resp = cli.request("POST", f"/api/rooms/{bcode}/steps", {"content": "批A 已知", "prereq_ids": []})
    bids["a"] = resp["state"]["steps"][-1]["id"]
    _, resp = cli.request("POST", f"/api/rooms/{bcode}/steps", {"content": "批B 用A", "prereq_ids": [bids["a"]]})
    bids["b"] = resp["state"]["steps"][-1]["id"]
    _, resp = cli.request("POST", f"/api/rooms/{bcode}/steps", {"content": "批C 用B", "prereq_ids": [bids["b"]]})
    bids["c"] = resp["state"]["steps"][-1]["id"]
    _, resp = cli.request("POST", f"/api/rooms/{bcode}/steps", {"content": "批D 独立", "prereq_ids": []})
    bids["d"] = resp["state"]["steps"][-1]["id"]

    reader_b = SSEReader(base, f"/api/stream/{bcode}")
    reader_b.start()
    wait_for(reader_b, lambda e: e["event"] == "snapshot", timeout=10)

    batch_id_1 = f"selfcheck-{ts}-chain"
    status, bout = cli.request("POST", f"/api/rooms/{bcode}/reveal-batch",
                               {"batch_id": batch_id_1,
                                "step_ids": [bids["a"], bids["b"], bids["c"], bids["d"]]})
    r.check("连点 4 步合成一个请求且全部揭开",
            status == 200 and [x["status"] for x in bout["results"]] == ["revealed"] * 4,
            f"status={status} body={bout}")
    r.check("整组返回一份完整讲师板书（4 步全公开）",
            bout is not None and [s["state"] for s in bout["state"]["steps"]] == ["revealed"] * 4)
    r.check("首次处理 replayed=false", bout is not None and bout.get("replayed") is False)

    last_frame = wait_for(
        reader_b,
        lambda e: e["event"] == "update" and len(e["data"].get("board", {}).get("steps", [])) == 4,
        timeout=10,
    )
    r.check("学生端按序收到该组每一步的公开板书（末帧含 4 步）", last_frame is not None)
    b_updates = [u for u in reader_b.update_events() if u["data"].get("type") == "step_revealed"]
    r.check("每次成功揭开各一帧（共 4 帧 step_revealed）", len(b_updates) == 4,
            f"收到 {len(b_updates)} 帧")
    if len(b_updates) == 4:
        sizes = [len(u["data"]["board"]["steps"]) for u in b_updates]
        r.check("帧内板书逐步增长 1→2→3→4", sizes == [1, 2, 3, 4], f"sizes={sizes}")
        vers = [u["data"]["version"] for u in b_updates]
        r.check("帧版本严格单调", vers == sorted(vers) and len(set(vers)) == 4, f"versions={vers}")
    reader_b.stop_reader()

    # 被拦步骤不中断同组后续点击
    _, resp = cli.request("POST", f"/api/rooms/{bcode}/steps", {"content": "批E 用C", "prereq_ids": [bids["c"]]})
    bids["e"] = resp["state"]["steps"][-1]["id"]
    cli.request("POST", f"/api/rooms/{bcode}/reset")
    status, bout2 = cli.request("POST", f"/api/rooms/{bcode}/reveal-batch",
                                {"batch_id": f"selfcheck-{ts}-reverse",
                                 "step_ids": [bids["e"], bids["c"], bids["a"]]})
    statuses2 = {x["step_id"]: x for x in bout2["results"]}
    r.check("倒序连点：E、C 被拦且指出缺哪步，A 照常揭开",
            status == 200
            and statuses2[bids["e"]]["status"] == "blocked"
            and [m["pos"] for m in statuses2[bids["e"]]["missing"]] == [3]
            and statuses2[bids["c"]]["status"] == "blocked"
            and statuses2[bids["a"]]["status"] == "revealed",
            f"status={status} results={bout2.get('results') if bout2 else None}")
    _, board_b = cli.request("GET", f"/api/boards/{bcode}")
    r.check("被拦后板书只含成功揭开的 A", [s["id"] for s in board_b["steps"]] == [bids["a"]])

    r.section("11. 丢回包后原组重试：幂等 + 他端收起不复活")
    status, created_c = cli.request("POST", "/api/rooms", {"title": "重试自检 " + ts})
    ccode = created_c["state"]["code"]
    _, resp = cli.request("POST", f"/api/rooms/{ccode}/steps", {"content": "试A 已知", "prereq_ids": []})
    ca = resp["state"]["steps"][-1]["id"]
    _, resp = cli.request("POST", f"/api/rooms/{ccode}/steps", {"content": "试B 用A", "prereq_ids": [ca]})
    cb = resp["state"]["steps"][-1]["id"]
    _, room_c0 = cli.request("GET", f"/api/rooms/{ccode}")
    v0 = room_c0["state"]["version"]

    batch_id_2 = f"selfcheck-{ts}-lost"
    payload2 = {"batch_id": batch_id_2, "step_ids": [ca, cb]}
    cli.drop_reply(f"/api/rooms/{ccode}/reveal-batch", payload2)
    time.sleep(1.2)  # 等服务器把已收到的请求处理并提交完

    _, room_c1 = cli.request("GET", f"/api/rooms/{ccode}")
    r.check("回包虽丢，服务器已处理该组（版本 +2）",
            room_c1["state"]["version"] == v0 + 2,
            f"v0={v0} v1={room_c1['state']['version']}")

    status, retry1 = cli.request("POST", f"/api/rooms/{ccode}/reveal-batch", payload2)
    r.check("原组重试 200 且 replayed=true",
            status == 200 and retry1.get("replayed") is True,
            f"status={status} body={retry1}")
    r.check("重试沿用当时的结果（两步均 revealed）",
            retry1 is not None and [x["status"] for x in retry1["results"]] == ["revealed", "revealed"])
    _, room_c2 = cli.request("GET", f"/api/rooms/{ccode}")
    r.check("重试没有产生任何新写入（版本不变）",
            room_c2["state"]["version"] == v0 + 2,
            f"version={room_c2['state']['version']}")

    # 另一窗口将其中一步收起，再次重试后它仍收着
    status, _ = cli.request("POST", f"/api/steps/{cb}/collapse")
    r.check("另一窗口收起 B 成功", status == 200, f"status={status}")
    status, retry2 = cli.request("POST", f"/api/rooms/{ccode}/reveal-batch", payload2)
    r.check("收起后再次重试仍 replayed=true", status == 200 and retry2.get("replayed") is True)
    states_c = {s["id"]: s["state"] for s in retry2["state"]["steps"]}
    r.check("重试后 B 仍保持收起、A 仍公开（当前板书为准）",
            states_c.get(cb) == "collapsed" and states_c.get(ca) == "revealed",
            f"states={states_c}")
    _, board_c = cli.request("GET", f"/api/boards/{ccode}")
    r.check("学生板书只剩 A", [s["id"] for s in board_c["steps"]] == [ca])

    # 同一 batch_id 换内容 -> 409 冲突
    status, conflict = cli.request("POST", f"/api/rooms/{ccode}/reveal-batch",
                                   {"batch_id": batch_id_2, "step_ids": [ca]})
    r.check("同 batch_id 不同内容被 409 拒绝",
            status == 409 and conflict.get("error") == "batch_conflict",
            f"status={status} body={conflict}")

    cli.request("POST", f"/api/rooms/{bcode}/reset")
    cli.request("POST", f"/api/rooms/{ccode}/reset")

    if demo_flow:
        r.section("12. demo 示例课堂完整走查（结束后重置）")
        _, demo_state = cli.request("GET", "/api/rooms/demo")
        demo_steps = demo_state["state"]["steps"]
        ok_all = True
        detail = ""
        for s in demo_steps:
            st, body = cli.request("POST", f"/api/steps/{s['id']}/reveal")
            if st != 200:
                ok_all = False
                detail = f"第{s['pos']}步揭开失败 status={st} body={body}"
                break
            time.sleep(0.15)
        r.check("demo 按录入顺序可全部揭开（依赖图合法）", ok_all, detail)
        _, demo_board = cli.request("GET", "/api/boards/demo")
        r.check("demo 最终公开 6 步且含结论",
                len(demo_board["steps"]) == 6
                and any("∠B = ∠C" in s["content"] for s in demo_board["steps"]))
        cli.request("POST", "/api/rooms/demo/reset")
        _, demo_after = cli.request("GET", "/api/boards/demo")
        r.check("demo 走查后已重置为空白板书", demo_after["steps"] == [])

    print(f"\n自检课堂码：{code}（数据保留在服务器 SQLite 中，可在首页课堂列表查看）")
    return r.summary()


def main() -> int:
    parser = argparse.ArgumentParser(description="Proof Board HTTP 端到端自检")
    parser.add_argument("--base", default=__import__("os").environ.get("SELFCHECK_BASE",
                                                                      "http://127.0.0.1:8000"))
    parser.add_argument("--demo-flow", action="store_true", help="同时对 demo 课堂做完整揭开/重置")
    args = parser.parse_args()
    try:
        return run(args.base, args.demo_flow)
    except ConnectionError as exc:
        print(f"无法连接服务器 {args.base}：{exc}\n请先启动服务（docker compose up --build 或 python server.py）。")
        return 2


if __name__ == "__main__":
    sys.exit(main())
