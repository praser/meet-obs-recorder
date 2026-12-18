import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRecorder } from '../src/recorder.js';

const OUTPUT = '/rec/2026-12-17_14-03-22.mkv';
const CONNECT_FAIL = 'Não foi possível conectar ao OBS. A reunião não está sendo gravada.';

function fakeObs({ notReady = 0, connectFailures = 0, recordActive = false, scenes = ['Reunião'], stopError = null, activeAfterStop = 0 } = {}) {
  let stopped = false;
  let pollsLeft = activeAfterStop;
  const obs = {
    calls: [], connectAttempts: 0, connected: false, disconnected: false, notReady, recordActive, outputDuration: 0,
    async connect() {
      obs.connectAttempts++;
      if (obs.connectAttempts <= connectFailures) throw new Error('refused');
      obs.connected = true;
    },
    async call(type, data) {
      obs.calls.push(data ? [type, data] : [type]);
      if (type === 'GetRecordStatus') {
        if (obs.notReady > 0) {
          obs.notReady--;
          throw Object.assign(new Error('OBS is not ready to perform the request.'), { code: 207 });
        }
        if (stopped) return { outputActive: pollsLeft-- > 0 };
        return { outputActive: obs.recordActive, outputDuration: obs.outputDuration };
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

test('gives up after 60 s and notifies', async () => {
  const { rec, obs, host, notes } = setup({ obs: fakeObs({ connectFailures: Infinity }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'idle');
  assert.deepEqual(notes, [CONNECT_FAIL]);
  assert.equal(obs.connectAttempts, 61);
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

// OBS launched but slow to answer: the first start fails after the full wait.
const SLOW = 61;

test('retries a failed start while in the call and records late', async () => {
  const { rec, obs, host, notes, clock } = setup({ obs: fakeObs({ connectFailures: SLOW }), host: fakeHost({ running: [false, true] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'idle');
  clock.t += 10_000;
  await rec.tabPing(1, 'abc-defg-hij');
  assert.equal(obs.connectAttempts, SLOW, 'no retry before 30 s');
  clock.t += 25_000;
  await rec.tabPing(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.deepEqual(notes, [CONNECT_FAIL, 'Gravação iniciada com atraso: o OBS demorou a responder.']);
  assert.equal(host.log.filter((l) => l === 'launch').length, 1);
  await rec.tabLeft(1);
  assert.ok(types(obs).includes('StopRecord'));
  assert.equal(host.log.at(-1), 'quit', 'OBS we launched is closed at the end');
});

test('retries on the minute alarm too, without notifying again', async () => {
  const { rec, obs, notes, clock } = setup({ obs: fakeObs({ connectFailures: SLOW + 1 }), host: fakeHost({ running: [false, true] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  clock.t += 31_000;
  await rec.checkTimeouts();
  assert.equal(rec.state, 'idle');
  clock.t += 20_000;
  rec.tabPing(1, 'abc-defg-hij');
  clock.t += 11_000;
  await rec.checkTimeouts();
  assert.equal(rec.state, 'recording');
  assert.equal(obs.connectAttempts, SLOW + 2);
  assert.deepEqual(notes, [CONNECT_FAIL, 'Gravação iniciada com atraso: o OBS demorou a responder.']);
});

test('a retry never relaunches an OBS that was closed', async () => {
  const { rec, obs, host, clock } = setup({ obs: fakeObs({ connectFailures: SLOW }), host: fakeHost({ running: [false, true, false] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  clock.t += 31_000;
  await rec.tabPing(1, 'abc-defg-hij');
  assert.equal(rec.state, 'idle');
  assert.equal(obs.connectAttempts, SLOW);
  assert.equal(host.log.filter((l) => l === 'launch').length, 1);
});

test('a recording started by hand after a failed start is stopped with the call', async () => {
  const { rec, obs, host, notes, clock } = setup({ obs: fakeObs({ connectFailures: SLOW }), host: fakeHost({ running: [false, true] }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  obs.recordActive = true;
  obs.outputDuration = 120_000;
  clock.t += 180_000;
  await rec.tabPing(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.ok(!types(obs).includes('StartRecord'));
  assert.equal(notes[1], 'A gravação iniciada no OBS será finalizada automaticamente ao sair da chamada.');
  await rec.tabLeft(1);
  assert.ok(types(obs).includes('StopRecord'));
  assert.deepEqual(host.log.find((l) => l[0] === 'rename')[2], '2026-12-17 14-04 Meet abc-defg-hij');
  assert.deepEqual(names(host), ['meeting.started', 'recording.failed', 'recording.started', 'meeting.finished', 'recording.finished']);
});

test('a call that ends during retries leaves the next call a fresh start', async () => {
  const { rec, obs, host, notes } = setup({ obs: fakeObs({ connectFailures: SLOW }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  await rec.tabLeft(1);
  assert.equal(rec.state, 'idle');
  await rec.tabInCall(2, 'xyz-wxyz-xyz');
  // A retry would have given up (OBS reported as not running); a fresh start connects at once.
  assert.equal(rec.state, 'recording');
  assert.deepEqual(notes, [CONNECT_FAIL]);
  assert.equal(obs.connectAttempts, SLOW + 1);
});

test('keeps retrying after a service worker restart', async () => {
  const first = setup({ obs: fakeObs({ connectFailures: SLOW }), host: fakeHost({ running: [false, true] }) });
  await first.rec.tabInCall(1, 'abc-defg-hij');
  const snapshot = first.snaps.at(-1);
  assert.equal(snapshot.retrying, true);
  const { rec, notes } = setup({ snapshot });
  await rec.checkTimeouts();
  assert.equal(rec.state, 'recording');
  assert.deepEqual(notes, ['Gravação iniciada com atraso: o OBS demorou a responder.']);
});

test('waits for OBS to finish loading when it answers NotReady', async () => {
  const { rec, obs, notes } = setup({ obs: fakeObs({ connectFailures: 1, notReady: 8 }), host: fakeHost({ running: false }) });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'recording');
  assert.deepEqual(notes, []);
  assert.equal(types(obs).filter((t) => t === 'GetRecordStatus').length, 9);
  assert.ok(types(obs).includes('StartRecord'));
});

test('other request errors are not retried as NotReady', async () => {
  const obs = fakeObs();
  const call = obs.call;
  obs.call = async (type, data) => {
    if (type === 'GetRecordStatus') { obs.calls.push([type]); throw Object.assign(new Error('boom'), { code: 500 }); }
    return call(type, data);
  };
  const { rec, notes } = setup({ obs });
  await rec.tabInCall(1, 'abc-defg-hij');
  assert.equal(rec.state, 'idle');
  assert.deepEqual(notes, ['Falha ao iniciar a gravação: boom']);
  assert.equal(types(obs).length, 1);
});
