/* ==========================================================================
   mrec · 会议记录器 — 无构建步骤的原生单页控制台
   - 所有服务端字符串都通过 textContent / DOM 节点写入，不拼接 HTML。
   - localStorage 只保存非敏感的界面偏好（详情页标签、历史筛选），绝不保存密钥。
   - 关闭或刷新页面不会调用停止接口，录制由本机 mrec 服务继续。
   ========================================================================== */
(() => {
  'use strict';

  const DEFAULT_HOTKEYS = {
    start: 'ctrl+alt+r', mark: 'ctrl+alt+k', pause: 'ctrl+alt+p', stop: 'ctrl+alt+s',
    auto_screenshot_off: 'ctrl+alt+z', auto_screenshot_on: 'ctrl+alt+x',
  };
  const ROLE_ORDER = ['asr', 'ocr', 'vision', 'llm'];
  const ROLE_META = {
    asr: { name: '语音转写', en: 'ASR', icon: 'mic', num: '01', desc: '把系统声与麦克风录音转成带时间戳的逐字稿。' },
    ocr: { name: '文字识别', en: 'OCR', icon: 'scan', num: '02', desc: '从截图中提取可见文字，辅助整理幻灯片、白板与文档内容。' },
    vision: { name: '视觉理解', en: 'VLM', icon: 'eye', num: '03', desc: '按需理解图表与画面，为纪要补充视觉线索。' },
    llm: { name: '纪要生成', en: 'LLM', icon: 'sparkles', num: '04', desc: '依据逐字稿与截图理解，撰写结论、议题、决议、待办与风险。' },
  };
  const STATUS_INFO = {
    idle: { label: '待命', tone: 'idle' },
    recording: { label: '录制中', tone: 'recording' },
    paused: { label: '已暂停', tone: 'paused' },
    stopped: { label: '已保存', tone: 'stopped' },
    processing: { label: 'AI 处理中', tone: 'processing' },
    done: { label: '已完成', tone: 'done' },
    failed: { label: '处理失败', tone: 'failed' },
    interrupted: { label: '已中断', tone: 'interrupted' },
    stopping: { label: '正在保存', tone: 'processing' },
  };
  const STAGE_LABELS = {
    prepare: '准备与校验', audio: '音频准备', asr: '语音转写', ocr: '截图文字识别',
    vision: '视觉理解', summary: '纪要生成', report: '报告构建', cleanup: '清理临时文件',
    import: '视频导入',
  };
  const REASON_LABELS = {
    manual: '手动标记', scene: '场景变化', scene_change: '场景变化', phash: '画面差异',
    diff: '画面差异', periodic: '定时留帧', max_gap: '定时留帧', interval: '定时留帧',
    settle: '稳定后留帧', first: '首帧', import: '导入抽帧',
  };
  const PREFS_KEY = 'mrec.ui.prefs.v1';
  const DASHBOARD_HOTKEYS = { start: 'Ctrl+Alt+R', mark: 'Ctrl+Alt+K', pause: 'Ctrl+Alt+P', stop: 'Ctrl+Alt+S' };
  const SSE_EVENTS = ['state', 'frame', 'mark', 'track', 'pipeline', 'error', 'session.started', 'session.paused', 'session.resumed', 'session.stopped'];
  const VALID_TABS = ['timeline', 'frames', 'pipeline', 'reports'];

  class ApiError extends Error {
    constructor(message, status = 0, data = null) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.data = data;
    }
  }

  function loadPrefs() {
    const base = { historyStatus: 'all', detailTabs: {} };
    try {
      const parsed = JSON.parse(localStorage.getItem(PREFS_KEY) || 'null');
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.historyStatus === 'string') base.historyStatus = parsed.historyStatus;
        if (parsed.detailTabs && typeof parsed.detailTabs === 'object') {
          for (const [key, value] of Object.entries(parsed.detailTabs)) {
            if (VALID_TABS.includes(value)) base.detailTabs[String(key)] = value;
          }
        }
      }
    } catch (_) { /* 隐私模式或损坏的偏好不影响使用 */ }
    return base;
  }

  function savePrefs() {
    try { localStorage.setItem(PREFS_KEY, JSON.stringify(state.prefs)); } catch (_) { /* 忽略 */ }
  }

  const state = {
    apiState: { status: 'idle', active_session_id: null, elapsed_ms: 0, session: null, config_ready: false, processing_session_id: null, auto_screenshot: false },
    baseElapsed: 0,
    baseAt: 0,
    online: false,
    uiReady: false,
    booted: false,
    stateSignature: '',
    stateSeq: 0,
    pollBusy: false,
    route: { name: 'dashboard', id: null },
    sessions: [],
    sessionsLoaded: false,
    sessionsLoading: false,
    sessionsError: null,
    sessionsSeq: 0,
    sessionsRefreshTimer: null,
    history: { query: '', status: 'all' },
    config: null,
    configLoaded: false,
    configLoading: false,
    configError: null,
    detail: null,
    detailSeq: 0,
    detailRefreshTimer: null,
    detailRequestToken: 0,
    live: { sessionId: null, seeded: false, latestFrame: null, events: [], highlightKey: null, pipeline: null, lastError: null, highlightTimer: null, flashTimer: null },
    liveSeedToken: 0,
    sse: { source: null, url: null, sessionId: null, generation: 0, retryTimer: null, status: 'idle' },
    actionBusy: '',
    autoScreenshotDraft: true,
    autoScreenshotPending: null,
    processBusyId: '',
    deleteBusyId: '',
    archiveBusyId: '',
    importBusy: false,
    trash: { entries: [], loaded: false, loading: false, error: null, seq: 0, clearing: false, restoreBusyId: '' },
    update: { result: null, checking: false, dismissed: false },
    titleDraft: '',
    lastNotifiedStartId: null,
    lastMarkToastAt: 0,
    lastErrorToastAt: 0,
    lastErrorToastText: '',
    prefs: loadPrefs(),
    modal: { open: false, returnFocus: null, onConfirm: null },
    lightbox: { open: false, sessionId: null, frames: [], index: 0, returnFocus: null },
    timers: { stateRefresh: null, statePoll: null, detailPoll: null, clock: null, timer: null },
  };
  state.history.status = state.prefs.historyStatus || 'all';

  // ------------------------------------------------------------------------
  // DOM helpers — server strings only ever become text nodes.
  // ------------------------------------------------------------------------
  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function appendChildren(node, children) {
    for (const child of children) {
      if (child === null || child === undefined || child === false || child === '') continue;
      if (Array.isArray(child)) appendChildren(node, child);
      else if (child instanceof Node) node.appendChild(child);
      else node.appendChild(document.createTextNode(String(child)));
    }
  }

  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    if (props) {
      for (const [key, value] of Object.entries(props)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = String(value);
        else if (key === 'dataset') Object.assign(node.dataset, value);
        else if (key === 'attrs') {
          for (const [attr, attrValue] of Object.entries(value)) {
            if (attrValue === true) node.setAttribute(attr, '');
            else if (attrValue !== false && attrValue !== null && attrValue !== undefined) node.setAttribute(attr, String(attrValue));
          }
        } else if (key === 'on') {
          for (const [eventName, handler] of Object.entries(value)) node.addEventListener(eventName, handler);
        } else if (key === 'style' && value && typeof value === 'object') Object.assign(node.style, value);
        else {
          try { node[key] = value; } catch (_) { node.setAttribute(key, String(value)); }
        }
      }
    }
    appendChildren(node, children);
    return node;
  }

  function icon(name, cls = 'icon') {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `#i-${name}`);
    svg.appendChild(use);
    return svg;
  }

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  // ------------------------------------------------------------------------
  // Formatting & domain helpers
  // ------------------------------------------------------------------------
  function pad2(value) { return String(value).padStart(2, '0'); }

  function formatDuration(ms) {
    const total = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return `${pad2(h)}:${pad2(m)}:${pad2(s)}`;
  }

  function formatCompactDuration(ms) {
    const total = Math.max(0, Math.round((Number(ms) || 0) / 1000));
    if (total < 60) return `${total} 秒`;
    const m = Math.floor(total / 60);
    const s = total % 60;
    if (m < 60) return s ? `${m} 分 ${s} 秒` : `${m} 分钟`;
    const h = Math.floor(m / 60);
    const mm = m % 60;
    return mm ? `${h} 小时 ${mm} 分` : `${h} 小时`;
  }

  function parseDate(value) {
    if (!value) return null;
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  function formatDateTime(value) {
    const d = parseDate(value);
    if (!d) return '—';
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function formatDateShort(value) {
    const d = parseDate(value);
    if (!d) return '—';
    return `${d.getMonth() + 1}月${d.getDate()}日 ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function formatTime(ts) {
    const total = Math.max(0, Math.floor((Number(ts) || 0) / 1000));
    return `${pad2(Math.floor(total / 3600))}:${pad2(Math.floor((total % 3600) / 60))}:${pad2(total % 60)}`;
  }

  function formatBytes(value) {
    const bytes = Math.max(0, Number(value) || 0);
    if (bytes < 1024) return `${Math.round(bytes)} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let size = bytes;
    let unit = -1;
    do {
      size /= 1024;
      unit += 1;
    } while (size >= 1024 && unit < units.length - 1);
    const digits = size >= 100 ? 0 : size >= 10 ? 1 : 2;
    return `${size.toFixed(digits)} ${units[unit]}`;
  }

  function formatHotkey(value, fallback) {
    const raw = String(value || fallback || '').trim();
    if (!raw) return '';
    return raw.split(/\s*\+\s*|\s+/).filter(Boolean).map((part) => {
      const lower = part.toLowerCase();
      if (lower === 'ctrl' || lower === 'control') return 'Ctrl';
      if (lower === 'alt') return 'Alt';
      if (lower === 'shift') return 'Shift';
      if (lower === 'win' || lower === 'meta' || lower === 'super') return 'Win';
      return part.length === 1 ? part.toUpperCase() : part.charAt(0).toUpperCase() + part.slice(1);
    }).join('+');
  }

  function currentHotkeys() {
    return { ...DEFAULT_HOTKEYS, ...(state.config && state.config.hotkeys ? state.config.hotkeys : {}) };
  }

  function hotkeyLabel(action) {
    const key = currentHotkeys()[action];
    return formatHotkey(key, DEFAULT_HOTKEYS[action]) || DASHBOARD_HOTKEYS[action];
  }

  function statusInfo(status) {
    return STATUS_INFO[status] || { label: status ? String(status) : '未知', tone: 'neutral' };
  }

  function statusPill(status, extraClass = '') {
    const info = statusInfo(status);
    return el('span', { class: `status-pill ${extraClass}`.trim(), dataset: { tone: info.tone } }, el('span', { class: 'status-dot' }), info.label);
  }

  function archivedBadge(extraClass = '') {
    return el('span', { class: `status-pill archived-pill ${extraClass}`.trim(), dataset: { tone: 'archived' } }, icon('archive', 'icon icon-sm'), '已归档');
  }

  function normalizeState(raw) {
    const source = raw && typeof raw === 'object' ? raw : {};
    return {
      status: typeof source.status === 'string' && source.status ? source.status : 'idle',
      active_session_id: source.active_session_id ? String(source.active_session_id) : null,
      elapsed_ms: Math.max(0, Number(source.elapsed_ms) || 0),
      session: source.session && typeof source.session === 'object' ? source.session : null,
      config_ready: Boolean(source.config_ready),
      processing_session_id: source.processing_session_id ? String(source.processing_session_id) : null,
      auto_screenshot: Boolean(source.auto_screenshot),
    };
  }

  function stateSignature(s) {
    const sess = s.session || {};
    return JSON.stringify([
      s.status, s.active_session_id, s.processing_session_id, s.config_ready, Boolean(s.auto_screenshot),
      sess.id || null, sess.title || '', sess.frames_count || 0, sess.marks_count || 0,
      sess.error || '', sess.status || '', sess.duration_ms || 0,
      sess.audio && sess.audio.sys ? sess.audio.sys.offset_ms : null,
      sess.audio && sess.audio.mic ? sess.audio.mic.offset_ms : null,
      sess.track_errors || null,
    ]);
  }

  function currentSessionId(s = state.apiState) {
    return s.active_session_id || (s.session && s.session.id ? String(s.session.id) : null);
  }

  function isActiveRecordingStatus(status) {
    return status === 'recording' || status === 'paused';
  }

  function isActiveRecording(s = state.apiState) {
    return Boolean(s.active_session_id) && isActiveRecordingStatus(s.status);
  }

  function autoScreenshotDesired() {
    if (isActiveRecording()) return Boolean(state.apiState.auto_screenshot);
    return Boolean(state.autoScreenshotDraft);
  }

  function updateAutoScreenshotControl() {
    const input = $('#auto-screenshot-toggle');
    if (!input) return;
    const active = isActiveRecording();
    const pending = active && state.autoScreenshotPending !== null;
    const checked = pending
      ? Boolean(state.autoScreenshotPending)
      : (active ? Boolean(state.apiState.auto_screenshot) : Boolean(state.autoScreenshotDraft));
    input.checked = checked;
    input.disabled = pending;
    const label = input.closest ? input.closest('.hero-auto-toggle') : null;
    if (label) label.dataset.state = pending ? 'pending' : (checked ? 'on' : 'off');
    const hint = $('#auto-screenshot-hint');
    if (hint) {
      if (pending) hint.textContent = '正在切换…';
      else if (!active) hint.textContent = checked ? '开始录制后自动留帧' : '本次录制不自动留帧';
      else hint.textContent = checked ? '画面变化时自动留帧，可随时切换' : '已关闭，仍可手动截图';
    }
  }

  function canStartRecording() {
    const s = state.apiState;
    return !isActiveRecordingStatus(s.status) && !s.active_session_id;
  }

  function currentElapsedMs() {
    const s = state.apiState;
    if (s.status === 'recording' && s.active_session_id) {
      return Math.max(0, state.baseElapsed + (performance.now() - state.baseAt));
    }
    return Math.max(0, state.baseElapsed);
  }

  function sessionIsProcessing(id) {
    if (!id) return false;
    const s = state.apiState;
    return s.processing_session_id === id || (s.status === 'processing' && s.session && s.session.id === id);
  }

  function processingOtherSession(id) {
    const s = state.apiState;
    const current = s.processing_session_id || (s.status === 'processing' && s.session ? s.session.id : null);
    return Boolean(current && current !== id);
  }

  function canProcessSession(meta) {
    if (!meta || !meta.id) return false;
    if (meta.archived) return false;
    const st = meta.status;
    if (!['stopped', 'interrupted', 'failed', 'done'].includes(st)) return false;
    if (state.apiState.active_session_id === meta.id) return false;
    if (sessionIsProcessing(meta.id)) return false;
    if (processingOtherSession(meta.id)) return false;
    return true;
  }

  function processDisabledReason(meta) {
    if (!meta) return '';
    if (meta.archived) return '已归档的会话仅保留智能纪要，不能重新进行 AI 处理。';
    if (meta.status === 'recording' || meta.status === 'paused') return '请先停止录制，再开始 AI 处理。';
    if (meta.status === 'processing' || sessionIsProcessing(meta.id)) return '这场会话正在 AI 处理中。';
    if (processingOtherSession(meta.id)) return '已有其他会话正在处理，请等待完成后再试。';
    if (meta.status === 'idle') return '当前没有可处理的会话。';
    return '';
  }

  function canArchiveSession(meta) {
    if (!meta || !meta.id) return false;
    if (meta.archived) return false;
    if (['recording', 'paused', 'processing'].includes(meta.status)) return false;
    if (state.apiState.active_session_id === meta.id) return false;
    if (sessionIsProcessing(meta.id)) return false;
    if (state.apiState.session && state.apiState.session.id === meta.id && ['recording', 'paused', 'processing'].includes(state.apiState.status)) return false;
    if (!meta.has_summary) return false;
    return true;
  }

  function archiveDisabledReason(meta) {
    if (!meta) return '';
    if (meta.archived) return '这场会话已经归档，不能重复归档。';
    if (meta.status === 'recording' || meta.status === 'paused') return '录制或暂停中的会话不能归档，请先停止并保存。';
    if (meta.status === 'processing' || sessionIsProcessing(meta.id)) return '这场会话正在 AI 处理中，完成后才能归档。';
    if (state.apiState.active_session_id === meta.id || (state.apiState.session && state.apiState.session.id === meta.id && ['recording', 'paused', 'processing'].includes(state.apiState.status))) return '当前活跃或处理中的会话不能归档。';
    if (!meta.has_summary) return '尚未生成智能纪要，无法归档；请先完成 AI 处理。';
    return '';
  }

  function canDeleteSession(meta) {
    if (!meta || !meta.id) return false;
    if (['recording', 'paused', 'processing'].includes(meta.status)) return false;
    if (state.apiState.active_session_id === meta.id) return false;
    if (sessionIsProcessing(meta.id)) return false;
    if (state.apiState.session && state.apiState.session.id === meta.id && ['recording', 'paused', 'processing'].includes(state.apiState.status)) return false;
    return true;
  }

  function canReportSession(meta) {
    if (!meta) return false;
    if (meta.archived) return false;
    if (meta.reports && typeof meta.reports === 'object') return Boolean(meta.reports.html);
    return meta.status === 'done';
  }

  function frameBasename(file) {
    return String(file || '').replace(/\\/g, '/').split('/').filter(Boolean).pop() || '';
  }

  function frameUrl(sessionId, file, frame = null) {
    if (frame && typeof frame.url === 'string' && frame.url.trim()) return frame.url;
    const raw = String(file || '');
    if (/^(https?:)?\/\//i.test(raw) || raw.startsWith('/api/')) return raw;
    return `/api/sessions/${encodeURIComponent(sessionId)}/frames/${encodeURIComponent(frameBasename(raw))}`;
  }

  function audioUrl(sessionId, file, fallback, track = null) {
    if (track && typeof track.url === 'string' && track.url.trim()) return track.url;
    const raw = String(file || '');
    if (/^(https?:)?\/\//i.test(raw) || raw.startsWith('/api/')) return raw;
    return `/api/sessions/${encodeURIComponent(sessionId)}/audio/${encodeURIComponent(frameBasename(raw) || fallback)}`;
  }

  function reportUrl(sessionId) {
    return `/api/sessions/${encodeURIComponent(sessionId)}/report`;
  }

  function exportUrl(sessionId, format) {
    return `/api/sessions/${encodeURIComponent(sessionId)}/export?format=${encodeURIComponent(format)}`;
  }

  function frameIsManual(frame, marks = []) {
    if (!frame) return false;
    if (String(frame.source || '').toLowerCase().includes('manual')) return true;
    if (Array.isArray(frame.reasons) && frame.reasons.some((reason) => {
      const text = String(reason || '').toLowerCase();
      return text === 'manual' || text.includes('手动') || text.includes('manual');
    })) return true;
    const frameTs = Number(frame.ts);
    return marks.some((mark) => {
      if (!mark) return false;
      if (mark.frame_id && mark.frame_id === frame.id) return true;
      if (mark.file && frame.file && frameBasename(mark.file) === frameBasename(frame.file)) return true;
      const markTs = Number(mark.ts);
      return Number.isFinite(markTs) && Number.isFinite(frameTs) && Math.abs(markTs - frameTs) <= 1500;
    });
  }

  function reasonLabel(reason) {
    const key = String(reason || '').trim();
    return REASON_LABELS[key] || key || '自动';
  }

  function normalizeSpeaker(raw) {
    const original = String(raw || '').trim();
    const lower = original.toLowerCase();
    if (!lower) return { key: 'unknown', label: '发言人', original };
    if (['me', '我', 'mic', 'microphone', 'local', 'self', 'user', 'speaker_1', 'spk_1', 'speaker1', 'spk1'].includes(lower) || original.includes('我')) {
      return { key: 'me', label: '我', original };
    }
    if (['other', '他方', '对方', 'sys', 'system', 'loopback', 'remote', 'speaker_0', 'spk_0', 'speaker0', 'spk0'].includes(lower) || original.includes('他') || original.includes('对')) {
      return { key: 'other', label: '他方', original };
    }
    return { key: 'unknown', label: original.length <= 8 ? original : '发言人', original };
  }

  function normalizeSegments(detail) {
    let raw = [];
    if (Array.isArray(detail)) raw = detail;
    else if (Array.isArray(detail && detail.transcript)) raw = detail.transcript;
    else if (detail && detail.transcript && Array.isArray(detail.transcript.segments)) raw = detail.transcript.segments;
    else if (detail && Array.isArray(detail.segments)) raw = detail.segments;
    return raw.filter((item) => item && typeof item === 'object').map((item) => {
      const start = Number(item.start_ms ?? item.start ?? item.ts ?? 0) || 0;
      const end = Number(item.end_ms ?? item.end ?? 0) || 0;
      return {
        start_ms: start,
        end_ms: Math.max(start, end),
        text: String(item.text ?? item.content ?? item.transcript ?? ''),
        speaker: String(item.speaker ?? ''),
      };
    });
  }

  function enrichFrames(detail) {
    const frames = Array.isArray(detail && detail.frames) ? detail.frames : [];
    const aiFrames = detail && detail.frames_ai && Array.isArray(detail.frames_ai.frames) ? detail.frames_ai.frames : [];
    const map = new Map();
    for (const item of aiFrames) {
      if (!item || typeof item !== 'object') continue;
      if (item.id !== undefined) map.set(String(item.id), item);
      if (item.frame_id !== undefined) map.set(String(item.frame_id), item);
      if (item.file) map.set(String(item.file), item);
      if (item.file) map.set(frameBasename(item.file), item);
    }
    return frames.filter((f) => f && typeof f === 'object').map((frame) => {
      const ai = map.get(String(frame.id ?? '')) || map.get(String(frame.file ?? '')) || map.get(frameBasename(frame.file)) || {};
      return {
        ...ai,
        ...frame,
        ocr_text: frame.ocr_text !== undefined ? frame.ocr_text : (ai.ocr_text || ''),
        vlm_description: frame.vlm_description !== undefined ? frame.vlm_description : (ai.vlm_description || ''),
        frame_type: frame.frame_type !== undefined ? frame.frame_type : (ai.frame_type || ''),
      };
    });
  }

  function clampPercent(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 0;
    return Math.max(0, Math.min(100, Math.round(n)));
  }

  // ------------------------------------------------------------------------
  // API layer
  // ------------------------------------------------------------------------
  function extractErrorDetail(data, status) {
    if (data && typeof data === 'object' && 'detail' in data) {
      const detail = data.detail;
      if (typeof detail === 'string' && detail.trim()) return detail;
      if (Array.isArray(detail)) return detail.map((item) => (item && typeof item === 'object' ? (item.msg || JSON.stringify(item)) : String(item))).join('；');
      if (detail && typeof detail === 'object') return detail.message || JSON.stringify(detail);
    }
    if (typeof data === 'string' && data.trim() && data.length < 500) return data;
    return status ? `请求失败（HTTP ${status}）` : '请求失败，请稍后重试。';
  }

  async function api(path, options = {}) {
    const { method = 'GET', body, headers = {} } = options;
    const init = { method, headers: { Accept: 'application/json', ...headers }, cache: 'no-store' };
    if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (error) {
      if (error && error.name === 'AbortError') throw error;
      throw new ApiError('无法连接本机服务，请确认 mrec 正在运行。', 0, null);
    }
    const text = await response.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch (_) { data = text; }
    }
    if (!response.ok) throw new ApiError(extractErrorDetail(data, response.status), response.status, data);
    return data;
  }

  const apiGet = (path) => api(path, { method: 'GET' });
  const apiPost = (path, body) => api(path, { method: 'POST', body });
  const apiPut = (path, body) => api(path, { method: 'PUT', body });
  const apiDelete = (path) => api(path, { method: 'DELETE' });

  // ------------------------------------------------------------------------
  // Toasts
  // ------------------------------------------------------------------------
  function toast(message, tone = 'info', options = {}) {
    const region = $('#toast-region');
    if (!region) return;
    const iconName = tone === 'success' ? 'check' : (tone === 'error' || tone === 'warn') ? 'alert' : 'info';
    const node = el('div', { class: 'toast', dataset: { tone }, attrs: { role: tone === 'error' ? 'alert' : 'status' } });
    const close = () => {
      if (!node.isConnected || node.classList.contains('is-leaving')) return;
      node.classList.add('is-leaving');
      window.setTimeout(() => { if (node.isConnected) node.remove(); }, 220);
    };
    node.append(
      el('span', { class: 'toast-icon' }, icon(iconName, 'icon icon-sm')),
      el('div', { class: 'toast-body', text: String(message || '') }),
      el('button', { class: 'toast-close', type: 'button', attrs: { 'aria-label': '关闭通知' }, on: { click: close } }, icon('x', 'icon')),
    );
    region.appendChild(node);
    while (region.children.length > 4) region.firstElementChild.remove();
    window.setTimeout(close, options.duration ?? (tone === 'error' ? 7000 : 4400));
  }

  function notifyErrorOnce(message) {
    const text = String(message || '操作失败');
    const now = Date.now();
    if (state.lastErrorToastText === text && now - state.lastErrorToastAt < 2500) return;
    state.lastErrorToastText = text;
    state.lastErrorToastAt = now;
    toast(text, 'error');
  }

  // ------------------------------------------------------------------------
  // Connection status
  // ------------------------------------------------------------------------
  function renderConnection() {
    const pill = $('#connection-pill');
    const label = $('#connection-label');
    if (!pill || !label) return;
    let tone = 'neutral';
    let text = '正在连接本机…';
    if (!state.online) {
      tone = 'offline';
      text = state.uiReady ? '本机服务未连接' : '无法连接本机服务';
    } else if (state.sse.status === 'open') {
      tone = 'connected';
      text = '本机在线 · 实时';
    } else if (state.sse.status === 'reconnecting') {
      tone = 'reconnecting';
      text = '实时事件重连中';
    } else if (state.sse.status === 'connecting') {
      tone = 'reconnecting';
      text = '正在连接实时事件…';
    } else {
      tone = 'connected';
      text = '本机在线';
    }
    pill.dataset.tone = tone;
    label.textContent = text;
  }

  // ------------------------------------------------------------------------
  // Routing & shell
  // ------------------------------------------------------------------------
  function parseRoute() {
    const raw = location.hash.replace(/^#\/?/, '');
    const parts = raw.split('/').filter(Boolean);
    if (parts.length === 0) return { name: 'dashboard', id: null };
    if (parts[0] === 'sessions' && parts.length === 1) return { name: 'history', id: null };
    if (parts[0] === 'trash' && parts.length === 1) return { name: 'trash', id: null };
    if (parts[0] === 'config' && parts.length === 1) return { name: 'config', id: null };
    if (parts[0] === 'session' && parts[1]) {
      let id = parts[1];
      try { id = decodeURIComponent(parts[1]); } catch (_) { /* 保留原始片段 */ }
      return { name: 'detail', id };
    }
    return { name: 'notfound', id: null };
  }

  const PAGE_TITLES = { dashboard: '主控台', history: '历史会话', trash: '回收站', detail: '会议详情', config: '设置', notfound: '页面不存在' };

  function updateNavAndTitle() {
    const route = state.route;
    const navName = route.name === 'detail' ? 'history' : route.name;
    for (const link of $$('.nav-item')) {
      if (link.dataset.route === navName) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    const page = PAGE_TITLES[route.name] || '主控台';
    const topbarPage = $('#topbar-page');
    if (topbarPage) topbarPage.textContent = page;
    document.title = `${page} · mrec 会议记录器`;
  }

  function navigate(hash) {
    if (location.hash === hash) handleRoute();
    else location.hash = hash;
  }

  function toggleMobileNav(open) {
    const shell = $('#app-shell');
    const scrim = $('#sidebar-scrim');
    const button = $('#menu-btn');
    if (!shell || !scrim || !button) return;
    const shouldOpen = typeof open === 'boolean' ? open : !shell.classList.contains('nav-open');
    shell.classList.toggle('nav-open', shouldOpen);
    scrim.hidden = !shouldOpen;
    button.setAttribute('aria-expanded', shouldOpen ? 'true' : 'false');
    button.setAttribute('aria-label', shouldOpen ? '关闭导航菜单' : '打开导航菜单');
  }

  function closeOverlaysForRoute() {
    closeLightbox(false);
    closeModal(false);
    toggleMobileNav(false);
  }

  function handleRoute() {
    const route = parseRoute();
    state.route = route;
    closeOverlaysForRoute();
    updateNavAndTitle();
    if (!state.uiReady) return;
    if (route.name === 'dashboard') {
      renderDashboard();
      const id = currentSessionId();
      if (id && state.live.sessionId !== id) resetLive(id);
      else if (id && !state.live.seeded) seedLive(id);
      if (!state.sessionsLoaded) refreshSessions({ silent: true });
      syncSSE();
    } else if (route.name === 'history') {
      renderHistory();
      refreshSessions({ silent: true });
      syncSSE();
    } else if (route.name === 'trash') {
      renderTrash();
      refreshTrash({ silent: true });
      syncSSE();
    } else if (route.name === 'detail') {
      loadDetail(route.id);
    } else if (route.name === 'config') {
      openConfig();
    } else {
      renderNotFound();
      syncSSE();
    }
    window.scrollTo({ top: 0, behavior: 'auto' });
  }

  async function ensurePublicConfigQuietly() {
    try {
      const cfg = await apiGet('/api/config');
      if (cfg && typeof cfg === 'object') {
        state.config = cfg;
        state.configLoaded = true;
        if (state.route.name === 'dashboard') renderHeroShortcuts();
      }
    } catch (_) { /* 配置读取失败不影响录制主控台；配置页会单独提示 */ }
  }

  // ------------------------------------------------------------------------
  // State polling & application
  // ------------------------------------------------------------------------
  function renderConnectionError() {
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    const retry = el('button', {
      class: 'btn btn-primary btn-lg', type: 'button',
      on: { click: async () => { retry.disabled = true; await refreshState({ silent: false, force: true }); if (!state.uiReady) retry.disabled = false; } },
    }, icon('refresh'), '重新连接');
    root.appendChild(el('section', { class: 'card connection-error-card', attrs: { 'aria-live': 'polite' } },
      el('span', { class: 'empty-art' }, icon('radio')),
      el('h1', { class: 'empty-title', text: '暂时连不上本机服务' }),
      el('p', { class: 'empty-text' }, '会议记录器需要与本机 mrec 服务通信。请确认服务正在运行，并且当前页面是通过本机地址打开的，然后重试。关闭或刷新页面不会中断正在进行的录制。'),
      el('p', { class: 'empty-text' }, '连接地址：', el('code', { text: `${location.origin}/api/state` })),
      el('div', { class: 'empty-actions' }, retry),
    ));
  }

  function applyApiState(raw) {
    const prev = state.apiState;
    const merged = normalizeState({ ...prev, ...(raw && typeof raw === 'object' ? raw : {}) });
    const prevActive = Boolean(prev.active_session_id) && isActiveRecordingStatus(prev.status);
    const nextActive = Boolean(merged.active_session_id) && isActiveRecordingStatus(merged.status);
    if (prevActive && !nextActive) state.autoScreenshotDraft = true;
    const prevCur = currentSessionId(prev);
    const nextCur = currentSessionId(merged);
    const prevSig = state.stateSignature;
    const nextSig = stateSignature(merged);
    state.apiState = merged;
    state.baseElapsed = merged.elapsed_ms;
    state.baseAt = performance.now();
    state.stateSignature = nextSig;
    state.online = true;
    if (!state.uiReady) {
      renderConnection();
      return;
    }
    const changed = prevSig !== nextSig || prevCur !== nextCur;
    if (prevCur !== nextCur) resetLive(nextCur);
    renderConnection();
    if (state.route.name === 'dashboard' && changed) updateDashboard();
    if (state.route.name === 'detail' && changed) scheduleDetailRefresh(90);
    if (state.route.name === 'history' && prevSig !== nextSig) scheduleSessionsRefresh(280);
    if (state.route.name === 'dashboard' && prevSig !== nextSig) scheduleSessionsRefresh(520);
    syncSSE();
  }

  async function refreshState(options = {}) {
    const { silent = false, force = false } = options;
    if (state.pollBusy && !force) return;
    const seq = ++state.stateSeq;
    state.pollBusy = true;
    try {
      const raw = await apiGet('/api/state');
      if (seq !== state.stateSeq) return;
      state.online = true;
      if (!state.uiReady) {
        state.uiReady = true;
        state.booted = true;
        applyApiState(raw);
        ensurePublicConfigQuietly();
        refreshSessions({ silent: true });
        handleRoute();
      } else {
        applyApiState(raw);
      }
    } catch (error) {
      if (seq !== state.stateSeq) return;
      state.online = false;
      renderConnection();
      if (!state.uiReady) {
        state.booted = false;
        renderConnectionError();
      } else if (!silent) {
        notifyErrorOnce(error && error.message ? error.message : '无法连接本机服务。');
      }
    } finally {
      if (seq === state.stateSeq) state.pollBusy = false;
    }
  }

  function scheduleStateRefresh(delay = 240) {
    if (state.timers.stateRefresh) window.clearTimeout(state.timers.stateRefresh);
    state.timers.stateRefresh = window.setTimeout(() => {
      state.timers.stateRefresh = null;
      refreshState({ silent: true, force: true });
    }, delay);
  }

  function scheduleSessionsRefresh(delay = 300) {
    if (state.sessionsRefreshTimer) window.clearTimeout(state.sessionsRefreshTimer);
    state.sessionsRefreshTimer = window.setTimeout(() => {
      state.sessionsRefreshTimer = null;
      refreshSessions({ silent: true });
    }, delay);
  }

  function tickClock() {
    const now = new Date();
    const clock = $('#local-clock');
    if (clock) {
      clock.textContent = `${pad2(now.getHours())}:${pad2(now.getMinutes())}`;
      clock.setAttribute('aria-label', `本机时间 ${pad2(now.getHours())}:${pad2(now.getMinutes())}`);
      clock.title = formatDateTime(now.toISOString());
    }
    const timer = $('#hero-timer');
    if (timer) timer.textContent = formatDuration(currentElapsedMs());
  }

  function startPolling() {
    if (state.timers.statePoll) return;
    state.timers.statePoll = window.setInterval(() => { refreshState({ silent: true }); }, 1000);
    state.timers.timer = window.setInterval(tickClock, 200);
    state.timers.clock = window.setInterval(tickClock, 1000);
    state.timers.detailPoll = window.setInterval(() => {
      if (state.route.name !== 'detail' || !state.detail || !state.detail.data || state.detail.errorStatus === 404) return;
      const meta = state.detail.data.meta || {};
      const live = state.detail.sessionId === state.apiState.active_session_id
        || state.detail.sessionId === state.apiState.processing_session_id
        || ['recording', 'paused', 'processing'].includes(meta.status);
      if (live) loadDetail(state.detail.sessionId, { silent: true });
    }, 2000);
    tickClock();
  }

  // ------------------------------------------------------------------------
  // Live preview state (dashboard)
  // ------------------------------------------------------------------------
  function resetLive(sessionId) {
    if (state.live.highlightTimer) window.clearTimeout(state.live.highlightTimer);
    if (state.live.flashTimer) window.clearTimeout(state.live.flashTimer);
    state.liveSeedToken += 1;
    state.live = {
      sessionId: sessionId ? String(sessionId) : null,
      seeded: false, latestFrame: null, events: [], highlightKey: null,
      pipeline: null, lastError: null, highlightTimer: null, flashTimer: null,
    };
    if (sessionId) seedLive(String(sessionId));
  }

  async function seedLive(sessionId) {
    if (!sessionId) return;
    if (state.live.sessionId !== sessionId) resetLive(sessionId);
    state.live.seeded = true;
    const token = ++state.liveSeedToken;
    try {
      const detail = await apiGet(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (token !== state.liveSeedToken || state.live.sessionId !== sessionId) return;
      const frames = Array.isArray(detail && detail.frames) ? detail.frames : [];
      const marks = Array.isArray(detail && detail.marks) ? detail.marks : [];
      const enriched = enrichFrames(detail);
      const markByFrame = new Map();
      for (const mark of marks) {
        if (!mark) continue;
        if (mark.frame_id) markByFrame.set(`id:${mark.frame_id}`, mark);
        if (mark.file) markByFrame.set(`file:${mark.file}`, mark);
      }
      const seededEvents = [];
      for (const frame of frames.slice(-8)) {
        const mark = markByFrame.get(`id:${frame.id}`) || markByFrame.get(`file:${frame.file}`) || null;
        const manual = frameIsManual(frame, marks);
        seededEvents.push({
          kind: 'frame', key: `frame:${frame.id || frame.file}`, frame, mark, manual,
          ts: Number(frame.ts) || 0, addedAt: 0,
        });
      }
      const existingKeys = new Set(state.live.events.map((item) => item.key));
      const extra = seededEvents.filter((item) => !existingKeys.has(item.key));
      state.live.events = state.live.events.concat(extra).slice(0, 8);
      if (!state.live.latestFrame && enriched.length) {
        const last = enriched[enriched.length - 1];
        const mark = markByFrame.get(`id:${last.id}`) || markByFrame.get(`file:${last.file}`) || null;
        state.live.latestFrame = { ...last, __manual: frameIsManual(last, marks), __mark: mark };
      }
      if (!state.live.pipeline && detail && detail.pipeline && typeof detail.pipeline === 'object') {
        state.live.pipeline = detail.pipeline;
      }
      if (state.route.name === 'dashboard') {
        renderLivePreview();
        renderEventList();
        renderLivePipeline();
      }
    } catch (_) {
      /* 静默失败：轮询与 SSE 仍会更新实时状态 */
    }
  }

  function highlightLive(key) {
    state.live.highlightKey = key;
    if (state.live.highlightTimer) window.clearTimeout(state.live.highlightTimer);
    state.live.highlightTimer = window.setTimeout(() => {
      state.live.highlightKey = null;
      if (state.route.name === 'dashboard') renderEventList();
    }, 6500);
  }

  function ingestFrame(sessionId, frame, options = {}) {
    if (!sessionId || !frame || typeof frame !== 'object') return;
    if (state.live.sessionId !== sessionId) resetLive(sessionId);
    const key = `frame:${frame.id || frame.file}`;
    const manual = frameIsManual(frame, []);
    const previous = state.live.events.find((item) => item.key === key);
    const event = previous || { kind: 'frame', key, frame: null, mark: null, manual: false, ts: 0, addedAt: Date.now() };
    event.kind = 'frame';
    event.frame = frame;
    event.manual = Boolean(event.manual || manual);
    event.ts = Number(frame.ts) || 0;
    event.addedAt = Date.now();
    state.live.events = [event, ...state.live.events.filter((item) => item.key !== key)].slice(0, 8);
    state.live.latestFrame = { ...frame, __manual: event.manual, __mark: event.mark || null };
    if (event.manual) highlightLive(key);
    if (state.route.name === 'dashboard') {
      renderLivePreview({ flash: true });
      renderEventList();
    }
  }

  function ingestMark(sessionId, mark, options = {}) {
    if (!sessionId || !mark || typeof mark !== 'object') return;
    if (state.live.sessionId !== sessionId) resetLive(sessionId);
    const key = `frame:${mark.frame_id || mark.file || mark.id}`;
    let event = state.live.events.find((item) => item.key === key);
    if (!event) {
      event = { kind: 'mark', key, frame: null, mark: null, manual: true, ts: Number(mark.ts) || 0, addedAt: Date.now() };
    }
    event.mark = mark;
    event.manual = true;
    event.ts = Number(mark.ts) || event.ts || 0;
    event.addedAt = Date.now();
    if (!event.frame && event.kind === 'mark') event.kind = 'mark';
    state.live.events = [event, ...state.live.events.filter((item) => item.key !== key)].slice(0, 8);
    const latest = state.live.latestFrame;
    if (latest && ((latest.id && mark.frame_id && latest.id === mark.frame_id) || (latest.file && mark.file && latest.file === mark.file))) {
      state.live.latestFrame = { ...latest, __manual: true, __mark: mark };
    }
    highlightLive(key);
    if (state.route.name === 'dashboard') {
      renderLivePreview({ flash: true });
      renderEventList();
    }
    const now = Date.now();
    if (!options.silent && now - state.lastMarkToastAt > 1500) {
      state.lastMarkToastAt = now;
      toast(`已手动标记 · ${formatTime(mark.ts)}`, 'success');
    }
  }

  // ------------------------------------------------------------------------
  // SSE — named events, native auto-reconnect + manual recovery when closed
  // ------------------------------------------------------------------------
  function desiredSSESessionId() {
    const s = state.apiState;
    const route = state.route;
    if (route.name === 'dashboard') {
      const id = currentSessionId(s);
      if (!id) return null;
      const live = s.active_session_id === id || s.processing_session_id === id || ['recording', 'paused', 'processing'].includes(s.status);
      return live ? id : null;
    }
    if (route.name === 'detail') {
      const id = route.id;
      if (!id) return null;
      if (state.detail && state.detail.sessionId === id && state.detail.errorStatus === 404) return null;
      if (state.detail && state.detail.sessionId === id && state.detail.data && state.detail.data.meta && state.detail.data.meta.archived) return null;
      const metaStatus = state.detail && state.detail.data && state.detail.data.meta ? state.detail.data.meta.status : '';
      const live = id === s.active_session_id || id === s.processing_session_id
        || (s.session && s.session.id === id && ['recording', 'paused', 'processing'].includes(s.status))
        || ['recording', 'paused', 'processing'].includes(metaStatus);
      return live ? id : null;
    }
    return null;
  }

  function closeSSE() {
    state.sse.generation += 1;
    if (state.sse.retryTimer) { window.clearTimeout(state.sse.retryTimer); state.sse.retryTimer = null; }
    const source = state.sse.source;
    state.sse.source = null;
    state.sse.url = null;
    state.sse.sessionId = null;
    state.sse.status = 'idle';
    if (source) {
      source.onopen = null;
      source.onerror = null;
      try { source.close(); } catch (_) { /* ignore */ }
    }
    renderConnection();
  }

  function syncSSE() {
    const sid = desiredSSESessionId();
    const url = sid ? `/api/sessions/${encodeURIComponent(sid)}/events` : null;
    if (url === state.sse.url && state.sse.source) return;
    closeSSE();
    if (!url) return;
    openSSE(url, sid);
  }

  function openSSE(url, sessionId) {
    if (typeof EventSource === 'undefined') return;
    const generation = ++state.sse.generation;
    let source;
    try { source = new EventSource(url); } catch (_) { state.sse.status = 'reconnecting'; renderConnection(); return; }
    state.sse.source = source;
    state.sse.url = url;
    state.sse.sessionId = sessionId;
    state.sse.status = 'connecting';
    renderConnection();
    source.onopen = () => {
      if (generation !== state.sse.generation) return;
      state.sse.status = 'open';
      renderConnection();
    };
    source.onerror = () => {
      if (generation !== state.sse.generation) return;
      state.sse.status = 'reconnecting';
      renderConnection();
      if (source.readyState === EventSource.CLOSED) {
        if (state.sse.retryTimer) window.clearTimeout(state.sse.retryTimer);
        state.sse.retryTimer = window.setTimeout(() => {
          state.sse.retryTimer = null;
          if (generation !== state.sse.generation) return;
          const wanted = desiredSSESessionId();
          const wantedUrl = wanted ? `/api/sessions/${encodeURIComponent(wanted)}/events` : null;
          if (wantedUrl === url) { closeSSE(); openSSE(url, sessionId); }
          else syncSSE();
        }, 2200);
      }
    };
    for (const type of SSE_EVENTS) {
      source.addEventListener(type, (event) => {
        if (generation !== state.sse.generation) return;
        handleSSEEvent(type, event, sessionId);
      });
    }
  }

  function handleSSEEvent(type, event, sseSessionId) {
    let envelope;
    try { envelope = JSON.parse(event.data); } catch (_) { return; }
    const data = envelope && typeof envelope === 'object' && 'data' in envelope ? envelope.data : envelope;
    if (type === 'state') {
      if (data && typeof data === 'object') applyApiState(data);
      return;
    }
    if (type === 'frame') {
      if (state.route.name === 'dashboard' && data) ingestFrame(sseSessionId, data, { fromSSE: true });
      if (state.route.name === 'detail' && state.route.id === sseSessionId) scheduleDetailRefresh(220);
      scheduleStateRefresh(260);
      return;
    }
    if (type === 'mark') {
      if (state.route.name === 'dashboard' && data) ingestMark(sseSessionId, data);
      if (state.route.name === 'detail' && state.route.id === sseSessionId) scheduleDetailRefresh(180);
      scheduleStateRefresh(240);
      return;
    }
    if (type === 'pipeline') {
      const info = data && typeof data === 'object' ? data : {};
      const sid = info.session_id || sseSessionId;
      const pStatus = info.status || info.state || 'processing';
      if (state.route.name === 'dashboard' && sid === currentSessionId()) {
        state.live.pipeline = { ...info, status: pStatus };
        renderLivePipeline();
      }
      if (state.route.name === 'detail' && state.route.id === sid) scheduleDetailRefresh(180);
      if (pStatus === 'done' || pStatus === 'failed') scheduleStateRefresh(140);
      return;
    }
    if (type === 'track') {
      const info = data && typeof data === 'object' ? data : {};
      if (sseSessionId === currentSessionId() && state.apiState.session) {
        const session = state.apiState.session;
        if (info.track && ['sys', 'mic'].includes(info.track)) {
          if (!session.audio || typeof session.audio !== 'object') session.audio = {};
          if (!session.audio[info.track]) session.audio[info.track] = { file: `audio/${info.track}.wav`, offset_ms: null };
          if (info.offset_ms !== undefined) session.audio[info.track].offset_ms = info.offset_ms;
          if (info.error) {
            session.track_errors = { ...(session.track_errors || {}), [info.track]: info.error };
            session.error = session.error || info.error;
            notifyErrorOnce(info.error);
          }
          if (state.route.name === 'dashboard') updateDashboard();
        }
      }
      scheduleStateRefresh(220);
      return;
    }
    if (type === 'error') {
      const info = data && typeof data === 'object' ? data : { message: String(data || '发生未知错误') };
      const message = info.message || '发生未知错误';
      if (!info.session_id || info.session_id === currentSessionId() || info.session_id === state.route.id) {
        if (state.live.sessionId === (info.session_id || sseSessionId)) {
          state.live.lastError = message;
          if (state.route.name === 'dashboard') updateDashboard();
        }
      }
      notifyErrorOnce(message);
      scheduleStateRefresh(260);
      return;
    }
    if (type === 'session.started') {
      const meta = data && typeof data === 'object' ? data : {};
      if (meta.id && meta.id !== state.lastNotifiedStartId && !state.actionBusy) {
        state.lastNotifiedStartId = meta.id;
        toast(`录制已开始 · ${meta.title || '新会话'}`, 'success');
      }
      scheduleStateRefresh(120);
      return;
    }
    if (type === 'session.paused' || type === 'session.resumed') {
      scheduleStateRefresh(100);
      return;
    }
    if (type === 'session.stopped') {
      scheduleStateRefresh(80);
      if (state.route.name === 'dashboard') scheduleSessionsRefresh(180);
    }
  }

  // ------------------------------------------------------------------------
  // Dashboard — hero, live preview, recent sessions
  // ------------------------------------------------------------------------
  const HERO_COPY = {
    idle: { lead: '把这场会议，', accent: '好好记下来。', desc: '把系统声、麦克风与关键画面留在本机。需要时再让 AI 整理成逐字稿与纪要。' },
    recording: { lead: '此刻，正在被', accent: '记录。', desc: '系统声、麦克风与关键画面正在写入本机会话目录。关闭页面不会中断录制。' },
    paused: { lead: '暂停一下，', accent: '思路还在。', desc: '录制已暂停，已写入的音频与截图都会保留。点击恢复继续记录。' },
    stopped: { lead: '素材已归档，', accent: '等待整理。', desc: '原始素材已保存在本机。需要时再开始 AI 处理，只会调用你已配置的服务商。' },
    processing: { lead: '会后整理，', accent: '正在进行。', desc: '逐字稿、截图理解与纪要正在后台生成。可以离开这个页面，处理不会中断。' },
    done: { lead: '这场会议，已经', accent: '整理好了。', desc: '逐字稿、截图与报告已就绪。打开会话即可回看时间轴或导出报告。' },
    failed: { lead: '整理遇到了一点', accent: '问题。', desc: '会后处理没有完成，原始素材仍然保留。可以打开会话查看原因并重新运行。' },
    interrupted: { lead: '上一次记录，停在了', accent: '中途。', desc: '上次运行意外中断，已保留原始素材。打开会话可以继续 AI 处理。' },
  };

  function renderDashboard() {
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    const view = el('div', { class: 'dashboard', id: 'dashboard-view' });
    view.append(buildHero(), el('div', { class: 'dashboard-grid' }, buildLiveCard(), buildRecentCard()), buildRitualStrip());
    root.appendChild(view);
    updateDashboard();
  }

  function buildHero() {
    const hero = el('section', { class: 'hero-card', id: 'hero-card', dataset: { status: 'idle' }, attrs: { 'aria-labelledby': 'hero-title' } });
    const pill = el('span', { id: 'hero-pill', attrs: { role: 'status', 'aria-live': 'polite' } });
    const top = el('div', { class: 'hero-top' },
      el('div', { class: 'hero-eyebrow' }, pill, el('span', { class: 'kicker', text: 'RECORDING DESK / 录制台' })),
      el('span', { class: 'hero-consent' }, icon('shield'), '录制前请告知参会者并取得同意'),
    );
    const titleInput = el('input', {
      type: 'text', id: 'title-input', class: 'hero-title-input', value: state.titleDraft,
      placeholder: '例如：周一产品评审（可选）', maxLength: 120, autocomplete: 'off', spellcheck: false,
      attrs: { 'aria-label': '会议标题（可选）' },
      on: { input: (event) => { state.titleDraft = event.target.value; } },
    });
    const autoScreenshotInput = el('input', {
      type: 'checkbox', id: 'auto-screenshot-toggle', class: 'hero-auto-toggle-input',
      checked: autoScreenshotDesired(),
      attrs: { 'aria-describedby': 'auto-screenshot-hint' },
      on: { change: handleAutoScreenshotToggle },
    });
    const autoScreenshotToggle = el('label', {
      class: 'hero-auto-toggle',
      attrs: { for: 'auto-screenshot-toggle' },
    },
      autoScreenshotInput,
      el('span', { class: 'hero-auto-toggle-body' },
        el('span', { class: 'hero-auto-toggle-title', text: '自动截图' }),
        el('span', { class: 'hero-auto-toggle-hint', id: 'auto-screenshot-hint', text: '画面变化时自动留帧' }),
      ),
    );
    const controls = el('div', { class: 'hero-controls' },
      el('div', { class: 'hero-title-field' },
        el('span', { class: 'field-icon', attrs: { 'aria-hidden': 'true' } }, icon('file-text')),
        el('label', { class: 'sr-only', for: 'title-input', text: '会议标题（可选）' }),
        titleInput,
        el('span', { class: 'input-tag', text: '可选 · 最多 120 字' }),
      ),
      autoScreenshotToggle,
      el('div', { class: 'hero-buttons', id: 'hero-buttons', attrs: { role: 'group', 'aria-label': '录制控制' } }),
    );
    const timer = el('div', { class: 'timer-block' },
      el('span', { class: 'timer-label', text: 'ELAPSED / 已录制时长' }),
      el('div', { class: 'hero-timer', id: 'hero-timer', text: '00:00:00', attrs: { role: 'timer', 'aria-live': 'off' } }),
    );
    const main = el('div', { class: 'hero-main' },
      el('h1', { class: 'hero-title', id: 'hero-title' }),
      el('p', { class: 'hero-desc', id: 'hero-desc' }),
      timer,
      controls,
      el('div', { class: 'hero-shortcuts', id: 'hero-shortcuts', attrs: { 'aria-label': '快捷键提示' } }),
      el('div', { class: 'hero-notices', id: 'hero-notices' }),
    );
    const ticket = el('aside', { class: 'hero-ticket', attrs: { 'aria-label': '本次会话摘要' } },
      el('div', { class: 'ticket-head' }, el('span', { text: 'SESSION LEDGER / 本次记录' }), el('span', { class: 'ticket-live', text: 'LIVE' })),
      el('div', { class: 'ticket-rows', id: 'hero-ticket-body' }),
      el('p', { class: 'ticket-note', text: '关闭页面不会中断录制；音频、截图与报告都保存在这台电脑上。' }),
    );
    hero.append(top, el('div', { class: 'hero-grid' }, main, ticket));
    return hero;
  }

  function renderHeroShortcuts() {
    const container = $('#hero-shortcuts');
    if (!container) return;
    clear(container);
    container.appendChild(el('span', { class: 'shortcut-label', text: 'SHORTCUTS' }));
    const items = [['start', '开始'], ['mark', '标记'], ['pause', '暂停 / 恢复'], ['stop', '停止']];
    for (const [action, label] of items) {
      container.appendChild(el('span', { class: 'shortcut' }, el('kbd', { text: hotkeyLabel(action) }), el('span', { text: label })));
    }
  }

  function updateHeroButtons() {
    const container = $('#hero-buttons');
    if (!container) return;
    const s = state.apiState;
    const status = s.status;
    const active = Boolean(s.active_session_id);
    const busy = state.actionBusy;
    clear(container);
    const makeButton = (action, className, iconName, label, disabled, hotkeyAction) => {
      const isBusy = busy === action;
      const button = el('button', {
        type: 'button', class: `btn ${className}`, disabled: Boolean(disabled || busy),
        dataset: { action },
        attrs: { title: disabled && busy ? '正在处理上一个操作…' : label },
        on: { click: () => handleAction(action) },
      });
      if (isBusy) button.appendChild(el('span', { class: action === 'stop' ? 'spinner' : 'spinner spinner-light', attrs: { 'aria-hidden': 'true' } }));
      else button.appendChild(icon(iconName));
      button.appendChild(el('span', { text: label }));
      if (hotkeyAction) button.appendChild(el('kbd', { text: hotkeyLabel(hotkeyAction) }));
      return button;
    };
    const startDisabled = !canStartRecording();
    container.appendChild(makeButton('start', 'btn-record btn-start', 'play', busy === 'start' ? '正在开始…' : '开始录制', startDisabled, 'start'));
    const canPause = active && ['recording', 'paused'].includes(status);
    const pauseAction = status === 'paused' ? 'resume' : 'pause';
    const pauseLabel = busy === 'pause' ? '正在暂停…' : busy === 'resume' ? '正在恢复…' : status === 'paused' ? '恢复录制' : '暂停录制';
    const pauseButton = makeButton(pauseAction, `btn-hero-ghost${status === 'paused' ? ' is-resume' : ''}`, status === 'paused' ? 'play' : 'pause', pauseLabel, !canPause, 'pause');
    if (!canPause) pauseButton.title = active ? '当前状态不可暂停或恢复' : '开始录制后可用';
    container.appendChild(pauseButton);
    const markDisabled = !(active && status === 'recording');
    const markButton = makeButton('mark', 'btn-hero-ghost', 'camera', busy === 'mark' ? '正在标记…' : '手动截图', markDisabled, 'mark');
    if (markDisabled) markButton.title = status === 'paused' ? '录制已暂停，恢复后才能手动截图' : '开始录制后可用';
    container.appendChild(markButton);
    const stopDisabled = !(active && ['recording', 'paused'].includes(status));
    const stopButton = makeButton('stop', 'btn-hero-stop', 'stop', busy === 'stop' ? '正在保存…' : '停止并保存', stopDisabled, 'stop');
    if (stopDisabled) stopButton.title = active ? '当前状态不可停止' : '开始录制后可用';
    container.appendChild(stopButton);
  }

  function renderHeroNotices() {
    const container = $('#hero-notices');
    if (!container) return;
    clear(container);
    const s = state.apiState;
    const sess = s.session;
    const current = currentSessionId();
    const notices = [];
    if (sess && sess.error) {
      notices.push(el('div', { class: 'hero-notice hero-notice-error', attrs: { role: 'status' } },
        icon('alert'), el('span', {}, '采集 / 处理提示：', String(sess.error))));
    }
    if (state.live.lastError && state.live.sessionId === current && (!sess || state.live.lastError !== sess.error)) {
      notices.push(el('div', { class: 'hero-notice hero-notice-error', attrs: { role: 'status' } },
        icon('alert'), el('span', {}, String(state.live.lastError))));
    }
    if (!s.config_ready) {
      notices.push(el('div', { class: 'hero-notice hero-notice-warn' },
        icon('info'),
        el('span', {}, 'AI 配置尚未完整（至少需要 ASR 与纪要 LLM）。录制与保存不受影响，会后处理前请先完成 ', el('a', { href: '#/config', text: '设置' }), '。'),
      ));
    }
    if (s.status === 'interrupted' && sess && sess.id) {
      notices.push(el('div', { class: 'hero-notice hero-notice-warn' },
        icon('alert'),
        el('span', {}, '上次运行意外中断，原始素材已保留。', el('a', { href: `#/session/${encodeURIComponent(sess.id)}`, text: '打开会话继续处理 →' })),
      ));
    }
    for (const notice of notices) container.appendChild(notice);
    container.hidden = notices.length === 0;
  }

  function healthInfo(track) {
    const sess = state.apiState.session;
    const audio = sess && sess.audio ? sess.audio[track] : null;
    const error = sess && sess.track_errors ? sess.track_errors[track] : null;
    if (error) return { state: 'error', text: '采集异常', detail: String(error) };
    if (audio && audio.offset_ms !== null && audio.offset_ms !== undefined) return { state: 'ready', text: '已就绪', detail: '' };
    return { state: 'waiting', text: '等待信号', detail: '' };
  }

  function renderHeroTicket() {
    const container = $('#hero-ticket-body');
    if (!container) return;
    clear(container);
    const s = state.apiState;
    const sess = s.session;
    const row = (key, valueNode) => el('div', { class: 'ticket-row' }, el('span', { class: 'ticket-key', text: key }), valueNode);
    // 当前会话
    const sessionValue = sess
      ? el('div', { class: 'ticket-val' }, String(sess.title || '未命名会议'), el('span', { class: 'ticket-val-sub', text: String(sess.id || '') }))
      : el('div', { class: 'ticket-val is-muted' }, '尚未开始', el('span', { class: 'ticket-val-sub', text: '等待第一次录制' }));
    container.appendChild(row('当前会话', sessionValue));
    // 开始时间
    const timeValue = sess && sess.created_at
      ? el('div', { class: 'ticket-val' }, formatDateTime(sess.created_at), el('span', { class: 'ticket-val-sub', text: sess.ended_at ? `结束于 ${formatDateTime(sess.ended_at)}` : '本机时间' }))
      : el('div', { class: 'ticket-val is-muted' }, '—');
    container.appendChild(row('开始时间', timeValue));
    // 已捕获
    const frames = sess ? Number(sess.frames_count) || 0 : 0;
    const marks = sess ? Number(sess.marks_count) || 0 : 0;
    const capturedValue = sess
      ? el('div', { class: 'ticket-val' }, `${frames} 张截图`, el('span', { class: 'ticket-val-sub', text: `${marks} 个手动标记` }))
      : el('div', { class: 'ticket-val is-muted' }, '—', el('span', { class: 'ticket-val-sub', text: '关键画面与标记会出现在这里' }));
    container.appendChild(row('已捕获', capturedValue));
    // 采集健康
    const healthWrap = el('div', { class: 'ticket-val' });
    const healthBox = el('div', { class: 'ticket-health' });
    for (const [track, label, iconName] of [['sys', '系统声', 'volume'], ['mic', '麦克风', 'mic']]) {
      const info = healthInfo(track);
      const line = el('span', { class: 'health-line', dataset: { state: info.state }, attrs: { title: info.detail || `${label}${info.text}` } },
        icon(iconName), el('span', { text: label }), el('span', { class: 'health-dot' }), el('span', { text: info.text }));
      healthBox.appendChild(line);
    }
    healthWrap.appendChild(healthBox);
    container.appendChild(row('采集健康', healthWrap));
  }

  function buildLiveCard() {
    return el('section', { class: 'live-card card', id: 'live-card', attrs: { 'aria-labelledby': 'live-card-title' } },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-head-copy' },
          el('span', { class: 'kicker', text: 'LIVE PREVIEW' }),
          el('h2', { class: 'card-title', id: 'live-card-title', text: '实时画面' }),
          el('p', { class: 'card-sub', id: 'live-card-sub' }),
        ),
        el('div', { class: 'card-head-meta', id: 'live-card-meta' }),
      ),
      el('div', { id: 'live-content' }),
    );
  }

  function buildRecentCard() {
    return el('section', { class: 'recent-card card', id: 'recent-card', attrs: { 'aria-labelledby': 'recent-title' } },
      el('div', { class: 'card-head' },
        el('div', { class: 'card-head-copy' },
          el('span', { class: 'kicker', text: 'RECENT SESSIONS' }),
          el('h2', { class: 'card-title', id: 'recent-title', text: '最近会话' }),
          el('p', { class: 'card-sub', text: '回到最近一场，或继续未完成的整理。' }),
        ),
        el('a', { class: 'link-arrow', href: '#/sessions' }, '查看全部', icon('arrow-right')),
      ),
      el('div', { id: 'recent-sessions' }),
      el('div', { class: 'recent-foot' },
        el('span', { class: 'recent-foot-text', text: '素材与报告仅保存在本机。' }),
        el('button', {
          class: 'btn btn-sm btn-ghost', type: 'button',
          on: { click: () => { const input = $('#title-input'); if (input && !input.disabled) { input.scrollIntoView({ block: 'center', behavior: 'smooth' }); input.focus(); } } },
        }, icon('play'), '准备新录制'),
      ),
    );
  }

  function buildRitualStrip() {
    const items = [
      ['01', '录制 · 留住现场', '系统声、麦克风与关键画面各自落盘，所有素材都留在这台电脑上。'],
      ['02', '标记 · 留住重点', `按下 ${hotkeyLabel('mark')} 或点击「手动截图」，重要瞬间会被单独高亮。`],
      ['03', '整理 · 生成纪要', '停止后按需调用已配置的 AI 服务，产出逐字稿、纪要、报告与导出文件。'],
    ];
    return el('section', { class: 'ritual-strip', attrs: { 'aria-label': '工作流说明' } },
      items.map(([num, title, text]) => el('div', { class: 'ritual' },
        el('span', { class: 'ritual-num', text: num }),
        el('div', {}, el('div', { class: 'ritual-title', text: title }), el('div', { class: 'ritual-text', text })),
      )),
    );
  }

  function updateHeroTitle(status) {
    const title = $('#hero-title');
    if (!title) return;
    const copy = HERO_COPY[status] || HERO_COPY.idle;
    clear(title);
    title.append(document.createTextNode(copy.lead), el('span', { class: 'accent', text: copy.accent }));
  }

  function updateDashboard() {
    const root = $('#dashboard-view');
    if (!root) return;
    const s = state.apiState;
    const sess = s.session;
    const status = s.status || 'idle';
    const active = Boolean(s.active_session_id) && ['recording', 'paused'].includes(status);
    const hero = $('#hero-card');
    if (hero) hero.dataset.status = status;
    const pill = $('#hero-pill');
    if (pill) { clear(pill); pill.appendChild(statusPill(status)); }
    updateHeroTitle(status);
    const desc = $('#hero-desc');
    if (desc) desc.textContent = (HERO_COPY[status] || HERO_COPY.idle).desc;
    const timer = $('#hero-timer');
    if (timer) timer.textContent = formatDuration(currentElapsedMs());
    const input = $('#title-input');
    if (input) {
      input.disabled = active;
      input.placeholder = active ? '录制进行中，标题已锁定' : (status === 'paused' ? '录制已暂停，标题已锁定' : '例如：周一产品评审（可选）');
      if (document.activeElement !== input && input.value !== state.titleDraft) input.value = state.titleDraft;
    }
    updateHeroButtons();
    updateAutoScreenshotControl();
    renderHeroShortcuts();
    renderHeroNotices();
    renderHeroTicket();
    updateLiveCard();
  }

  async function handleAction(action) {
    if (state.actionBusy) return;
    const s = state.apiState;
    if (action === 'start' && !canStartRecording()) return;
    if ((action === 'pause' || action === 'resume') && !(s.active_session_id && ['recording', 'paused'].includes(s.status))) return;
    if (action === 'mark' && !(s.active_session_id && s.status === 'recording')) return;
    if (action === 'stop' && !(s.active_session_id && ['recording', 'paused'].includes(s.status))) return;
    state.actionBusy = action;
    updateHeroButtons();
    try {
      if (action === 'start') {
        const title = state.titleDraft.trim();
        const toggle = $('#auto-screenshot-toggle');
        const autoScreenshot = toggle ? Boolean(toggle.checked) : Boolean(state.autoScreenshotDraft);
        const payload = { auto_screenshot: autoScreenshot };
        if (title) payload.title = title;
        const meta = await apiPost('/api/record/start', payload);
        if (meta && meta.id) state.lastNotifiedStartId = meta.id;
        state.titleDraft = '';
        const input = $('#title-input');
        if (input) input.value = '';
        toast('录制已开始。请先告知参会者并取得同意。', 'success');
      } else if (action === 'pause') {
        await apiPost('/api/record/pause', {});
        toast('录制已暂停，已写入的素材会保留。', 'info');
      } else if (action === 'resume') {
        await apiPost('/api/record/resume', {});
        toast('已恢复录制。', 'success');
      } else if (action === 'mark') {
        const frame = await apiPost('/api/record/mark', {});
        const sid = state.apiState.active_session_id || (state.apiState.session && state.apiState.session.id);
        if (sid && frame && typeof frame === 'object') ingestFrame(sid, frame, { flash: true });
        if (Date.now() - state.lastMarkToastAt > 1200) {
          state.lastMarkToastAt = Date.now();
          toast(`已手动标记 · ${formatTime(frame && frame.ts !== undefined ? frame.ts : currentElapsedMs())}`, 'success');
        }
      } else if (action === 'stop') {
        await apiPost('/api/record/stop', {});
        toast('录制已停止并保存，素材已保留在本机。', 'success');
      }
    } catch (error) {
      notifyErrorOnce(error && error.message ? error.message : '操作失败，请稍后重试。');
    } finally {
      state.actionBusy = '';
      await refreshState({ silent: true, force: true });
      if (state.route.name === 'dashboard') updateDashboard();
      if (state.route.name === 'detail') scheduleDetailRefresh(80);
      if (state.route.name === 'history') refreshSessions({ silent: true });
    }
  }

  async function handleAutoScreenshotToggle(event) {
    const input = event && event.target ? event.target : $('#auto-screenshot-toggle');
    if (!input) return;
    const desired = Boolean(input.checked);
    if (!isActiveRecording()) {
      state.autoScreenshotDraft = desired;
      updateAutoScreenshotControl();
      return;
    }
    if (state.autoScreenshotPending !== null) {
      updateAutoScreenshotControl();
      return;
    }
    const previous = Boolean(state.apiState.auto_screenshot);
    state.autoScreenshotPending = desired;
    updateAutoScreenshotControl();
    try {
      const result = await apiPost('/api/record/auto-screenshot', { enabled: desired });
      state.autoScreenshotPending = null;
      if (result && typeof result.auto_screenshot === 'boolean') {
        state.apiState = { ...state.apiState, auto_screenshot: result.auto_screenshot };
        state.stateSignature = stateSignature(state.apiState);
      }
      updateDashboard();
    } catch (error) {
      state.autoScreenshotPending = null;
      state.apiState = { ...state.apiState, auto_screenshot: previous };
      state.stateSignature = stateSignature(state.apiState);
      updateDashboard();
      notifyErrorOnce(error && error.message ? error.message : '切换自动截图失败，请稍后重试。');
    } finally {
      state.autoScreenshotPending = null;
      updateAutoScreenshotControl();
    }
  }

  // Live preview / event stream builders
  function buildIdleLive() {
    return el('div', { class: 'idle-live' },
      el('div', { class: 'idle-live-copy' },
        el('span', { class: 'kicker', text: 'READY WHEN YOU ARE' }),
        el('h3', { class: 'idle-live-title' }, '从一次安静的记录，', el('em', { text: '开始。' })),
        el('p', { class: 'idle-live-text', text: '没有会议正在进行。你可以在上方填写标题后开始录制；也可以先回看最近一场会话的截图与纪要。' }),
        el('div', { class: 'idle-steps' },
          el('div', { class: 'idle-step' }, el('span', { class: 'idle-step-num', text: '01' }), el('div', {}, el('div', { class: 'idle-step-title', text: '先告知，再开始' }), el('div', { class: 'idle-step-text', text: '录制前请告知参会者并取得同意；素材默认只保存在本机。' }))),
          el('div', { class: 'idle-step' }, el('span', { class: 'idle-step-num', text: '02' }), el('div', {}, el('div', { class: 'idle-step-title', text: '专注于会议本身' }), el('div', { class: 'idle-step-text', text: '系统会在画面变化时自动留帧；重要时刻按一下手动标记。' }))),
          el('div', { class: 'idle-step' }, el('span', { class: 'idle-step-num', text: '03' }), el('div', {}, el('div', { class: 'idle-step-title', text: '会后按需整理' }), el('div', { class: 'idle-step-text', text: '只有你发起 AI 处理时，才会调用已配置的服务商生成逐字稿与报告。' }))),
        ),
      ),
      el('div', { class: 'idle-live-art', attrs: { 'aria-hidden': 'true' } },
        el('div', { class: 'art-head' }, el('span', { text: 'MREC · FIELD NOTES' }), el('span', { text: 'NO. 01' })),
        el('div', { class: 'art-wave' }, Array.from({ length: 12 }, () => el('span'))),
        el('div', { class: 'art-foot' },
          el('div', {}, el('div', { class: 'art-foot-title', text: '声音、画面与标记，' }), el('div', { class: 'art-foot-sub', text: '各得其所 · 本地优先 · 随时可回看' })),
          el('span', { class: 'art-seal', text: 'REC' }),
        ),
      ),
    );
  }

  function buildLiveLayout() {
    return el('div', { class: 'live-layout' },
      el('div', { class: 'preview-column' },
        el('div', { id: 'live-preview' }),
        el('div', { id: 'live-pipeline-slot' }),
      ),
      el('div', { class: 'event-panel' },
        el('div', { class: 'event-panel-head' },
          el('span', { class: 'event-panel-title', text: '最近动态' }),
          el('span', { class: 'event-count', id: 'live-event-count', text: 'LATEST 8' }),
        ),
        el('div', { class: 'event-list', id: 'live-events', attrs: { role: 'log', 'aria-live': 'polite', 'aria-relevant': 'additions', 'aria-label': '最近截图与标记' } }),
      ),
    );
  }

  function ensureLiveLayout() {
    const content = $('#live-content');
    if (!content) return;
    const sid = currentSessionId();
    const mode = sid ? 'session' : 'idle';
    if (content.dataset.mode !== mode || content.dataset.sessionId !== (sid || '')) {
      content.dataset.mode = mode;
      content.dataset.sessionId = sid || '';
      clear(content);
      content.appendChild(sid ? buildLiveLayout() : buildIdleLive());
    }
  }

  function updateLiveCard() {
    if (!$('#dashboard-view')) return;
    const sid = currentSessionId();
    const status = state.apiState.status;
    const sess = state.apiState.session;
    const title = $('#live-card-title');
    const sub = $('#live-card-sub');
    const meta = $('#live-card-meta');
    if (title) title.textContent = sid && ['stopped', 'done', 'failed', 'interrupted'].includes(status) ? '最近画面' : '实时画面';
    if (sub) {
      let text = '开始录制后，最新画面与标记会出现在这里。';
      if (sid) {
        if (status === 'recording') text = '最新关键帧会随录制实时出现，手动标记会高亮显示。';
        else if (status === 'paused') text = '录制已暂停，画面停留在最后一帧。';
        else if (status === 'processing') text = '会后整理中，下方保留最近画面与动态。';
        else text = '这场会话的最后画面与最近动态。';
      }
      sub.textContent = text;
    }
    if (meta) {
      clear(meta);
      if (sid && sess) {
        meta.appendChild(el('span', { class: 'chip' }, icon('image'), `${Number(sess.frames_count) || 0} 张截图`));
        meta.appendChild(el('span', { class: 'chip' }, icon('flag'), `${Number(sess.marks_count) || 0} 个标记`));
        if (status === 'processing') meta.appendChild(el('span', { class: 'chip chip-teal' }, icon('sparkles'), 'AI 整理中'));
      } else {
        meta.appendChild(el('span', { class: 'chip' }, icon('clock'), '待命中'));
      }
    }
    ensureLiveLayout();
    if (!sid) return;
    renderLivePreview();
    renderLivePipeline();
    renderEventList();
  }

  function renderLivePreview(options = {}) {
    const container = $('#live-preview');
    if (!container) return;
    const sid = currentSessionId();
    if (!sid) return;
    const flash = Boolean(options.flash);
    const f = state.live.latestFrame;
    clear(container);
    const stage = el('div', { class: `preview-stage${flash ? ' is-new is-flash' : ''}` });
    if (!f) {
      const status = state.apiState.status;
      let text = '开始录制后，最新关键帧会出现在这里。';
      if (status === 'recording') text = '画面稳定或发生变化时会自动留帧；也可以随时手动截图。';
      else if (status === 'paused') text = '录制已暂停，恢复后继续捕捉画面。';
      else if (state.live.seeded) text = '这场会话没有保留截图。';
      stage.appendChild(el('div', { class: 'preview-empty' },
        el('span', { class: 'preview-empty-art' }, icon('scan', 'icon icon-lg')),
        el('span', { class: 'preview-empty-title', text: status === 'recording' ? '正在等待第一张截图' : '还没有可预览的画面' }),
        el('span', { class: 'preview-empty-text', text }),
        el('span', { class: 'preview-empty-code', text: 'LIVE FRAME · STANDBY' }),
      ));
      container.appendChild(stage);
      container.appendChild(el('div', { class: 'preview-caption' },
        el('div', { class: 'preview-caption-left' }, el('span', { class: 'preview-caption-title', text: '画面预览' })),
        el('span', { class: 'preview-caption-right', text: '等待画面写入' }),
      ));
      return;
    }
    const manual = Boolean(f.__manual || frameIsManual(f, []));
    const src = frameUrl(sid, f.file, f);
    const img = el('img', {
      class: 'preview-image', src, alt: `最新截图 ${formatTime(f.ts)}${manual ? '，手动标记' : ''}`,
      on: { error: () => {
        img.remove();
        stage.appendChild(el('div', { class: 'preview-empty' },
          el('span', { class: 'preview-empty-art' }, icon('image', 'icon icon-lg')),
          el('span', { class: 'preview-empty-title', text: '截图暂时无法读取' }),
          el('span', { class: 'preview-empty-text', text: '图片可能仍在写入，或已被清理。稍后会自动刷新。' }),
        ));
      } },
    });
    stage.appendChild(img);
    stage.appendChild(el('div', { class: 'preview-overlay' },
      el('span', { class: `preview-tag${manual ? ' is-manual' : ''}` }, icon(manual ? 'flag' : 'camera'), manual ? '手动标记' : '自动截图'),
      el('span', { class: 'preview-time', text: formatTime(f.ts) }),
    ));
    container.appendChild(stage);
    const left = el('div', { class: 'preview-caption-left' }, el('span', { class: 'preview-caption-title', text: `截图 #${f.id || '—'}` }));
    const reasons = Array.isArray(f.reasons) && f.reasons.length ? f.reasons : (manual ? ['manual'] : []);
    const shown = new Set();
    for (const reason of reasons) {
      const label = reasonLabel(reason);
      if (shown.has(label)) continue;
      shown.add(label);
      left.appendChild(el('span', { class: `reason-tag${reason === 'manual' ? ' is-manual' : ''}`, text: label }));
    }
    if (f.frame_type) left.appendChild(el('span', { class: 'chip chip-mono', text: String(f.frame_type) }));
    const rightText = [f.width && f.height ? `${f.width} × ${f.height}` : '', frameBasename(f.file)].filter(Boolean).join(' · ');
    container.appendChild(el('div', { class: 'preview-caption' }, left, el('span', { class: 'preview-caption-right', text: rightText })));
  }

  function renderLivePipeline() {
    const slot = $('#live-pipeline-slot');
    if (!slot) return;
    clear(slot);
    const status = state.apiState.status;
    let p = state.live.pipeline;
    if (!p && status === 'processing') p = { status: 'processing', stage: 'queued', progress: 0, message: '已进入会后处理队列' };
    if (!p || (p.status || p.state) !== 'processing' || status !== 'processing') return;
    const progress = clampPercent(p.progress);
    const stageLabel = STAGE_LABELS[p.stage] || p.stage || '';
    slot.appendChild(el('div', { class: 'live-pipeline' },
      el('div', { class: 'live-pipeline-top' },
        el('span', {}, icon('sparkles', 'icon icon-sm'), ' AI 处理中', stageLabel ? ` · ${stageLabel}` : ''),
        el('span', { class: 'mono', text: `${progress}%` }),
      ),
      el('div', { class: 'progress-track' }, el('span', { class: 'progress-bar', style: { width: `${progress}%` } })),
      p.message ? el('div', { class: 'live-pipeline-msg', text: String(p.message) }) : null,
    ));
  }

  function renderEventList() {
    const container = $('#live-events');
    if (!container) return;
    clear(container);
    const events = state.live.events;
    const count = $('#live-event-count');
    if (count) count.textContent = events.length ? `LATEST ${events.length}` : 'LATEST 8';
    if (!events.length) {
      container.appendChild(el('div', { class: 'event-empty' }, icon('list'), '录制开始后，截图与手动标记会按时间出现在这里。'));
      return;
    }
    const now = Date.now();
    for (const event of events) {
      const manual = Boolean(event.manual);
      const frame = event.frame;
      const mark = event.mark;
      const ts = event.ts !== undefined ? event.ts : (frame ? frame.ts : mark ? mark.ts : 0);
      const isNew = event.addedAt && now - event.addedAt < 1200;
      const isHighlight = state.live.highlightKey === event.key;
      const idText = frame && frame.id ? `#${frame.id}` : mark && mark.id ? String(mark.id) : '';
      const title = manual ? '手动标记' : '自动截图';
      const metaText = [idText, formatTime(ts), manual ? '已高亮' : '自动留帧'].filter(Boolean).join(' · ');
      container.appendChild(el('div', {
        class: `event-item${manual ? ' is-manual' : ''}${isHighlight ? ' is-highlight' : ''}${isNew ? ' is-new' : ''}`,
        dataset: { key: event.key },
      },
        el('span', { class: 'event-icon' }, icon(manual ? 'flag' : 'camera')),
        el('span', { class: 'event-body' },
          el('span', { class: 'event-title', text: title }),
          el('span', { class: 'event-meta', text: metaText }),
        ),
        el('span', { class: 'event-tag', text: manual ? '标记' : '截图' }),
      ));
    }
  }

  async function refreshSessions(options = {}) {
    const { silent = false } = options;
    const seq = ++state.sessionsSeq;
    state.sessionsLoading = true;
    try {
      const raw = await apiGet('/api/sessions');
      if (seq !== state.sessionsSeq) return;
      const list = raw && Array.isArray(raw.sessions) ? raw.sessions : (Array.isArray(raw) ? raw : []);
      state.sessions = list.filter((item) => item && typeof item === 'object');
      state.sessionsLoaded = true;
      state.sessionsError = null;
      state.sessionsLoading = false;
      if (state.route.name === 'dashboard') renderRecentSessions();
      if (state.route.name === 'history') renderHistoryList();
    } catch (error) {
      if (seq !== state.sessionsSeq) return;
      state.sessionsLoading = false;
      state.sessionsError = error && error.message ? error.message : '会话列表加载失败';
      if (state.route.name === 'dashboard') renderRecentSessions();
      if (state.route.name === 'history') {
        renderHistoryList();
        if (state.sessionsLoaded && !silent) notifyErrorOnce(state.sessionsError);
      }
    }
  }

  function renderRecentSessions() {
    const container = $('#recent-sessions');
    if (!container) return;
    clear(container);
    if (!state.sessionsLoaded) {
      if (state.sessionsError) {
        container.appendChild(el('div', { class: 'empty-state compact' },
          el('span', { class: 'empty-art' }, icon('alert')),
          el('div', { class: 'empty-title', text: '会话列表暂时不可用' }),
          el('div', { class: 'empty-text', text: state.sessionsError }),
          el('div', { class: 'empty-actions' }, el('button', { class: 'btn btn-sm btn-ghost', type: 'button', on: { click: () => refreshSessions({ silent: true }) } }, icon('refresh'), '重试')),
        ));
      } else {
        container.appendChild(el('div', { class: 'history-loading' }, el('span', { class: 'spinner spinner-dark' }), '正在读取最近会话…'));
      }
      return;
    }
    if (!state.sessions.length) {
      container.appendChild(el('div', { class: 'empty-state compact' },
        el('span', { class: 'empty-art' }, icon('archive')),
        el('div', { class: 'empty-title', text: '还没有会话记录' }),
        el('div', { class: 'empty-text', text: '按下「开始录制」，第一场会议就会出现在这里。' }),
      ));
      return;
    }
    const list = el('div', { class: 'recent-list' });
    state.sessions.slice(0, 4).forEach((meta, index) => {
      const title = String(meta.title || '未命名会议');
      list.appendChild(el('a', { class: 'recent-item', href: `#/session/${encodeURIComponent(meta.id)}`, attrs: { 'aria-label': `打开会话：${title}` } },
        el('span', { class: 'recent-index', text: pad2(index + 1) }),
        el('span', { class: 'recent-body' },
          el('span', { class: 'recent-title', text: title }),
          el('span', { class: 'recent-meta' },
            el('span', { text: formatDateShort(meta.created_at) }),
            el('span', { class: 'mono', text: formatDuration(meta.duration_ms) }),
            el('span', { text: `${Number(meta.frames_count) || 0} 张截图` }),
          ),
        ),
        statusPill(meta.status),
        el('span', { class: 'recent-arrow' }, icon('arrow-right')),
      ));
    });
    container.appendChild(list);
  }

  // ------------------------------------------------------------------------
  // History
  // ------------------------------------------------------------------------
  const HISTORY_STATUS_OPTIONS = [
    ['all', '全部状态'], ['recording', '录制中'], ['paused', '已暂停'], ['stopped', '已保存'],
    ['processing', 'AI 处理中'], ['done', '已完成'], ['failed', '处理失败'], ['interrupted', '已中断'],
  ];

  async function refreshUpdateStatus() {
    try {
      const result = await apiGet('/api/update');
      state.update.result = result && typeof result === 'object' ? result : null;
      if (state.route.name === 'history') renderHistory();
    } catch (_) { /* 更新提示失败不影响主界面 */ }
  }

  async function checkForUpdate() {
    if (state.update.checking) return;
    state.update.checking = true;
    if (state.route.name === 'history') renderHistory();
    try {
      const result = await apiPost('/api/update/check', {});
      state.update.result = result && typeof result === 'object' ? result : null;
      if (result && result.ok) {
        if (result.update_available) toast(`发现新版本 ${result.latest}。`, 'success', { duration: 4200 });
        else toast('已是最新版本。', 'info');
      } else {
        toast((result && result.error) || '检查更新失败。', 'warn', { duration: 4200 });
      }
    } catch (error) {
      toast(error && error.message ? error.message : '检查更新失败。', 'warn', { duration: 4200 });
    } finally {
      state.update.checking = false;
      if (state.route.name === 'history') renderHistory();
    }
  }

  function renderUpdateBanner() {
    const result = state.update.result;
    if (!result || !result.update_available || state.update.dismissed) return null;
    return el('div', { class: 'update-banner card', role: 'status' },
      el('span', { class: 'update-banner-icon' }, icon('sparkles')),
      el('div', { class: 'update-banner-copy' },
        el('strong', { text: `发现新版本 ${result.latest || ''}`.trim() }),
        el('span', { text: `当前版本 ${result.current || '未知'}；只提示，不会自动下载或安装。` }),
      ),
      result.url ? el('a', { class: 'btn btn-primary btn-sm', href: result.url, target: '_blank', rel: 'noopener noreferrer' }, icon('external'), '打开发布页') : null,
      el('button', {
        class: 'icon-btn', type: 'button', attrs: { 'aria-label': '本次忽略更新提示', title: '本次忽略' },
        on: { click: () => { state.update.dismissed = true; renderHistory(); } },
      }, icon('x')),
    );
  }

  function renderHistory() {
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    const view = el('div', { class: 'history-page', id: 'history-view' });
    const head = el('div', { class: 'page-head' },
      el('div', { class: 'page-head-copy' },
        el('span', { class: 'kicker', text: 'ARCHIVE / 会话档案' }),
        el('h1', { class: 'page-title' }, '历史会话', el('span', { class: 'title-dot', text: '.' })),
        el('p', { class: 'page-lede', text: '每一场记录都留在这里：原始截图、逐字稿、纪要，以及可随时打开的导出报告。' }),
      ),
      el('div', { class: 'head-actions' },
        el('button', { class: 'btn btn-ghost', type: 'button', on: { click: () => openImportModal() } }, icon('download'), '导入视频'),
        el('button', { class: 'btn btn-ghost', type: 'button', on: { click: () => checkForUpdate() } }, icon('refresh'), state.update.checking ? '检查中…' : '检查更新'),
        el('button', { class: 'btn btn-ghost', type: 'button', on: { click: () => { refreshSessions({ silent: false }); toast('正在刷新会话列表…', 'info', { duration: 1600 }); } } }, icon('refresh'), '刷新列表'),
        el('a', { class: 'btn btn-primary', href: '#/' }, icon('play'), '开始新录制'),
      ),
    );
    const searchInput = el('input', {
      type: 'search', id: 'history-search', class: 'input', value: state.history.query,
      placeholder: '搜索标题或会话编号…', autocomplete: 'off', spellcheck: false,
      attrs: { 'aria-label': '搜索会话标题或编号' },
      on: { input: (event) => {
        state.history.query = event.target.value;
        const clearButton = $('#history-search-clear');
        if (clearButton) clearButton.hidden = !event.target.value;
        renderHistoryList();
      } },
    });
    const clearSearch = el('button', {
      class: 'search-clear', id: 'history-search-clear', type: 'button', hidden: !state.history.query,
      attrs: { 'aria-label': '清除搜索' },
      on: { click: () => {
        state.history.query = '';
        if (searchInput) { searchInput.value = ''; searchInput.focus(); }
        const button = $('#history-search-clear'); if (button) button.hidden = true;
        renderHistoryList();
      } },
    }, icon('x'));
    const searchField = el('div', { class: 'search-field' }, icon('search'), searchInput, clearSearch);
    const statusSelect = el('select', {
      id: 'history-status', class: 'select filter-select', attrs: { 'aria-label': '按状态筛选会话' },
      on: { change: (event) => {
        state.history.status = event.target.value;
        state.prefs.historyStatus = event.target.value;
        savePrefs();
        renderHistoryList();
      } },
    }, HISTORY_STATUS_OPTIONS.map(([value, label]) => el('option', { value, text: label, selected: state.history.status === value })));
    if (!HISTORY_STATUS_OPTIONS.some(([value]) => value === state.history.status)) {
      statusSelect.appendChild(el('option', { value: state.history.status, text: state.history.status, selected: true }));
    }
    const stats = el('div', { class: 'toolbar-stats', id: 'history-stats', attrs: { 'aria-live': 'polite' } });
    const toolbar = el('div', { class: 'toolbar card', attrs: { role: 'search' } }, searchField, statusSelect, stats);
    appendChildren(view, [head, renderUpdateBanner(), toolbar, el('div', { id: 'history-list' })]);
    root.appendChild(view);
    renderHistoryList();
  }

  function filterSessions() {
    const query = state.history.query.trim().toLowerCase();
    const status = state.history.status;
    return state.sessions.filter((meta) => {
      if (status !== 'all' && meta.status !== status) return false;
      if (!query) return true;
      const haystack = [meta.title, meta.id, statusInfo(meta.status).label, meta.status, meta.archived ? '已归档 archived' : ''].map((v) => String(v || '').toLowerCase()).join(' ');
      return haystack.includes(query);
    });
  }

  function renderHistoryStats(filteredCount) {
    const stats = $('#history-stats');
    if (!stats) return;
    clear(stats);
    const all = state.sessions.length;
    const done = state.sessions.filter((meta) => meta.status === 'done').length;
    const active = state.sessions.filter((meta) => ['recording', 'paused', 'processing'].includes(meta.status)).length;
    stats.append(
      el('span', { class: 'toolbar-stat' }, el('strong', { text: String(all) }), '全部'),
      el('span', { class: 'toolbar-stat' }, el('strong', { text: String(filteredCount) }), '当前显示'),
      el('span', { class: 'toolbar-stat' }, el('strong', { text: String(done) }), '已完成'),
      el('span', { class: 'toolbar-stat' }, el('strong', { text: String(active) }), '进行中'),
    );
  }

  function renderHistoryList() {
    const container = $('#history-list');
    if (!container) return;
    clear(container);
    const filtered = state.sessionsLoaded ? filterSessions() : [];
    renderHistoryStats(filtered.length);
    if (!state.sessionsLoaded) {
      if (state.sessionsError) {
        container.appendChild(el('section', { class: 'card empty-state' },
          el('span', { class: 'empty-art' }, icon('alert')),
          el('div', { class: 'empty-title', text: '会话列表暂时不可用' }),
          el('div', { class: 'empty-text', text: state.sessionsError }),
          el('div', { class: 'empty-actions' }, el('button', { class: 'btn btn-primary', type: 'button', on: { click: () => refreshSessions({ silent: false }) } }, icon('refresh'), '重试')),
        ));
      } else {
        container.appendChild(el('div', { class: 'history-loading' }, el('span', { class: 'spinner spinner-dark' }), '正在读取历史会话…'));
      }
      return;
    }
    if (!state.sessions.length) {
      container.appendChild(el('section', { class: 'card empty-state' },
        el('span', { class: 'empty-art' }, icon('archive', 'icon icon-lg')),
        el('h2', { class: 'empty-title', text: '还没有历史会话' }),
        el('p', { class: 'empty-text', text: '你的第一场会议记录会出现在这里：截图、逐字稿、纪要与导出报告都会保存在本机。' }),
        el('div', { class: 'empty-actions' }, el('a', { class: 'btn btn-primary btn-lg', href: '#/' }, icon('play'), '开始第一场录制')),
      ));
      return;
    }
    if (!filtered.length) {
      container.appendChild(el('section', { class: 'card empty-state' },
        el('span', { class: 'empty-art' }, icon('search', 'icon icon-lg')),
        el('h2', { class: 'empty-title', text: '没有匹配的会话' }),
        el('p', { class: 'empty-text', text: '换一个关键词，或清除状态筛选后再看看。' }),
        el('div', { class: 'empty-actions' }, el('button', {
          class: 'btn btn-ghost', type: 'button',
          on: { click: () => {
            state.history.query = ''; state.history.status = 'all';
            state.prefs.historyStatus = 'all'; savePrefs();
            const search = $('#history-search'); if (search) search.value = '';
            const clearBtn = $('#history-search-clear'); if (clearBtn) clearBtn.hidden = true;
            const select = $('#history-status'); if (select) select.value = 'all';
            renderHistoryList();
          } },
        }, icon('refresh'), '清除筛选条件')),
      ));
      return;
    }
    const list = el('div', { class: 'history-list' });
    filtered.forEach((meta) => {
      const id = String(meta.id || '');
      const title = String(meta.title || '未命名会议');
      const archived = Boolean(meta.archived);
      const originalIndex = state.sessions.findIndex((item) => item.id === meta.id);
      const busy = Boolean(state.actionBusy || state.processBusyId || state.deleteBusyId || state.archiveBusyId);
      const reportOk = canReportSession(meta);
      const processOk = canProcessSession(meta) && !busy;
      const archiveOk = canArchiveSession(meta) && !busy;
      const deleteOk = canDeleteSession(meta) && !busy;
      const processing = meta.status === 'processing' || sessionIsProcessing(id);
      const processLabel = state.processBusyId === id ? '正在启动…' : processing ? '处理中' : (meta.status === 'failed' || meta.status === 'interrupted') ? '继续处理' : meta.status === 'done' ? '重新处理' : 'AI 处理';
      const row = el('article', { class: `session-row${archived ? ' is-archived' : ''}`, dataset: { sessionId: id, archived: archived ? 'true' : 'false' } },
        el('div', { class: 'session-row-main' },
          el('span', { class: 'session-row-index', text: pad2((originalIndex >= 0 ? originalIndex : 0) + 1) }),
          el('div', { class: 'session-row-body' },
            el('div', { class: 'session-row-title-line' },
              el('h2', { class: 'session-row-title' }, el('a', { href: `#/session/${encodeURIComponent(id)}`, text: title })),
              archived ? archivedBadge() : null,
              statusPill(meta.status),
            ),
            el('div', { class: 'session-row-id', text: `ID · ${id}` }),
            archived
              ? el('div', { class: 'session-row-stats' },
                el('span', { class: 'session-stat' }, icon('clock'), el('span', { class: 'mono', text: formatDateTime(meta.created_at) })),
                el('span', { class: 'session-stat' }, icon('archive'), el('span', { class: 'mono', text: meta.archived_at ? `归档于 ${formatDateTime(meta.archived_at)}` : '已归档' })),
                el('span', { class: 'session-stat' }, icon('sparkles'), el('span', { class: 'mono', text: '仅保留智能纪要' })),
              )
              : el('div', { class: 'session-row-stats' },
                el('span', { class: 'session-stat' }, icon('clock'), el('span', { class: 'mono', text: formatDateTime(meta.created_at) })),
                el('span', { class: 'session-stat' }, icon('timer'), el('span', { class: 'mono', text: formatDuration(meta.duration_ms) })),
                el('span', { class: 'session-stat' }, icon('image'), el('span', { class: 'mono', text: `${Number(meta.frames_count) || 0} 张截图` })),
                el('span', { class: 'session-stat' }, icon('flag'), el('span', { class: 'mono', text: `${Number(meta.marks_count) || 0} 个标记` })),
              ),
            meta.error && !archived ? el('div', { class: 'session-row-error' }, icon('alert'), el('span', { text: String(meta.error) })) : null,
          ),
        ),
        el('div', { class: 'session-row-side' },
          el('div', { class: 'session-row-actions', attrs: { role: 'group', 'aria-label': `${title} 的操作` } },
            el('a', { class: 'btn btn-sm btn-primary', href: `#/session/${encodeURIComponent(id)}`, attrs: { 'aria-label': `打开会话：${title}` } }, icon('arrow-right'), '打开'),
            reportOk
              ? el('a', { class: 'btn btn-sm btn-ghost', href: reportUrl(id), target: '_blank', rel: 'noopener', attrs: { 'aria-label': `打开报告：${title}` } }, icon('file-text'), '报告')
              : el('button', { class: 'btn btn-sm btn-ghost', type: 'button', disabled: true, attrs: { title: archived ? '已归档会话仅保留智能纪要，不提供报告' : '完成 AI 处理并生成报告后可查看' } }, icon('file-text'), '报告'),
            el('button', {
              class: 'btn btn-sm btn-ghost', type: 'button', disabled: !processOk,
              attrs: { title: processOk ? '开始 / 继续 AI 处理（仅调用已配置的 AI 服务）' : (processDisabledReason(meta) || '当前不可开始处理') },
              on: { click: () => handleProcessSession(id) },
            }, icon(processing ? 'sparkles' : 'sparkles'), processLabel),
            el('button', {
              class: 'btn btn-sm btn-ghost', type: 'button', disabled: !archiveOk,
              attrs: { title: archiveOk ? '归档：仅保留智能纪要，其余文件移入回收站' : (archiveDisabledReason(meta) || '当前不可归档') },
              on: { click: () => confirmArchiveSession(meta) },
            }, icon('archive'), state.archiveBusyId === id ? '归档中…' : '归档'),
            el('button', {
              class: 'btn btn-sm btn-danger', type: 'button', disabled: !deleteOk,
              attrs: { title: deleteOk ? (archived ? '将这场已归档会话移入回收站，可在回收站还原' : '将这场会话移入回收站，可在回收站还原') : (['recording', 'paused', 'processing'].includes(meta.status) ? '录制或处理中的会话不能删除，请先停止。' : '当前不能删除这场会话') },
              on: { click: () => confirmDeleteSession(meta) },
            }, icon('trash'), state.deleteBusyId === id ? '删除中…' : '删除'),
          ),
        ),
      );
      list.appendChild(row);
    });
    container.appendChild(list);
  }

  function refreshActionViews() {
    if (state.route.name === 'dashboard') updateHeroButtons();
    if (state.route.name === 'history') renderHistoryList();
    if (state.route.name === 'detail' && state.detail && state.detail.data) renderDetail({ preserveScroll: true });
  }

  async function handleProcessSession(id) {
    if (!id || state.processBusyId) return;
    const known = state.sessions.find((item) => item.id === id) || (state.detail && state.detail.data && state.detail.data.meta && state.detail.data.meta.id === id ? state.detail.data.meta : null);
    if (known && !canProcessSession(known)) {
      toast(processDisabledReason(known) || '当前状态不能开始 AI 处理。', 'warn');
      return;
    }
    state.processBusyId = id;
    refreshActionViews();
    try {
      await apiPost(`/api/sessions/${encodeURIComponent(id)}/process`);
      toast('已开始 AI 处理，仅会调用已配置的 AI 服务。', 'success');
      if (state.live.sessionId === id) {
        state.live.pipeline = { status: 'processing', stage: 'queued', progress: 0, message: '已进入会后处理队列' };
        state.live.lastError = null;
      }
      await refreshState({ silent: true, force: true });
      if (state.route.name === 'detail' && state.route.id === id) scheduleDetailRefresh(60);
      if (state.route.name === 'history') refreshSessions({ silent: true });
    } catch (error) {
      notifyErrorOnce(error && error.message ? error.message : '无法开始 AI 处理。');
    } finally {
      state.processBusyId = '';
      refreshActionViews();
    }
  }

  function confirmDeleteSession(meta) {
    if (!meta || !meta.id || state.deleteBusyId) return;
    const title = String(meta.title || '未命名会议');
    const archived = Boolean(meta.archived);
    openConfirmModal({
      kicker: 'MOVE TO TRASH',
      title: archived ? '将这场已归档会话移入回收站？' : '将这场会话移入回收站？',
      confirmLabel: '移入回收站',
      confirmIcon: 'trash',
      cancelLabel: '保留会话',
      body: [
        el('p', {}, '即将把 ', el('strong', { text: title }), ' 移入回收站。'),
        el('p', { class: 'field-hint', text: `会话编号：${meta.id}` }),
        el('div', { class: 'modal-warn' }, icon('alert'), el('span', {
          text: archived
            ? '会话将移入回收站，可在回收站还原；已归档移出的素材与会话剩余的元数据、智能纪要会合并为同一个回收站条目，清空回收站后才会永久删除。'
            : '会话将移入回收站，可在回收站还原；音频、截图、逐字稿、纪要、报告与缓存文件都会保留在回收站中，清空回收站后才会永久删除。',
        })),
      ],
      onConfirm: async () => {
        state.deleteBusyId = meta.id;
        refreshActionViews();
        try {
          await apiDelete(`/api/sessions/${encodeURIComponent(meta.id)}`);
          toast('会话已移入回收站', 'success');
          if (state.route.name === 'detail' && state.route.id === meta.id) {
            state.detail = null;
            navigate('#/sessions');
          }
          await refreshState({ silent: true, force: true });
          await refreshSessions({ silent: true });
          await refreshTrash({ silent: true });
          if (state.route.name === 'history') renderHistoryList();
          if (state.route.name === 'dashboard') updateDashboard();
          if (state.route.name === 'trash') renderTrashList();
        } catch (error) {
          notifyErrorOnce(error && error.message ? error.message : '删除失败，请稍后重试。');
        } finally {
          state.deleteBusyId = '';
          refreshActionViews();
        }
      },
    });
  }

  function confirmArchiveSession(meta) {
    if (!meta || !meta.id || state.archiveBusyId) return;
    if (!canArchiveSession(meta)) {
      toast(archiveDisabledReason(meta) || '当前不能归档这场会话。', 'warn');
      return;
    }
    const title = String(meta.title || '未命名会议');
    openConfirmModal({
      kicker: 'ARCHIVE SESSION',
      title: '归档这场会话？',
      confirmLabel: '确认归档',
      confirmIcon: 'archive',
      confirmTone: 'primary',
      cancelLabel: '暂不归档',
      body: [
        el('p', {}, '即将归档 ', el('strong', { text: title }), '。'),
        el('p', { class: 'field-hint', text: `会话编号：${meta.id}` }),
        el('div', { class: 'modal-warn' }, icon('archive'), el('span', {
          text: '归档后仅保留智能纪要（meta.json 与 summary.json / summary.md）；音频、截图、逐字稿、报告与缓存等其余文件将全部移入回收站，清空回收站后无法恢复。',
        })),
      ],
      onConfirm: async () => {
        state.archiveBusyId = meta.id;
        refreshActionViews();
        try {
          await apiPost(`/api/sessions/${encodeURIComponent(meta.id)}/archive`);
          toast('会话已归档：仅保留智能纪要，其余文件已移入回收站。', 'success');
          await refreshState({ silent: true, force: true });
          await refreshSessions({ silent: true });
          await refreshTrash({ silent: true });
          if (state.route.name === 'detail' && state.route.id === meta.id) await loadDetail(meta.id, { silent: true });
          if (state.route.name === 'history') renderHistoryList();
          if (state.route.name === 'trash') renderTrashList();
        } catch (error) {
          notifyErrorOnce(error && error.message ? error.message : '归档失败，请稍后重试。');
        } finally {
          state.archiveBusyId = '';
          refreshActionViews();
        }
      },
    });
  }

  // ------------------------------------------------------------------------
  // Trash
  // ------------------------------------------------------------------------
  async function refreshTrash(options = {}) {
    const { silent = false } = options;
    const seq = ++state.trash.seq;
    state.trash.loading = true;
    try {
      const raw = await apiGet('/api/trash');
      if (seq !== state.trash.seq) return;
      const list = raw && Array.isArray(raw.entries) ? raw.entries : (Array.isArray(raw) ? raw : []);
      state.trash.entries = list.filter((item) => item && typeof item === 'object');
      state.trash.loaded = true;
      state.trash.error = null;
      state.trash.loading = false;
      if (state.route.name === 'trash') renderTrashList();
    } catch (error) {
      if (seq !== state.trash.seq) return;
      state.trash.loading = false;
      state.trash.error = error && error.message ? error.message : '回收站加载失败';
      if (state.route.name === 'trash') {
        renderTrashList();
        if (state.trash.loaded && !silent) notifyErrorOnce(state.trash.error);
      }
    }
  }

  function updateTrashClearButton() {
    const button = $('#trash-clear-btn');
    if (!button) return;
    const disabled = !state.trash.loaded || !state.trash.entries.length || state.trash.clearing;
    button.disabled = disabled;
    button.title = state.trash.clearing
      ? '正在清空回收站…'
      : (state.trash.entries.length ? '永久删除回收站中的全部文件，不可恢复' : '回收站已经是空的');
    const label = $('#trash-clear-label');
    if (label) label.textContent = state.trash.clearing ? '正在清空…' : '清空回收站';
  }

  function renderTrash() {
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    const view = el('div', { class: 'trash-page', id: 'trash-view' });
    const head = el('div', { class: 'page-head' },
      el('div', { class: 'page-head-copy' },
        el('span', { class: 'kicker', text: 'TRASH / 回收站' }),
        el('h1', { class: 'page-title' }, '回收站', el('span', { class: 'title-dot', text: '.' })),
        el('p', { class: 'page-lede', text: '删除的会话与归档时移出的音频、截图、逐字稿、报告等文件暂存在这里；可以逐条还原，也可以清空回收站永久删除。' }),
      ),
      el('div', { class: 'head-actions' },
        el('button', {
          class: 'btn btn-ghost', type: 'button',
          on: { click: () => { refreshTrash({ silent: false }); toast('正在刷新回收站…', 'info', { duration: 1500 }); } },
        }, icon('refresh'), '刷新列表'),
        el('button', {
          class: 'btn btn-danger', id: 'trash-clear-btn', type: 'button',
          disabled: !state.trash.loaded || !state.trash.entries.length || state.trash.clearing,
          attrs: { title: state.trash.entries.length ? '永久删除回收站中的全部文件，不可恢复' : '回收站已经是空的' },
          on: { click: () => confirmClearTrash() },
        }, icon('trash'), el('span', { id: 'trash-clear-label', text: state.trash.clearing ? '正在清空…' : '清空回收站' })),
      ),
    );
    const toolbar = el('div', { class: 'toolbar card trash-toolbar' },
      el('div', { class: 'trash-toolbar-note' }, icon('archive'),
        el('span', { text: '删除的会话与归档移出的内容按会话暂存在这里，可随时还原；清空回收站会永久删除这里的全部内容，且不影响历史会话中保留的智能纪要。' })),
      el('div', { class: 'toolbar-stats', id: 'trash-stats', attrs: { 'aria-live': 'polite' } }),
    );
    appendChildren(view, [head, toolbar, el('div', { id: 'trash-list' })]);
    root.appendChild(view);
    renderTrashList();
  }

  function renderTrashList() {
    updateTrashClearButton();
    const entries = state.trash.entries;
    const stats = $('#trash-stats');
    if (stats) {
      clear(stats);
      const totalBytes = entries.reduce((sum, entry) => sum + Math.max(0, Number(entry.size_bytes) || 0), 0);
      const totalFiles = entries.reduce((sum, entry) => sum + Math.max(0, Number(entry.file_count) || 0), 0);
      stats.append(
        el('span', { class: 'toolbar-stat' }, el('strong', { text: String(entries.length) }), '个条目'),
        el('span', { class: 'toolbar-stat' }, el('strong', { text: String(totalFiles) }), '个文件'),
        el('span', { class: 'toolbar-stat' }, el('strong', { text: formatBytes(totalBytes) }), '占用'),
      );
    }
    const container = $('#trash-list');
    if (!container) return;
    clear(container);
    if (!state.trash.loaded) {
      if (state.trash.error) {
        container.appendChild(el('section', { class: 'card empty-state' },
          el('span', { class: 'empty-art' }, icon('alert')),
          el('div', { class: 'empty-title', text: '回收站暂时不可用' }),
          el('div', { class: 'empty-text', text: state.trash.error }),
          el('div', { class: 'empty-actions' }, el('button', { class: 'btn btn-primary', type: 'button', on: { click: () => refreshTrash({ silent: false }) } }, icon('refresh'), '重试')),
        ));
      } else {
        container.appendChild(el('div', { class: 'history-loading' }, el('span', { class: 'spinner spinner-dark' }), '正在读取回收站…'));
      }
      return;
    }
    if (!entries.length) {
      container.appendChild(el('section', { class: 'card empty-state' },
        el('span', { class: 'empty-art' }, icon('trash', 'icon icon-lg')),
        el('h2', { class: 'empty-title', text: '回收站是空的' }),
        el('p', { class: 'empty-text', text: '删除的会话或归档移出的素材会暂存在这里，可随时还原。当前没有需要清理的内容。' }),
        el('div', { class: 'empty-actions' }, el('a', { class: 'btn btn-ghost', href: '#/sessions' }, icon('history'), '回到历史会话')),
      ));
      return;
    }
    const list = el('div', { class: 'trash-list' });
    entries.forEach((entry) => {
      const id = String(entry.session_id || '');
      const title = String(entry.title || '未命名会议');
      const fileCount = Math.max(0, Number(entry.file_count) || 0);
      const sizeBytes = Math.max(0, Number(entry.size_bytes) || 0);
      const files = Array.isArray(entry.files) ? entry.files : [];
      const preview = files.slice(0, 4).map((item) => (item && item.path ? String(item.path) : '')).filter(Boolean).join('、');
      const sessionDeleted = Boolean(entry.session_deleted || entry.deleted || entry.kind === 'deleted');
      const sourceLabel = sessionDeleted ? '已删除' : '归档移出';
      const deletedAt = entry.deleted_at || null;
      const archivedAt = entry.archived_at || null;
      const timeText = sessionDeleted
        ? `删除于 ${formatDateTime(deletedAt || archivedAt)}`
        : `归档于 ${formatDateTime(archivedAt)}`;
      const restoreBusy = Boolean(state.trash.restoreBusyId);
      const restoring = state.trash.restoreBusyId === id;
      const restoreButton = el('button', {
        class: 'btn btn-sm btn-primary trash-restore-btn', type: 'button',
        disabled: restoreBusy || state.trash.clearing,
        attrs: {
          title: restoreBusy && !restoring
            ? '正在还原其他条目，请稍候'
            : (sessionDeleted ? '还原这场会话到历史会话' : '把归档移出的素材还原回这场会话'),
        },
        on: { click: () => restoreTrashEntry(entry) },
      }, icon('refresh'), restoring ? '还原中…' : '还原');
      list.appendChild(el('article', { class: 'card trash-row', dataset: { sessionId: id } },
        el('div', { class: 'trash-row-main' },
          el('span', { class: 'trash-row-icon' }, icon(sessionDeleted ? 'trash' : 'archive')),
          el('div', { class: 'trash-row-body' },
            el('div', { class: 'trash-row-title-line' },
              el('h2', { class: 'trash-row-title', text: title }),
              el('span', { class: `chip ${sessionDeleted ? 'chip-red' : 'chip-amber'}` }, sourceLabel),
              el('span', { class: 'chip' }, `${fileCount} 个文件`),
              el('span', { class: 'chip chip-mono', text: formatBytes(sizeBytes) }),
            ),
            el('div', { class: 'trash-row-id', text: `原会话 ID · ${id}` }),
            el('div', { class: 'trash-row-stats' },
              el('span', { class: 'session-stat' }, icon('clock'), el('span', { class: 'mono', text: timeText })),
              el('span', { class: 'session-stat' }, icon('history'), el('span', {
                text: sessionDeleted
                  ? (entry.archived ? '已删除 · 含归档移出素材' : '已从历史会话删除，可完整还原')
                  : '智能纪要仍保留在历史会话',
              })),
            ),
            preview ? el('div', { class: 'trash-row-files', text: `包含：${preview}${files.length > 4 ? ` 等 ${files.length} 个文件` : ''}` }) : null,
          ),
        ),
        el('div', { class: 'trash-row-actions' }, restoreButton),
      ));
    });
    container.appendChild(list);
  }

  async function restoreTrashEntry(entry) {
    const id = String(entry && entry.session_id || '');
    if (!id || state.trash.restoreBusyId || state.trash.clearing) return;
    state.trash.restoreBusyId = id;
    renderTrashList();
    try {
      const result = await apiPost(`/api/trash/${encodeURIComponent(id)}/restore`);
      const session = result && result.session && typeof result.session === 'object' ? result.session : null;
      const restoredId = session && session.id ? String(session.id) : id;
      toast('会话已从回收站还原', 'success');
      await refreshState({ silent: true, force: true });
      await refreshSessions({ silent: true });
      await refreshTrash({ silent: true });
      if (state.route.name === 'trash') renderTrashList();
      if (state.route.name === 'history') renderHistoryList();
      if (state.route.name === 'dashboard') updateDashboard();
      if (state.route.name === 'detail' && state.route.id === restoredId) await loadDetail(restoredId, { silent: true });
    } catch (error) {
      notifyErrorOnce(error && error.message ? error.message : '还原失败，请稍后重试。');
    } finally {
      state.trash.restoreBusyId = '';
      if (state.route.name === 'trash') renderTrashList();
    }
  }

  function confirmClearTrash() {
    if (state.trash.clearing) return;
    const entries = state.trash.entries;
    if (!entries.length) {
      toast('回收站已经是空的。', 'info');
      updateTrashClearButton();
      return;
    }
    const totalFiles = entries.reduce((sum, entry) => sum + Math.max(0, Number(entry.file_count) || 0), 0);
    openConfirmModal({
      kicker: 'EMPTY TRASH',
      title: '清空回收站？',
      confirmLabel: '永久清空',
      cancelLabel: '保留回收站',
      confirmTone: 'danger',
      body: [
        el('p', {}, '回收站中有 ', el('strong', { text: `${entries.length} 个条目` }), `，共 ${totalFiles} 个文件。`),
        el('div', { class: 'modal-warn' }, icon('alert'), el('span', {
          text: '将永久删除回收站中的全部文件（包括已删除会话与归档移出素材），清空后无法恢复；此操作不会影响历史会话中仍保留的智能纪要。',
        })),
      ],
      onConfirm: async () => {
        state.trash.clearing = true;
        updateTrashClearButton();
        try {
          const result = await apiDelete('/api/trash');
          const removed = result && Number.isFinite(Number(result.removed)) ? Number(result.removed) : entries.length;
          toast(removed > 0 ? `回收站已清空（移除 ${removed} 个条目）。` : '回收站已清空。', 'success');
          await refreshTrash({ silent: true });
        } catch (error) {
          notifyErrorOnce(error && error.message ? error.message : '清空回收站失败，请稍后重试。');
        } finally {
          state.trash.clearing = false;
          if (state.route.name === 'trash') renderTrashList();
        }
      },
    });
  }

  function openImportModal() {
    if (state.importBusy) return;
    const pathInput = el('input', {
      class: 'input', type: 'text', id: 'import-path', autocomplete: 'off', spellcheck: false,
      placeholder: '例如 E:\\meetings\\2026-12-23-周会.mp4',
      attrs: { 'aria-label': '视频文件路径' },
    });
    const titleInput = el('input', {
      class: 'input', type: 'text', id: 'import-title', autocomplete: 'off',
      placeholder: '留空则使用文件名', attrs: { 'aria-label': '会话标题' },
    });
    const intervalInput = el('input', {
      class: 'input', type: 'number', id: 'import-interval', value: '60', min: '1', max: '3600',
      attrs: { 'aria-label': '抽帧间隔（秒）' },
    });
    const maxInput = el('input', {
      class: 'input', type: 'number', id: 'import-max', value: '30', min: '1', max: '500',
      attrs: { 'aria-label': '最多抽帧数' },
    });
    const field = (label, node, hint) => el('div', { class: 'import-field' },
      el('span', { class: 'field-label', text: label }),
      node,
      hint ? el('span', { class: 'field-hint', text: hint }) : null,
    );
    openConfirmModal({
      kicker: 'IMPORT VIDEO',
      title: '导入已有视频',
      confirmLabel: '开始导入',
      confirmIcon: 'download',
      confirmTone: 'primary',
      validate: () => {
        if (!pathInput.value.trim()) {
          toast('请先填写视频文件路径。', 'warn');
          try { pathInput.focus(); } catch (_) { /* ignore */ }
          return false;
        }
        return true;
      },
      body: [
        el('p', { class: 'field-hint', text: '把本机已有的会议录像（MP4、MKV、MOV 等）导入为一场会话：按间隔抽帧、抽取混合音轨，然后走同一套 AI 处理与报告管线。' }),
        field('视频文件路径（必填）', pathInput, '需为本机可读文件；浏览器无法直接上传大文件，因此按路径导入。'),
        field('会话标题（可选）', titleInput),
        el('div', { class: 'import-grid' },
          field('抽帧间隔（秒）', intervalInput),
          field('最多抽帧数', maxInput),
        ),
        el('div', { class: 'modal-warn' }, icon('info'), el('span', { text: '导入视频的音轨是混合音轨，无法区分说话人，逐字稿会标记为「未知说话人」。' })),
      ],
      onConfirm: async () => {
        const path = pathInput.value.trim();
        const interval = Math.max(1, Math.min(3600, Number(intervalInput.value) || 60));
        const maxFrames = Math.max(1, Math.min(500, Number(maxInput.value) || 30));
        state.importBusy = true;
        try {
          const result = await apiPost('/api/import', {
            path,
            title: titleInput.value.trim() || null,
            frame_interval_s: interval,
            max_frames: maxFrames,
          });
          toast('已开始导入视频，进度可在会话详情页查看。', 'success');
          await refreshSessions({ silent: true });
          if (result && result.session_id) navigate(`#/session/${encodeURIComponent(result.session_id)}`);
        } catch (error) {
          notifyErrorOnce(error && error.message ? error.message : '导入视频失败。');
        } finally {
          state.importBusy = false;
        }
      },
    });
  }

  // ------------------------------------------------------------------------
  // Modal & lightbox (focus management + keyboard support)
  // ------------------------------------------------------------------------
  function getFocusable(root) {
    if (!root) return [];
    return $$('button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])', root)
      .filter((node) => !node.hidden && node.getClientRects().length > 0);
  }

  function trapFocus(container, event) {
    const focusable = getFocusable(container);
    if (!focusable.length) { event.preventDefault(); return; }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || !container.contains(document.activeElement))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (document.activeElement === last || !container.contains(document.activeElement))) {
      event.preventDefault();
      first.focus();
    }
  }

  function closeModal(restoreFocus = true) {
    if (!state.modal.open) return;
    const returnFocus = state.modal.returnFocus;
    state.modal = { open: false, returnFocus: null, onConfirm: null };
    clear($('#modal-root'));
    if (restoreFocus && returnFocus && returnFocus.isConnected) {
      try { returnFocus.focus(); } catch (_) { /* ignore */ }
    }
  }

  function openConfirmModal(options) {
    const root = $('#modal-root');
    if (!root) return;
    const previous = state.modal.open ? state.modal.returnFocus : document.activeElement;
    clear(root);
    state.modal = { open: true, returnFocus: previous || null, onConfirm: options.onConfirm || null };
    const titleId = 'modal-title';
    const bodyId = 'modal-body';
    const cancelButton = el('button', { class: 'btn btn-ghost', type: 'button', on: { click: () => closeModal(true) } }, options.cancelLabel || '取消');
    const confirmButton = el('button', {
      class: `btn ${options.confirmTone === 'danger' || !options.confirmTone ? 'btn-danger-solid' : 'btn-primary'}`, type: 'button',
      on: { click: () => {
        if (typeof options.validate === 'function' && options.validate() === false) return;
        const callback = state.modal.onConfirm;
        closeModal(false);
        if (typeof callback === 'function') callback();
      } },
    }, icon(options.confirmIcon || 'trash'), options.confirmLabel || '确认');
    const card = el('div', { class: 'modal-card', id: 'modal-card', attrs: { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, 'aria-describedby': bodyId, tabindex: -1 } },
      el('div', { class: 'modal-top' },
        el('span', { class: 'modal-icon' }, icon(options.confirmTone === 'danger' || !options.confirmTone ? 'alert' : 'info')),
        el('div', { class: 'modal-heading' },
          el('div', { class: 'modal-kicker', text: options.kicker || 'CONFIRM' }),
          el('h2', { class: 'modal-title', id: titleId, text: options.title || '请确认' }),
        ),
      ),
      el('div', { class: 'modal-body', id: bodyId }, options.body || []),
      el('div', { class: 'modal-actions' }, cancelButton, confirmButton),
    );
    const backdrop = el('div', { class: 'modal-backdrop', on: { mousedown: (event) => { if (event.target === backdrop) closeModal(true); } } }, card);
    root.appendChild(backdrop);
    window.setTimeout(() => { try { cancelButton.focus(); } catch (_) { /* ignore */ } }, 0);
  }

  function closeLightbox(restoreFocus = true) {
    if (!state.lightbox.open) return;
    const returnFocus = state.lightbox.returnFocus;
    state.lightbox = { open: false, sessionId: null, frames: [], index: 0, returnFocus: null };
    clear($('#lightbox-root'));
    if (restoreFocus && returnFocus && returnFocus.isConnected) {
      try { returnFocus.focus(); } catch (_) { /* ignore */ }
    }
  }

  function openLightbox(sessionId, frames, index) {
    if (!Array.isArray(frames) || !frames.length) return;
    const safeIndex = Math.max(0, Math.min(frames.length - 1, Number(index) || 0));
    state.lightbox = { open: true, sessionId, frames: frames.slice(), index: safeIndex, returnFocus: document.activeElement || null };
    renderLightbox('close');
  }

  function stepLightbox(delta) {
    if (!state.lightbox.open) return;
    const next = state.lightbox.index + delta;
    if (next < 0 || next >= state.lightbox.frames.length) return;
    state.lightbox.index = next;
    renderLightbox(delta > 0 ? 'next' : 'prev');
  }

  function renderLightbox(focusTarget = null) {
    if (!state.lightbox.open) return;
    const root = $('#lightbox-root');
    if (!root) return;
    clear(root);
    const { sessionId, frames, index } = state.lightbox;
    const frame = frames[index];
    if (!frame) { closeLightbox(true); return; }
    const manual = frameIsManual(frame, []);
    const closeButton = el('button', { class: 'lightbox-btn', type: 'button', dataset: { action: 'close' }, attrs: { 'aria-label': '关闭大图' }, on: { click: () => closeLightbox(true) } }, icon('x'));
    const prevButton = el('button', {
      class: 'lightbox-nav prev', type: 'button', disabled: index <= 0, attrs: { 'aria-label': '上一张截图' },
      on: { click: () => stepLightbox(-1) },
    }, icon('chevron-left'));
    const nextButton = el('button', {
      class: 'lightbox-nav next', type: 'button', disabled: index >= frames.length - 1, attrs: { 'aria-label': '下一张截图' },
      on: { click: () => stepLightbox(1) },
    }, icon('chevron-right'));
    const img = el('img', {
      class: 'lightbox-image', src: frameUrl(sessionId, frame.file, frame),
      alt: `截图 ${frame.id || index + 1} · ${formatTime(frame.ts)}${manual ? ' · 手动标记' : ''}`,
      on: { error: () => {
        img.remove();
        stage.appendChild(el('div', { class: 'preview-empty' },
          el('span', { class: 'preview-empty-art' }, icon('image', 'icon icon-lg')),
          el('span', { class: 'preview-empty-title', text: '截图暂时无法读取' }),
          el('span', { class: 'preview-empty-text', text: '图片可能已被清理或仍在写入。' }),
        ));
      } },
    });
    const stage = el('div', { class: 'lightbox-stage' }, img, prevButton, nextButton);
    const caption = el('div', { class: 'lightbox-caption' },
      el('div', { class: 'lightbox-caption-title', text: `截图 #${frame.id || '—'} · ${formatTime(frame.ts)}${manual ? ' · 手动标记' : ' · 自动截图'}` }),
    );
    const reasons = Array.isArray(frame.reasons) && frame.reasons.length ? frame.reasons.map(reasonLabel).filter((v, i, a) => a.indexOf(v) === i).join(' / ') : (manual ? '手动标记' : '');
    const parts = [];
    if (reasons) parts.push(`触发：${reasons}`);
    if (frame.ocr_text) parts.push(`OCR：${String(frame.ocr_text)}`);
    if (frame.vlm_description) parts.push(`视觉理解：${String(frame.vlm_description)}`);
    if (parts.length) caption.appendChild(el('div', { class: 'lightbox-caption-text', text: parts.join('\n') }));
    const metaText = [frame.width && frame.height ? `${frame.width} × ${frame.height}` : '', frame.frame_type ? `类型 ${frame.frame_type}` : '', frameBasename(frame.file)].filter(Boolean).join(' · ');
    if (metaText) caption.appendChild(el('div', { class: 'lightbox-caption-meta', text: metaText }));
    const card = el('div', { class: 'lightbox-card', attrs: { role: 'dialog', 'aria-modal': 'true', 'aria-label': '截图查看器' } },
      el('div', { class: 'lightbox-top' },
        el('div', { class: 'lightbox-heading' },
          el('span', { class: 'mono', text: formatTime(frame.ts) }),
          el('span', { class: `lb-tag${manual ? ' is-manual' : ''}`, text: manual ? '手动标记' : '自动截图' }),
          el('span', { text: `#${frame.id || '—'}` }),
        ),
        el('div', { class: 'lightbox-tools' },
          el('span', { class: 'lightbox-counter', text: `${index + 1} / ${frames.length}` }),
          closeButton,
        ),
      ),
      stage,
      caption,
    );
    const backdrop = el('div', { class: 'lightbox', on: { mousedown: (event) => { if (event.target === backdrop) closeLightbox(true); } } }, card);
    root.appendChild(backdrop);
    window.setTimeout(() => {
      try {
        if (focusTarget === 'next' && !nextButton.disabled) nextButton.focus();
        else if (focusTarget === 'prev' && !prevButton.disabled) prevButton.focus();
        else closeButton.focus();
      } catch (_) { /* ignore */ }
    }, 0);
  }

  function renderNotFound() {
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    root.appendChild(el('section', { class: 'card empty-state' },
      el('span', { class: 'empty-art' }, icon('archive', 'icon icon-lg')),
      el('h1', { class: 'empty-title', text: '这页没有找到' }),
      el('p', { class: 'empty-text', text: '链接可能已经变化。回到主控台，或打开历史会话继续查看。' }),
      el('div', { class: 'empty-actions' },
        el('a', { class: 'btn btn-primary', href: '#/' }, icon('dashboard'), '回到主控台'),
        el('a', { class: 'btn btn-ghost', href: '#/sessions' }, icon('history'), '历史会话'),
      ),
    ));
  }

  // ------------------------------------------------------------------------
  // Session detail
  // ------------------------------------------------------------------------
  const DETAIL_TABS = [['timeline', '时间轴'], ['frames', '截图'], ['pipeline', 'AI 处理状态'], ['reports', '报告与导出']];
  const ARCHIVED_SUMMARY_SECTIONS = [
    ['topics', '核心议题'], ['decisions', '决议'], ['todos', '待办'],
    ['risks', '风险与分歧'], ['open_questions', '未决问题'], ['keyframes', '关键画面'],
  ];
  const PIPELINE_STAGES = [
    ['prepare', '准备会话'], ['audio', '音频准备'], ['asr', '语音转写'], ['ocr', '截图 OCR'],
    ['vision', '视觉理解'], ['summary', '纪要生成'], ['report', '报告生成'], ['cleanup', '清理与收尾'],
  ];
  const STAGE_STATUS_TEXT = { pending: '等待', running: '进行中', processing: '进行中', done: '完成', skipped: '已跳过', failed: '失败', error: '失败', warning: '需留意' };

  function normalizeDetailData(raw, id) {
    const data = raw && typeof raw === 'object' ? raw : {};
    const meta = data.meta && typeof data.meta === 'object' ? { ...data.meta } : { id, title: '未命名会议', status: 'stopped' };
    if (!meta.id) meta.id = id;
    if (typeof data.has_summary === 'boolean') meta.has_summary = data.has_summary;
    const marks = Array.isArray(data.marks) ? data.marks.filter((item) => item && typeof item === 'object') : [];
    const baseFrames = Array.isArray(data.frames) ? data.frames.filter((item) => item && typeof item === 'object') : [];
    const aiFrames = data.frames_ai && Array.isArray(data.frames_ai.frames) ? data.frames_ai.frames : [];
    // Merge the raw capture frames with the AI-enriched frame index. Some
    // sessions keep frames only in frames_ai (or only in frames); the UI must
    // show the union so screenshots, timeline and lightbox never go empty.
    const merged = [];
    const consumedAi = new Set();
    const aiById = new Map();
    const aiByFile = new Map();
    for (const item of aiFrames) {
      if (!item || typeof item !== 'object') continue;
      if (item.id !== undefined && item.id !== null) aiById.set(String(item.id), item);
      if (item.frame_id !== undefined && item.frame_id !== null) aiById.set(String(item.frame_id), item);
      if (item.file) aiByFile.set(frameBasename(item.file), item);
    }
    for (const frame of baseFrames) {
      const ai = aiById.get(String(frame.id ?? '')) || aiByFile.get(frameBasename(frame.file)) || null;
      if (ai) consumedAi.add(ai);
      merged.push({ ...(ai || {}), ...frame });
    }
    const mergedIds = new Set(merged.map((frame) => (frame.id !== undefined && frame.id !== null ? String(frame.id) : '')).filter(Boolean));
    const mergedFiles = new Set(merged.map((frame) => frameBasename(frame.file)).filter(Boolean));
    let aiIndex = 0;
    for (const ai of aiFrames) {
      if (!ai || typeof ai !== 'object' || consumedAi.has(ai)) continue;
      const aiId = ai.id !== undefined && ai.id !== null ? String(ai.id) : (ai.frame_id !== undefined && ai.frame_id !== null ? String(ai.frame_id) : '');
      const aiFile = frameBasename(ai.file);
      if ((aiId && mergedIds.has(aiId)) || (aiFile && mergedFiles.has(aiFile))) continue;
      aiIndex += 1;
      const tsRaw = ai.ts !== undefined ? ai.ts : (ai.timestamp_ms !== undefined ? ai.timestamp_ms : ai.timestamp);
      const ts = Number(tsRaw);
      merged.push({
        id: aiId || `ai-frame-${aiIndex}`,
        ts: Number.isFinite(ts) ? ts : 0,
        file: ai.file || ai.image || '',
        source: ai.source || 'ai',
        reasons: Array.isArray(ai.reasons) ? ai.reasons : (ai.reason ? [ai.reason] : []),
        width: Number(ai.width) || 0,
        height: Number(ai.height) || 0,
        ocr_text: ai.ocr_text !== undefined && ai.ocr_text !== null ? ai.ocr_text : '',
        vlm_description: ai.vlm_description !== undefined && ai.vlm_description !== null ? ai.vlm_description : '',
        frame_type: ai.frame_type || '',
      });
      if (aiId) mergedIds.add(aiId);
      if (aiFile) mergedFiles.add(aiFile);
    }
    const frames = enrichFrames({ frames: merged, frames_ai: data.frames_ai })
      .slice()
      .sort((a, b) => (Number(a.ts) || 0) - (Number(b.ts) || 0));
    for (const frame of frames) frame.__manual = frameIsManual(frame, marks);
    let transcript = null;
    if (Array.isArray(data.transcript)) {
      transcript = { segments: normalizeSegments(data.transcript) };
    } else if (data.transcript && typeof data.transcript === 'object') {
      transcript = { ...data.transcript, segments: normalizeSegments(data.transcript) };
    }
    const pipeline = data.pipeline && typeof data.pipeline === 'object' ? data.pipeline : null;
    const summary = data.summary && typeof data.summary === 'object' ? data.summary : null;
    const reports = data.reports && typeof data.reports === 'object' ? data.reports : {};
    return { ...data, meta, frames, marks, transcript, frames_ai: data.frames_ai || null, pipeline, summary, reports };
  }

  function applyDetailData(data) {
    const d = state.detail;
    if (!d || d.sessionId !== data.meta.id) return;
    const wasLoaded = d.loaded && Boolean(d.data);
    d.data = data;
    d.loaded = true;
    d.loading = false;
    d.error = null;
    d.errorStatus = null;
    if (state.route.name !== 'detail' || state.route.id !== data.meta.id) return;
    const view = $('#detail-view');
    const archivedChanged = Boolean(view && (view.dataset.archived === 'true') !== Boolean(data.meta.archived));
    if (!view || !wasLoaded || view.dataset.loading === 'true' || view.dataset.sessionId !== data.meta.id || archivedChanged) {
      renderDetail();
    } else {
      renderDetailHeader();
      updateDetailAudio(data.meta);
      updateTabCounts(data);
      renderDetailPanel();
    }
  }

  async function loadDetail(id, options = {}) {
    const { silent = false } = options;
    if (!id) return;
    if (!state.detail || state.detail.sessionId !== id) {
      state.detail = { sessionId: id, loading: true, loaded: false, error: null, errorStatus: null, data: null, refreshError: null, activeTab: validDetailTab(state.prefs.detailTabs[id]) };
    }
    const seq = ++state.detailSeq;
    if (!silent) state.detail.loading = true;
    try {
      const raw = await apiGet(`/api/sessions/${encodeURIComponent(id)}`);
      if (seq !== state.detailSeq) return;
      if (state.route.name !== 'detail' || state.route.id !== id) return;
      const data = normalizeDetailData(raw, id);
      applyDetailData(data);
      if (state.route.name === 'detail' && state.route.id === id) {
        const meta = data.meta;
        const active = ['recording', 'paused'].includes(meta.status);
        const isProcessing = meta.status === 'processing' || sessionIsProcessing(id);
        if (isProcessing) scheduleDetailRefresh(1500);
        else if (active) scheduleDetailRefresh(2000);
      }
    } catch (error) {
      if (seq !== state.detailSeq) return;
      if (state.route.name !== 'detail' || state.route.id !== id) return;
      const status = error && error.status ? error.status : 0;
      if (status === 404) {
        state.detail = { sessionId: id, loading: false, loaded: false, error: (error && error.message) || '会话不存在或已被删除。', errorStatus: 404, data: null, refreshError: null, activeTab: state.detail ? state.detail.activeTab : 'timeline' };
        renderDetail();
      } else if (!state.detail || !state.detail.data) {
        state.detail = { sessionId: id, loading: false, loaded: false, error: (error && error.message) || '会话加载失败。', errorStatus: status, data: null, refreshError: null, activeTab: state.detail ? state.detail.activeTab : 'timeline' };
        renderDetail();
      } else {
        state.detail.refreshError = (error && error.message) || '会话刷新失败。';
        if (!silent) notifyErrorOnce(state.detail.refreshError);
      }
    }
  }

  function scheduleDetailRefresh(delay = 150) {
    if (state.detailTimer) window.clearTimeout(state.detailTimer);
    const id = state.route.name === 'detail' ? state.route.id : null;
    if (!id) return;
    state.detailTimer = window.setTimeout(() => {
      state.detailTimer = null;
      if (state.route.name === 'detail' && state.route.id === id) loadDetail(id, { silent: true });
    }, Math.max(0, Number(delay) || 0));
  }

  function validDetailTab(tab) {
    return DETAIL_TABS.some(([id]) => id === tab) ? tab : 'timeline';
  }

  function renderDetail(options = {}) {
    const root = $('#view-root');
    if (!root) return;
    const sid = state.route.id;
    const d = state.detail;
    if (!root.querySelector('#detail-view') && d && d.sessionId === sid && d.loading && !d.data && !d.error) {
      // keep the existing loading skeleton
    } else if (!d || d.sessionId !== sid || (!d.data && !d.error)) {
      clear(root);
      root.appendChild(buildDetailSkeleton());
      return;
    }
    clear(root);
    if (d.errorStatus === 404 && !d.data) {
      root.appendChild(buildDetailMissing(d.error));
      return;
    }
    if (!d.data) {
      root.appendChild(buildDetailError(d.error, sid));
      return;
    }
    const data = d.data;
    const archived = Boolean(data.meta.archived);
    const view = el('div', { class: `detail-page${archived ? ' is-archived' : ''}`, id: 'detail-view', dataset: { sessionId: data.meta.id, archived: archived ? 'true' : 'false' } });
    view.appendChild(buildDetailHead(data.meta));
    if (archived) view.appendChild(buildArchivedSummary(data));
    else view.appendChild(buildDetailTabs(data));
    root.appendChild(view);
    renderDetailHeader();
    if (!archived) {
      updateDetailAudio(data.meta);
      renderDetailPanel();
    }
    if (options.preserveScroll) {
      // Background refreshes update in place; explicit re-renders can restore the reading position.
      window.requestAnimationFrame(() => { try { window.scrollTo(0, options.scrollY || 0); } catch (_) { /* ignore */ } });
    }
  }

  function buildDetailSkeleton() {
    return el('div', { class: 'detail-loading card', attrs: { role: 'status', 'aria-live': 'polite' } },
      el('div', { class: 'detail-loading-head' },
        el('span', { class: 'spinner spinner-dark' }),
        el('span', { class: 'kicker', text: 'OPENING SESSION' }),
        el('span', { class: 'detail-loading-text', text: '正在打开会话…' }),
      ),
      el('div', { class: 'skeleton skeleton-title' }),
      el('div', { class: 'skeleton skeleton-line' }),
      el('div', { class: 'skeleton skeleton-line short' }),
      el('div', { class: 'skeleton-grid' },
        el('div', { class: 'skeleton skeleton-card' }),
        el('div', { class: 'skeleton skeleton-card' }),
        el('div', { class: 'skeleton skeleton-card' }),
      ),
    );
  }

  function buildDetailMissing(message) {
    return el('section', { class: 'card empty-state', id: 'detail-missing' },
      el('span', { class: 'empty-art' }, icon('archive', 'icon icon-lg')),
      el('span', { class: 'kicker', text: 'SESSION NOT FOUND' }),
      el('h1', { class: 'empty-title', text: '没有找到这场会话' }),
      el('p', { class: 'empty-text', text: message || '这场会话可能已被删除，或链接中的编号不正确。' }),
      el('div', { class: 'empty-actions' },
        el('a', { class: 'btn btn-primary', href: '#/sessions' }, icon('history'), '回到历史会话'),
        el('a', { class: 'btn btn-ghost', href: '#/' }, icon('dashboard'), '主控台'),
      ),
    );
  }

  function buildDetailError(message, sid) {
    return el('section', { class: 'card empty-state', id: 'detail-error' },
      el('span', { class: 'empty-art' }, icon('alert', 'icon icon-lg')),
      el('span', { class: 'kicker', text: 'SESSION UNAVAILABLE' }),
      el('h1', { class: 'empty-title', text: '会话暂时无法加载' }),
      el('p', { class: 'empty-text', text: message || '请检查本机服务是否仍在运行，然后重试。' }),
      el('div', { class: 'empty-actions' },
        el('button', { class: 'btn btn-primary', type: 'button', on: { click: () => {
          state.detail = { sessionId: sid, loading: true, loaded: false, error: null, errorStatus: null, data: null, refreshError: null, activeTab: validDetailTab(state.prefs.detailTabs[sid]) };
          renderDetail();
          loadDetail(sid, { silent: false });
        } } }, icon('refresh'), '重试'),
        el('a', { class: 'btn btn-ghost', href: '#/sessions' }, icon('history'), '历史会话'),
      ),
    );
  }

  function buildDetailHead(meta) {
    const titleId = 'detail-title';
    const archived = Boolean(meta && meta.archived);
    return el('section', { class: 'detail-head card', id: 'detail-head', attrs: { 'aria-labelledby': titleId } },
      el('div', { class: 'detail-top' },
        el('a', { class: 'back-link', href: '#/sessions' }, icon('arrow-left'), '返回历史会话'),
        el('div', { class: 'detail-actions', id: 'detail-actions', attrs: { role: 'group', 'aria-label': '会话操作' } }),
      ),
      el('div', { class: 'detail-title-row' },
        el('div', { class: 'detail-title-wrap' },
          el('span', { class: 'kicker', text: archived ? 'ARCHIVED SESSION / 已归档会话' : 'SESSION DOSSIER / 会话档案' }),
          el('h1', { class: 'detail-title', id: titleId, text: String(meta.title || '未命名会议') }),
        ),
        el('span', { id: 'detail-status' }),
      ),
      el('div', { class: 'detail-error', id: 'detail-error-slot' }),
      el('div', { class: 'detail-meta-grid', id: 'detail-meta-grid' }),
      el('p', { class: 'detail-process-hint', id: 'detail-process-hint' }),
    );
  }

  function detailProcessHint(meta) {
    if (!meta) return '';
    if (meta.archived) return '这场会话已归档：仅保留智能纪要，其余原始素材已移入回收站。';
    if (meta.status === 'recording' || meta.status === 'paused') return '录制或暂停期间不能开始 AI 处理，请先回到主控台停止并保存。';
    if (processingOtherSession(meta.id)) return '另一场会话正在 AI 处理中，请等待它完成后再开始。';
    if (meta.status === 'processing') return 'AI 处理在后台进行中，只会调用你在「设置」里启用的服务商。可以离开本页，处理不会中断。';
    if (!state.apiState.config_ready) return 'AI 配置尚未完整，请先前往「设置」补全必填项，再开始 AI 处理。';
    return '开始 / 继续 AI 处理仅会调用你在「设置」中已配置的 AI 服务（ASR、OCR、视觉理解、纪要 LLM），不会上传到其他位置。';
  }

  function renderDetailHeader() {
    const d = state.detail;
    if (!d || !d.data) return;
    const meta = d.data.meta;
    const archived = Boolean(meta.archived);
    const head = $('#detail-head');
    if (head) {
      head.dataset.status = archived ? 'archived' : String(meta.status || 'idle');
      head.dataset.archived = archived ? 'true' : 'false';
    }
    const title = $('#detail-title');
    if (title) title.textContent = String(meta.title || '未命名会议');
    const status = $('#detail-status');
    if (status) {
      clear(status);
      if (archived) {
        status.appendChild(archivedBadge());
        status.appendChild(el('span', { class: 'chip' }, '仅保留智能纪要'));
      } else {
        status.appendChild(statusPill(meta.status));
      }
    }
    renderDetailActions(meta);
    renderDetailMeta(meta);
    const hint = $('#detail-process-hint');
    if (hint) {
      clear(hint);
      hint.appendChild(icon(archived ? 'archive' : 'info'));
      hint.appendChild(document.createTextNode(detailProcessHint(meta)));
      if (!archived && !state.apiState.config_ready && ['stopped', 'failed', 'interrupted', 'done'].includes(meta.status)) {
        hint.appendChild(document.createTextNode(' '));
        hint.appendChild(el('a', { href: '#/config', text: '前往设置 →' }));
      }
    }
    const errorSlot = $('#detail-error-slot');
    if (errorSlot) {
      clear(errorSlot);
      if (!archived && meta.error) errorSlot.appendChild(el('div', { class: 'callout callout-danger', attrs: { role: 'status' } }, icon('alert'), el('div', { class: 'callout-body' }, el('strong', { text: '会话提示' }), el('p', { text: String(meta.error) }))));
    }
  }

  function renderDetailActions(meta) {
    const container = $('#detail-actions');
    if (!container) return;
    clear(container);
    const archived = Boolean(meta.archived);
    const reports = state.detail && state.detail.data ? state.detail.data.reports || {} : {};
    const busy = Boolean(state.actionBusy || state.processBusyId || state.deleteBusyId || state.archiveBusyId);
    const deleteDisabled = !canDeleteSession(meta) || busy;
    const deleteButton = el('button', {
      class: 'btn btn-danger', type: 'button', id: 'detail-delete-btn', disabled: deleteDisabled,
      attrs: { title: deleteDisabled ? (['recording', 'paused', 'processing'].includes(meta.status) ? '录制或处理中的会话不能删除，请先停止。' : '当前不能删除这场会话') : (archived ? '将这场已归档会话移入回收站，可在回收站还原' : '将这场会话移入回收站，可在回收站还原') },
      on: { click: () => confirmDeleteSession(meta) },
    }, icon('trash'), state.deleteBusyId === meta.id ? '正在删除…' : '删除');
    if (archived) {
      container.appendChild(el('a', { class: 'btn btn-ghost', href: '#/sessions' }, icon('history'), '返回历史会话'));
      container.appendChild(deleteButton);
      return;
    }
    container.appendChild(el('a', { class: 'btn btn-ghost', href: '#/sessions' }, icon('arrow-left'), '返回'));
    if (reports.html) {
      container.appendChild(el('a', { class: 'btn btn-ghost', href: reportUrl(meta.id), target: '_blank', rel: 'noopener', attrs: { title: '在新标签页打开 HTML 报告' } }, icon('file-text'), '打开报告'));
    }
    const processing = meta.status === 'processing' || sessionIsProcessing(meta.id);
    const processLabel = state.processBusyId === meta.id ? '正在启动…' : processing ? 'AI 处理中…' : (meta.status === 'failed' || meta.status === 'interrupted') ? '继续 AI 处理' : meta.status === 'done' ? '重新进行 AI 处理' : '开始 AI 处理';
    const processDisabled = !canProcessSession(meta) || busy;
    container.appendChild(el('button', {
      class: 'btn btn-primary', type: 'button', id: 'detail-process-btn', disabled: processDisabled,
      attrs: { title: processDisabled ? (processDisabledReason(meta) || '当前不可开始处理') : '仅调用已配置的 AI 服务' },
      on: { click: () => handleProcessSession(meta.id) },
    }, state.processBusyId === meta.id ? el('span', { class: 'spinner spinner-light' }) : icon('sparkles'), processLabel));
    const archiveDisabled = !canArchiveSession(meta) || busy;
    container.appendChild(el('button', {
      class: 'btn btn-ghost', type: 'button', id: 'detail-archive-btn', disabled: archiveDisabled,
      attrs: { title: archiveDisabled ? (archiveDisabledReason(meta) || '当前不可归档') : '归档：仅保留智能纪要，其余文件移入回收站' },
      on: { click: () => confirmArchiveSession(meta) },
    }, icon('archive'), state.archiveBusyId === meta.id ? '正在归档…' : '归档'));
    container.appendChild(deleteButton);
  }

  function renderDetailMeta(meta) {
    const grid = $('#detail-meta-grid');
    if (!grid) return;
    clear(grid);
    const item = (label, valueNode, sub) => el('div', { class: 'detail-meta-item' },
      el('span', { class: 'detail-meta-label', text: label }),
      el('span', { class: 'detail-meta-value' }, valueNode),
      sub ? el('span', { class: 'detail-meta-sub', text: sub }) : null,
    );
    const idWrap = el('span', { class: 'detail-id-wrap' },
      el('span', { class: 'mono detail-id', text: String(meta.id || '—') }),
      el('button', {
        class: 'copy-btn', type: 'button', attrs: { 'aria-label': '复制会话编号', title: '复制会话编号' },
        on: { click: () => copyText(String(meta.id || ''), '会话编号已复制') },
      }, icon('copy')),
    );
    if (meta.archived) {
      grid.appendChild(item('归档时间', meta.archived_at ? formatDateTime(meta.archived_at) : '—', '仅保留智能纪要'));
      grid.appendChild(item('开始时间', formatDateTime(meta.created_at), meta.updated_at ? `最近更新 ${formatDateTime(meta.updated_at)}` : ''));
      grid.appendChild(item('时长', el('span', { class: 'mono', text: formatDuration(meta.duration_ms) }), '按录制墙钟时间'));
      grid.appendChild(item('会话编号', idWrap, '仅保存在本机'));
      return;
    }
    grid.appendChild(item('开始时间', formatDateTime(meta.created_at), meta.updated_at ? `最近更新 ${formatDateTime(meta.updated_at)}` : ''));
    grid.appendChild(item('结束时间', meta.ended_at ? formatDateTime(meta.ended_at) : '尚未结束', meta.ended_at ? '' : (meta.status === 'recording' || meta.status === 'paused' ? '录制仍在进行' : '—')));
    grid.appendChild(item('时长', el('span', { class: 'mono', text: formatDuration(meta.duration_ms) }), '按录制墙钟时间'));
    grid.appendChild(item('截图', `${Number(meta.frames_count) || 0} 张`, `其中 ${Number(meta.marks_count) || 0} 个手动标记`));
    if (meta.source === 'import') {
      const imported = meta.import && typeof meta.import === 'object' ? meta.import : {};
      const subParts = [];
      if (imported.frame_interval_s) subParts.push(`每 ${imported.frame_interval_s} 秒抽帧`);
      if (imported.has_audio === false) subParts.push('无音轨');
      grid.appendChild(item('来源', '导入的视频', [String(meta.source_name || ''), subParts.join(' · ')].filter(Boolean).join(' · ')));
    } else {
      grid.appendChild(item('来源', '实时录制', '系统声 + 麦克风双轨'));
    }
    grid.appendChild(item('会话编号', idWrap, '仅保存在本机'));
  }

  async function copyText(text, successMessage) {
    if (!text) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = el('textarea', { value: text, attrs: { readonly: '', 'aria-hidden': 'true' } });
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
      }
      toast(successMessage || '已复制', 'success', { duration: 2200 });
    } catch (_) {
      toast('复制失败，请手动选择文本。', 'error');
    }
  }

  function archivedSummaryItems(value) {
    if (Array.isArray(value)) return value;
    if (value === null || value === undefined || value === '') return [];
    return [value];
  }

  function archivedSummaryItemText(item, key) {
    if (item === null || item === undefined) return '（无）';
    if (typeof item === 'string') return item.trim() || '（无）';
    if (typeof item === 'number' || typeof item === 'boolean') return String(item);
    if (Array.isArray(item)) return item.map((value) => archivedSummaryItemText(value, key)).join('；');
    if (typeof item === 'object') {
      if (key === 'todos') {
        const primary = [item.task, item.content, item.title, item.text, item.item].find((value) => typeof value === 'string' && value.trim());
        if (primary) {
          const suffixes = [];
          const owner = item.owner !== undefined ? item.owner : item.assignee;
          if (typeof owner === 'string' && owner.trim()) suffixes.push(`负责人：${owner.trim()}`);
          const due = item.due !== undefined ? item.due : item.deadline;
          if (typeof due === 'string' && due.trim()) suffixes.push(`截止：${due.trim()}`);
          if (typeof item.status === 'string' && item.status.trim()) suffixes.push(`状态：${item.status.trim()}`);
          const known = new Set(['task', 'content', 'title', 'text', 'item', 'owner', 'assignee', 'due', 'deadline', 'status']);
          const extra = {};
          for (const [field, value] of Object.entries(item)) {
            if (!known.has(field) && value !== null && value !== undefined && value !== '') extra[field] = value;
          }
          let text = primary.trim() + (suffixes.length ? `（${suffixes.join('；')}）` : '');
          if (Object.keys(extra).length) {
            try { text += ` ${JSON.stringify(extra)}`; } catch (_) { /* 忽略无法序列化的附加字段 */ }
          }
          return text;
        }
      }
      if (key === 'keyframes') {
        const frameId = item.id !== undefined ? item.id : (item.frame_id !== undefined ? item.frame_id : item.frame);
        const reason = item.reason !== undefined ? item.reason : (item.description !== undefined ? item.description : item.text);
        if (frameId === null || frameId === undefined) {
          if (typeof reason === 'string' && reason.trim()) return reason.trim();
        } else if (typeof reason === 'string' && reason.trim()) {
          return `帧 ${frameId}：${reason.trim()}`;
        } else {
          return `帧 ${frameId}`;
        }
      }
      try { return JSON.stringify(item); } catch (_) { return String(item); }
    }
    return String(item);
  }

  function archivedSummaryHasContent(summary) {
    if (!summary || typeof summary !== 'object') return false;
    const conclusion = summary.conclusion;
    if (typeof conclusion === 'string' && conclusion.trim()) return true;
    if (conclusion && typeof conclusion === 'object' && Object.keys(conclusion).length) return true;
    if (typeof conclusion === 'number' && Number.isFinite(conclusion)) return true;
    return ARCHIVED_SUMMARY_SECTIONS.some(([key]) => archivedSummaryItems(summary[key]).length > 0);
  }

  function buildArchivedSummary(data) {
    const summary = data.summary && typeof data.summary === 'object' && !Array.isArray(data.summary) ? data.summary : null;
    const summaryMd = typeof data.summary_md === 'string' ? data.summary_md.trim() : '';
    const useStructured = Boolean(summary && (archivedSummaryHasContent(summary) || !summaryMd));
    const wrap = el('section', { class: 'archived-summary card panel-card', id: 'archived-summary', attrs: { 'aria-label': '智能纪要' } });
    wrap.appendChild(el('div', { class: 'archived-summary-head' },
      el('div', { class: 'archived-summary-heading' },
        el('span', { class: 'kicker', text: 'ARCHIVED MINUTES / 归档纪要' }),
        el('h2', { class: 'panel-title', text: '智能纪要' }),
      ),
      el('span', { class: 'archived-summary-note' }, icon('archive'), '仅保留智能纪要'),
    ));
    if (useStructured && summary) {
      const conclusion = summary.conclusion === null || summary.conclusion === undefined
        ? ''
        : (typeof summary.conclusion === 'string' ? summary.conclusion.trim() : archivedSummaryItemText(summary.conclusion, 'conclusion'));
      wrap.appendChild(el('section', { class: 'archived-section' },
        el('h3', { class: 'archived-section-title', text: '结论' }),
        el('p', { class: `summary-conclusion${conclusion ? '' : ' is-empty'}`, text: conclusion || '（无）' }),
      ));
      for (const [key, label] of ARCHIVED_SUMMARY_SECTIONS) {
        const items = archivedSummaryItems(summary[key]);
        wrap.appendChild(el('section', { class: 'archived-section', dataset: { section: key } },
          el('h3', { class: 'archived-section-title' },
            el('span', { text: label }),
            el('span', { class: 'archived-section-count mono', text: String(items.length) }),
          ),
          items.length
            ? el('ul', { class: 'archived-list' }, items.map((item, index) => el('li', { class: 'archived-item', dataset: { index: String(index) }, text: archivedSummaryItemText(item, key) })))
            : el('p', { class: 'archived-empty', text: '（无）' }),
        ));
      }
    } else if (summaryMd) {
      wrap.appendChild(el('pre', { class: 'archived-markdown', text: summaryMd }));
    } else {
      wrap.appendChild(el('div', { class: 'empty-state compact' },
        el('span', { class: 'empty-art' }, icon('file-text')),
        el('div', { class: 'empty-title', text: '这场会话没有可读取的智能纪要' }),
        el('div', { class: 'empty-text', text: '纪要文件可能已被清理，或尚未生成。' }),
      ));
    }
    return wrap;
  }

  function buildDetailTabs(data) {
    const list = el('div', { class: 'tab-list', attrs: { role: 'tablist', 'aria-label': '会话内容' } });
    for (const [tab, label] of DETAIL_TABS) {
      const selected = state.detail && state.detail.activeTab === tab;
      const button = el('button', {
        class: 'tab-btn', id: `tab-${tab}`, type: 'button', role: 'tab', dataset: { tab },
        attrs: { 'aria-selected': selected ? 'true' : 'false', 'aria-controls': 'detail-panel', tabindex: selected ? '0' : '-1' },
        on: { click: () => selectDetailTab(tab, true), keydown: handleTabKey },
      }, el('span', { text: label }), el('span', { class: 'tab-count', id: `tab-count-${tab}`, text: tabCount(tab, data) }));
      list.appendChild(button);
    }
    return el('div', { class: 'detail-tabs-wrap' }, list,
      el('section', { class: 'tab-panel card panel-card', id: 'detail-panel', role: 'tabpanel', attrs: { 'aria-labelledby': 'tab-timeline', tabindex: '0' } }),
    );
  }

  function tabCount(tab, data) {
    const frames = data && Array.isArray(data.frames) ? data.frames : [];
    const segments = data && data.transcript && Array.isArray(data.transcript.segments) ? data.transcript.segments : [];
    if (tab === 'timeline') return String(segments.length + frames.length);
    if (tab === 'frames') return String(frames.length);
    if (tab === 'pipeline') {
      const p = data && data.pipeline;
      if (!p) return '未开始';
      const stages = p.stages && typeof p.stages === 'object' ? p.stages : {};
      const total = PIPELINE_STAGES.length;
      const finished = PIPELINE_STAGES.filter(([key]) => ['done', 'skipped'].includes((stages[key] && stages[key].status) || '')).length;
      if ((p.status || p.state) === 'processing') return `${clampPercent(p.progress)}%`;
      if ((p.status || p.state) === 'done') return '已完成';
      if ((p.status || p.state) === 'failed') return '失败';
      return `${finished}/${total}`;
    }
    const reports = data && data.reports ? data.reports : {};
    return `${['html', 'export_html', 'md', 'docx', 'pdf'].filter((key) => Boolean(reports[key])).length}/5`;
  }

  function updateTabCounts(data) {
    for (const [tab] of DETAIL_TABS) {
      const node = $(`#tab-count-${tab}`);
      if (node) node.textContent = tabCount(tab, data);
    }
  }

  function handleTabKey(event) {
    const keys = ['ArrowRight', 'ArrowLeft', 'Home', 'End'];
    if (!keys.includes(event.key)) return;
    event.preventDefault();
    const current = DETAIL_TABS.findIndex(([id]) => id === (state.detail && state.detail.activeTab));
    let next = current < 0 ? 0 : current;
    if (event.key === 'ArrowRight') next = (current + 1) % DETAIL_TABS.length;
    else if (event.key === 'ArrowLeft') next = (current - 1 + DETAIL_TABS.length) % DETAIL_TABS.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = DETAIL_TABS.length - 1;
    selectDetailTab(DETAIL_TABS[next][0], true);
  }

  function selectDetailTab(tab, focusTab = false) {
    if (!state.detail) return;
    const safeTab = validDetailTab(tab);
    state.detail.activeTab = safeTab;
    state.prefs.detailTabs[state.detail.sessionId] = safeTab;
    savePrefs();
    $$('.tab-btn').forEach((button) => {
      const selected = button.dataset.tab === safeTab;
      button.setAttribute('aria-selected', selected ? 'true' : 'false');
      button.tabIndex = selected ? 0 : -1;
      if (selected && focusTab) { try { button.focus(); } catch (_) { /* ignore */ } }
    });
    renderDetailPanel();
  }

  function panelSignature(tab, data) {
    if (tab === 'timeline') return JSON.stringify({ segments: data.transcript ? data.transcript.segments : [], frames: data.frames, marks: data.marks });
    if (tab === 'frames') return JSON.stringify(data.frames);
    if (tab === 'pipeline') return JSON.stringify(data.pipeline);
    if (tab === 'reports') return JSON.stringify(data.reports);
    return '';
  }

  function renderDetailPanel() {
    const panel = $('#detail-panel');
    const d = state.detail;
    if (!panel || !d || !d.data) return;
    const data = d.data;
    const tab = validDetailTab(d.activeTab);
    const sig = panelSignature(tab, data);
    if (panel.dataset.tab === tab && panel.dataset.sig === sig) return;
    clear(panel);
    panel.dataset.tab = tab;
    panel.dataset.sig = sig;
    panel.setAttribute('aria-labelledby', `tab-${tab}`);
    let content = null;
    if (tab === 'timeline') content = buildTimelineTab(data);
    else if (tab === 'frames') content = buildFramesTab(data);
    else if (tab === 'pipeline') content = buildPipelineTab(data);
    else if (tab === 'reports') content = buildReportsTab(data);
    if (content) panel.appendChild(content);
  }

  // Audio playback panel
  function audioTrackList(meta) {
    const audio = meta && meta.audio && typeof meta.audio === 'object' ? meta.audio : {};
    const tracks = [];
    for (const [key, label] of [['sys', '系统声'], ['mic', '麦克风']]) {
      const track = audio[key];
      if (!track || typeof track !== 'object') continue;
      if (track.offset_ms === null || track.offset_ms === undefined) continue;
      tracks.push({ key, label, track });
    }
    return tracks;
  }

  function updateDetailAudio(meta) {
    const view = $('#detail-view');
    if (!view || !meta) return;
    if (meta.archived) {
      const archivedSlot = $('#detail-audio-slot');
      if (archivedSlot) archivedSlot.remove();
      return;
    }
    const tracks = audioTrackList(meta);
    let slot = $('#detail-audio-slot');
    if (!tracks.length) {
      if (slot) slot.remove();
      return;
    }
    if (!slot) {
      slot = el('section', { class: 'audio-panel card', id: 'detail-audio-slot' });
      const head = $('#detail-head');
      if (head) head.after(slot); else view.prepend(slot);
    }
    const sig = JSON.stringify(tracks.map(({ key, track }) => ({ key, file: track.file || '', url: track.url || '', offset: track.offset_ms })));
    if (slot.dataset.sig === sig) return;
    slot.dataset.sig = sig;
    clear(slot);
    const trackWrap = el('div', { class: 'audio-tracks' });
    for (const { key, label, track } of tracks) {
      const src = audioUrl(meta.id, track.file, key === 'sys' ? 'sys.wav' : 'mic.wav', track);
      const fileName = frameBasename(track.file) || `${key}.wav`;
      const audio = el('audio', { class: 'audio-player', controls: true, preload: 'metadata', src, attrs: { 'aria-label': `${label}音频回放` } });
      const note = el('div', { class: 'audio-note', hidden: true }, icon('alert'), '音频暂时无法加载，文件可能尚未生成或格式不受支持。');
      audio.addEventListener('error', () => { note.hidden = false; });
      audio.addEventListener('loadedmetadata', () => { note.hidden = true; });
      const offset = Number(track.offset_ms);
      const offsetText = Number.isFinite(offset) && offset > 0 ? `起始偏移 +${formatDuration(offset)}` : '从会话起点开始';
      trackWrap.appendChild(el('div', { class: 'audio-track', dataset: { track: key } },
        el('div', { class: 'audio-track-head' },
          el('div', { class: 'audio-track-name' }, icon(key === 'sys' ? 'volume' : 'mic'), el('span', { text: `${label}音频` }), el('span', { class: 'chip chip-mono', text: fileName })),
          el('span', { class: 'audio-track-offset', text: offsetText }),
        ),
        audio,
        note,
        el('div', { class: 'audio-track-foot' },
          el('span', { class: 'field-hint', text: '音频保存在本机会话目录中，可离线回放。' }),
          el('a', { class: 'btn btn-sm btn-ghost', href: src, download: fileName, attrs: { title: `下载 ${label}音频` } }, icon('download'), '下载音频'),
        ),
      ));
    }
    slot.append(
      el('div', { class: 'audio-head' },
        el('div', {},
          el('span', { class: 'kicker', text: 'AUDIO TRACKS' }),
          el('h2', { class: 'panel-title', text: '音频回放' }),
        ),
        el('span', { class: 'audio-head-hint', text: '系统声与麦克风分别保存；已就绪的音轨可在此回放。' }),
      ),
      trackWrap,
    );
  }

  // ------------------------------------------------------------------------
  // Detail tabs: timeline, frames, pipeline, reports
  // ------------------------------------------------------------------------
  function speakerInfo(speaker) {
    const normalized = normalizeSpeaker(speaker);
    if (normalized && normalized.key === 'me') return { label: '我', cls: 'speaker-me' };
    if (normalized && normalized.key === 'other') return { label: '他方', cls: 'speaker-other' };
    return { label: '未知发言方', cls: 'speaker-unknown' };
  }

  function frameAiEmptyText(data, kind) {
    const status = data.meta && data.meta.status;
    if (status === 'done') return kind === 'ocr' ? '没有识别到文字。' : '没有生成视觉描述。';
    if (status === 'processing') return kind === 'ocr' ? '文字识别生成中…' : '视觉描述生成中…';
    return kind === 'ocr' ? '尚未生成文字识别结果。' : '尚未生成视觉描述。';
  }

  function buildFrameInline(frame, frameIndex, data) {
    const manual = Boolean(frame.__manual);
    const wrap = el('div', { class: 'frame-inline' });
    const thumbBtn = el('button', {
      class: 'frame-thumb-btn', type: 'button',
      attrs: { 'aria-label': `查看大图：截图 #${frame.id || ''} · ${formatTime(frame.ts)}`, title: '点击查看大图' },
      on: { click: () => openLightbox(data.meta.id, data.frames, frameIndex) },
    });
    const img = el('img', {
      class: 'frame-thumb', src: frameUrl(data.meta.id, frame.file, frame),
      alt: `截图 ${formatTime(frame.ts)}${manual ? '，手动标记' : ''}`, loading: 'lazy', decoding: 'async',
    });
    img.addEventListener('error', () => {
      img.remove();
      clear(thumbBtn);
      thumbBtn.appendChild(el('div', { class: 'frame-thumb-fallback' }, icon('image'), el('span', { text: '无法读取截图' })));
      thumbBtn.disabled = true;
    });
    thumbBtn.append(img, el('span', { class: 'frame-thumb-zoom' }, icon('eye'), '查看大图'));
    wrap.appendChild(thumbBtn);

    const info = el('div', { class: 'frame-inline-info' });
    const head = el('div', { class: 'frame-inline-head' });
    head.appendChild(el('span', { class: 'frame-inline-title', text: `截图 #${frame.id || '—'}` }));
    if (manual) head.appendChild(el('span', { class: 'reason-tag is-manual' }, icon('flag'), '手动标记'));
    const reasons = Array.isArray(frame.reasons) && frame.reasons.length ? frame.reasons : (manual ? ['manual'] : []);
    const shown = new Set(manual ? ['手动标记'] : []);
    for (const reason of reasons) {
      if (reason === 'manual') continue;
      const label = reasonLabel(reason);
      if (shown.has(label)) continue;
      shown.add(label);
      head.appendChild(el('span', { class: 'reason-tag', text: label }));
    }
    const dims = [frame.width && frame.height ? `${frame.width} × ${frame.height}` : '', frame.frame_type ? String(frame.frame_type) : ''].filter(Boolean).join(' · ');
    if (dims) head.appendChild(el('span', { class: 'frame-dim', text: dims }));
    info.appendChild(head);
    info.appendChild(el('div', { class: 'frame-ai-block' },
      el('span', { class: 'frame-ai-label', text: 'OCR 识别' }),
      el('p', { class: `frame-ai-text${frame.ocr_text ? '' : ' is-empty'}`, text: frame.ocr_text ? String(frame.ocr_text) : frameAiEmptyText(data, 'ocr') }),
    ));
    info.appendChild(el('div', { class: 'frame-ai-block' },
      el('span', { class: 'frame-ai-label', text: '视觉理解' }),
      el('p', { class: `frame-ai-text${frame.vlm_description ? '' : ' is-empty'}`, text: frame.vlm_description ? String(frame.vlm_description) : frameAiEmptyText(data, 'vlm') }),
    ));
    info.appendChild(el('div', { class: 'frame-file mono', text: frameBasename(frame.file) }));
    wrap.appendChild(info);
    return wrap;
  }

  function buildTimelineItem(event, data) {
    const ts = Number(event.ts) || 0;
    if (event.kind === 'segment') {
      const seg = event.data;
      const who = speakerInfo(seg.speaker);
      return el('div', { class: 'tl-item tl-segment', dataset: { kind: 'segment', speaker: who.cls === 'speaker-me' ? 'me' : 'other' } },
        el('div', { class: 'tl-time' }, el('span', { class: 'mono', text: formatTime(ts) }), el('span', { class: 'tl-time-sub', text: '逐字稿' })),
        el('div', { class: 'tl-card tl-card-segment' },
          el('div', { class: 'segment-head' },
            el('span', { class: `speaker-badge ${who.cls}` }, who.label),
            el('span', { class: 'segment-range mono', text: `${formatTime(seg.start_ms)} – ${formatTime(seg.end_ms)}` }),
          ),
          el('p', { class: 'segment-text', text: String(seg.text || '') }),
        ),
      );
    }
    const frame = event.data;
    const manual = Boolean(frame.__manual);
    const item = el('div', { class: `tl-item tl-frame${manual ? ' is-manual' : ''}`, dataset: { kind: 'frame' } });
    if (manual) {
      item.appendChild(el('div', { class: 'tl-time' }, el('span', { class: 'mono', text: formatTime(ts) }), el('span', { class: 'tl-time-sub', text: '手动标记' })));
    } else {
      item.appendChild(el('div', { class: 'tl-time' }, el('span', { class: 'mono', text: formatTime(ts) }), el('span', { class: 'tl-time-sub', text: '截图' })));
    }
    item.appendChild(el('div', { class: `tl-card tl-card-frame${manual ? ' is-manual' : ''}` }, buildFrameInline(frame, event.frameIndex, data)));
    return item;
  }

  function buildTimelineTab(data) {
    const wrap = el('div', { class: 'timeline-tab' });
    const segments = data.transcript && Array.isArray(data.transcript.segments) ? data.transcript.segments : [];
    const frames = Array.isArray(data.frames) ? data.frames : [];
    const meta = data.meta || {};
    let noteText = '';
    if (!segments.length) {
      if (meta.status === 'processing') noteText = '逐字稿正在生成中，完成后会自动出现在时间轴里。';
      else if (meta.status === 'recording' || meta.status === 'paused') noteText = '录制结束后，可按需开始 AI 处理生成逐字稿；截图会先出现在时间轴中。';
      else if (meta.status === 'failed') noteText = '逐字稿尚未生成：上次 AI 处理没有完成，可在「AI 处理状态」查看原因后重试。';
      else if (meta.status === 'interrupted') noteText = '逐字稿尚未生成：上次运行中断，可点击「继续 AI 处理」接着整理。';
      else if (meta.status === 'done') noteText = '这场会话没有可用的逐字稿片段。';
      else noteText = '还没有逐字稿。点击「开始 AI 处理」后，逐字稿会与截图一起出现在时间轴里。';
    }
    if (noteText) {
      const note = el('div', { class: 'timeline-note' }, icon('info'),
        el('div', { class: 'timeline-note-body' },
          el('span', { text: noteText }),
          ['stopped', 'failed', 'interrupted', 'done', 'processing'].includes(meta.status)
            ? el('button', { class: 'link-btn', type: 'button', on: { click: () => selectDetailTab('pipeline', true) } }, '查看 AI 处理状态', icon('arrow-right'))
            : null,
        ),
      );
      wrap.appendChild(note);
    }
    const events = [];
    segments.forEach((seg, index) => events.push({ kind: 'segment', ts: Number(seg.start_ms) || 0, order: 0, seq: index, data: seg }));
    frames.forEach((frame, index) => events.push({ kind: 'frame', ts: Number(frame.ts) || 0, order: 1, seq: index, data: frame, frameIndex: index }));
    events.sort((a, b) => (a.ts - b.ts) || (a.order - b.order) || (a.seq - b.seq));
    if (!events.length) {
      wrap.appendChild(el('div', { class: 'empty-state compact' },
        el('span', { class: 'empty-art' }, icon('archive')),
        el('div', { class: 'empty-title', text: '这场会话还没有时间轴内容' }),
        el('div', { class: 'empty-text', text: '逐字稿与截图会按时间顺序出现在这里。' }),
      ));
      return wrap;
    }
    const timeline = el('div', { class: 'timeline', attrs: { 'aria-label': '时间轴：逐字稿与截图按时间交错' } });
    events.forEach((event) => timeline.appendChild(buildTimelineItem(event, data)));
    wrap.appendChild(timeline);
    return wrap;
  }

  function buildFramesTab(data) {
    const frames = Array.isArray(data.frames) ? data.frames : [];
    const meta = data.meta || {};
    if (!frames.length) {
      const text = (meta.status === 'recording' || meta.status === 'paused')
        ? '录制中，画面稳定或发生变化时会自动留帧；也可以在主控台手动截图。'
        : '这场会话没有保留截图。如果录制时画面没有变化，可能没有触发自动留帧。';
      return el('div', { class: 'frames-tab' },
        el('div', { class: 'empty-state compact' },
          el('span', { class: 'empty-art' }, icon('image')),
          el('div', { class: 'empty-title', text: '还没有截图' }),
          el('div', { class: 'empty-text', text }),
        ),
      );
    }
    const manualCount = frames.filter((frame) => frame.__manual).length;
    const grid = el('div', { class: 'frames-grid' });
    frames.forEach((frame, index) => {
      const manual = Boolean(frame.__manual);
      const tile = el('button', {
        class: `frame-tile${manual ? ' is-manual' : ''}`, type: 'button',
        attrs: { 'aria-label': `查看截图 #${frame.id || index + 1}，${formatTime(frame.ts)}${manual ? '，手动标记' : ''}` },
        on: { click: () => openLightbox(data.meta.id, frames, index) },
      });
      const media = el('div', { class: 'frame-tile-media' });
      const img = el('img', {
        src: frameUrl(data.meta.id, frame.file, frame),
        alt: `截图 ${formatTime(frame.ts)}${manual ? '，手动标记' : ''}`,
        loading: 'lazy', decoding: 'async',
      });
      img.addEventListener('error', () => {
        img.remove();
        clear(media);
        media.appendChild(el('div', { class: 'frame-thumb-fallback' }, icon('image'), el('span', { text: '无法读取截图' })));
      });
      media.appendChild(img);
      media.appendChild(el('div', { class: 'frame-tile-badges' },
        el('span', { class: `frame-tile-badge${manual ? ' is-manual' : ''}` }, icon(manual ? 'flag' : 'camera'), manual ? '手动标记' : '自动截图'),
        el('span', { class: 'frame-tile-badge is-time mono', text: formatTime(frame.ts) }),
      ));
      tile.appendChild(media);
      const text = frame.ocr_text ? String(frame.ocr_text) : (frame.vlm_description ? String(frame.vlm_description) : frameAiEmptyText(data, 'ocr'));
      const reasons = Array.isArray(frame.reasons) && frame.reasons.length
        ? frame.reasons.map(reasonLabel).filter((v, i, a) => a.indexOf(v) === i)
        : (manual ? ['手动标记'] : ['自动截图']);
      tile.appendChild(el('div', { class: 'frame-tile-info' },
        el('div', { class: 'frame-tile-title' }, `截图 #${frame.id || index + 1}`, el('span', { class: 'mono', text: `${formatTime(frame.ts)}${frame.width && frame.height ? ` · ${frame.width}×${frame.height}` : ''}` })),
        el('div', { class: 'frame-tile-text', text }),
        el('div', { class: 'frame-tile-reasons' }, reasons.map((label) => el('span', { class: `reason-tag${label === '手动标记' ? ' is-manual' : ''}`, text: label }))),
      ));
      grid.appendChild(tile);
    });
    return el('div', { class: 'frames-tab' },
      el('div', { class: 'tab-content-bar' },
        el('span', { class: 'tab-content-count', text: `共 ${frames.length} 张截图 · ${manualCount} 个手动标记` }),
        el('span', { class: 'tab-content-hint', text: '点击任意截图查看大图，可使用 ← → 切换。' }),
      ),
      grid,
    );
  }

  function normalizeStageStatus(status) {
    const value = String(status || 'pending').toLowerCase();
    if (value === 'processing' || value === 'in_progress') return 'running';
    if (value === 'error') return 'failed';
    if (['running', 'done', 'skipped', 'failed', 'warning', 'pending'].includes(value)) return value;
    return value;
  }

  function pipelineSummaryText(p) {
    if (!p) return '尚未开始 AI 处理。';
    const status = p.status || p.state || '';
    if (status === 'done') return '全部阶段已完成。';
    if (status === 'failed') return '处理中断，可查看错误信息后重试。';
    if (status === 'processing') return '后台处理进行中。';
    return String(p.message || status || '');
  }

  function buildPipelineTab(data) {
    const wrap = el('div', { class: 'pipeline-tab' });
    const p = data.pipeline && typeof data.pipeline === 'object' ? data.pipeline : null;
    const status = p ? String(p.status || p.state || '') : '';
    const statusNorm = status === 'processing' ? 'processing' : status === 'done' ? 'done' : status === 'failed' ? 'failed' : status === 'skipped' ? 'skipped' : '';
    const tone = statusNorm === 'done' ? 'done' : statusNorm === 'failed' ? 'failed' : statusNorm === 'processing' ? 'processing' : 'idle';
    const iconName = statusNorm === 'done' ? 'check' : statusNorm === 'failed' ? 'alert' : statusNorm === 'processing' ? 'sparkles' : 'clock';
    const title = !p ? '尚未开始 AI 处理' : statusNorm === 'processing' ? 'AI 处理进行中' : statusNorm === 'done' ? 'AI 处理已完成' : statusNorm === 'failed' ? 'AI 处理失败' : statusNorm === 'skipped' ? 'AI 处理已跳过' : 'AI 处理状态';
    const message = !p
      ? '停止录制后，点击上方「开始 AI 处理」。只会调用你在「设置」中已配置的服务商。'
      : String(p.message || p.error || pipelineSummaryText(p));
    const progress = p ? clampPercent(p.progress) : 0;
    const stageKey = p && p.stage ? String(p.stage) : '';
    const stageLabel = STAGE_LABELS[stageKey] || stageKey || '等待开始';
    const metaParts = [];
    if (p && p.started_at) metaParts.push(`开始于 ${formatDateTime(p.started_at)}`);
    if (p && p.finished_at) metaParts.push(`完成于 ${formatDateTime(p.finished_at)}`);
    if (p && status) metaParts.push(`状态 ${status}`);
    const banner = el('div', { class: 'pipeline-banner', dataset: { tone } },
      el('span', { class: 'pipeline-banner-icon', dataset: { tone } }, icon(iconName)),
      el('div', { class: 'pipeline-banner-body' },
        el('div', { class: 'pipeline-banner-title', text: title }),
        el('div', { class: 'pipeline-banner-msg', text: message }),
        metaParts.length ? el('div', { class: 'pipeline-banner-meta mono', text: metaParts.join(' · ') }) : null,
      ),
    );
    wrap.appendChild(banner);
    if (p) {
      wrap.appendChild(el('div', { class: 'progress-row' },
        el('span', { class: 'progress-label', text: stageLabel }),
        el('span', { class: 'progress-value mono', text: `${progress}%` }),
      ));
      wrap.appendChild(el('div', { class: 'progress-track' },
        el('span', { class: 'progress-bar', dataset: { tone: statusNorm === 'failed' ? 'failed' : statusNorm === 'done' ? 'done' : 'processing' }, style: { width: `${progress}%` } }),
      ));
    }
    const stages = p && p.stages && typeof p.stages === 'object' ? p.stages : {};
    const list = el('div', { class: 'stage-list', attrs: { 'aria-label': 'AI 处理阶段' } });
    PIPELINE_STAGES.forEach(([key, label], index) => {
      const rawStage = stages[key] && typeof stages[key] === 'object' ? stages[key] : {};
      const stageStatus = normalizeStageStatus(rawStage.status);
      const knownStatus = STAGE_STATUS_TEXT[stageStatus] ? stageStatus : 'pending';
      const stageMessage = rawStage.message ? String(rawStage.message) : (knownStatus === 'pending' ? (p ? '等待上一阶段完成' : '等待开始') : '');
      const row = el('div', { class: 'stage-row', dataset: { status: knownStatus } });
      row.appendChild(el('span', { class: 'stage-index mono', text: pad2(index + 1) }));
      const body = el('div', { class: 'stage-body' });
      body.appendChild(el('div', { class: 'stage-name-line' },
        el('span', { class: 'stage-name', text: label }),
        el('span', { class: 'stage-key mono', text: key }),
      ));
      if (stageMessage) body.appendChild(el('div', { class: 'stage-msg', text: stageMessage }));
      if (rawStage.progress !== undefined && rawStage.progress !== null && knownStatus !== 'pending') {
        const stageProgress = clampPercent(rawStage.progress);
        body.appendChild(el('div', { class: 'stage-progress' },
          el('div', { class: 'progress-track' }, el('span', { class: 'progress-bar', style: { width: `${stageProgress}%` } })),
          el('span', { class: 'progress-value mono', text: `${stageProgress}%` }),
        ));
      }
      row.appendChild(body);
      row.appendChild(el('span', { class: 'stage-status' }, icon(knownStatus === 'done' ? 'check' : knownStatus === 'failed' ? 'alert' : knownStatus === 'skipped' ? 'minus' : knownStatus === 'running' ? 'refresh' : 'clock', 'icon icon-sm'), STAGE_STATUS_TEXT[stageStatus] || stageStatus));
      list.appendChild(row);
    });
    wrap.appendChild(el('div', { class: 'panel-sub', text: '处理阶段' }));
    wrap.appendChild(list);

    const warnings = [];
    if (Array.isArray(p && p.warnings)) warnings.push(...p.warnings);
    if (p && Array.isArray(p.errors)) warnings.push(...p.errors.map((item) => (typeof item === 'string' ? item : (item && item.message ? item.message : ''))));
    if (p && p.error && !warnings.includes(p.error)) warnings.push(String(p.error));
    const cleanWarnings = warnings.map((item) => (typeof item === 'string' ? item : (item && item.message ? String(item.message) : JSON.stringify(item)))).filter(Boolean);
    if (cleanWarnings.length) {
      wrap.appendChild(el('div', { class: 'pipeline-warnings' },
        el('div', { class: 'warning-head' }, icon('alert'), '提示与错误'),
        el('div', { class: 'warning-list' }, cleanWarnings.map((text) => el('div', { class: 'warning-item' }, icon('alert', 'icon icon-sm'), el('span', { text })))),
      ));
    }

    const summary = data.summary && typeof data.summary === 'object' ? data.summary : null;
    if (summary) {
      const conclusion = typeof summary.conclusion === 'string' && summary.conclusion.trim() ? summary.conclusion.trim() : '';
      const counts = [['topics', '议题'], ['decisions', '决议'], ['todos', '待办'], ['risks', '风险'], ['open_questions', '未决问题'], ['keyframes', '关键画面']];
      const preview = el('div', { class: 'summary-preview' },
        el('div', { class: 'summary-preview-head' },
          el('span', { class: 'summary-preview-title' }, icon('file-text'), '纪要预览'),
          data.reports && data.reports.html ? el('button', { class: 'link-btn', type: 'button', on: { click: () => selectDetailTab('reports', true) } }, '查看报告与导出', icon('arrow-right')) : null,
        ),
        conclusion ? el('p', { class: 'summary-conclusion', text: conclusion }) : el('p', { class: 'summary-conclusion is-empty', text: '纪要已生成，但没有返回摘要结论。可打开完整报告查看结构化内容。' }),
        el('div', { class: 'summary-counts' }, counts.map(([key, label]) => {
          const value = summary[key];
          const count = Array.isArray(value) ? value.length : (typeof value === 'number' ? value : null);
          return count === null ? null : el('span', { class: 'chip' }, `${label} ${count}`);
        })),
      );
      wrap.appendChild(preview);
    }
    return wrap;
  }

  function buildReportsTab(data) {
    const reports = data.reports && typeof data.reports === 'object' ? data.reports : {};
    const id = data.meta.id;
    const specs = [
      { key: 'html', format: 'html', name: 'HTML 报告', code: 'HTML', desc: '在浏览器中直接阅读的完整排版报告，含时间轴与纪要。', iconName: 'file-text', action: '打开报告' },
      { key: 'export_html', format: 'html', name: '单文件 HTML', code: 'HTML × 1', desc: '样式内嵌的独立 HTML 文件，便于归档、分享与离线查看。', iconName: 'archive', action: '下载文件' },
      { key: 'md', format: 'md', name: 'Markdown', code: 'MD', desc: '纯文本纪要，便于继续编辑或纳入个人知识库。', iconName: 'file-text', action: '下载文件' },
      { key: 'docx', format: 'docx', name: 'Word 文档', code: 'DOCX', desc: '适合正式整理、批注与分发的 Word 文档。', iconName: 'file-text', action: '下载文件' },
      { key: 'pdf', format: 'pdf', name: 'PDF', code: 'PDF', desc: '版式固定的 PDF 文件，适合打印与对外分发。', iconName: 'file-text', action: '下载文件' },
    ];
    const grid = el('div', { class: 'report-grid' });
    let availableCount = 0;
    for (const spec of specs) {
      const available = Boolean(reports[spec.key]);
      if (available) availableCount += 1;
      const href = spec.key === 'html' ? reportUrl(id) : exportUrl(id, spec.format);
      const card = el('article', { class: `report-card${available ? ' is-available' : ' is-unavailable'}`, dataset: { report: spec.key } });
      const top = el('div', { class: 'report-card-top' },
        el('span', { class: 'report-icon' }, icon(spec.iconName)),
        el('div', { class: 'report-heading' },
          el('span', { class: 'report-format mono', text: spec.code }),
          el('h3', { class: 'report-name', text: spec.name }),
        ),
        el('span', { class: `report-availability${available ? ' is-ready' : ''}` }, el('span', { class: 'report-dot' }), available ? '可用' : '未生成'),
      );
      card.appendChild(top);
      card.appendChild(el('p', { class: 'report-desc', text: spec.desc }));
      const foot = el('div', { class: 'report-foot' });
      if (available) {
        if (spec.key === 'html') {
          foot.appendChild(el('a', { class: 'btn btn-primary btn-sm', href, target: '_blank', rel: 'noopener', attrs: { 'aria-label': `在新标签页打开 ${spec.name}` } }, icon('external'), spec.action));
        } else {
          foot.appendChild(el('a', { class: 'btn btn-primary btn-sm', href, attrs: { download: '', 'aria-label': `下载 ${spec.name}` } }, icon('download'), spec.action));
        }
      } else {
        foot.appendChild(el('button', { class: 'btn btn-ghost btn-sm', type: 'button', disabled: true, attrs: { title: '完成 AI 处理并生成该格式后可用' } }, icon('clock'), '暂不可用'));
      }
      card.appendChild(foot);
      grid.appendChild(card);
    }
    const wrap = el('div', { class: 'reports-tab' });
    wrap.appendChild(el('div', { class: 'tab-content-bar' },
      el('span', { class: 'tab-content-count', text: `${availableCount} / ${specs.length} 种格式可用` }),
      el('span', { class: 'tab-content-hint', text: 'HTML 报告在新标签页打开；其余格式作为文件下载。' }),
    ));
    wrap.appendChild(grid);
    wrap.appendChild(el('div', { class: 'reports-note' }, icon('info'),
      el('span', { text: availableCount ? '报告与导出文件由本机会后处理生成。只有标记为「可用」的格式才能打开或下载；如果导出失败，请重新运行 AI 处理。' : '还没有可用的报告。完成「AI 处理」后，报告与导出文件会出现在这里。' }),
    ));
    return wrap;
  }

  // ------------------------------------------------------------------------
  // Config — roles, capture, hotkeys, server
  // ------------------------------------------------------------------------
  const ROLE_PROTOCOLS = {
    asr: [
      ['openai', 'OpenAI 兼容（openai）'],
      ['minimax_asr', 'MiniMax ASR（minimax_asr）'],
      ['minimax_speech_to_text', 'MiniMax 语音转文字（minimax_speech_to_text）'],
    ],
    ocr: [['openai', 'OpenAI 兼容（openai）']],
    vision: [['openai', 'OpenAI 兼容（openai）']],
    llm: [['openai', 'OpenAI 兼容（openai）']],
  };
  const VISION_SCOPE_OPTIONS = [
    ['chart', '仅图表与关键画面（chart）'],
    ['all', '全部截图（all）'],
    ['none', '不调用视觉理解（none）'],
  ];
  // 模型目录：由后端 /api/model-catalog 提供，用于服务商与模型的下拉选择。
  const MODEL_CATALOG = { data: null, error: '', loaded: false };
  const CUSTOM_PROVIDER_VALUE = 'custom';
  const CUSTOM_MODEL_VALUE = '__custom__';
  const HOTKEY_FIELDS = [
    ['start', '开始录制', 'ctrl+alt+r'],
    ['mark', '手动标记', 'ctrl+alt+k'],
    ['pause', '暂停 / 恢复', 'ctrl+alt+p'],
    ['stop', '停止并保存', 'ctrl+alt+s'],
    ['auto_screenshot_off', '停止自动截图', 'ctrl+alt+z'],
    ['auto_screenshot_on', '开启自动截图', 'ctrl+alt+x'],
  ];
  const configUi = {
    loadToken: 0,
    testing: {},
    saving: {},
    results: {},
    captureResult: null,
    proxyResult: null,
    activeRole: 'llm',
    devices: { loaded: false, loading: false, data: null, error: '' },
    deviceTesting: {},
    deviceResults: {},
    deviceUi: {},
  };

  function catalogProviders() {
    const data = MODEL_CATALOG.data;
    return data && Array.isArray(data.providers) ? data.providers : [];
  }

  function catalogProvider(providerId) {
    if (!providerId) return null;
    return catalogProviders().find((provider) => provider.id === providerId) || null;
  }

  function catalogRoleEntry(providerId, role) {
    const provider = catalogProvider(providerId);
    if (!provider || !provider.roles) return null;
    return provider.roles[role] || null;
  }

  function catalogModelLabel(model) {
    const parts = [model.id];
    if (model.tier_label) parts.push(model.tier_label);
    if (model.verified === false) parts.push('未核实');
    if (model.note) parts.push(model.note);
    return parts.join(' · ');
  }

  function fillSelect(select, choices, current) {
    clear(select);
    const seen = new Set();
    for (const choice of choices) {
      select.appendChild(el('option', { value: choice[0], text: choice[1] }));
      seen.add(choice[0]);
    }
    const currentValue = configValue(current);
    if (currentValue && !seen.has(currentValue)) {
      select.appendChild(el('option', { value: currentValue, text: `${currentValue}（当前配置）` }));
    }
    select.value = currentValue || (choices.length ? choices[0][0] : '');
    return select;
  }

  function resolveProviderValue(panel) {
    const select = $('[data-field="provider"]', panel);
    if (!select) return '';
    const value = String(select.value || '').trim();
    if (value === CUSTOM_PROVIDER_VALUE) {
      const custom = $('[data-field="provider_custom"]', panel);
      return custom ? String(custom.value || '').trim() : '';
    }
    return value;
  }

  function resolveModelValue(panel) {
    const select = $('[data-field="model"]', panel);
    if (!select) return '';
    const value = String(select.value || '').trim();
    if (value === CUSTOM_MODEL_VALUE) {
      const custom = $('[data-field="model_custom"]', panel);
      return custom ? String(custom.value || '').trim() : '';
    }
    return value;
  }

  function configValue(value, fallback = '') {
    if (value === null || value === undefined) return fallback;
    return String(value);
  }

  function clearInvalidOnInput(event) {
    const target = event && event.target;
    if (!target || !target.classList) return;
    target.classList.remove('is-invalid');
    target.removeAttribute('aria-invalid');
  }

  function configValidation(message, input) {
    const error = new Error(message);
    error.input = input || null;
    return error;
  }

  function configInput(options) {
    const {
      id, field, value, type = 'text', placeholder = '', min, max, step,
      autocomplete = 'off', spellcheck = false, ariaDescribedby = '',
    } = options;
    const attrs = { autocomplete, spellcheck: spellcheck ? 'true' : 'false' };
    if (placeholder) attrs.placeholder = placeholder;
    if (min !== undefined) attrs.min = String(min);
    if (max !== undefined) attrs.max = String(max);
    if (step !== undefined) attrs.step = String(step);
    if (type === 'number') attrs.inputmode = 'decimal';
    if (ariaDescribedby) attrs['aria-describedby'] = ariaDescribedby;
    return el('input', {
      class: 'input', id, type, value: configValue(value), dataset: { field }, attrs,
      on: { input: clearInvalidOnInput },
    });
  }

  function configSelect(options) {
    const { id, field, value, choices, ariaDescribedby = '' } = options;
    const select = el('select', {
      class: 'select', id, dataset: { field },
      attrs: ariaDescribedby ? { 'aria-describedby': ariaDescribedby } : {},
      on: { change: clearInvalidOnInput },
    });
    const seen = new Set();
    for (const [optionValue, label] of choices) {
      select.appendChild(el('option', { value: optionValue, text: label }));
      seen.add(optionValue);
    }
    const current = configValue(value);
    if (current && !seen.has(current)) {
      select.appendChild(el('option', { value: current, text: `${current}（当前配置）` }));
    }
    select.value = current || (choices[0] ? choices[0][0] : '');
    return select;
  }

  function configField(options) {
    const { id, label, control, hint = '', spanClass = '' } = options;
    return el('div', { class: `field ${spanClass}`.trim() },
      el('label', { for: id, text: label }),
      control,
      hint ? el('p', { class: 'field-hint', id: `${id}-hint`, text: hint }) : null,
    );
  }

  function configCheckbox(options) {
    const { id, field, checked, label, hint = '', spanClass = '' } = options;
    const input = el('input', {
      type: 'checkbox', id, checked: Boolean(checked), dataset: { field },
      on: { change: clearInvalidOnInput },
    });
    return el('div', { class: `field ${spanClass}`.trim() },
      el('label', { class: 'checkbox-field', for: id }, input, el('span', { text: label })),
      hint ? el('p', { class: 'field-hint', text: hint }) : null,
    );
  }

  function readConfigText(root, field, label, options = {}) {
    const input = $(`[data-field="${field}"]`, root);
    if (!input) throw configValidation(`缺少字段：${label}`, null);
    const value = String(input.value || '').trim();
    if (options.required && !value) {
      throw configValidation(`${label}不能为空。`, input);
    }
    if (options.url && value && !/^https?:\/\//i.test(value)) {
      throw configValidation(`${label}必须是 http(s):// 开头的地址，或留空。`, input);
    }
    return value;
  }

  function readConfigNumber(root, field, label, options) {
    const input = $(`[data-field="${field}"]`, root);
    if (!input) throw configValidation(`缺少字段：${label}`, null);
    const raw = String(input.value || '').trim();
    const value = Number(raw);
    const integer = Boolean(options.integer);
    const valid = raw !== '' && Number.isFinite(value) && (!integer || Number.isInteger(value))
      && value >= options.min && value <= options.max;
    if (!valid) {
      throw configValidation(`${label}必须是 ${options.min}–${options.max} 的${integer ? '整数' : '数字'}。`, input);
    }
    return value;
  }

  function fillResultInto(node, result) {
    if (!node) return;
    clear(node);
    if (!result) {
      node.classList.remove('is-visible');
      node.removeAttribute('data-tone');
      return;
    }
    node.classList.add('is-visible');
    node.dataset.tone = result.tone || 'pending';
    if (result.tone === 'pending') {
      node.appendChild(el('span', { class: 'spinner' }));
      node.appendChild(el('span', { text: result.message || '请稍候…' }));
      return;
    }
    node.appendChild(icon(result.tone === 'success' ? 'check' : 'alert'));
    const body = el('span', {});
    if (result.strong) body.appendChild(el('span', { class: 'result-strong', text: result.strong }));
    if (result.strong && result.message) body.appendChild(document.createTextNode(' '));
    if (result.message) body.appendChild(document.createTextNode(String(result.message)));
    node.appendChild(body);
    if (result.hint) {
      node.appendChild(el('p', { class: 'result-hint', text: String(result.hint) }));
    }
  }

  function setRoleResult(role, result) {
    configUi.results[role] = result || null;
    fillResultInto($(`#cfg-${role}-result`), result || null);
  }

  function setCaptureResult(result) {
    configUi.captureResult = result || null;
    fillResultInto($('#capture-result'), result || null);
  }

  function setProxyResult(result) {
    configUi.proxyResult = result || null;
    fillResultInto($('#proxy-result'), result || null);
  }

  function configErrorInfo(error, strong) {
    const message = error && error.message ? error.message : '操作失败，请稍后重试。';
    const input = error && error.input ? error.input : null;
    if (input && input.isConnected) {
      input.classList.add('is-invalid');
      input.setAttribute('aria-invalid', 'true');
      try {
        input.focus({ preventScroll: true });
        if (input.scrollIntoView) input.scrollIntoView({ block: 'center', behavior: 'smooth' });
      } catch (_) { /* ignore */ }
    }
    return { tone: 'error', strong, message };
  }

  function buildKeyField(role, cfg, options = {}) {
    const keySet = Boolean(cfg && cfg.api_key_set);
    const source = cfg && cfg.api_key_source ? String(cfg.api_key_source) : 'none';
    const envName = cfg && cfg.api_key_env ? String(cfg.api_key_env) : '';
    const inputId = `cfg-${role}-api_key`;
    const statusId = `cfg-${role}-key-status`;
    const keyInput = el('input', {
      class: 'input', id: inputId, type: 'password', value: '',
      dataset: { field: 'api_key' },
      attrs: {
        placeholder: keySet ? '已设置（留空保持不变）' : '未设置',
        autocomplete: 'new-password', autocapitalize: 'off', spellcheck: 'false',
        'aria-describedby': statusId,
      },
      on: { input: clearInvalidOnInput },
    });
    const toggle = el('button', {
      class: 'key-toggle', type: 'button', dataset: { action: 'toggle-key' },
      attrs: { 'aria-label': '显示 API 密钥', 'aria-pressed': 'false', title: '显示或隐藏输入的密钥' },
    }, icon('eye'));
    toggle.addEventListener('click', () => {
      if (keyInput.disabled) return;
      const show = keyInput.type === 'password';
      keyInput.type = show ? 'text' : 'password';
      toggle.setAttribute('aria-pressed', show ? 'true' : 'false');
      toggle.setAttribute('aria-label', show ? '隐藏 API 密钥' : '显示 API 密钥');
      clear(toggle);
      toggle.appendChild(icon(show ? 'eye-off' : 'eye'));
    });
    const status = el('div', { class: 'key-status-line', id: statusId, attrs: { role: 'status' } });
    status.appendChild(el('span', { class: `key-badge ${keySet ? 'is-set' : 'is-unset'}`, text: keySet ? '已设置' : '未设置' }));
    let statusText = '尚未配置密钥；如服务商无需密钥可留空。';
    if (keySet) {
      if (source === 'env') statusText = `来源：环境变量 ${envName || '（未命名）'}`;
      else if (source === 'config') statusText = '来源：本机配置文件';
      else statusText = '来源：当前已生效的密钥';
    } else if (source === 'env' && envName) {
      statusText = `环境变量 ${envName} 当前为空`;
    }
    status.appendChild(el('span', { text: statusText }));
    const children = [
      el('div', { class: 'key-input-wrap' }, keyInput, toggle),
      status,
    ];
    if (keySet) {
      const clearId = `cfg-${role}-clear`;
      const clearBox = el('input', { type: 'checkbox', id: clearId, dataset: { field: 'clear_api_key' } });
      const hintId = `cfg-${role}-clear-hint`;
      const defaultHint = source === 'env'
        ? `当前密钥来自环境变量 ${envName || '（未命名）'}。在此清除只会移除本机配置文件中的值，环境变量仍需另行修改。`
        : '保存后将清除本机配置文件中已保存的密钥。';
      const clearHint = el('p', { class: 'key-clear-hint', id: hintId, text: defaultHint });
      clearBox.addEventListener('change', () => {
        keyInput.disabled = clearBox.checked;
        toggle.disabled = clearBox.checked;
        if (clearBox.checked) {
          keyInput.value = '';
          keyInput.type = 'password';
          toggle.setAttribute('aria-pressed', 'false');
          toggle.setAttribute('aria-label', '显示 API 密钥');
          clear(toggle);
          toggle.appendChild(icon('eye'));
          clearHint.textContent = '保存后将清除已保存的密钥。';
        } else {
          clearHint.textContent = defaultHint;
        }
      });
      children.push(el('div', { class: 'key-clear' },
        el('label', { class: 'checkbox-field', for: clearId }, clearBox, el('span', { text: '清除密钥（clear_api_key）' })),
        clearHint,
      ));
    }
    return el('div', { class: 'field span-2 key-field' },
      el('label', { for: inputId, text: 'API Key' }),
      ...children,
      el('p', { class: 'field-hint', text: '密钥只写入本机配置，页面不会回显已保存的值；环境变量引用的密钥请在环境中管理。' }),
      options.envHintNode || null,
      options.keyHintNode || null,
    );
  }

  function buildRoleResult(role) {
    const result = configUi.results[role] || null;
    const node = el('div', {
      class: `role-result${result ? ' is-visible' : ''}`, id: `cfg-${role}-result`,
      dataset: { tone: result ? (result.tone || 'pending') : 'pending' },
      attrs: { role: 'status', 'aria-live': 'polite' },
    });
    if (result) fillResultInto(node, result);
    return node;
  }

  function buildModelPicker(role, cfg) {
    const safeCfg = cfg && typeof cfg === 'object' ? cfg : {};
    const prefix = `cfg-${role}`;
    const currentProvider = configValue(safeCfg.provider);
    const currentModel = configValue(safeCfg.model);
    const currentBaseUrl = configValue(safeCfg.base_url);

    const providerSelect = el('select', {
      class: 'select', id: `${prefix}-provider`, dataset: { field: 'provider' },
      on: { change: clearInvalidOnInput },
    });
    const providerCustomInput = el('input', {
      class: 'input', id: `${prefix}-provider-custom`, type: 'text', value: '',
      dataset: { field: 'provider_custom' },
      attrs: { placeholder: '例如 openai、my-gateway', autocomplete: 'off', spellcheck: 'false' },
      on: { input: clearInvalidOnInput },
    });
    const providerCustomWrap = el('div', { class: 'ai-sub-field' },
      el('label', { class: 'ai-sub-label', for: `${prefix}-provider-custom`, text: '自定义服务商标识' }),
      providerCustomInput,
    );
    const providerHint = el('p', { class: 'field-hint', id: `${prefix}-provider-hint` });

    const modelSelect = el('select', {
      class: 'select', id: `${prefix}-model`, dataset: { field: 'model' },
      on: { change: clearInvalidOnInput },
    });
    const modelCustomInput = el('input', {
      class: 'input', id: `${prefix}-model-custom`, type: 'text', value: '',
      dataset: { field: 'model_custom' },
      attrs: { placeholder: '填写服务商提供的模型或部署名', autocomplete: 'off', spellcheck: 'false' },
      on: { input: clearInvalidOnInput },
    });
    const modelCustomWrap = el('div', { class: 'ai-sub-field' },
      el('label', { class: 'ai-sub-label', for: `${prefix}-model-custom`, text: '自定义模型 ID' }),
      modelCustomInput,
    );

    const baseUrlInput = el('input', {
      class: 'input', id: `${prefix}-base_url`, type: 'url', value: currentBaseUrl,
      dataset: { field: 'base_url' },
      attrs: { placeholder: 'https://…', autocomplete: 'off', spellcheck: 'false' },
      on: { input: clearInvalidOnInput },
    });
    const protocolSelect = el('select', {
      class: 'select', id: `${prefix}-protocol`, dataset: { field: 'protocol' },
      on: { change: clearInvalidOnInput },
    });
    const protocolChoices = ROLE_PROTOCOLS[role] || [['openai', 'OpenAI 兼容（openai）']];
    fillSelect(protocolSelect, protocolChoices, configValue(safeCfg.protocol) || 'openai');

    const providerChoices = [];
    for (const provider of catalogProviders()) {
      if (provider.roles && provider.roles[role]) providerChoices.push([provider.id, provider.label]);
    }
    if (currentProvider && !providerChoices.some((choice) => choice[0] === currentProvider)) {
      providerChoices.push([currentProvider, `${currentProvider}（当前配置）`]);
    }
    providerChoices.push([CUSTOM_PROVIDER_VALUE, '自定义（OpenAI 兼容）']);
    fillSelect(providerSelect, providerChoices, currentProvider || CUSTOM_PROVIDER_VALUE);

    const envHint = el('p', { class: 'field-hint ai-env-hint', id: `${prefix}-key-env-hint` });
    const keyHint = el('p', { class: 'field-hint ai-key-hint', id: `${prefix}-key-hint` });

    function modelChoicesFor(providerId) {
      const entry = catalogRoleEntry(providerId, role);
      if (!entry || !Array.isArray(entry.models) || !entry.models.length) return [];
      return entry.models.map((model) => [model.id, catalogModelLabel(model)]);
    }

    function showCustomModel(visible) {
      if (visible) modelCustomWrap.classList.add('is-visible');
      else modelCustomWrap.classList.remove('is-visible');
    }

    function updateProviderHint(providerId) {
      const provider = catalogProvider(providerId);
      if (!provider) {
        providerHint.textContent = '自定义模式：协议、端点与模型都由你填写，目录不会自动接管。';
        envHint.textContent = '';
        keyHint.textContent = '';
        return;
      }
      const entry = catalogRoleEntry(providerId, role);
      const note = entry && entry.note ? entry.note : '';
      providerHint.textContent = note ? `${provider.label}：${note}` : `${provider.label} 的官方端点与模型列表。`;
      envHint.textContent = provider.api_key_env
        ? `推荐环境变量：${provider.api_key_env}（密钥只写入本机，页面不会回显已保存的值）。`
        : '';
      const surfaces = Array.isArray(provider.key_surfaces) ? provider.key_surfaces : [];
      if (surfaces.length > 1) {
        const lines = surfaces.map((surface) => {
          const prefix = surface.key_prefix ? `前缀 ${surface.key_prefix}` : '';
          const models = Array.isArray(surface.model_ids) && surface.model_ids.length
            ? `可用模型 ${surface.model_ids.join('、')}` : '';
          return `${surface.label}（${prefix}${models ? ' · ' + models : ''}）→ ${surface.console_url}`;
        });
        keyHint.textContent = `该服务商的密钥分属不同计费面，不能混用：${lines.join('；')}。`;
      } else if (surfaces.length === 1) {
        const surface = surfaces[0];
        keyHint.textContent = `密钥类型：${surface.label}${surface.key_prefix ? `（前缀 ${surface.key_prefix}）` : ''}，申请地址 ${surface.console_url}。`;
      } else {
        keyHint.textContent = '';
      }
    }

    function applyProvider(providerId, mode) {
      const provider = catalogProvider(providerId);
      const entry = catalogRoleEntry(providerId, role);
      const choices = modelChoicesFor(providerId);
      choices.push([CUSTOM_MODEL_VALUE, '自定义模型…']);
      if (mode === 'change') {
        if (provider) baseUrlInput.value = provider.base_url;
        if (entry && protocolChoices.some((choice) => choice[0] === entry.protocol)) {
          protocolSelect.value = entry.protocol;
        } else if (protocolChoices.some((choice) => choice[0] === 'openai')) {
          protocolSelect.value = 'openai';
        }
        const lowest = entry && entry.lowest_model ? entry.lowest_model : '';
        fillSelect(modelSelect, choices, lowest);
        modelCustomInput.value = '';
        showCustomModel(String(modelSelect.value || '') === CUSTOM_MODEL_VALUE);
      } else {
        const wanted = currentModel || (entry && entry.lowest_model ? entry.lowest_model : '');
        fillSelect(modelSelect, choices, wanted);
        if (String(modelSelect.value || '') === CUSTOM_MODEL_VALUE) {
          modelCustomInput.value = currentModel;
          showCustomModel(true);
        } else {
          showCustomModel(false);
        }
        if (!currentBaseUrl && provider) baseUrlInput.value = provider.base_url;
        if (entry && protocolChoices.some((choice) => choice[0] === entry.protocol)
          && !protocolChoices.some((choice) => choice[0] === protocolSelect.value)) {
          protocolSelect.value = entry.protocol;
        }
      }
      updateProviderHint(providerId);
    }

    providerSelect.addEventListener('change', () => {
      const value = String(providerSelect.value || '');
      if (value === CUSTOM_PROVIDER_VALUE) {
        providerCustomWrap.classList.add('is-visible');
      } else {
        providerCustomWrap.classList.remove('is-visible');
      }
      applyProvider(value, 'change');
    });
    modelSelect.addEventListener('change', () => {
      showCustomModel(String(modelSelect.value || '') === CUSTOM_MODEL_VALUE);
    });

    applyProvider(String(providerSelect.value || ''), 'init');
    if (String(providerSelect.value || '') === CUSTOM_PROVIDER_VALUE) {
      providerCustomWrap.classList.add('is-visible');
      providerCustomInput.value = currentProvider;
    }

    return {
      providerField: el('div', { class: 'field' },
        el('label', { for: `${prefix}-provider`, text: '服务商 Provider' }),
        providerSelect,
        providerCustomWrap,
        providerHint,
      ),
      modelField: el('div', { class: 'field' },
        el('label', { for: `${prefix}-model`, text: '模型 Model' }),
        modelSelect,
        modelCustomWrap,
        el('p', { class: 'field-hint', text: '按档位排序：最低档成本最低，旗舰档效果最好；标注「未核实」的条目请以服务商文档为准。' }),
      ),
      baseUrlInput,
      protocolSelect,
      envHint,
      keyHint,
    };
  }

  function buildRolePanel(role, cfg) {
    const meta = ROLE_META[role] || { name: role, en: role.toUpperCase(), icon: 'settings', num: '00', desc: '' };
    const safeCfg = cfg && typeof cfg === 'object' ? cfg : {};
    const prefix = `cfg-${role}`;
    const panel = el('section', {
      class: 'ai-role-panel', id: `panel-${role}`, dataset: { role },
      attrs: { role: 'tabpanel', 'aria-labelledby': `tab-${role}` },
    });
    const grid = el('div', { class: 'form-grid' });
    const addField = (options) => grid.appendChild(configField(options));
    const picker = buildModelPicker(role, safeCfg);
    grid.appendChild(picker.providerField);
    grid.appendChild(picker.modelField);
    addField({
      id: `${prefix}-base_url`, label: 'Base URL', spanClass: 'span-2',
      control: picker.baseUrlInput,
      hint: '服务商接口地址，需以 http:// 或 https:// 开头；选择服务商会自动填入官方端点，可按需修改。',
    });
    addField({
      id: `${prefix}-protocol`, label: '协议 Protocol',
      control: picker.protocolSelect,
      hint: role === 'asr' ? 'OpenAI 兼容转写接口，或 MiniMax 原生语音协议。' : '当前角色仅支持 OpenAI 兼容协议。',
    });
    if (role === 'asr') {
      addField({
        id: `${prefix}-chunk_minutes`, label: '分片时长（分钟）',
        control: configInput({ id: `${prefix}-chunk_minutes`, field: 'chunk_minutes', value: safeCfg.chunk_minutes, type: 'number', min: 1, max: 60, step: 1 }),
        hint: '1–60 分钟；较长音频会按此切分后转写。',
      });
      addField({
        id: `${prefix}-concurrency`, label: '转写并发数',
        control: configInput({ id: `${prefix}-concurrency`, field: 'concurrency', value: safeCfg.concurrency, type: 'number', min: 1, max: 16, step: 1 }),
        hint: '1–16；并发越高对服务商限流越敏感。',
      });
      addField({
        id: `${prefix}-language`, label: '识别语言',
        control: configInput({ id: `${prefix}-language`, field: 'language', value: safeCfg.language, placeholder: '例如 zh、en，可留空' }),
        hint: '语言代码由服务商定义，留空表示使用其默认行为。',
      });
      grid.appendChild(configCheckbox({
        id: `${prefix}-diarize_mixed`, field: 'diarize_mixed', checked: safeCfg.diarize_mixed,
        label: '混合单轨整段说话人分离（diarize_mixed）',
        hint: '仅对导入视频等 mixed 单轨生效：整段单请求并发送 spk=true（OpenAI 协议）；双轨录制不受影响。',
        spanClass: 'span-2',
      }));
      addField({
        id: `${prefix}-diarize_max_minutes`, label: '整段分离最大时长（分钟）',
        control: configInput({ id: `${prefix}-diarize_max_minutes`, field: 'diarize_max_minutes', value: safeCfg.diarize_max_minutes, type: 'number', min: 1, max: 480, step: 1 }),
        hint: '1–480 分钟；超出后回退分片转写且不启用说话人分离。',
      });
    } else if (role === 'vision') {
      addField({
        id: `${prefix}-only_for`, label: '视觉理解范围 only_for',
        control: configSelect({ id: `${prefix}-only_for`, field: 'only_for', value: safeCfg.only_for, choices: VISION_SCOPE_OPTIONS }),
        hint: '选择 chart 可减少调用量；none 表示不调用视觉理解。',
      });
    } else if (role === 'llm') {
      addField({
        id: `${prefix}-temperature`, label: '采样温度 temperature',
        control: configInput({ id: `${prefix}-temperature`, field: 'temperature', value: safeCfg.temperature, type: 'number', min: 0, max: 2, step: 0.1 }),
        hint: '0–2；越低输出越稳定，纪要通常使用较低温度。',
      });
    }
    grid.appendChild(buildKeyField(role, safeCfg, { envHintNode: picker.envHint, keyHintNode: picker.keyHint }));
    const timeoutMax = role === 'asr' ? 3600 : 900;
    addField({
      id: `${prefix}-timeout_s`, label: '超时时间（秒）',
      control: configInput({ id: `${prefix}-timeout_s`, field: 'timeout_s', value: safeCfg.timeout_s, type: 'number', min: 5, max: timeoutMax, step: 1 }),
      hint: role === 'asr' ? '5–3600 秒；开启整段分离时超时按 3600 秒生效。' : '5–900 秒。',
    });
    if (role === 'asr') {
      const diarizeToggle = $(`#${prefix}-diarize_mixed`, grid);
      const timeoutInput = $(`#${prefix}-timeout_s`, grid);
      if (diarizeToggle && timeoutInput) {
        diarizeToggle.addEventListener('change', () => {
          if (!diarizeToggle.checked) return;
          const current = Number(timeoutInput.value);
          if (!Number.isFinite(current) || current < 3600) timeoutInput.value = '3600';
        });
      }
    }
    addField({
      id: `${prefix}-max_retries`, label: '最大重试次数',
      control: configInput({ id: `${prefix}-max_retries`, field: 'max_retries', value: safeCfg.max_retries, type: 'number', min: 0, max: 10, step: 1 }),
      hint: '0–10 次；仅对可重试的请求失败生效。',
    });
    panel.appendChild(grid);

    const testButton = el('button', {
      class: 'btn btn-ghost', type: 'button', dataset: { action: 'test-role' },
      on: { click: () => testRoleConnection(role, panel, testButton) },
    }, icon('radio'), '测试连接');
    const saveButton = el('button', {
      class: 'btn btn-primary', type: 'button', dataset: { action: 'save-role' },
      on: { click: () => saveRoleConfig(role, panel, saveButton) },
    }, icon('check'), `保存${meta.name}`);
    panel.appendChild(el('div', { class: 'role-foot' },
      el('div', { class: 'role-actions' },
        el('div', { class: 'role-actions-left' },
          testButton,
          el('span', { class: 'role-test-note', text: '测试使用已保存配置发送一个很小的请求，可能产生少量费用；修改后请先保存。' }),
        ),
        el('div', { class: 'role-actions-right' }, saveButton),
      ),
      buildRoleResult(role),
    ));
    return panel;
  }

  function buildAiModelCard(cfg) {
    const card = el('article', { class: 'ai-model-card card', id: 'ai-model-card' });
    card.appendChild(el('div', { class: 'role-head' },
      el('span', { class: 'role-mark' }, icon('sparkles')),
      el('div', { class: 'role-head-copy' },
        el('div', { class: 'role-title-line' },
          el('h2', { class: 'role-title', text: 'AI 服务与模型' }),
          el('span', { class: 'role-en', text: 'MODELS' }),
        ),
        el('p', { class: 'role-desc', text: '四个角色共用一份配置：先选服务商，再选该服务商提供的模型；切换服务商会自动带上官方端点与该角色的最低档模型。' }),
      ),
      el('span', { class: 'role-num', text: 'AI' }),
    ));
    const tabs = el('div', { class: 'ai-role-tabs', attrs: { role: 'tablist', 'aria-label': 'AI 角色' } });
    const body = el('div', { class: 'ai-role-body' });
    const panels = {};
    const activeRole = ROLE_ORDER.includes(configUi.activeRole) ? configUi.activeRole : 'llm';
    for (const role of ROLE_ORDER) {
      const meta = ROLE_META[role] || { name: role };
      const roleCfg = cfg.ai && typeof cfg.ai === 'object' && cfg.ai[role] && typeof cfg.ai[role] === 'object' ? cfg.ai[role] : {};
      const panel = buildRolePanel(role, roleCfg);
      panels[role] = panel;
      body.appendChild(panel);
      const providerId = configValue(roleCfg.provider);
      const provider = catalogProvider(providerId);
      const subtitle = provider ? provider.label : (providerId || '未配置');
      tabs.appendChild(el('button', {
        class: 'ai-role-tab', type: 'button', id: `tab-${role}`, dataset: { role },
        attrs: { role: 'tab', 'aria-selected': role === activeRole ? 'true' : 'false', 'aria-controls': `panel-${role}` },
        on: { click: () => activateRole(role) },
      },
        el('span', { class: 'ai-role-tab-name', text: meta.name }),
        el('span', { class: 'ai-role-tab-sub', text: subtitle }),
      ));
    }
    function activateRole(role) {
      configUi.activeRole = role;
      for (const key of ROLE_ORDER) {
        const tab = $(`#tab-${key}`, tabs);
        const panel = panels[key];
        if (tab) tab.setAttribute('aria-selected', key === role ? 'true' : 'false');
        if (panel) panel.hidden = key !== role;
      }
    }
    card.appendChild(tabs);
    card.appendChild(body);
    activateRole(activeRole);
    return card;
  }

  function collectRolePayload(role, card) {
    const value = (field) => {
      const input = $(`[data-field="${field}"]`, card);
      return input ? String(input.value || '').trim() : '';
    };
    const provider = resolveProviderValue(card);
    if (!provider) {
      throw configValidation('请选择服务商，或填写自定义服务商标识。', $('[data-field="provider"]', card) || null);
    }
    const model = resolveModelValue(card);
    if (!model) {
      throw configValidation('请选择模型，或填写自定义模型 ID。', $('[data-field="model"]', card) || null);
    }
    const payload = {
      provider,
      protocol: value('protocol') || 'openai',
      base_url: readConfigText(card, 'base_url', 'Base URL', { url: true }),
      model,
    };
    if (role === 'asr') {
      payload.chunk_minutes = readConfigNumber(card, 'chunk_minutes', '分片时长', { min: 1, max: 60, integer: true });
      payload.concurrency = readConfigNumber(card, 'concurrency', '转写并发数', { min: 1, max: 16, integer: true });
      payload.language = value('language');
      const diarizeBox = $('[data-field="diarize_mixed"]', card);
      payload.diarize_mixed = Boolean(diarizeBox && diarizeBox.checked);
      payload.diarize_max_minutes = readConfigNumber(card, 'diarize_max_minutes', '整段分离最大时长', { min: 1, max: 480, integer: true });
    } else if (role === 'vision') {
      const scope = value('only_for');
      payload.only_for = ['chart', 'all', 'none'].includes(scope) ? scope : 'chart';
    } else if (role === 'llm') {
      payload.temperature = readConfigNumber(card, 'temperature', '采样温度', { min: 0, max: 2, integer: false });
    }
    const keyInput = $('[data-field="api_key"]', card);
    const clearInput = $('[data-field="clear_api_key"]', card);
    if (clearInput && clearInput.checked) payload.clear_api_key = true;
    else if (keyInput && keyInput.value.trim()) payload.api_key = keyInput.value.trim();
    payload.timeout_s = readConfigNumber(card, 'timeout_s', '超时时间', { min: 5, max: role === 'asr' ? 3600 : 900, integer: true });
    payload.max_retries = readConfigNumber(card, 'max_retries', '最大重试次数', { min: 0, max: 10, integer: true });
    return payload;
  }

  function setSaveButtonBusy(button, busy, role) {
    if (!button) return;
    button.disabled = busy;
    clear(button);
    if (busy) {
      button.appendChild(el('span', { class: 'spinner' }));
      button.appendChild(document.createTextNode('正在保存…'));
    } else {
      button.appendChild(icon('check'));
      button.appendChild(document.createTextNode(`保存${ROLE_META[role].name}`));
    }
  }

  async function saveRoleConfig(role, card, button) {
    if (configUi.saving[role]) return;
    let payload;
    try {
      payload = collectRolePayload(role, card);
    } catch (error) {
      const info = configErrorInfo(error, '无法保存');
      setRoleResult(role, info);
      toast(info.message, 'error');
      return;
    }
    configUi.saving[role] = true;
    setSaveButtonBusy(button, true, role);
    setRoleResult(role, { tone: 'pending', message: '正在保存配置…' });
    try {
      const updated = await apiPut('/api/config', { ai: { [role]: payload } });
      if (updated && typeof updated === 'object') {
        state.config = updated;
        state.configLoaded = true;
        state.configError = null;
      }
      configUi.saving[role] = false;
      configUi.results[role] = { tone: 'success', strong: '已保存', message: `${ROLE_META[role].name}配置已写入本机，后续 AI 处理会使用新配置。` };
      toast(`已保存${ROLE_META[role].name}配置。`, 'success');
      if (state.route.name === 'config') renderConfig();
    } catch (error) {
      configUi.saving[role] = false;
      setSaveButtonBusy(button, false, role);
      const info = configErrorInfo(error, '保存失败');
      setRoleResult(role, info);
      toast(info.message, 'error');
    } finally {
      configUi.saving[role] = false;
    }
  }

  function setTestButtonBusy(button, busy) {
    if (!button) return;
    button.disabled = busy;
    clear(button);
    if (busy) {
      button.appendChild(el('span', { class: 'spinner' }));
      button.appendChild(document.createTextNode('测试中…'));
    } else {
      button.appendChild(icon('radio'));
      button.appendChild(document.createTextNode('测试连接'));
    }
  }

  async function testRoleConnection(role, card, button) {
    if (configUi.testing[role]) return;
    configUi.testing[role] = true;
    setTestButtonBusy(button, true);
    setRoleResult(role, { tone: 'pending', message: '正在测试连接：使用已保存的配置发送一个很小的请求…' });
    try {
      const result = await apiPost('/api/config/test', { role });
      const ok = Boolean(result && result.ok);
      const latency = result && typeof result.latency_ms === 'number' && Number.isFinite(result.latency_ms)
        ? ` · 延迟 ${Math.round(result.latency_ms)} ms` : '';
      const message = `${result && result.message ? String(result.message) : (ok ? '服务商已响应。' : '未能连接服务商。')}${latency}`;
      const hint = result && result.hint ? String(result.hint) : '';
      setRoleResult(role, { tone: ok ? 'success' : 'error', strong: ok ? '连接成功' : '连接失败', message, hint });
      if (ok) toast(`${ROLE_META[role].name}连接测试通过。`, 'success');
      else toast(`${ROLE_META[role].name}连接测试未通过：${message}`, 'error');
    } catch (error) {
      const message = error && error.message ? error.message : '请求失败，请稍后重试。';
      setRoleResult(role, { tone: 'error', strong: '连接测试失败', message });
      toast(message, 'error');
    } finally {
      configUi.testing[role] = false;
      setTestButtonBusy(button, false);
    }
  }

  function buildConfigHead() {
    return el('div', { class: 'page-head' },
      el('div', { class: 'page-head-copy' },
        el('span', { class: 'kicker', text: 'AI & SETTINGS / 模型与服务' }),
        el('h1', { class: 'page-title' }, '设置', el('span', { class: 'title-dot', text: '.' })),
        el('p', { class: 'page-lede', text: '配置 AI 服务商与模型、采集设备与本机服务。录制本身只在本机进行；密钥仅保存在本机配置中，不会回显在页面上。' }),
      ),
      el('div', { class: 'head-actions' },
        el('span', { class: 'chip chip-green' }, icon('shield'), '仅保存于本机'),
      ),
    );
  }

  function buildConfigBanner() {
    return el('div', { class: 'callout callout-warn config-banner', attrs: { role: 'note' } },
      el('span', { class: 'config-banner-icon' }, icon('shield')),
      el('div', { class: 'config-banner-body' },
        el('div', { class: 'config-banner-title', text: '隐私提醒：会后处理会把相关音频与截图发送到你配置的服务商' }),
        el('div', { class: 'config-banner-text', text: '只有你发起「AI 处理」或点击「测试连接」时，才会调用对应服务商。请先告知参会者并取得同意，并了解各服务商的数据处理与留存规则。' }),
      ),
    );
  }

  function buildConfigErrorBanner() {
    const retry = el('button', {
      class: 'btn btn-ghost btn-sm', type: 'button',
      on: { click: () => { loadConfig(); toast('正在重新读取配置…', 'info', { duration: 1600 }); } },
    }, icon('refresh'), '重试');
    return el('div', { class: 'callout callout-danger', attrs: { role: 'alert' } },
      icon('alert'),
      el('div', { class: 'callout-body' },
        el('strong', { text: state.config ? '配置刷新失败，当前显示上次读取的内容' : '配置读取失败' }),
        el('p', { text: state.configError || '无法读取本机配置，请稍后重试。' }),
        el('div', { class: 'empty-actions' }, retry),
      ),
    );
  }

  function buildConfigPathRow(cfg) {
    const meta = cfg && cfg._meta && typeof cfg._meta === 'object' ? cfg._meta : {};
    const path = meta.config_path ? String(meta.config_path) : '';
    const exists = Boolean(meta.config_exists);
    const copyButton = el('button', {
      class: 'btn btn-ghost btn-sm', type: 'button', dataset: { action: 'copy-config-path' },
      on: { click: () => {
        if (!path) { toast('当前配置没有返回文件路径。', 'warn'); return; }
        copyText(path, '配置路径已复制');
      } },
    }, icon('copy'), '复制路径');
    return el('div', { class: 'config-path-row' },
      el('span', { class: 'label', text: 'CONFIG FILE' }),
      el('code', { text: path || '未返回配置文件路径' }),
      el('span', { class: `chip ${exists ? 'chip-green' : 'chip-amber'}` }, icon(exists ? 'check' : 'info'), exists ? '配置文件已存在' : '首次保存时创建'),
      el('span', { class: 'spacer' }),
      copyButton,
    );
  }

  const DEVICE_TRACKS = {
    sys: {
      field: 'speaker',
      label: '系统声设备 speaker',
      emptyLabel: '留空使用系统默认输出设备',
      listKey: 'speakers',
      defaultKey: 'default_speaker',
      hint: '选择用于采集系统声音的输出设备（loopback）。留空则跟随 Windows 默认播放设备。',
    },
    mic: {
      field: 'microphone',
      label: '麦克风设备 microphone',
      emptyLabel: '留空使用系统默认输入设备',
      listKey: 'microphones',
      defaultKey: 'default_microphone',
      hint: '选择用于采集人声的输入设备。留空则跟随 Windows 默认录音设备。',
    },
  };

  function deviceEntries(track) {
    const meta = DEVICE_TRACKS[track];
    const data = configUi.devices.data && typeof configUi.devices.data === 'object' ? configUi.devices.data : {};
    const raw = Array.isArray(data[meta.listKey]) ? data[meta.listKey] : [];
    const seen = new Set();
    const items = [];
    for (const entry of raw) {
      const name = entry && entry.name ? String(entry.name) : '';
      if (!name || seen.has(name)) continue;
      seen.add(name);
      items.push({ name, channels: Number((entry && entry.channels) || 0) });
    }
    return items;
  }

  function fillDeviceSelect(track, select, currentValue) {
    const meta = DEVICE_TRACKS[track];
    const current = currentValue === undefined ? String(select.value || '') : String(currentValue || '');
    const data = configUi.devices.data && typeof configUi.devices.data === 'object' ? configUi.devices.data : {};
    const defaultName = data[meta.defaultKey] ? String(data[meta.defaultKey]) : '';
    clear(select);
    select.appendChild(el('option', { value: '', text: meta.emptyLabel }));
    const names = new Set();
    for (const item of deviceEntries(track)) {
      let label = item.name;
      if (item.channels) label += `（${item.channels} 声道）`;
      if (item.name === defaultName) label += ' · 系统默认';
      select.appendChild(el('option', { value: item.name, text: label }));
      names.add(item.name);
    }
    if (current && !names.has(current)) {
      select.appendChild(el('option', { value: current, text: `${current}（当前配置，设备列表中未找到）` }));
    }
    select.value = current;
  }

  function levelPercent(peakDb) {
    const value = Number(peakDb);
    if (!Number.isFinite(value)) return 0;
    const ratio = (value + 60) / 60; // -60 dBFS → 0%，0 dBFS → 100%
    return Math.max(0, Math.min(100, Math.round(ratio * 100)));
  }

  function renderDeviceTest(track, result) {
    const ui = configUi.deviceUi[track];
    if (!ui || !ui.result) return;
    const node = ui.result;
    const meter = ui.meter;
    clear(node);
    if (!result) {
      node.classList.remove('is-visible');
      node.removeAttribute('data-tone');
      if (meter) { meter.hidden = true; clear(meter); }
      return;
    }
    const tone = result.tone || 'pending';
    node.classList.add('is-visible');
    node.dataset.tone = tone;
    if (tone === 'pending') {
      node.appendChild(el('span', { class: 'spinner' }));
      node.appendChild(el('span', { text: result.message || '请稍候…' }));
      if (meter) { meter.hidden = true; clear(meter); }
      return;
    }
    node.appendChild(icon(tone === 'success' ? 'check' : 'alert'));
    const body = el('span', {});
    if (result.strong) body.appendChild(el('span', { class: 'result-strong', text: result.strong }));
    if (result.strong && result.message) body.appendChild(document.createTextNode(' '));
    if (result.message) body.appendChild(document.createTextNode(String(result.message)));
    node.appendChild(body);
    if (meter) {
      meter.hidden = false;
      clear(meter);
      meter.dataset.level = tone;
      meter.appendChild(el('div', { class: 'device-meter-fill', style: { width: `${levelPercent(result.peak_db)}%` } }));
    }
  }

  function renderDeviceStatus() {
    const ui = configUi.deviceUi;
    const node = ui && ui.status;
    if (!node) return;
    clear(node);
    if (configUi.devices.loading) {
      node.appendChild(el('span', { class: 'spinner' }));
      node.appendChild(document.createTextNode('正在读取本机音频设备…'));
      return;
    }
    if (configUi.devices.error) {
      node.appendChild(icon('alert'));
      node.appendChild(document.createTextNode(` 读取音频设备失败：${configUi.devices.error}`));
      return;
    }
    node.appendChild(icon('info'));
    node.appendChild(document.createTextNode(
      ` 本机检测到 ${deviceEntries('sys').length} 个输出设备、${deviceEntries('mic').length} 个输入设备；`
      + '「测试」会实际打开设备并测量 0.9 秒电平。',
    ));
  }

  function renderDeviceRefreshState() {
    const button = configUi.deviceUi && configUi.deviceUi.refresh;
    if (!button) return;
    clear(button);
    if (configUi.devices.loading) {
      button.disabled = true;
      button.appendChild(el('span', { class: 'spinner' }));
      button.appendChild(document.createTextNode('读取中'));
      return;
    }
    button.disabled = false;
    button.appendChild(icon('refresh'));
    button.appendChild(document.createTextNode('刷新设备'));
  }

  function refreshDeviceSelects() {
    for (const track of Object.keys(DEVICE_TRACKS)) {
      const ui = configUi.deviceUi[track];
      if (!ui || !ui.select) continue;
      fillDeviceSelect(track, ui.select);
    }
    renderDeviceStatus();
    renderDeviceRefreshState();
  }

  async function loadAudioDevices(force = false) {
    if (configUi.devices.loading) return;
    if (configUi.devices.loaded && !force) return;
    configUi.devices.loading = true;
    configUi.devices.error = '';
    renderDeviceStatus();
    renderDeviceRefreshState();
    try {
      const data = await apiGet('/api/audio/devices');
      configUi.devices.data = data && typeof data === 'object' ? data : {};
      configUi.devices.loaded = true;
      configUi.devices.error = data && data.error ? String(data.error) : '';
    } catch (error) {
      configUi.devices.loaded = false;
      configUi.devices.error = error && error.message ? error.message : '音频设备列表读取失败。';
    } finally {
      configUi.devices.loading = false;
      refreshDeviceSelects();
    }
  }

  async function runDeviceTest(track) {
    const ui = configUi.deviceUi[track];
    if (!ui || !ui.select) return;
    if (configUi.deviceTesting[track]) return;
    const device = String(ui.select.value || '');
    configUi.deviceTesting[track] = true;
    if (ui.button) {
      ui.button.disabled = true;
      clear(ui.button);
      ui.button.appendChild(el('span', { class: 'spinner' }));
      ui.button.appendChild(document.createTextNode('测试中'));
    }
    renderDeviceTest(track, { tone: 'pending', message: '正在打开设备并测量 0.9 秒电平…' });
    try {
      const result = await apiPost('/api/audio/test', { track, device });
      const tone = result && result.ok ? 'success' : 'error';
      const payload = {
        ...(result && typeof result === 'object' ? result : {}),
        tone,
        strong: result && result.ok
          ? (result.has_signal ? '测试通过' : '设备可用')
          : '测试未通过',
      };
      configUi.deviceResults[track] = payload;
      renderDeviceTest(track, payload);
    } catch (error) {
      const message = error && error.message ? error.message : '设备测试失败。';
      const payload = { tone: 'error', strong: '测试失败', message };
      configUi.deviceResults[track] = payload;
      renderDeviceTest(track, payload);
    } finally {
      configUi.deviceTesting[track] = false;
      if (ui.button) {
        ui.button.disabled = false;
        clear(ui.button);
        ui.button.appendChild(icon('play'));
        ui.button.appendChild(document.createTextNode('测试'));
      }
    }
  }

  function buildDeviceField(track, options) {
    const meta = DEVICE_TRACKS[track];
    const { id, value } = options;
    const select = el('select', {
      class: 'select', id, dataset: { field: meta.field },
      attrs: { 'aria-describedby': `${id}-hint` },
      on: { change: () => clearInvalidOnInput({ target: select }) },
    });
    const button = el('button', {
      class: 'btn btn-ghost btn-sm', type: 'button',
      dataset: { action: 'test-audio-device', track },
      on: { click: () => runDeviceTest(track) },
    }, icon('play'), '测试');
    const meter = el('div', { class: 'device-meter', attrs: { 'aria-hidden': 'true' } });
    meter.hidden = true;
    const result = el('div', {
      class: 'role-result device-test-result', attrs: { role: 'status', 'aria-live': 'polite' },
    });
    configUi.deviceUi[track] = { select, button, meter, result };
    fillDeviceSelect(track, select, value);
    const stored = configUi.deviceResults[track];
    if (stored) renderDeviceTest(track, stored);
    return el('div', { class: 'field span-2 device-field' },
      el('label', { for: id, text: meta.label }),
      el('div', { class: 'device-row' }, select, button),
      el('p', { class: 'field-hint', id: `${id}-hint`, text: meta.hint }),
      meter,
      result,
    );
  }

  function buildCaptureCard(cfg) {
    const capture = cfg.capture && typeof cfg.capture === 'object' ? cfg.capture : {};
    const hotkeys = { ...DEFAULT_HOTKEYS, ...(cfg.hotkeys && typeof cfg.hotkeys === 'object' ? cfg.hotkeys : {}) };
    const processing = cfg.processing && typeof cfg.processing === 'object' ? cfg.processing : {};
    const update = cfg.update && typeof cfg.update === 'object' ? cfg.update : {};
    const details = el('details', { class: 'capture-card card capture-details', id: 'capture-details', open: Boolean(state.configCaptureOpen) });
    details.addEventListener('toggle', () => { state.configCaptureOpen = details.open; });
    details.appendChild(el('summary', { class: 'capture-summary' },
      el('span', { class: 'capture-summary-icon' }, icon('sliders')),
      el('span', { class: 'capture-summary-copy' },
        el('span', { class: 'capture-summary-title', text: '采集、快捷键与高级设置' }),
        el('span', { class: 'capture-summary-sub', text: '调整画面留帧阈值、音频设备、全局热键与停止录制后的自动处理行为。修改后需要点击保存。' }),
      ),
      el('span', { class: 'capture-summary-chevron' }, icon('chevron-down')),
    ));
    const body = el('div', { class: 'capture-body' });
    const p = 'cfg-cap';

    const visualGrid = el('div', { class: 'settings-grid' });
    visualGrid.append(
      configField({
        id: `${p}-probe_interval_ms`, label: '画面探测间隔（ms）',
        control: configInput({ id: `${p}-probe_interval_ms`, field: 'probe_interval_ms', value: capture.probe_interval_ms, type: 'number', min: 100, max: 60000, step: 1 }),
        hint: '100–60000 毫秒。',
      }),
      configField({
        id: `${p}-probe_width`, label: '探测采样宽度（px）',
        control: configInput({ id: `${p}-probe_width`, field: 'probe_width', value: capture.probe_width, type: 'number', min: 160, max: 1920, step: 1 }),
        hint: '160–1920 像素。',
      }),
      configField({
        id: `${p}-scene_threshold`, label: '场景变化阈值',
        control: configInput({ id: `${p}-scene_threshold`, field: 'scene_threshold', value: capture.scene_threshold, type: 'number', min: 0, max: 1, step: 0.01 }),
        hint: '0–1；越小越敏感。',
      }),
      configField({
        id: `${p}-phash_threshold`, label: '感知哈希阈值',
        control: configInput({ id: `${p}-phash_threshold`, field: 'phash_threshold', value: capture.phash_threshold, type: 'number', min: 0, max: 64, step: 1 }),
        hint: '0–64 的整数。',
      }),
      configField({
        id: `${p}-max_gap_s`, label: '最长留帧间隔（s）',
        control: configInput({ id: `${p}-max_gap_s`, field: 'max_gap_s', value: capture.max_gap_s, type: 'number', min: 1, max: 86400, step: 1 }),
        hint: '1–86400 秒。',
      }),
      configField({
        id: `${p}-settle_ms`, label: '画面稳定等待（ms）',
        control: configInput({ id: `${p}-settle_ms`, field: 'settle_ms', value: capture.settle_ms, type: 'number', min: 0, max: 30000, step: 1 }),
        hint: '0–30000 毫秒。',
      }),
      configField({
        id: `${p}-frame_format`, label: '截图格式',
        control: configSelect({ id: `${p}-frame_format`, field: 'frame_format', value: capture.frame_format, choices: [['jpeg', 'JPEG'], ['png', 'PNG']] }),
        hint: 'jpeg 体积更小；png 为无损格式。',
      }),
      configField({
        id: `${p}-jpeg_quality`, label: 'JPEG 质量',
        control: configInput({ id: `${p}-jpeg_quality`, field: 'jpeg_quality', value: capture.jpeg_quality, type: 'number', min: 1, max: 100, step: 1 }),
        hint: '1–100；仅在 JPEG 格式下生效。',
      }),
    );
    body.appendChild(el('section', { class: 'settings-section' },
      el('div', { class: 'settings-section-title', text: '画面采集' }),
      visualGrid,
    ));

    const audioGrid = el('div', { class: 'settings-grid' });
    audioGrid.append(
      configField({
        id: `${p}-audio_rate`, label: '音频采样率（Hz）',
        control: configInput({ id: `${p}-audio_rate`, field: 'audio_rate', value: capture.audio_rate, type: 'number', min: 8000, max: 192000, step: 1 }),
        hint: '8000–192000 Hz。',
      }),
      configCheckbox({
        id: `${p}-keep_wav`, field: 'keep_wav', checked: capture.keep_wav, label: '保留 WAV 原始音频（keep_wav）',
        hint: '开启后会同时保留 WAV 文件，占用更多磁盘空间。', spanClass: 'span-2',
      }),
      buildDeviceField('sys', { id: `${p}-speaker`, value: capture.speaker }),
      buildDeviceField('mic', { id: `${p}-microphone`, value: capture.microphone }),
    );
    const deviceRefresh = el('button', {
      class: 'btn btn-ghost btn-sm', type: 'button', id: 'refresh-audio-devices',
      on: { click: () => loadAudioDevices(true) },
    }, icon('refresh'), '刷新设备');
    const deviceStatus = el('p', { class: 'settings-section-hint', id: 'audio-device-status' });
    configUi.deviceUi.refresh = deviceRefresh;
    configUi.deviceUi.status = deviceStatus;
    body.appendChild(el('section', { class: 'settings-section' },
      el('div', { class: 'settings-section-head' },
        el('div', { class: 'settings-section-title', text: '音频与设备' }),
        deviceRefresh,
      ),
      deviceStatus,
      audioGrid,
    ));

    const hotkeyGrid = el('div', { class: 'hotkey-grid' });
    for (const [action, label, fallback] of HOTKEY_FIELDS) {
      hotkeyGrid.appendChild(configField({
        id: `${p}-hotkey-${action}`, label,
        control: configInput({ id: `${p}-hotkey-${action}`, field: `hotkey_${action}`, value: hotkeys[action] || fallback, placeholder: fallback, spellcheck: false }),
      }));
    }
    body.appendChild(el('section', { class: 'settings-section' },
      el('div', { class: 'settings-section-title', text: '全局快捷键' }),
      el('p', { class: 'settings-section-hint', text: '格式如 ctrl+alt+r。快捷键由本机服务全局监听，保存后会立即重新注册；如果被其他程序占用，主控台会提示错误。' }),
      hotkeyGrid,
    ));

    body.appendChild(el('section', { class: 'settings-section' },
      el('div', { class: 'settings-section-title', text: '会后处理' }),
      configCheckbox({
        id: `${p}-auto_start`, field: 'auto_start', checked: processing.auto_start,
        label: '停止录制后自动开始 AI 处理（processing.auto_start）',
        hint: '开启后，每次停止录制都会自动把会话送入处理队列；只有已配置的服务商才会被调用，可能产生相应费用。',
      }),
    ));

    body.appendChild(el('section', { class: 'settings-section' },
      el('div', { class: 'settings-section-title', text: '更新提示' }),
      configCheckbox({
        id: `${p}-update_auto_check`, field: 'update_auto_check', checked: update.auto_check,
        label: '启动时在后台检查新版本（update.auto_check）',
        hint: '只访问 GitHub Releases 接口获取版本号，不上传任何会议数据；发现新版本只在历史页提示，不自动下载或安装。',
      }),
    ));

    const saveButton = el('button', {
      class: 'btn btn-primary', type: 'button', id: 'save-capture-btn',
      on: { click: () => saveCaptureConfig(details, saveButton) },
    }, icon('check'), '保存采集与快捷键设置');
    const resultBox = el('div', {
      class: `role-result${configUi.captureResult ? ' is-visible' : ''}`, id: 'capture-result',
      dataset: { tone: configUi.captureResult ? configUi.captureResult.tone : 'pending' },
      attrs: { role: 'status', 'aria-live': 'polite' },
    });
    if (configUi.captureResult) fillResultInto(resultBox, configUi.captureResult);
    body.appendChild(el('div', { class: 'capture-actions' }, saveButton, resultBox));
    details.appendChild(body);
    renderDeviceStatus();
    renderDeviceRefreshState();
    return details;
  }

  function collectCapturePayload(details) {
    const value = (field) => {
      const input = $(`[data-field="${field}"]`, details);
      return input ? String(input.value || '').trim() : '';
    };
    const capture = {
      probe_interval_ms: readConfigNumber(details, 'probe_interval_ms', '画面探测间隔', { min: 100, max: 60000, integer: true }),
      probe_width: readConfigNumber(details, 'probe_width', '探测采样宽度', { min: 160, max: 1920, integer: true }),
      scene_threshold: readConfigNumber(details, 'scene_threshold', '场景变化阈值', { min: 0, max: 1, integer: false }),
      phash_threshold: readConfigNumber(details, 'phash_threshold', '感知哈希阈值', { min: 0, max: 64, integer: true }),
      max_gap_s: readConfigNumber(details, 'max_gap_s', '最长留帧间隔', { min: 1, max: 86400, integer: true }),
      settle_ms: readConfigNumber(details, 'settle_ms', '画面稳定等待', { min: 0, max: 30000, integer: true }),
      frame_format: ['jpeg', 'png'].includes(value('frame_format')) ? value('frame_format') : 'jpeg',
      jpeg_quality: readConfigNumber(details, 'jpeg_quality', 'JPEG 质量', { min: 1, max: 100, integer: true }),
      audio_rate: readConfigNumber(details, 'audio_rate', '音频采样率', { min: 8000, max: 192000, integer: true }),
      keep_wav: Boolean($('[data-field="keep_wav"]', details) && $('[data-field="keep_wav"]', details).checked),
      speaker: value('speaker'),
      microphone: value('microphone'),
    };
    const hotkeys = {};
    for (const [action, label] of HOTKEY_FIELDS) {
      const input = $(`[data-field="hotkey_${action}"]`, details);
      const raw = String(input ? input.value || '' : '').trim();
      if (!raw) throw configValidation(`快捷键「${label}」不能为空。`, input);
      hotkeys[action] = raw;
    }
    const autoStart = Boolean($('[data-field="auto_start"]', details) && $('[data-field="auto_start"]', details).checked);
    const updateAutoCheck = Boolean($('[data-field="update_auto_check"]', details) && $('[data-field="update_auto_check"]', details).checked);
    return { capture, hotkeys, processing: { auto_start: autoStart }, update: { auto_check: updateAutoCheck } };
  }

  async function saveCaptureConfig(details, button) {
    if (configUi.saving.capture) return;
    let payload;
    try {
      payload = collectCapturePayload(details);
    } catch (error) {
      const info = configErrorInfo(error, '无法保存');
      setCaptureResult(info);
      toast(info.message, 'error');
      return;
    }
    configUi.saving.capture = true;
    button.disabled = true;
    clear(button);
    button.appendChild(el('span', { class: 'spinner' }));
    button.appendChild(document.createTextNode('正在保存…'));
    setCaptureResult({ tone: 'pending', message: '正在保存采集与快捷键设置…' });
    try {
      const updated = await apiPut('/api/config', payload);
      if (updated && typeof updated === 'object') {
        state.config = updated;
        state.configLoaded = true;
        state.configError = null;
      }
      configUi.saving.capture = false;
      configUi.captureResult = { tone: 'success', strong: '已保存', message: '采集、快捷键与处理后配置已写入本机。' };
      toast('已保存采集与快捷键设置。', 'success');
      if (state.route.name === 'config') {
        state.configCaptureOpen = true;
        renderConfig();
      }
    } catch (error) {
      configUi.saving.capture = false;
      if (button.isConnected) {
        button.disabled = false;
        clear(button);
        button.appendChild(icon('check'));
        button.appendChild(document.createTextNode('保存采集与快捷键设置'));
      }
      const info = configErrorInfo(error, '保存失败');
      setCaptureResult(info);
      toast(info.message, 'error');
    } finally {
      configUi.saving.capture = false;
    }
  }

  function buildServerCard(cfg) {
    const server = cfg.server && typeof cfg.server === 'object' ? cfg.server : {};
    return el('section', { class: 'server-card card', attrs: { 'aria-label': '本机服务信息' } },
      el('div', {},
        el('div', { class: 'server-title' }, icon('server'), '本机服务'),
        el('p', { class: 'server-text', text: 'mrec 只监听本机回环地址，录制数据写入 data_dir。监听地址、端口与数据目录属于启动级配置，不能在页面中热更新；如需修改，请编辑本机配置文件后重启服务。' }),
      ),
      el('div', {},
        el('div', { class: 'server-fields' },
          el('div', {}, el('div', { class: 'server-field-label', text: 'HOST' }), el('div', { class: 'server-field-value', text: configValue(server.host, '—') })),
          el('div', {}, el('div', { class: 'server-field-label', text: 'PORT' }), el('div', { class: 'server-field-value', text: configValue(server.port, '—') })),
          el('div', {}, el('div', { class: 'server-field-label', text: 'DATA DIR' }), el('div', { class: 'server-field-value', text: configValue(server.data_dir, '—') })),
        ),
        el('p', { class: 'server-ro-note' }, icon('info'), '以上为当前生效的只读信息。如果通过命令行参数覆盖了监听地址或端口，请以实际启动参数为准。'),
      ),
    );
  }

  function buildProxyCard(cfg) {
    const currentProxy = cfg.proxy ?? '';
    const input = el('input', {
      class: 'input', id: 'cfg-proxy', type: 'text', value: currentProxy,
      dataset: { field: 'proxy' },
      attrs: {
        placeholder: 'http://127.0.0.1:19999',
        autocomplete: 'off', spellcheck: 'false',
        'aria-describedby': 'cfg-proxy-hint',
      },
      on: { input: clearInvalidOnInput },
    });
    const saveButton = el('button', {
      class: 'btn btn-primary', type: 'button', id: 'save-proxy-btn',
      on: { click: () => saveProxyConfig(input, saveButton) },
    }, icon('check'), '保存代理设置');
    const stored = configUi.proxyResult || null;
    const resultBox = el('div', {
      class: `role-result${stored ? ' is-visible' : ''}`, id: 'proxy-result',
      dataset: { tone: stored ? (stored.tone || 'pending') : 'pending' },
      attrs: { role: 'status', 'aria-live': 'polite' },
    });
    if (stored) fillResultInto(resultBox, stored);
    return el('section', { class: 'server-card card proxy-card', attrs: { 'aria-label': '系统代理设置' } },
      el('div', {},
        el('div', { class: 'server-title' }, icon('info'), '系统代理'),
        el('p', { class: 'server-text', text: '留空则直连、不使用系统代理；填写后 AI 请求与检查更新均通过该代理。' }),
      ),
      el('div', { class: 'proxy-form' },
        el('div', { class: 'field' },
          el('label', { for: 'cfg-proxy', text: '代理地址（proxy）' }),
          input,
          el('p', {
            class: 'field-hint', id: 'cfg-proxy-hint',
            text: '仅支持 http:// 或 https:// 地址（需包含 host），例如 http://127.0.0.1:19999；留空表示直连，不读取系统或环境代理。',
          }),
        ),
        el('div', { class: 'capture-actions' }, saveButton, resultBox),
      ),
    );
  }

  function setProxySaveBusy(button, busy) {
    if (!button) return;
    button.disabled = busy;
    clear(button);
    if (busy) {
      button.appendChild(el('span', { class: 'spinner' }));
      button.appendChild(document.createTextNode('正在保存…'));
    } else {
      button.appendChild(icon('check'));
      button.appendChild(document.createTextNode('保存代理设置'));
    }
  }

  async function saveProxyConfig(input, button) {
    if (configUi.saving.proxy) return;
    const proxy = String(input && input.value ? input.value : '').trim();
    configUi.saving.proxy = true;
    setProxySaveBusy(button, true);
    setProxyResult({ tone: 'pending', message: '正在保存代理设置…' });
    try {
      const updated = await apiPut('/api/config', { proxy });
      if (updated && typeof updated === 'object') {
        state.config = updated;
        state.configLoaded = true;
        state.configError = null;
      }
      configUi.saving.proxy = false;
      configUi.proxyResult = {
        tone: 'success', strong: '已保存',
        message: proxy ? 'AI 请求、连接测试与检查更新将通过该代理。' : '已切换为直连，不使用系统代理。',
      };
      toast('已保存系统代理设置。', 'success');
      if (state.route.name === 'config') renderConfig();
    } catch (error) {
      configUi.saving.proxy = false;
      if (button && button.isConnected) setProxySaveBusy(button, false);
      if (input && input.isConnected) {
        input.classList.add('is-invalid');
        input.setAttribute('aria-invalid', 'true');
      }
      const info = configErrorInfo(error, '保存失败');
      setProxyResult(info);
      toast(info.message, 'error');
    } finally {
      configUi.saving.proxy = false;
    }
  }

  function renderConfig() {
    if (state.route.name !== 'config') return;
    const root = $('#view-root');
    if (!root) return;
    clear(root);
    const page = el('div', { class: 'config-page', id: 'config-view' });
    page.appendChild(buildConfigHead());
    if (state.configError) page.appendChild(buildConfigErrorBanner());
    if (!state.config) {
      if (state.configLoading || !state.configError) {
        page.appendChild(el('div', { class: 'card config-loading', attrs: { role: 'status', 'aria-live': 'polite' } },
          el('span', { class: 'spinner spinner-dark' }),
          el('span', { text: '正在读取本机配置…' }),
        ));
      } else {
        page.appendChild(el('div', { class: 'empty-state card' },
          el('span', { class: 'empty-art' }, icon('settings')),
          el('div', { class: 'empty-title', text: '暂时无法读取配置' }),
          el('div', { class: 'empty-text', text: state.configError || '请确认本机 mrec 服务正在运行。' }),
          el('div', { class: 'empty-actions' }, el('button', {
            class: 'btn btn-primary', type: 'button',
            on: { click: () => loadConfig() },
          }, icon('refresh'), '重新读取')),
        ));
      }
      root.appendChild(page);
      return;
    }
    const cfg = state.config;
    page.appendChild(buildConfigBanner());
    page.appendChild(buildConfigPathRow(cfg));
    if (MODEL_CATALOG.error) {
      page.appendChild(el('div', { class: 'callout callout-warn', attrs: { role: 'note' } },
        el('span', { class: 'config-banner-icon' }, icon('alert')),
        el('div', { class: 'config-banner-body' },
          el('div', { class: 'config-banner-title', text: '模型目录读取失败' }),
          el('div', { class: 'config-banner-text', text: `${MODEL_CATALOG.error} 下拉框暂无可选服务商，请改用「自定义（OpenAI 兼容）」手填端点与模型，或更新本机 mrec 服务。` }),
        ),
      ));
    }
    page.appendChild(buildAiModelCard(cfg));
    page.appendChild(buildCaptureCard(cfg));
    page.appendChild(buildServerCard(cfg));
    page.appendChild(buildProxyCard(cfg));
    root.appendChild(page);
    loadAudioDevices();
  }

  async function loadConfig() {
    const token = ++configUi.loadToken;
    state.configLoading = true;
    state.configError = null;
    if (state.route.name === 'config' && !state.config) renderConfig();
    try {
      const cfg = await apiGet('/api/config');
      if (token !== configUi.loadToken) return;
      state.config = cfg && typeof cfg === 'object' ? cfg : {};
      state.configLoaded = true;
      state.configError = null;
    } catch (error) {
      if (token !== configUi.loadToken) return;
      state.configError = error && error.message ? error.message : '配置读取失败，请稍后重试。';
    } finally {
      if (token === configUi.loadToken) {
        state.configLoading = false;
        if (state.route.name === 'config') renderConfig();
      }
    }
  }

  async function loadModelCatalog() {
    const first = !MODEL_CATALOG.loaded;
    try {
      const data = await apiGet('/api/model-catalog');
      MODEL_CATALOG.data = data && typeof data === 'object' ? data : null;
      MODEL_CATALOG.error = '';
    } catch (error) {
      MODEL_CATALOG.data = null;
      MODEL_CATALOG.error = error && error.message ? error.message : '模型目录读取失败，请检查 mrec 服务是否已更新。';
    }
    MODEL_CATALOG.loaded = true;
    if (first && state.route.name === 'config') renderConfig();
  }

  function openConfig() {
    if (state.route.name !== 'config') return;
    renderConfig();
    loadConfig();
    if (!MODEL_CATALOG.loaded) loadModelCatalog();
  }

  // ------------------------------------------------------------------------
  // Global keyboard support & boot
  // ------------------------------------------------------------------------
  function handleGlobalKeydown(event) {
    if (event.key === 'Escape') {
      if (state.lightbox.open) { event.preventDefault(); closeLightbox(true); return; }
      if (state.modal.open) { event.preventDefault(); closeModal(true); return; }
      const shell = $('#app-shell');
      if (shell && shell.classList.contains('nav-open')) { toggleMobileNav(false); return; }
    }
    if (event.key === 'Tab') {
      if (state.modal.open) { trapFocus($('#modal-card'), event); return; }
      if (state.lightbox.open) { trapFocus($('.lightbox-card'), event); return; }
    }
    if (state.lightbox.open) {
      if (event.key === 'ArrowLeft') { event.preventDefault(); stepLightbox(-1); }
      else if (event.key === 'ArrowRight') { event.preventDefault(); stepLightbox(1); }
      return;
    }
    if (state.modal.open) return;
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    const target = event.target;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable)) return;
    if ((event.key === 'k' || event.key === 'K') && state.route.name === 'dashboard' && state.uiReady
      && state.apiState.active_session_id && state.apiState.status === 'recording' && !state.actionBusy) {
      event.preventDefault();
      handleAction('mark');
    }
  }

  function handleVisibilityChange() {
    if (document.hidden || !state.uiReady) return;
    refreshState({ silent: true, force: true });
    if (state.route.name === 'detail' && state.detail && state.detail.sessionId) loadDetail(state.detail.sessionId, { silent: true });
    if (state.route.name === 'history') refreshSessions({ silent: true });
  }

  function bindShell() {
    const menuBtn = $('#menu-btn');
    if (menuBtn) menuBtn.addEventListener('click', () => toggleMobileNav());
    const scrim = $('#sidebar-scrim');
    if (scrim) scrim.addEventListener('click', () => toggleMobileNav(false));
    for (const link of $$('.nav-item')) link.addEventListener('click', () => toggleMobileNav(false));
    const brand = $('.brand');
    if (brand) brand.addEventListener('click', () => toggleMobileNav(false));
    window.addEventListener('hashchange', handleRoute);
    window.addEventListener('resize', () => { if (window.innerWidth > 960) toggleMobileNav(false); });
    document.addEventListener('keydown', handleGlobalKeydown);
    document.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('online', () => refreshState({ silent: true, force: true }));
    window.addEventListener('offline', () => renderConnection());
  }

  function init() {
    bindShell();
    updateNavAndTitle();
    renderConnection();
    tickClock();
    handleRoute();
    refreshUpdateStatus();
    startPolling();
    refreshState({ silent: false, force: true });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
