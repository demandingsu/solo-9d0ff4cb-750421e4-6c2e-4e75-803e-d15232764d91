/* BoardSync 版本守卫的纯逻辑自测：
 *   node tests/test_sync.js
 * 覆盖：首帧接受、新版本渲染、同版本去重、迟到旧帧丢弃、重连快照追上、非法帧。
 */
"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const BoardSync = require(path.join(__dirname, "..", "static", "sync.js"));

function board(version, ids, title) {
  return {
    code: "TEST",
    title: title || "测试板书",
    version,
    steps: ids.map((id, i) => ({ id, pos: i + 1, content: "步骤" + id })),
  };
}
function msg(version, ids, seq) {
  return { version, seq: seq == null ? version : seq, type: "update", board: board(version, ids) };
}

let passed = 0;
function check(name, fn) {
  fn();
  passed += 1;
  console.log("  ✓ " + name);
}

// 1. 初始状态接受 v0 快照（例如课堂刚建好、板书为空）
check("首帧 v0 空板书被接受", () => {
  let s = BoardSync.createState();
  const r = BoardSync.acceptMessage(s, msg(0, []));
  assert.equal(r.applied, true);
  assert.equal(r.state.version, 0);
  assert.deepEqual(BoardSync.visibleStepIds(r.state.board), []);
  s = r.state;
});

// 2. 依次揭开 1、2：新版本逐帧应用
check("v1 -> v2 顺序更新逐帧应用", () => {
  let s = BoardSync.createState();
  s = BoardSync.acceptMessage(s, msg(1, [1])).state;
  assert.deepEqual(BoardSync.visibleStepIds(s.board), [1]);
  const r2 = BoardSync.acceptMessage(s, msg(2, [1, 2]));
  assert.equal(r2.applied, true);
  assert.deepEqual(BoardSync.visibleStepIds(r2.state.board), [1, 2]);
});

// 3. 核心场景：v3 是改写级联收起后的板书（只剩无关步骤 1、4）；
//    此时一个“迟到的 v2 旧帧”（仍含已收起的 2、3）必须被丢弃。
check("迟到的旧版本帧不能把已收起步骤放回来", () => {
  let s = BoardSync.createState();
  s = BoardSync.acceptMessage(s, msg(1, [1])).state;
  s = BoardSync.acceptMessage(s, msg(2, [1, 2, 3])).state;
  // 老师改写第 2 步 -> 级联收起 2、3，课堂到 v3，公开只剩 1
  const collapse = BoardSync.acceptMessage(s, msg(3, [1]));
  assert.equal(collapse.applied, true);
  s = collapse.state;
  assert.deepEqual(BoardSync.visibleStepIds(s.board), [1]);

  // 网络抖动后，一个迟到的 v2 帧抵达（内容是收起前的旧板书）
  const stale = BoardSync.acceptMessage(s, msg(2, [1, 2, 3], 20));
  assert.equal(stale.applied, false);
  assert.equal(stale.reason, "stale");
  // 状态与板书保持 v3，2、3 没有复活
  assert.equal(stale.state.version, 3);
  assert.deepEqual(BoardSync.visibleStepIds(stale.state.board), [1]);
});

// 4. 同版本重复帧（SSE 与轮询同时返回）不重复应用
check("同版本重复帧被去重", () => {
  let s = BoardSync.createState();
  s = BoardSync.acceptMessage(s, msg(4, [1, 2])).state;
  const dup = BoardSync.acceptMessage(s, msg(4, [1, 2]));
  assert.equal(dup.applied, false);
  assert.equal(dup.reason, "same");
});

// 5. 断线重连：新连接先收到当前权威快照 v9（可能跳过中间帧），直接追上
check("重连后当前快照（可跳版本）直接追上", () => {
  let s = BoardSync.createState();
  s = BoardSync.acceptMessage(s, msg(3, [1])).state; // 断线前停在 v3
  const reconnect = BoardSync.acceptMessage(s, msg(9, [1, 5, 6])); // 服务器当前 v9
  assert.equal(reconnect.applied, true);
  assert.deepEqual(BoardSync.visibleStepIds(reconnect.state.board), [1, 5, 6]);
});

// 6. 非法帧不改变状态
check("非法消息被拒绝", () => {
  let s = BoardSync.createState();
  s = BoardSync.acceptMessage(s, msg(1, [1])).state;
  for (const bad of [null, {}, { version: "x", board: { steps: [] } }, { version: 2 }]) {
    const r = BoardSync.acceptMessage(s, bad);
    assert.equal(r.applied, false);
    assert.equal(r.state, s);
  }
});

console.log("\nBoardSync: " + passed + " 组检查全部通过");
