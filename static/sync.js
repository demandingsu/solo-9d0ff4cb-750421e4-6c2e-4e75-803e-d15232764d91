/*!
 * BoardSync —— 板书快照的版本守卫归约器。
 *
 * 学生页可能通过 SSE、轮询、重连快照收到多帧板书。每一帧都带单调递增的
 * `version`（服务器每次状态变更 +1，且事件负载内嵌“该次操作后的公开
 * 快照”）。本模块只接受比当前版本更新的帧；迟到的旧帧（例如收起操作前
 * 生成的旧快照）会被判定为 stale 并丢弃，从而保证已收起的步骤不会被
 * 旧更新重新放回来。
 *
 * 同时兼容浏览器（window.BoardSync）与 Node（module.exports，供自测）。
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.BoardSync = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  /** 初始同步状态：version = -1，保证服务器首帧（version 可能为 0）可被接受。 */
  function createState() {
    return { version: -1, seq: 0, board: null };
  }

  function isValidMessage(msg) {
    return (
      !!msg &&
      typeof msg.version === "number" &&
      Number.isFinite(msg.version) &&
      !!msg.board &&
      Array.isArray(msg.board.steps)
    );
  }

  /**
   * 处理一帧消息，返回 `{ state, applied, reason }`。
   * 只有 applied === true 时调用方才需要重新渲染。
   */
  function acceptMessage(state, msg) {
    if (!isValidMessage(msg)) {
      return { state: state, applied: false, reason: "invalid" };
    }
    if (msg.version < state.version) {
      return { state: state, applied: false, reason: "stale" };
    }
    if (msg.version === state.version && state.board) {
      return { state: state, applied: false, reason: "same" };
    }
    var next = {
      version: msg.version,
      seq: Math.max(state.seq || 0, typeof msg.seq === "number" ? msg.seq : 0),
      board: msg.board,
    };
    return { state: next, applied: true, reason: "ok" };
  }

  /** 快照内容签名（仅用于调试/测试）：公开步骤 id 序列。 */
  function visibleStepIds(board) {
    return board && Array.isArray(board.steps)
      ? board.steps.map(function (s) { return s.id; })
      : [];
  }

  return {
    createState: createState,
    acceptMessage: acceptMessage,
    visibleStepIds: visibleStepIds,
  };
});
