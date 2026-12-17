import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHostBridge, HOST_NAME } from '../src/host-bridge.js';

function fakeSend(responses = {}) {
  const sent = [];
  const send = async (name, msg) => {
    sent.push([name, msg]);
    return responses[msg.cmd] ?? { ok: true };
  };
  send.sent = sent;
  return send;
}

test('host name', () => {
  assert.equal(HOST_NAME, 'dev.local.meet_obs_recorder');
});

test('maps methods to host commands', async () => {
  const send = fakeSend({
    'get-config': { ok: true, port: 4455, password: 'x', enabled: true },
    'is-obs-running': { ok: true, running: true },
    rename: { ok: true, path: '/rec/a.mkv' },
  });
  const host = createHostBridge(send);
  assert.deepEqual(await host.getConfig(), { port: 4455, password: 'x' });
  assert.equal(await host.isObsRunning(), true);
  await host.launchObs();
  await host.quitObs();
  assert.deepEqual(await host.rename('/rec/o.mkv', 'base'), { path: '/rec/a.mkv' });
  await host.postProcess('/rec/a.mkv', { id: 'm', room: 'r' });
  await host.emit('meeting.started', { meeting: { id: 'm' } });
  await host.cloudFlush();
  assert.deepEqual(send.sent, [
    [HOST_NAME, { cmd: 'get-config' }],
    [HOST_NAME, { cmd: 'is-obs-running' }],
    [HOST_NAME, { cmd: 'launch-obs' }],
    [HOST_NAME, { cmd: 'quit-obs' }],
    [HOST_NAME, { cmd: 'rename', path: '/rec/o.mkv', base: 'base' }],
    [HOST_NAME, { cmd: 'post-process', path: '/rec/a.mkv', meeting: { id: 'm', room: 'r' } }],
    [HOST_NAME, { cmd: 'emit', event: 'meeting.started', data: { meeting: { id: 'm' } } }],
    [HOST_NAME, { cmd: 'cloud-flush' }],
  ]);
});

test('rejects with host error text', async () => {
  const host = createHostBridge(fakeSend({ 'quit-obs': { ok: false, error: 'falhou' } }));
  await assert.rejects(host.quitObs(), { message: 'falhou' });
});

test('getConfig rejects when websocket server disabled', async () => {
  const host = createHostBridge(fakeSend({ 'get-config': { ok: true, port: 4455, password: '', enabled: false } }));
  await assert.rejects(host.getConfig(), /install\.sh/);
});
