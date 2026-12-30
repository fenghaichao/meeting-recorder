/* ==========================================================================
   mrec · 自动截图开关的纯状态推导与请求编排
   - 无 DOM 依赖，浏览器通过 window.MrecAutoScreenshot 引用，Node 可直接 require 测试。
   - 页面脚本 app.js 只负责绑定控件与渲染，不重复实现状态规则。
   ========================================================================== */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.MrecAutoScreenshot = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const ACTIVE_STATUSES = ['recording', 'paused'];
  const TOGGLE_PATH = '/api/record/auto-screenshot';

  function isActiveRecording(state) {
    const value = state && typeof state === 'object' ? state : {};
    return Boolean(value.active_session_id) && ACTIVE_STATUSES.includes(value.status);
  }

  function createUiState() {
    return { draft: true, pending: null };
  }

  function normalizeUi(ui) {
    if (!ui || typeof ui !== 'object') return createUiState();
    return {
      draft: ui.draft === undefined ? true : Boolean(ui.draft),
      pending: ui.pending === undefined ? null : (ui.pending === null ? null : Boolean(ui.pending)),
    };
  }

  function reconcileServerState(ui, prevState, nextState) {
    const base = normalizeUi(ui);
    const prevActive = isActiveRecording(prevState);
    const nextActive = isActiveRecording(nextState);
    if (prevActive && !nextActive) {
      return { draft: true, pending: null };
    }
    return base;
  }

  function isChecked(ui, active, serverEnabled) {
    const base = normalizeUi(ui);
    if (active && base.pending !== null) return base.pending;
    return active ? Boolean(serverEnabled) : base.draft;
  }

  function isBusy(ui, active) {
    const base = normalizeUi(ui);
    return Boolean(active) && base.pending !== null;
  }

  function setDraft(ui, checked) {
    const base = normalizeUi(ui);
    return { draft: Boolean(checked), pending: base.pending };
  }

  function clearPending(ui) {
    const base = normalizeUi(ui);
    return { draft: base.draft, pending: null };
  }

  function buildStartPayload(title, checked) {
    const payload = { auto_screenshot: Boolean(checked) };
    const trimmed = typeof title === 'string' ? title.trim() : '';
    if (trimmed) payload.title = trimmed;
    return payload;
  }

  async function toggleActive(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const ui = normalizeUi(opts.ui);
    const active = Boolean(opts.active);
    const desired = Boolean(opts.desired);
    const currentEnabled = Boolean(opts.currentEnabled);
    if (!active) {
      return { ui: clearPending(setDraft(ui, desired)), enabled: desired, ok: true, error: null, skipped: true };
    }
    if (ui.pending !== null) {
      return { ui, enabled: currentEnabled, ok: false, error: null, skipped: true };
    }
    const pendingUi = { draft: ui.draft, pending: desired };
    if (typeof opts.onPending === 'function') opts.onPending(pendingUi);
    try {
      const post = opts.post;
      const endpoint = opts.endpoint || TOGGLE_PATH;
      const result = await post(endpoint, { enabled: desired });
      const enabled = result && typeof result.auto_screenshot === 'boolean' ? result.auto_screenshot : desired;
      return { ui: clearPending(ui), enabled, ok: true, error: null, skipped: false };
    } catch (error) {
      const message = error && error.message ? error.message : '切换自动截图失败，请稍后重试。';
      if (typeof opts.notifyError === 'function') opts.notifyError(message);
      return { ui: clearPending(ui), enabled: currentEnabled, ok: false, error: message, skipped: false };
    }
  }

  return {
    ACTIVE_STATUSES,
    TOGGLE_PATH,
    isActiveRecording,
    createUiState,
    reconcileServerState,
    isChecked,
    isBusy,
    setDraft,
    clearPending,
    buildStartPayload,
    toggleActive,
  };
});
