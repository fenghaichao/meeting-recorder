'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const AutoScreenshot = require('../mrec/web/static/auto-screenshot.js');

const RECORDING = { status: 'recording', active_session_id: 's1', auto_screenshot: true };
const PAUSED = { status: 'paused', active_session_id: 's1', auto_screenshot: true };
const STOPPED = { status: 'stopped', active_session_id: null, auto_screenshot: false };
const IDLE = { status: 'idle', active_session_id: null, auto_screenshot: false };

test('idle defaults to checked and keeps a pre-start uncheck across idle polls', () => {
  let ui = AutoScreenshot.createUiState();
  assert.equal(AutoScreenshot.isChecked(ui, false, false), true);

  ui = AutoScreenshot.setDraft(ui, false);
  assert.equal(AutoScreenshot.isChecked(ui, false, false), false);

  ui = AutoScreenshot.reconcileServerState(ui, IDLE, IDLE);
  assert.equal(AutoScreenshot.isChecked(ui, false, false), false);
});

test('start payload carries the current checkbox value and optional title', () => {
  assert.deepEqual(AutoScreenshot.buildStartPayload('  周会  ', false), {
    auto_screenshot: false,
    title: '周会',
  });
  assert.deepEqual(AutoScreenshot.buildStartPayload('   ', true), { auto_screenshot: true });
  assert.deepEqual(AutoScreenshot.buildStartPayload(null, false), { auto_screenshot: false });
});

test('recording and paused toggles post to auto-screenshot API and apply success', async () => {
  for (const serverState of [RECORDING, PAUSED]) {
    const active = AutoScreenshot.isActiveRecording(serverState);
    assert.equal(active, true);
    const calls = [];
    const pendingSeen = [];
    const outcome = await AutoScreenshot.toggleActive({
      ui: AutoScreenshot.createUiState(),
      active,
      desired: false,
      currentEnabled: serverState.auto_screenshot,
      post: async (path, body) => {
        calls.push({ path, body });
        return { ok: true, auto_screenshot: body.enabled };
      },
      onPending: (pendingUi) => {
        pendingSeen.push({
          ui: pendingUi,
          busy: AutoScreenshot.isBusy(pendingUi, active),
          checked: AutoScreenshot.isChecked(pendingUi, active, serverState.auto_screenshot),
        });
      },
      notifyError: () => {
        throw new Error('success path must not notify errors');
      },
    });
    assert.deepEqual(calls, [{ path: '/api/record/auto-screenshot', body: { enabled: false } }]);
    assert.equal(pendingSeen.length, 1);
    assert.equal(pendingSeen[0].ui.pending, false);
    assert.equal(pendingSeen[0].busy, true);
    assert.equal(pendingSeen[0].checked, false);
    assert.equal(outcome.ok, true);
    assert.equal(outcome.enabled, false);
    assert.equal(outcome.ui.pending, null);
    assert.equal(AutoScreenshot.isChecked(outcome.ui, active, outcome.enabled), false);
  }
});

test('server state synced from SSE updates the active checkbox', () => {
  let ui = AutoScreenshot.createUiState();
  const nextOff = { ...RECORDING, auto_screenshot: false };
  ui = AutoScreenshot.reconcileServerState(ui, RECORDING, nextOff);
  assert.equal(AutoScreenshot.isChecked(ui, AutoScreenshot.isActiveRecording(nextOff), nextOff.auto_screenshot), false);

  const nextOn = { ...RECORDING, auto_screenshot: true };
  ui = AutoScreenshot.reconcileServerState(ui, nextOff, nextOn);
  assert.equal(AutoScreenshot.isChecked(ui, AutoScreenshot.isActiveRecording(nextOn), nextOn.auto_screenshot), true);
});

test('stopping or non-active state resets the checkbox to default true', () => {
  const active = { status: 'recording', active_session_id: 's1', auto_screenshot: false };
  let ui = { draft: false, pending: false };
  for (const next of [STOPPED, IDLE, { status: 'processing', active_session_id: null, auto_screenshot: false }]) {
    const nextUi = AutoScreenshot.reconcileServerState(ui, active, next);
    assert.equal(nextUi.draft, true);
    assert.equal(nextUi.pending, null);
    assert.equal(AutoScreenshot.isChecked(nextUi, false, next.auto_screenshot), true);
    ui = nextUi;
  }
});

test('failed toggle rolls back to the previous state and notifies the error', async () => {
  const calls = [];
  const notifications = [];
  const outcome = await AutoScreenshot.toggleActive({
    ui: AutoScreenshot.createUiState(),
    active: true,
    desired: false,
    currentEnabled: true,
    post: async (path, body) => {
      calls.push({ path, body });
      throw new Error('HTTP 409: 当前没有正在进行的录制');
    },
    notifyError: (message) => notifications.push(message),
  });
  assert.deepEqual(calls, [{ path: '/api/record/auto-screenshot', body: { enabled: false } }]);
  assert.equal(outcome.ok, false);
  assert.equal(outcome.enabled, true);
  assert.equal(outcome.ui.pending, null);
  assert.equal(AutoScreenshot.isChecked(outcome.ui, true, outcome.enabled), true);
  assert.deepEqual(notifications, ['HTTP 409: 当前没有正在进行的录制']);
});

test('toggle is ignored while another request is pending', async () => {
  let calls = 0;
  const outcome = await AutoScreenshot.toggleActive({
    ui: { draft: true, pending: false },
    active: true,
    desired: true,
    currentEnabled: true,
    post: async () => {
      calls += 1;
      return { ok: true, auto_screenshot: true };
    },
  });
  assert.equal(calls, 0);
  assert.equal(outcome.skipped, true);
  assert.equal(outcome.ui.pending, false);
});
