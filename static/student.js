/* 学生观看页：SSE 实时跟随 + 轮询/可见性兜底 + 版本守卫。 */
(function () {
  "use strict";

  var code = window.ROOM_CODE;
  var sync = window.BoardSync;
  if (!sync) {
    console.error("BoardSync 未加载");
    return;
  }

  var state = sync.createState();

  var listEl = document.getElementById("board-steps");
  var emptyEl = document.getElementById("board-empty");
  var titleEl = document.getElementById("board-title");
  var versionEl = document.getElementById("board-version");
  var connDot = document.getElementById("conn-dot");
  var connText = document.getElementById("conn-text");

  /** stepId -> <li>，用于按键差量更新与收起动画。 */
  var nodeMap = new Map();
  var removeTimers = new Map();

  function setConn(kind, text) {
    connDot.className = "conn-dot " + kind;
    connText.textContent = text;
  }

  function renderBoard(board) {
    if (!board) return;
    titleEl.textContent = board.title || "几何证明板书";
    versionEl.textContent = board.version >= 0 ? "v" + board.version : "";

    var ids = new Set(board.steps.map(function (s) { return s.id; }));

    // 新增 / 更新 / 排序
    board.steps.forEach(function (step) {
      var li = nodeMap.get(step.id);
      if (!li) {
        li = document.createElement("li");
        li.className = "chalk-step enter";
        li.dataset.id = String(step.id);

        var num = document.createElement("span");
        num.className = "chalk-num";
        num.textContent = String(step.pos);

        var text = document.createElement("div");
        text.className = "chalk-text";
        // textContent 赋值，天然防止 HTML 注入；保留换行由 CSS white-space 处理。
        text.textContent = step.content;

        li.appendChild(num);
        li.appendChild(text);
        listEl.appendChild(li);
        nodeMap.set(step.id, li);

        window.setTimeout(function () { li.classList.remove("enter"); }, 600);
      } else {
        var pending = removeTimers.get(step.id);
        if (pending) {
          window.clearTimeout(pending);
          removeTimers.delete(step.id);
        }
        li.classList.remove("leaving");
        li.querySelector(".chalk-num").textContent = String(step.pos);
        var textEl = li.querySelector(".chalk-text");
        if (textEl.textContent !== step.content) {
          textEl.textContent = step.content;
        }
      }
      // 按快照顺序重排（appendChild 对已存在节点是移动）。
      listEl.appendChild(li);
    });

    // 已不在公开快照中的步骤：播放收起动画后移除。
    nodeMap.forEach(function (li, id) {
      if (ids.has(id) || removeTimers.has(id)) return;
      li.classList.add("leaving");
      var timer = window.setTimeout(function () {
        li.remove();
        nodeMap.delete(id);
        removeTimers.delete(id);
      }, 240);
      removeTimers.set(id, timer);
    });

    emptyEl.hidden = board.steps.length > 0;
  }

  function handleMessage(msg) {
    var result = sync.acceptMessage(state, msg);
    if (result.applied) {
      state = result.state;
      renderBoard(state.board);
      return true;
    }
    if (result.reason === "stale") {
      // 迟到的旧快照：版本更旧，直接丢弃，不触碰当前板书。
      console.debug("丢弃过期板书帧 v" + msg.version + "（当前 v" + state.version + "）");
    }
    return false;
  }

  function applyBoardPayload(board) {
    return handleMessage({ version: board.version, seq: 0, type: "snapshot", board: board });
  }

  // ---------------- SSE 主通道 ----------------

  var eventSource = null;

  function connectSSE() {
    var url = "/api/stream/" + encodeURIComponent(code);
    try {
      eventSource = new EventSource(url);
    } catch (err) {
      setConn("bad", "SSE 不可用，使用轮询同步");
      return;
    }

    eventSource.addEventListener("snapshot", function (e) {
      setConn("live", "实时同步中");
      try {
        handleMessage(JSON.parse(e.data));
      } catch (err) {
        console.error("快照帧解析失败", err);
      }
    });

    eventSource.addEventListener("update", function (e) {
      setConn("live", "实时同步中");
      try {
        handleMessage(JSON.parse(e.data));
      } catch (err) {
        console.error("更新帧解析失败", err);
      }
    });

    eventSource.onopen = function () {
      setConn("live", "实时同步中");
    };

    eventSource.onerror = function () {
      // EventSource 会自动重连；服务器每次新连接都会先下发权威快照，
      // 因此重连后必然追上当前板书。
      if (eventSource.readyState === EventSource.CONNECTING) {
        setConn("connecting", "连接中断，正在重连…");
      } else if (eventSource.readyState === EventSource.CLOSED) {
        setConn("bad", "连接已关闭，轮询兜底中");
      }
    };
  }

  // ---------------- 轮询兜底 / 重连追赶 ----------------

  function pollBoard() {
    return fetch("/api/boards/" + encodeURIComponent(code), { cache: "no-store" })
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .then(function (board) {
        applyBoardPayload(board);
        setConn("live", "实时同步中");
      })
      .catch(function () {
        setConn("bad", "与服务器连接失败，将自动重试");
      });
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) pollBoard();
  });
  window.addEventListener("online", pollBoard);

  // 先拉一次权威快照（首屏 / 与 SSE 首帧互为保险），再建立 SSE 与定时兜底。
  pollBoard();
  window.setInterval(pollBoard, 5000);
  connectSSE();
})();
