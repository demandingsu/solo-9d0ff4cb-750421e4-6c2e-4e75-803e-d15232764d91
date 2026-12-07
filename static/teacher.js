/* 讲师页：录入步骤、按前提揭开、改写级联收起、保存后重新揭开。 */
(function () {
  "use strict";

  var code = window.ROOM_CODE;

  var listEl = document.getElementById("step-list");
  var addPrereqEl = document.getElementById("add-prereqs");
  var addForm = document.getElementById("add-form");
  var resetBtn = document.getElementById("reset-btn");
  var copyBtn = document.getElementById("copy-link");
  var syncPill = document.getElementById("teacher-sync");
  var bannerEl = document.getElementById("global-banner");
  var toastRoot = document.getElementById("toasts");

  var data = null;
  var editingId = null; // 当前正在改写的步骤 id；编辑期间暂停自动重渲染

  // ---------------- 连点合发（批量揭开）状态 ----------------
  // 短时间内的多次“揭开此步”点击先进入队列并标为“待处理”，
  // 窗口结束后合成一个请求发出；等回包期间新点击继续入队，
  // 作为下一组发送。每组带客户端生成的 batch_id（幂等键）：
  // 回包丢失时按原 batch_id 重试，服务端已处理的步骤沿用当时结果。
  var BATCH_WINDOW_MS = 450;
  var revealQueue = [];      // 待发送的步骤 id（按点击顺序）
  var revealQueued = {};     // id -> true：已入队、未发出（待处理）
  var revealSending = {};    // id -> true：已发出、等待回包（提交中）
  var failedBatch = null;    // {batchId, ids}：回包丢失、可重试的一组
  var revealInFlight = false;
  var revealTimer = null;
  var batchCounter = 0;

  // ---------------- 小工具 ----------------

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function snippet(text, n) {
    text = String(text || "");
    return text.length > n ? text.slice(0, n) + "…" : text;
  }

  function toast(message, kind, ttl) {
    var el = document.createElement("div");
    el.className = "toast " + (kind || "info");
    el.textContent = message;
    toastRoot.appendChild(el);
    window.setTimeout(function () {
      el.classList.add("leaving");
      window.setTimeout(function () { el.remove(); }, 260);
    }, ttl || 3600);
  }

  async function api(path, options) {
    var opts = Object.assign({ headers: { "Content-Type": "application/json" } }, options || {});
    var res = await fetch(path, opts);
    var body = null;
    try { body = await res.json(); } catch (e) { /* 非 JSON */ }
    if (!res.ok || (body && body.ok === false)) {
      var err = new Error((body && body.message) || ("请求失败（HTTP " + res.status + "）"));
      err.status = res.status;
      err.body = body;
      throw err;
    }
    return body;
  }

  // ---------------- 渲染 ----------------

  var STATE_LABEL = {
    revealed: "已公开",
    hidden: "未揭开",
    collapsed: "已收起·待重揭"
  };

  function renderHead() {
    document.getElementById("room-title").textContent = data.title || code;
    syncPill.textContent = "● 已同步 v" + data.version;
    syncPill.classList.remove("stale");
  }

  function prereqChips(step) {
    if (!step.prerequisites || !step.prerequisites.length) {
      return '<span class="muted">无（可直接揭开）</span>';
    }
    return step.prerequisites.map(function (p) {
      var open = p.state === "revealed";
      var cls = open ? "open" : "closed";
      var stateText = p.state === "revealed" ? "已公开"
        : p.state === "collapsed" ? "已收起" : "未揭开";
      return '<span class="prereq-chip ' + cls + '" title="' + esc(p.content) + '">' +
        "第" + p.pos + "步 · " + esc(snippet(p.snippet, 22)) +
        ' <span class="chip-state">(' + stateText + ")</span></span>";
    }).join("");
  }

  function isFailedId(id) {
    return !!failedBatch && failedBatch.ids.indexOf(id) !== -1;
  }

  function isBusyId(id) {
    return !!(revealQueued[id] || revealSending[id]) || isFailedId(id);
  }

  function pendingBadge(step) {
    if (revealSending[step.id]) return '<span class="badge sending">提交中…</span>';
    if (isFailedId(step.id)) return '<span class="badge failed">发送失败·待重试</span>';
    if (revealQueued[step.id]) return '<span class="badge pending">待处理</span>';
    return "";
  }

  function renderViewCard(step) {
    var revealDisabled = (step.state === "revealed" || isBusyId(step.id)) ? "disabled" : "";
    return (
      '<div class="card-main">' +
        '<div class="card-head">' +
          '<span class="pos-badge">第 ' + step.pos + " 步</span>" +
          '<span class="badge ' + step.state + '">' + STATE_LABEL[step.state] + "</span>" +
          pendingBadge(step) +
        "</div>" +
        '<p class="step-content">' + esc(step.content) + "</p>" +
        '<div class="prereq-line"><span>用到的前提：</span>' + prereqChips(step) + "</div>" +
        '<div class="card-actions">' +
          '<button type="button" class="btn primary small" data-act="reveal" data-id="' + step.id +
            '" ' + revealDisabled + ">揭开此步</button>" +
          '<button type="button" class="btn small" data-act="edit" data-id="' + step.id + '">改写</button>' +
        "</div>" +
        '<div class="card-feedback" data-role="feedback"></div>' +
      "</div>"
    );
  }

  function renderEditCard(step) {
    var boxes = data.steps
      .filter(function (s) { return s.id !== step.id; })
      .map(function (s) {
        var checked = step.prereq_ids.indexOf(s.id) !== -1 ? "checked" : "";
        return (
          '<label class="check-item">' +
            '<input type="checkbox" name="prereq" value="' + s.id + '" ' + checked + ">" +
            '<span><span class="check-label">第 ' + s.pos + " 步（" +
              STATE_LABEL[s.state] + "）</span>" +
            '<span class="check-sub">' + esc(snippet(s.content, 40)) + "</span></span>" +
          "</label>"
        );
      }).join("");

    return (
      '<div class="card-main edit-form">' +
        '<div class="card-head">' +
          '<span class="pos-badge">第 ' + step.pos + " 步</span>" +
          '<span class="badge collapsed">改写中（已级联收起）</span>' +
        "</div>" +
        '<p class="cascade-note">保存改写后，本步及所有直接/间接用到它的步骤都处于收起状态；' +
          "请按前提顺序重新逐步揭开。无关步骤始终保持公开。</p>" +
        '<label class="field-label" for="edit-content-' + step.id + '">改写后的步骤正文</label>' +
        '<textarea id="edit-content-' + step.id + '" name="content" rows="4" maxlength="4000">' +
          esc(step.content) + "</textarea>" +
        '<fieldset class="prereq-fieldset">' +
          "<legend>本步用到的前提（可调整；不能形成循环依赖）</legend>" +
          '<div class="check-grid">' + (boxes || '<p class="muted">没有其他步骤可作为前提。</p>') + "</div>" +
        "</fieldset>" +
        '<div class="form-actions">' +
          '<button type="button" class="btn primary small" data-act="save-edit" data-id="' + step.id + '">保存改写</button>' +
          '<button type="button" class="btn small" data-act="cancel-edit" data-id="' + step.id + '">取消</button>' +
        "</div>" +
        '<div class="card-feedback" data-role="feedback"></div>' +
      "</div>"
    );
  }

  function renderList() {
    if (!data.steps.length) {
      listEl.innerHTML = '<p class="muted">还没有步骤，请在下方录入第一步。</p>';
      return;
    }
    listEl.innerHTML = "";
    data.steps.forEach(function (step) {
      var card = document.createElement("article");
      card.className = "step-card state-" + step.state;
      card.dataset.id = String(step.id);
      card.innerHTML = editingId === step.id ? renderEditCard(step) : renderViewCard(step);
      listEl.appendChild(card);
    });
  }

  function renderAddPrereqs() {
    if (!data.steps.length) {
      addPrereqEl.innerHTML = '<p class="muted">先添加至少一个步骤，才能为后续步骤选择前提。</p>';
      return;
    }
    addPrereqEl.innerHTML = data.steps.map(function (s) {
      return (
        '<label class="check-item">' +
          '<input type="checkbox" name="new-prereq" value="' + s.id + '">' +
          '<span><span class="check-label">第 ' + s.pos + " 步（" + STATE_LABEL[s.state] + "）</span>" +
          '<span class="check-sub">' + esc(snippet(s.content, 44)) + "</span></span>" +
        "</label>"
      );
    }).join("");
  }

  function renderRetryBanner() {
    if (!failedBatch) {
      if (bannerEl.dataset.mode === "retry") bannerEl.innerHTML = "";
      return;
    }
    bannerEl.dataset.mode = "retry";
    bannerEl.innerHTML =
      '<div class="retry-banner">' +
        "<span>上一组 " + failedBatch.ids.length +
        " 步的揭开请求未收到服务器回复（服务器可能已处理）。可按原组重试：" +
        "已处理的步骤会沿用当时的结果，不会被重复揭开。</span>" +
        '<span class="retry-actions">' +
          '<button type="button" class="btn small primary" id="retry-batch-btn">重试该组</button>' +
          '<button type="button" class="btn small ghost" id="discard-batch-btn">放弃并刷新</button>' +
        "</span>" +
      "</div>";
  }

  function renderAll() {
    renderHead();
    renderList();
    renderAddPrereqs();
    renderRetryBanner();
  }

  function findCard(id) {
    return listEl.querySelector('.step-card[data-id="' + id + '"]');
  }

  function showFeedback(card, html) {
    var box = card.querySelector('[data-role="feedback"]');
    if (box) box.innerHTML = html;
  }

  function missingHtml(missing) {
    var items = missing.map(function (m) {
      return "<li>第 " + m.pos + " 步：" + esc(snippet(m.content, 60)) +
        "（当前状态：" + STATE_LABEL[m.state] + "）</li>";
    }).join("");
    return (
      '<div class="missing-box"><h4>还有 ' + missing.length + ' 个前提未公开，本步不能揭开，板书保持原样：</h4>' +
      "<ul>" + items + "</ul></div>"
    );
  }

  // ---------------- 数据加载 / 轮询 ----------------

  async function loadState() {
    var body = await api("/api/rooms/" + encodeURIComponent(code));
    data = body.state;
    renderAll();
  }

  async function pollState() {
    if (editingId !== null) return; // 编辑中不打断输入
    try {
      var res = await fetch("/api/rooms/" + encodeURIComponent(code), { cache: "no-store" });
      if (!res.ok) return;
      var body = await res.json();
      if (!data || body.state.version !== data.version) {
        data = body.state;
        renderAll();
      }
    } catch (e) { /* 轮询失败静默，下轮重试 */ }
  }

  // ---------------- 动作 ----------------

  function genBatchId() {
    batchCounter += 1;
    return "rb-" + Date.now().toString(36) + "-" +
      Math.random().toString(36).slice(2, 10) + "-" + batchCounter;
  }

  // 点击“揭开此步”：不立即发请求，先入队并标“待处理”，窗口内连点合成一组。
  function queueReveal(id) {
    if (!data) return;
    var step = null;
    data.steps.forEach(function (s) { if (s.id === id) step = s; });
    if (!step || step.state === "revealed" || isBusyId(id)) return;
    revealQueue.push(id);
    revealQueued[id] = true;
    renderAll();
    scheduleRevealFlush();
  }

  function scheduleRevealFlush() {
    if (revealTimer) window.clearTimeout(revealTimer);
    revealTimer = window.setTimeout(flushRevealQueue, BATCH_WINDOW_MS);
  }

  function flushRevealQueue() {
    if (revealInFlight || failedBatch || !revealQueue.length) return;
    var ids = revealQueue;
    revealQueue = [];
    ids.forEach(function (id) {
      delete revealQueued[id];
      revealSending[id] = true;
    });
    sendRevealBatch(genBatchId(), ids);
  }

  async function sendRevealBatch(batchId, ids) {
    revealInFlight = true;
    renderAll();
    try {
      var r = await api("/api/rooms/" + encodeURIComponent(code) + "/reveal-batch", {
        method: "POST",
        body: JSON.stringify({ batch_id: batchId, step_ids: ids })
      });
      ids.forEach(function (id) { delete revealSending[id]; });
      failedBatch = null;
      data = r.state;
      renderAll();
      applyBatchResults(r.results || [], !!r.replayed);
    } catch (err) {
      if (err.status && err.status >= 400 && err.status < 500) {
        // 请求本身被拒绝（参数/幂等键冲突）：重试无意义，丢弃该组并与服务器对齐
        ids.forEach(function (id) { delete revealSending[id]; });
        failedBatch = null;
        toast(err.message, "err", 5200);
        try { await loadState(); } catch (e) { /* 保持现状 */ }
      } else {
        // 回包丢失 / 网络失败：保留原组（含原 batch_id），标出后可一键重试
        ids.forEach(function (id) { delete revealSending[id]; });
        failedBatch = { batchId: batchId, ids: ids };
        renderAll();
        toast("未收到服务器回复，该组已标记为待重试", "err", 4200);
      }
    } finally {
      revealInFlight = false;
      // 等回包期间积累的新点击，作为下一组发送
      if (revealQueue.length) scheduleRevealFlush();
    }
  }

  function applyBatchResults(results, replayed) {
    var revealedCount = 0;
    var blocked = [];
    results.forEach(function (r) {
      if (r.status === "revealed") revealedCount += 1;
      else if (r.status === "blocked") blocked.push(r);
    });
    // 缺前提的步骤：在各自卡片内指出还缺哪几步
    blocked.forEach(function (r) {
      var card = findCard(r.step_id);
      if (card) showFeedback(card, missingHtml(r.missing || []));
    });
    if (replayed) {
      toast("该组此前已在服务器生效，已按当时的结果同步当前板书", "ok", 4600);
    } else if (revealedCount > 0) {
      toast("本组 " + revealedCount + " 步已揭开，学生端同步可见", "ok");
    }
    if (blocked.length > 0) {
      toast(blocked.length + " 步前提未齐被拦（卡片内已标出缺哪几步），其余步骤照常处理", "warn", 5600);
    }
  }

  function retryFailedBatch() {
    if (!failedBatch || revealInFlight) return;
    sendRevealBatch(failedBatch.batchId, failedBatch.ids);
  }

  async function discardFailedBatch() {
    if (!failedBatch) return;
    failedBatch.ids.forEach(function (id) { delete revealSending[id]; });
    failedBatch = null;
    try { await loadState(); } catch (e) { /* 保持现状 */ }
    renderAll();
    toast("已放弃重试，板书已与服务器同步", "info");
    if (revealQueue.length) scheduleRevealFlush();
  }

  bannerEl.addEventListener("click", function (e) {
    if (e.target.closest("#retry-batch-btn")) retryFailedBatch();
    else if (e.target.closest("#discard-batch-btn")) discardFailedBatch();
  });

  async function doPrepareEdit(id) {
    try {
      var r = await api("/api/steps/" + id + "/collapse", { method: "POST" });
      data = r.state;
      editingId = id;
      renderAll();
      var collapsed = (r.event && r.event.collapsed_ids) || [id];
      var target = data.steps.find(function (s) { return s.id === id; });
      var downstream = collapsed.length - 1;
      toast(
        "已收起第 " + (target ? target.pos : "?") + " 步" +
        (downstream > 0 ? " 及 " + downstream + " 个直接/间接依赖它的步骤" : "") +
        "；无关步骤保留公开",
        "warn", 5200
      );
      var ta = findCard(id) && findCard(id).querySelector("textarea[name=content]");
      if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function doSaveEdit(id) {
    var card = findCard(id);
    if (!card) return;
    var content = card.querySelector('textarea[name=content]').value.trim();
    var prereqIds = Array.prototype.slice
      .call(card.querySelectorAll('input[name=prereq]:checked'))
      .map(function (el) { return Number(el.value); });
    if (!content) { toast("步骤内容不能为空", "err"); return; }

    var btn = card.querySelector('button[data-act="save-edit"]');
    btn.disabled = true;
    try {
      var r = await api("/api/steps/" + id, {
        method: "PUT",
        body: JSON.stringify({ content: content, prereq_ids: prereqIds })
      });
      data = r.state;
      editingId = null;
      renderAll();
      toast("改写已保存；被收起的步骤请按前提顺序重新揭开", "ok", 4600);
    } catch (err) {
      btn.disabled = false;
      if (err.body && err.body.error === "cycle") {
        toast("保存被拒绝：前提依赖形成循环", "err", 5200);
      } else {
        toast(err.message, "err");
      }
    }
  }

  // 事件委托：列表内所有按钮
  listEl.addEventListener("click", function (e) {
    var btn = e.target.closest("button[data-act]");
    if (!btn) return;
    var id = Number(btn.dataset.id);
    var act = btn.dataset.act;
    if (act === "reveal") queueReveal(id);
    else if (act === "edit") doPrepareEdit(id);
    else if (act === "save-edit") doSaveEdit(id);
    else if (act === "cancel-edit") { editingId = null; renderAll(); toast("已取消编辑；收起状态保持，可重新揭开"); }
  });

  // 新步骤录入
  addForm.addEventListener("submit", async function (e) {
    e.preventDefault();
    var content = document.getElementById("add-content").value.trim();
    if (!content) { toast("步骤内容不能为空", "err"); return; }
    var prereqIds = Array.prototype.slice
      .call(addPrereqEl.querySelectorAll('input[name="new-prereq"]:checked'))
      .map(function (el) { return Number(el.value); });
    var btn = addForm.querySelector('button[type=submit]');
    btn.disabled = true;
    try {
      var r = await api("/api/rooms/" + encodeURIComponent(code) + "/steps", {
        method: "POST",
        body: JSON.stringify({ content: content, prereq_ids: prereqIds })
      });
      data = r.state;
      addForm.reset();
      renderAll();
      toast("新步骤已录入（当前未公开）", "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // 重置整板
  resetBtn.addEventListener("click", async function () {
    if (!window.confirm("确定重置整板吗？\n所有步骤将收回为“未揭开”，步骤内容与前提关系保留，可重新逐步讲解。")) return;
    resetBtn.disabled = true;
    try {
      var r = await api("/api/rooms/" + encodeURIComponent(code) + "/reset", { method: "POST" });
      data = r.state;
      editingId = null;
      // 重置后一切在途/失败的揭开组都失去意义，清掉标记与重试条
      revealQueue = [];
      revealQueued = {};
      revealSending = {};
      failedBatch = null;
      if (revealTimer) { window.clearTimeout(revealTimer); revealTimer = null; }
      renderAll();
      bannerEl.dataset.mode = "";
      bannerEl.innerHTML = '<div class="missing-box" style="border-color:#bfe6d2;background:var(--ok-bg);color:#177a4e">板书已重置，所有步骤回到未揭开状态。</div>';
      window.setTimeout(function () {
        if (bannerEl.dataset.mode !== "retry") bannerEl.innerHTML = "";
      }, 4000);
      toast("板书已重置", "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      resetBtn.disabled = false;
    }
  });

  // 复制学生链接
  copyBtn.addEventListener("click", async function () {
    var url = window.location.origin + "/student/" + encodeURIComponent(code);
    try {
      await navigator.clipboard.writeText(url);
      toast("学生链接已复制：" + url, "ok", 4200);
    } catch (e) {
      window.prompt("请复制学生链接：", url);
    }
  });

  // 启动
  loadState().catch(function (err) {
    listEl.innerHTML = '<div class="missing-box">课堂加载失败：' + esc(err.message) +
      '。请确认课堂码正确，或返回<a href="/">首页</a>重新创建。</div>';
  });
  window.setInterval(pollState, 4000);
})();
