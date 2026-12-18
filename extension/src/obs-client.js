// Minimal obs-websocket v5 client (rpcVersion 1).
const OP = { HELLO: 0, IDENTIFY: 1, IDENTIFIED: 2, REQUEST: 6, REQUEST_RESPONSE: 7 };
const CONNECT_TIMEOUT_MS = 3000;

async function sha256Base64(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  let binary = '';
  for (const byte of new Uint8Array(digest)) binary += String.fromCharCode(byte);
  return btoa(binary);
}

export async function authString(password, salt, challenge) {
  return sha256Base64((await sha256Base64(password + salt)) + challenge);
}

export function createObsClient({ WebSocketImpl = globalThis.WebSocket, requestTimeoutMs = 10_000 } = {}) {
  let ws = null;
  let isConnected = false;
  let nextId = 1;
  const pending = new Map();
  const closeListeners = [];

  function failAll(error) {
    for (const { reject } of pending.values()) reject(error);
    pending.clear();
  }

  return {
    get connected() {
      return isConnected;
    },

    connect({ port, password }) {
      return new Promise((resolve, reject) => {
        let settled = false;
        const settle = (fn, value) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          fn(value);
        };
        const timer = setTimeout(() => {
          settle(reject, new Error('Tempo esgotado ao conectar ao OBS'));
          try { socket.close(); } catch {}
        }, CONNECT_TIMEOUT_MS);

        const socket = new WebSocketImpl(`ws://127.0.0.1:${port}`);
        ws = socket;

        socket.onmessage = async (event) => {
          const { op, d } = JSON.parse(event.data);
          if (op === OP.HELLO) {
            const identify = { rpcVersion: 1 };
            if (d.authentication) {
              identify.authentication = await authString(password, d.authentication.salt, d.authentication.challenge);
            }
            socket.send(JSON.stringify({ op: OP.IDENTIFY, d: identify }));
          } else if (op === OP.IDENTIFIED) {
            isConnected = true;
            settle(resolve);
          } else if (op === OP.REQUEST_RESPONSE) {
            const entry = pending.get(d.requestId);
            if (!entry) return;
            pending.delete(d.requestId);
            if (d.requestStatus?.result === false) {
              const error = new Error(d.requestStatus.comment || `Erro do OBS ${d.requestStatus.code}`);
              error.code = d.requestStatus.code;
              entry.reject(error);
            } else {
              entry.resolve(d.responseData ?? {});
            }
          }
        };

        socket.onerror = () => {};
        socket.onclose = () => {
          const wasConnected = isConnected;
          isConnected = false;
          if (ws === socket) ws = null;
          const error = new Error('Conexão com o OBS encerrada');
          failAll(error);
          settle(reject, error);
          if (wasConnected) closeListeners.forEach((cb) => cb());
        };
      });
    },

    call(requestType, requestData) {
      if (!isConnected || !ws) return Promise.reject(new Error('Não conectado ao OBS'));
      const requestId = String(nextId++);
      const socket = ws;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          pending.delete(requestId);
          reject(new Error(`OBS não respondeu a ${requestType}`));
          socket.close();
        }, requestTimeoutMs);
        const done = (fn) => (value) => {
          clearTimeout(timer);
          fn(value);
        };
        pending.set(requestId, { resolve: done(resolve), reject: done(reject) });
        ws.send(JSON.stringify({ op: OP.REQUEST, d: { requestType, requestId, requestData } }));
      });
    },

    disconnect() {
      if (ws) ws.close();
    },

    onClose(cb) {
      closeListeners.push(cb);
    },
  };
}
