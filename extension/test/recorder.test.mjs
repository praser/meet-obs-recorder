import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRecorder } from '../src/recorder.js';

const OUTPUT = '/rec/2026-12-17_14-03-22.mkv';
const CONNECT_FAIL = 'Não foi possível conectar ao OBS. A reunião não está sendo gravada.';

function fakeObs({ connectFailures = 0, recordActive = false, scenes = ['Reunião'], stopError = null, activeAfterStop = 0 } = {}) {
  let stopped = false;
  let pollsLeft = activeAfterStop;
  const obs = {
    calls: [], connectAttempts: 0, connected: false, disconnected: false,
    async connect() {
      obs.connectAttempts++;
      if (obs.connectAttempts <= connectFailures) throw new Error('refused');
      obs.connected = true;
    },
    async call(type, data) {
      obs.calls.push(data ? [type, data] : [type]);
      if (type === 'GetRecordStatus') {
        if (stopped) return { outputActive: pollsLeft-- > 0 };
        return { outputActive: recordActive };
      }
      if (type === 'GetSceneList') return { scenes: scenes.map((sceneName) => ({ sceneName })) };
      if (type === 'StopRecord') { obs.beforeStop?.(); if (stopError) throw new Error(stopError); stopped = true; return { outputPath: OUTPUT }; }
      return {};
    },
    disconnect() { obs.connected = false; obs.disconnected = true; },
    onClose() {},
  };
  return obs;
}

function fakeHost({ running = true, postError = null } = {}) {
  const runningSeq = Array.isArray(running) ? [...running] : null;
  const host = {
    log: [],
    async getConfig() { host.log.push('getConfig'); return { port: 4455, password: 'x' }; },
    async isObsRunning() { return runningSeq ? (runningSeq.length > 1 ? runningSeq.shift() : runningSeq[0]) : running; },
    async launchObs() { host.log.push('launch'); },
    async quitObs() { host.log.push('quit'); },
    async rename(path, base) { host.log.push(['rename', path, base]); return { path: `/rec/${base}.mkv` }; },
    async postProcess(path, meeting) { host.log.push(['post', path]); host.postMeeting = meeting; if (postError) throw new Error(postError); },
    events: [],
    async emit(event, data) { host.events.push([event, data]); if (host.emitError) throw new Error('webhook down'); },
  };
  return host;
}

function setup({ obs = fakeObs(), host = fakeHost(), snapshot = null } = {}) {
  const notes = [];
  const clock = { t: new Date(2026, 11, 17, 14, 3, 22).getTime() };
  const snaps = [];
  const rec = createRecorder({
    obs, host, notify: (m) => notes.push(m),
    now: () => new Date(clock.t), sleep: async () => {},
    saveSnapshot: async (s) => snaps.push(s), snapshot,
  });
  return { rec, obs, host, notes, clock, snaps };
}

const types = (obs) => obs.calls.map((c) => c[0]);

test('starts recording with Reunião scene when OBS already open', async () => {
  const { rec, obs, host } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.deepEqual(types(obs), ['GetRecordStatus', 'GetSceneList', 'SetCurrentProgramScene', 'StartRecord']);
  assert.deepEqual(obs.calls[2][1], { sceneName: 'Reunião' });
  assert.ok(!host.log.includes('launch'));
});

test('launches OBS when connect fails, and quits it after stop', async () => {
  const { rec, obs, host } = setup({ obs: fakeObs({ connectFailures: 2 }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.ok(host.log.includes('launch'));
  assert.equal(rec.state, 'recording');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'idle');
  assert.ok(types(obs).includes('StopRecord'));
  assert.deepEqual(host.log.find((l) => l[0] === 'rename'), ['rename', OUTPUT, '2026-12-17 14-03 Meet abc-defg-hij']);
  assert.equal(host.log.at(-1), 'quit');
  assert.ok(obs.disconnected);
});

test('does not quit OBS it did not open', async () => {
  const { rec, host } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.ok(!host.log.includes('quit'));
});

test('gives up after 20 s and notifies', async () => {
  const { rec, obs, host, notes } = setup({ obs: fakeObs({ connectFailures: Infinity }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'idle');
  assert.deepEqual(notes, [CONNECT_FAIL]);
  assert.equal(obs.connectAttempts, 21);
  assert.ok(!types(obs).includes('StartRecord'));
  assert.ok(host.log.includes('launch'));
});

test('missing scene notifies and still records', async () => {
  const { rec, obs, notes } = setup({ obs: fakeObs({ scenes: ['Cena'] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.deepEqual(notes, ['Cena "Reunião" não encontrada no OBS; gravando a cena atual.']);
  assert.ok(!types(obs).includes('SetCurrentProgramScene'));
  assert.ok(types(obs).includes('StartRecord'));
});

test('manual recording is left untouched', async () => {
  const { rec, obs, host } = setup({ obs: fakeObs({ recordActive: true }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'idle');
  assert.deepEqual(types(obs), ['GetRecordStatus']);
  assert.ok(!host.log.some((l) => l === 'quit' || l[0] === 'rename'));
});

test('two tabs: stops only when both left', async () => {
  const { rec, obs } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabInCall(2, 'xyz-wxyz-xyz');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'recording');
  await rec.tabLeft(2);
  assert.equal(rec.state, 'idle');
  assert.equal(types(obs).filter((t) => t === 'StartRecord').length, 1);
});

test('in-call during stopping starts a new recording after stop', async () => {
  const { rec, obs } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  obs.beforeStop = () => { obs.beforeStop = null; rec.tabInCall(1, 'abc-defg-hij'); };
  await rec.tabLeft(1);
  await rec.idle();
  assert.equal(rec.state, 'recording');
  const t = types(obs);
  assert.ok(t.indexOf('StopRecord') < t.lastIndexOf('StartRecord'));
  assert.equal(t.filter((x) => x === 'StartRecord').length, 2);
});

test('ping timeout counts as leave', async () => {
  const { rec, obs, clock } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  clock.t += 30_000;
  rec.tabPing(1);
  clock.t += 59_000;
  await rec.checkTimeouts();
  assert.equal(rec.state, 'recording');
  clock.t += 2_000;
  await rec.checkTimeouts();
  assert.equal(rec.state, 'idle');
  assert.ok(types(obs).includes('StopRecord'));
});

test('stop failure notifies and resets', async () => {
  const { rec, notes } = setup({ obs: fakeObs({ stopError: 'OBS fechado' }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'idle');
  assert.deepEqual(notes, ['Falha ao finalizar a gravação: OBS fechado']);
});

test('restores from snapshot and stops', async () => {
  const clockStart = new Date(2026, 11, 17, 14, 3, 22);
  const snapshot = {
    state: 'recording', mode: 'auto', launchedByUs: true, startedAt: clockStart.toISOString(),
    room: 'abc-defg-hij', tabs: { 1: { room: 'abc-defg-hij', lastPing: clockStart.getTime() } },
  };
  const { rec, obs, host } = setup({ snapshot });
  assert.equal(rec.state, 'recording');
  await rec.tabLeft(1);
  assert.ok(host.log.includes('getConfig'));
  assert.equal(obs.connectAttempts, 1);
  assert.deepEqual(types(obs), ['StopRecord', 'GetRecordStatus']);
  assert.deepEqual(host.log.find((l) => l[0] === 'rename')[2], '2026-12-17 14-03 Meet abc-defg-hij');
  assert.equal(host.log.at(-1), 'quit');
});

test('persists snapshot on transitions', async () => {
  const { rec, snaps } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  const last = snaps.at(-1);
  assert.equal(last.state, 'recording');
  assert.equal(last.mode, 'auto');
  assert.equal(last.room, 'abc-defg-hij');
  assert.ok(last.tabs[1]);
});

test('waits for OBS to finish writing before rename and quit', async () => {
  const { rec, obs, host } = setup({ obs: fakeObs({ connectFailures: 1, activeAfterStop: 3 }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  const t = types(obs);
  const stopAt = t.indexOf('StopRecord');
  assert.equal(t.slice(stopAt).filter((x) => x === 'GetRecordStatus').length, 4);
  assert.ok(host.log.some((l) => l[0] === 'rename'));
  assert.equal(host.log.at(-1), 'quit');
});

test('ping from an unknown tab re-adds it and restarts recording', async () => {
  const { rec, obs, clock } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  clock.t += 120_000;
  await rec.checkTimeouts();
  assert.equal(rec.state, 'idle');
  await rec.tabPing(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.equal(types(obs).filter((x) => x === 'StartRecord').length, 2);
});

test('relaunches OBS if it exits during the connect retries', async () => {
  const { rec, host } = setup({ obs: fakeObs({ connectFailures: 3 }), host: fakeHost({ running: [true, true, false] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.ok(host.log.includes('launch'));
});

test('starts transcription of the renamed file before quitting OBS', async () => {
  const { rec, host } = setup({ obs: fakeObs({ connectFailures: 1 }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  const post = host.log.findIndex((l) => l[0] === 'post');
  assert.deepEqual(host.log[post], ['post', '/rec/2026-12-17 14-03 Meet abc-defg-hij.mkv']);
  assert.ok(post < host.log.indexOf('quit'));
});

test('transcription start failure notifies and still quits OBS', async () => {
  const { rec, host, notes } = setup({ obs: fakeObs({ connectFailures: 1 }), host: fakeHost({ running: false, postError: 'sem script' }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.deepEqual(notes, ['Falha ao iniciar a transcrição: sem script']);
  assert.equal(host.log.at(-1), 'quit');
});

const names = (host) => host.events.map((e) => e[0]);

test('emits lifecycle events in chronological order with one meeting id', async () => {
  const { rec, host } = setup();
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.deepEqual(names(host), ['meeting.started', 'recording.started', 'meeting.finished', 'recording.finished']);
  const ids = new Set(host.events.map(([, d]) => d.meeting.id));
  assert.equal(ids.size, 1);
  const meeting = host.events[0][1].meeting;
  assert.match(meeting.id, /^abc-defg-hij_2026-12-17T14:03:22[+-]\d\d:\d\d$/);
  assert.equal(meeting.room, 'abc-defg-hij');
  assert.equal(meeting.url, 'https://meet.google.com/abc-defg-hij');
  const finished = host.events[3][1];
  assert.deepEqual(finished.files, {
    video: { path: '/rec/2026-12-17 14-03 Meet abc-defg-hij.mkv', url: null },
    audio: { path: null, url: null },
    transcript: { path: null, url: null },
  });
  assert.deepEqual(host.postMeeting, meeting);
});

test('manual recording emits only meeting events', async () => {
  const { rec, host } = setup({ obs: fakeObs({ recordActive: true }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.deepEqual(names(host), ['meeting.started', 'meeting.finished']);
});

test('start failure emits recording.failed with message', async () => {
  const { rec, host } = setup({ obs: fakeObs({ connectFailures: Infinity }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  const failed = host.events.find(([e]) => e === 'recording.failed');
  assert.equal(failed[1].error.message, 'Não foi possível conectar ao OBS. A reunião não está sendo gravada.');
  assert.equal(failed[1].meeting.room, 'abc-defg-hij');
});

test('stop failure emits recording.failed with message', async () => {
  const { rec, host } = setup({ obs: fakeObs({ stopError: 'OBS fechado' }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  const failed = host.events.find(([e]) => e === 'recording.failed');
  assert.equal(failed[1].error.message, 'OBS fechado');
  assert.ok(!names(host).includes('recording.finished'));
});

test('webhook errors do not change the flow', async () => {
  const host = fakeHost();
  host.emitError = true;
  const { rec, obs } = setup({ host });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'idle');
  assert.ok(types(obs).includes('StopRecord'));
});
