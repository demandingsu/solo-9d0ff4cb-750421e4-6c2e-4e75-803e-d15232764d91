/* DOM 级冒烟：用 jsdom 挂载真实的 /static/*.js 与服务器真实 API，
 * 验证讲师点击流程与学生端差量渲染 + 版本守卫的接线。
 *
 * 前置：先启动服务（默认 http://127.0.0.1:8000，可用 SMOKE_BASE 覆盖），
 * 并在 tests/ 下安装可选依赖：`npm install jsdom`（或用 NODE_PATH 指向
 * 已安装 jsdom 的 node_modules）。
 * 运行：node tests/dom_smoke.cjs
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const BASE = process.env.SMOKE_BASE || "http://127.0.0.1:8000";
const STATIC = path.join(__dirname, "..", "static");
let passed = 0;
const failures = [];

function check(name, cond, detail) {
  if (cond) { passed++; console.log("  PASS  " + name); }
  else { failures.push(name + (detail ? " :: " + detail : "")); console.log("  FAIL  " + name + (detail ? " :: " + detail : "")); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(method, path, body) {
  const res = await fetch(BASE + path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  let json = null;
  try { json = await res.json(); } catch {}
  return { status: res.status, json };
}

class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.handlers = {};
    FakeEventSource.last = this;
  }
  addEventListener(type, fn) {
    (this.handlers[type] ||= []).push(fn);
  }
  dispatch(type, data) {
    for (const fn of this.handlers[type] || []) fn({ data: JSON.stringify(data) });
  }
  close() {}
}
FakeEventSource.CONNECTING = 0;
FakeEventSource.OPEN = 1;
FakeEventSource.CLOSED = 2;

async function mountPage(pathname, code, jsFiles, { sse = false } = {}) {
  const htmlRes = await fetch(BASE + pathname);
  const html = await htmlRes.text();
  const dom = new JSDOM(html, {
    url: BASE + pathname,
    runScripts: "outside-only",
    pretendToBeVisual: true,
  });
  const { window } = dom;
  // 让页面脚本里的相对 fetch 走到真实服务器
  window.fetch = (input, init) => {
    const u = typeof input === "string" ? new URL(input, window.location.href).href : input.url;
    return fetch(u, init);
  };
  window.setInterval = () => 0; // 关闭轮询定时器，避免测试期间干扰
  if (sse) window.EventSource = FakeEventSource;
  window.ROOM_CODE = code;
  for (const f of jsFiles) {
    window.eval(fs.readFileSync(`${STATIC}/${f}`, "utf8"));
  }
  return dom;
}

function click(el) {
  el.dispatchEvent(new (el.ownerDocument.defaultView.MouseEvent)("click", { bubbles: true, cancelable: true }));
}

async function main() {
  // ---------------------------------------------------------------
  console.log("=== A. 学生页 DOM 接线 + 旧帧守卫 ===");
  const sCode = "DOMS" + Date.now().toString().slice(-6);
  // 直接用 API 建房间（通过服务器）
  {
    const r = await api("POST", "/api/rooms", { title: "DOM 学生冒烟", code: undefined });
    // 服务端忽略 code 字段，返回随机码；改用返回码
    var sRoom = r.json.state.code;
  }
  // 上面的 sCode 未被使用，改为使用服务端返回码
  const codeS = sRoom;
  const a = (await api("POST", `/api/rooms/${codeS}/steps`, { content: "DOM-A 第一步", prereq_ids: [] })).json.state.steps.at(-1);
  const b = (await api("POST", `/api/rooms/${codeS}/steps`, { content: "DOM-B 第二步用 A", prereq_ids: [a.id] })).json.state.steps.at(-1);
  await api("POST", `/api/steps/${a.id}/reveal`);
  await api("POST", `/api/steps/${b.id}/reveal`);
  const boardNow = (await api("GET", `/api/boards/${codeS}`)).json;

  const sDom = await mountPage(`/student/${codeS}`, codeS, ["sync.js", "student.js"], { sse: true });
  const sDoc = sDom.window.document;
  await sleep(700); // 等待首屏 poll 渲染

  let items = sDoc.querySelectorAll("#board-steps .chalk-step");
  check("学生页首屏渲染 2 个公开步骤", items.length === 2, `got ${items.length}`);
  check("渲染文本来自服务器快照", sDoc.querySelector("#board-steps").textContent.includes("DOM-B 第二步用 A"));
  check("空提示在有步骤时隐藏", sDoc.getElementById("board-empty").hidden === true);
  check("连接状态进入 live", sDoc.getElementById("conn-text").textContent.includes("同步"),
    sDoc.getElementById("conn-text").textContent);

  const es = FakeEventSource.last;
  check("学生页建立了 EventSource", !!es && es.url.includes(`/api/stream/${codeS}`), es && es.url);

  // 模拟 v6：老师改写 B 并级联收起 -> 公开只剩 A
  const vCollapse = boardNow.version + 1;
  es.dispatch("update", {
    version: vCollapse, seq: 9001, type: "steps_collapsed",
    board: { code: codeS, title: "DOM 学生冒烟", version: vCollapse,
      steps: [{ id: a.id, pos: 1, content: "DOM-A 第一步" }] },
  });
  await sleep(30);
  const bNode = sDoc.querySelector(`.chalk-step[data-id="${b.id}"]`);
  check("收起帧到达后 B 节点进入 leaving 动画", !!bNode && bNode.classList.contains("leaving"));
  await sleep(320);
  check("动画结束后 B 节点移除，只剩 A",
    sDoc.querySelectorAll("#board-steps .chalk-step").length === 1 &&
    !!sDoc.querySelector(`.chalk-step[data-id="${a.id}"]`));

  // 迟到的旧帧（v=boardNow.version，含 A、B）必须被版本守卫丢弃
  es.dispatch("update", { version: boardNow.version, seq: 9000, type: "update", board: boardNow });
  await sleep(100);
  check("迟到旧帧不会让 B 复活", !sDoc.querySelector(`.chalk-step[data-id="${b.id}"]`) &&
    sDoc.querySelectorAll("#board-steps .chalk-step").length === 1);

  // 更新的一帧重新公开 B -> 重新创建节点
  const vRedo = vCollapse + 1;
  es.dispatch("update", {
    version: vRedo, seq: 9002, type: "update",
    board: { code: codeS, title: "DOM 学生冒烟", version: vRedo,
      steps: [
        { id: a.id, pos: 1, content: "DOM-A 第一步" },
        { id: b.id, pos: 2, content: "DOM-B 改写后" },
      ] },
  });
  await sleep(100);
  const bAgain = sDoc.querySelector(`.chalk-step[data-id="${b.id}"]`);
  check("新版本帧可重新渲染 B（含新文字）", !!bAgain && bAgain.textContent.includes("DOM-B 改写后"),
    bAgain && bAgain.textContent.slice(0, 60));
  sDom.window.close();

  // ---------------------------------------------------------------
  console.log("\n=== B. 讲师页点击流程（拦截提示 / 揭开 / 改写 / 保存 / 重揭 / 录入）===");
  const tRoom = (await api("POST", "/api/rooms", { title: "DOM 讲师冒烟" })).json.state.code;
  const A = (await api("POST", `/api/rooms/${tRoom}/steps`, { content: "T-A 已知", prereq_ids: [] })).json.state.steps.at(-1);
  const B = (await api("POST", `/api/rooms/${tRoom}/steps`, { content: "T-B 用 A", prereq_ids: [A.id] })).json.state.steps.at(-1);
  const C = (await api("POST", `/api/rooms/${tRoom}/steps`, { content: "T-C 用 B", prereq_ids: [B.id] })).json.state.steps.at(-1);

  const tDom = await mountPage(`/teacher/${tRoom}`, tRoom, ["teacher.js"]);
  const tDoc = tDom.window.document;
  await sleep(700);

  check("讲师页渲染 3 张步骤卡片", tDoc.querySelectorAll("#step-list .step-card").length === 3);
  check("录入表单列出 3 个前提复选框",
    tDoc.querySelectorAll('#add-prereqs input[name="new-prereq"]').length === 3);
  check("标题来自服务器", tDoc.getElementById("room-title").textContent === "DOM 讲师冒烟",
    tDoc.getElementById("room-title").textContent);

  // 点击 C 的揭开 -> 409 -> 卡片内出现缺失提示（第 2 步）
  const cardC = tDoc.querySelector(`.step-card[data-id="${C.id}"]`);
  click(cardC.querySelector('button[data-act="reveal"]'));
  await sleep(700);
  const fbC = cardC.querySelector("[data-role=feedback]");
  check("缺前提时卡片内显示 missing-box", !!fbC && fbC.querySelector(".missing-box"), fbC && fbC.innerHTML.slice(0, 120));
  check("缺失提示点名第 2 步", fbC && fbC.textContent.includes("第 2 步"));
  const boardEmpty = (await api("GET", `/api/boards/${tRoom}`)).json;
  check("拦截后服务器板书仍为空", boardEmpty.steps.length === 0);

  // 依次揭开 A、B
  click(tDoc.querySelector(`.step-card[data-id="${A.id}"] button[data-act="reveal"]`));
  await sleep(700);
  check("A 揭开后徽章为已公开",
    tDoc.querySelector(`.step-card[data-id="${A.id}"] .badge`).textContent.includes("已公开"));
  click(tDoc.querySelector(`.step-card[data-id="${B.id}"] button[data-act="reveal"]`));
  await sleep(700);
  check("A 公开后 B 可揭开",
    tDoc.querySelector(`.step-card[data-id="${B.id}"] .badge`).textContent.includes("已公开"));

  // 改写 B -> 级联收起（B、C），进入编辑表单
  click(tDoc.querySelector(`.step-card[data-id="${B.id}"] button[data-act="edit"]`));
  await sleep(800);
  const cardB = tDoc.querySelector(`.step-card[data-id="${B.id}"]`);
  const ta = cardB.querySelector('textarea[name=content]');
  check("点改写后出现预填正文的编辑框", !!ta && ta.value === "T-B 用 A", ta && ta.value);
  check("编辑表单显示级联说明", !!cardB.querySelector(".cascade-note"));
  const states1 = (await api("GET", `/api/rooms/${tRoom}`)).json.state.steps;
  check("服务器状态：B、C 均为 collapsed，A 仍 revealed",
    states1.find((s) => s.id === B.id).state === "collapsed" &&
    states1.find((s) => s.id === C.id).state === "collapsed" &&
    states1.find((s) => s.id === A.id).state === "revealed");

  // 保存新正文
  ta.value = "T-B 改写后的内容";
  click(cardB.querySelector('button[data-act="save-edit"]'));
  await sleep(800);
  const cardB2 = tDoc.querySelector(`.step-card[data-id="${B.id}"]`);
  check("保存后退出编辑态并显示新正文",
    !cardB2.querySelector("textarea") && cardB2.querySelector(".step-content").textContent.includes("T-B 改写后的内容"),
    cardB2.querySelector(".step-content") && cardB2.querySelector(".step-content").textContent);
  check("保存后 B 徽章为待重揭(collapsed)", cardB2.querySelector(".badge").textContent.includes("待重揭"));

  // C 重揭被拦（B collapsed），然后 B、C 依次恢复
  click(tDoc.querySelector(`.step-card[data-id="${C.id}"] button[data-act="reveal"]`));
  await sleep(700);
  check("B 收起时 C 揭开被拦并提示第 2 步",
    !!tDoc.querySelector(`.step-card[data-id="${C.id}"] .missing-box`) &&
    tDoc.querySelector(`.step-card[data-id="${C.id}"] .missing-box`).textContent.includes("第 2 步"));
  click(tDoc.querySelector(`.step-card[data-id="${B.id}"] button[data-act="reveal"]`));
  await sleep(700);
  check("B 重新揭开成功且显示新文字",
    tDoc.querySelector(`.step-card[data-id="${B.id}"] .badge`).textContent.includes("已公开") &&
    tDoc.querySelector(`.step-card[data-id="${B.id}"] .step-content`).textContent.includes("T-B 改写后的内容"));
  click(tDoc.querySelector(`.step-card[data-id="${C.id}"] button[data-act="reveal"]`));
  await sleep(700);
  check("C 随后揭开成功",
    tDoc.querySelector(`.step-card[data-id="${C.id}"] .badge`).textContent.includes("已公开"));
  const finalBoard = (await api("GET", `/api/boards/${tRoom}`)).json;
  check("学生板书最终按序号含 A、B 新文、C",
    finalBoard.steps.map((s) => s.id).join(",") === [A.id, B.id, C.id].join(",") &&
    finalBoard.steps[1].content === "T-B 改写后的内容",
    JSON.stringify(finalBoard.steps.map((s) => s.content)));

  // 录入新步骤（通过真实表单提交）
  tDoc.getElementById("add-content").value = "T-D 表单录入的新步骤";
  const firstCheck = tDoc.querySelector('#add-prereqs input[name="new-prereq"]');
  firstCheck.checked = true;
  const form = tDoc.getElementById("add-form");
  form.dispatchEvent(new tDom.window.Event("submit", { bubbles: true, cancelable: true }));
  await sleep(800);
  check("表单提交后卡片数变为 4", tDoc.querySelectorAll("#step-list .step-card").length === 4);
  const roomAfterAdd = (await api("GET", `/api/rooms/${tRoom}`)).json.state;
  check("服务器确有 4 步且新步骤内容正确",
    roomAfterAdd.steps.length === 4 && roomAfterAdd.steps[3].content === "T-D 表单录入的新步骤");

  tDom.window.close();

  console.log(`\nDOM 冒烟：${passed} 通过，${failures.length} 失败`);
  for (const f of failures) console.log("  - " + f);
  process.exit(failures.length ? 1 : 0);
}

main().catch((err) => { console.error("HARNESS ERROR", err); process.exit(2); });
