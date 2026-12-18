import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createObsClient } from '../src/obs-client.js';

class FakeWebSocket {
  static last;
  constructor(url) {
    this.url = url;
    this.sent = [];
    FakeWebSocket.last = this;
    queueMicrotask(() => this.onopen?.());
  }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() { this.onclose?.({}); }
  receive(msg) { this.onmessage?.({ data: JSON.stringify(msg) }); }
}

const tick = () => new Promise((r) => setTimeout(r, 0));
const until = async (cond) => { for (let i = 0; i < 100 && !cond(); i++) await tick(); };
const b64sha = (s) => createHash('sha256').update(s).digest('base64');

async function connected(password = '') {
  const client = createObsClient({ WebSocketImpl: FakeWebSocket });
  const p = client.connect({ port: 4455, password });
  await tick();
  const ws = FakeWebSocket.last;
  ws.receive({ op: 0, d: { rpcVersion: 1 } });
  await tick();
  ws.receive({ op: 2, d: { negotiatedRpcVersion: 1 } });
  await p;
  return { client, ws };
}

test('identifies without auth', async () => {
  const { client, ws } = await connected();
  assert.equal(ws.url, 'ws://127.0.0.1:4455');
  assert.deepEqual(ws.sent[0], { op: 1, d: { rpcVersion: 1 } });
  assert.equal(client.connected, true);
});

test('computes auth string', async () => {
  const client = createObsClient({ WebSocketImpl: FakeWebSocket });
  const p = client.connect({ port: 4455, password: 'p' });
  await tick();
  const ws = FakeWebSocket.last;
  ws.receive({ op: 0, d: { rpcVersion: 1, authentication: { challenge: 'c', salt: 's' } } });
  await until(() => ws.sent.length > 0);
  assert.equal(ws.sent[0].d.authentication, b64sha(b64sha('ps') + 'c'));
  ws.receive({ op: 2, d: {} });
  await p;
});

test('call resolves responseData', async () => {
  const { client, ws } = await connected();
  const p = client.call('GetRecordStatus');
  await tick();
  const req = ws.sent[1];
  assert.equal(req.op, 6);
  assert.equal(req.d.requestType, 'GetRecordStatus');
  ws.receive({ op: 7, d: { requestId: req.d.requestId, requestStatus: { result: true, code: 100 }, responseData: { outputActive: false } } });
  assert.deepEqual(await p, { outputActive: false });
});

test('call rejects on failure status', async () => {
  const { client, ws } = await connected();
  const p = client.call('SetCurrentProgramScene', { sceneName: 'X' });
  await tick();
  ws.receive({ op: 7, d: { requestId: ws.sent[1].d.requestId, requestStatus: { result: false, code: 600, comment: 'No source' } } });
  await assert.rejects(p, { message: 'No source', code: 600 });
});

test('close rejects pending calls and fires onClose', async () => {
  const { client, ws } = await connected();
  let closed = false;
  client.onClose(() => { closed = true; });
  const p = client.call('StopRecord');
  await tick();
  ws.close();
  await assert.rejects(p);
  assert.equal(closed, true);
  assert.equal(client.connected, false);
});

test('connect rejects when socket closes before Identified', async () => {
  const client = createObsClient({ WebSocketImpl: FakeWebSocket });
  const p = client.connect({ port: 4455, password: '' });
  await tick();
  FakeWebSocket.last.close();
  await assert.rejects(p);
});

test('call rejects and closes the socket when OBS does not answer', async () => {
  const client = createObsClient({ WebSocketImpl: FakeWebSocket, requestTimeoutMs: 20 });
  const p = client.connect({ port: 4455, password: '' });
  await tick();
  const ws = FakeWebSocket.last;
  ws.receive({ op: 0, d: { rpcVersion: 1 } });
  await tick();
  ws.receive({ op: 2, d: {} });
  await p;
  await assert.rejects(client.call('StopRecord'), /não respondeu/);
  assert.equal(client.connected, false);
});
