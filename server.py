"""Flask 应用：讲师页、学生观看页、JSON API 与 SSE 板书事件流。

启动（容器内）::

    gunicorn -w 1 -k gthread --threads 64 --timeout 3600 -b 0.0.0.0:8000 server:app

本地快速运行::

    DB_PATH=./data/board.db python server.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, Tuple

from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
)

from proofboard import db, logic


def _sse_message(event: str, data: Dict[str, Any], seq: int | None = None) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    lines = []
    if seq is not None:
        lines.append(f"id: {seq}")
    lines.append(f"event: {event}")
    # json.dumps 已转义换行，这里仍按行保护一次。
    for chunk in payload.split("\n"):
        lines.append(f"data: {chunk}")
    lines.append("")
    return "\n".join(lines) + "\n"


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or db.default_db_path()
    app.json.ensure_ascii = False  # API 直接返回可读中文

    db.ensure_demo(app.config["DB_PATH"])

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/teacher/<code>")
    def teacher_page(code: str):
        return render_template("teacher.html", code=code)

    @app.get("/student/<code>")
    def student_page(code: str):
        return render_template("student.html", code=code)

    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "service": "proof-board", "time": int(time.time())})

    # ------------------------------------------------------------------
    # 课堂管理
    # ------------------------------------------------------------------

    @app.get("/api/rooms")
    def list_rooms():
        conn = db.connect(app.config["DB_PATH"])
        try:
            rows = conn.execute(
                """
                SELECT c.code AS code, c.title AS title, c.version AS version,
                       c.created_at AS created_at,
                       (SELECT COUNT(*) FROM steps s
                          WHERE s.classroom_code = c.code) AS step_count,
                       (SELECT COUNT(*) FROM steps s
                          WHERE s.classroom_code = c.code
                            AND s.state = 'revealed') AS revealed_count
                FROM classrooms c
                ORDER BY c.created_at DESC, c.code ASC
                LIMIT 100
                """
            ).fetchall()
            return jsonify([dict(r) for r in rows])
        finally:
            conn.close()

    @app.post("/api/rooms")
    def create_room():
        body = request.get_json(silent=True) or {}
        title = body.get("title")
        sample = bool(body.get("sample", False))
        conn = db.connect(app.config["DB_PATH"])
        try:
            conn.execute("BEGIN IMMEDIATE")
            state, _payload = logic.create_room(conn, title=title, sample=sample)
            conn.commit()
        except logic.BoardError as exc:
            conn.rollback()
            return _error_response(exc)
        finally:
            conn.close()
        return jsonify({"ok": True, "state": state}), 201

    @app.get("/api/rooms/<code>")
    def get_room(code: str):
        conn = db.connect(app.config["DB_PATH"])
        try:
            try:
                return jsonify({"ok": True, "state": logic.teacher_state(conn, code)})
            except logic.RoomNotFound as exc:
                return jsonify({"ok": False, "error": "room_not_found", "message": str(exc)}), 404
        finally:
            conn.close()

    @app.get("/api/boards/<code>")
    def get_board(code: str):
        """学生端权威快照：只含当前公开的步骤与版本号。"""
        conn = db.connect(app.config["DB_PATH"])
        try:
            try:
                return jsonify(logic.public_snapshot(conn, code))
            except logic.RoomNotFound as exc:
                return jsonify({"error": "room_not_found", "message": str(exc)}), 404
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 步骤操作
    # ------------------------------------------------------------------

    @app.post("/api/rooms/<code>/steps")
    def add_step(code: str):
        body = request.get_json(silent=True) or {}
        return _run_mutation(
            lambda conn: logic.add_step(
                conn,
                code,
                body.get("content"),
                body.get("prereq_ids") or [],
            )
        )

    @app.post("/api/steps/<int:step_id>/reveal")
    def reveal_step(step_id: int):
        return _run_mutation(lambda conn: logic.reveal_step(conn, step_id))

    @app.post("/api/rooms/<code>/reveal-batch")
    def reveal_batch(code: str):
        """连点合发：一组“揭开此步”点击合并为一个请求。

        请求体 ``{"batch_id": "...", "step_ids": [..]}``；按数组顺序逐步处理，
        每步用处理到该步时的板书核对前提。整组只返回一份完整讲师板书；
        每次成功揭开各自产生一条事件，学生端按序收到每步公开板书。
        同一 batch_id 重试（回包丢失）时返回当时的结果与当前板书，不重复写入。
        """
        body = request.get_json(silent=True) or {}
        conn = db.connect(app.config["DB_PATH"])
        try:
            conn.execute("BEGIN IMMEDIATE")
            results, state, replayed = logic.reveal_batch(
                conn, code, body.get("batch_id"), body.get("step_ids")
            )
            conn.commit()
        except logic.BoardError as exc:
            conn.rollback()
            return _error_response(exc)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return jsonify(
            {
                "ok": True,
                "batch_id": body.get("batch_id"),
                "replayed": replayed,
                "results": results,
                "state": state,
            }
        )

    @app.post("/api/steps/<int:step_id>/collapse")
    def collapse_step(step_id: int):
        """点击“改写”时调用：先级联收起，再进入编辑表单。"""
        return _run_mutation(lambda conn: logic.collapse_for_rewrite(conn, step_id))

    @app.put("/api/steps/<int:step_id>")
    def update_step(step_id: int):
        body = request.get_json(silent=True) or {}
        return _run_mutation(
            lambda conn: logic.update_step(
                conn,
                step_id,
                body.get("content"),
                body.get("prereq_ids"),
            )
        )

    @app.post("/api/rooms/<code>/reset")
    def reset_room(code: str):
        return _run_mutation(lambda conn: logic.reset_room(conn, code))

    # ------------------------------------------------------------------
    # SSE：操作后快照流
    # ------------------------------------------------------------------

    @app.get("/api/stream/<code>")
    def stream(code: str):
        probe = db.connect(app.config["DB_PATH"])
        try:
            if logic.get_room(probe, code) is None:
                return jsonify({"error": "room_not_found"}), 404
        finally:
            probe.close()

        def event_generator():
            conn = db.connect(app.config["DB_PATH"])
            last_ping = time.monotonic()
            try:
                # 连接建立即下发当前权威板书 —— 断线重连靠这一帧追上现状。
                room = logic.require_room(conn, code)
                board = logic.public_snapshot(conn, code)
                last_seq = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS m FROM events "
                        "WHERE classroom_code = ?",
                        (code,),
                    ).fetchone()["m"]
                )
                bootstrap = {
                    "seq": last_seq,
                    "version": int(room["version"]),
                    "type": "snapshot",
                    "board": board,
                }
                yield _sse_message("snapshot", bootstrap, seq=last_seq)

                while True:
                    rows = conn.execute(
                        "SELECT seq, payload_json FROM events "
                        "WHERE classroom_code = ? AND seq > ? ORDER BY seq ASC",
                        (code, last_seq),
                    ).fetchall()
                    for row in rows:
                        last_seq = int(row["seq"])
                        payload = json.loads(row["payload_json"])
                        yield _sse_message("update", payload, seq=last_seq)

                    now = time.monotonic()
                    if now - last_ping >= 15.0:
                        yield ": ping\n\n"
                        last_ping = now
                    time.sleep(0.25)
            finally:
                conn.close()

        headers = {
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
        return Response(
            event_generator(),
            mimetype="text/event-stream",
            headers=headers,
        )

    # ------------------------------------------------------------------
    # 错误映射与事务包装
    # ------------------------------------------------------------------

    def _error_response(exc: logic.BoardError) -> Tuple[Any, int]:
        if isinstance(exc, logic.RevealBlocked):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "reveal_blocked",
                        "message": str(exc),
                        "missing": exc.missing,
                    }
                ),
                409,
            )
        if isinstance(exc, (logic.RoomNotFound, logic.StepNotFound)):
            return jsonify({"ok": False, "error": "not_found", "message": str(exc)}), 404
        if isinstance(exc, logic.BatchConflict):
            return (
                jsonify({"ok": False, "error": "batch_conflict", "message": str(exc)}),
                409,
            )
        if isinstance(exc, logic.CycleError):
            return jsonify({"ok": False, "error": "cycle", "message": str(exc)}), 400
        if isinstance(exc, logic.ValidationError):
            return jsonify({"ok": False, "error": "validation", "message": str(exc)}), 400
        return jsonify({"ok": False, "error": "bad_request", "message": str(exc)}), 400

    def _run_mutation(
        operation: Callable[[sqlite3.Connection], Tuple[Dict[str, Any], Dict[str, Any]]]
    ):
        conn = db.connect(app.config["DB_PATH"])
        try:
            conn.execute("BEGIN IMMEDIATE")
            state, payload = operation(conn)
            conn.commit()
        except logic.BoardError as exc:
            conn.rollback()
            return _error_response(exc)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return jsonify({"ok": True, "state": state, "event": payload})

    return app


app = create_app()


if __name__ == "__main__":
    # 本地直接运行：python server.py [--host 0.0.0.0] [--port 8000]
    # 也支持 PORT 环境变量；容器内使用 Dockerfile 中的 gunicorn 命令。
    import argparse

    parser = argparse.ArgumentParser(description="几何证明板书 Flask 服务")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()
    app.run(host=args.host, port=args.port, threaded=True, debug=False)
