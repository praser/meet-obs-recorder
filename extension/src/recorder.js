import { formatRecordingName } from './filename.js';

export const SCENE_NAME = 'Reunião';
const CONNECT_RETRIES = 20;
const RETRY_DELAY_MS = 1000;
const PING_TIMEOUT_MS = 60_000;
const MSG_CONNECT_FAIL = 'Não foi possível conectar ao OBS. A reunião não está sendo gravada.';
const MSG_SCENE_MISSING = `Cena "${SCENE_NAME}" não encontrada no OBS; gravando a cena atual.`;

export function createRecorder({
  obs, host, notify,
  now = () => new Date(),
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  saveSnapshot = async () => {},
  snapshot = null,
}) {
  let state = 'idle';
  let mode = null;
  let launchedByUs = false;
  let startedAt = null;
  let room = null;
  let startBlocked = false;
  const tabs = new Map(); // tabId -> { room, lastPing }

  if (snapshot) {
    // A transition interrupted by a worker restart: 'stopping' retries the stop,
    // 'starting' is treated as never started.
    state = snapshot.state === 'stopping' ? 'recording' : snapshot.state === 'starting' ? 'idle' : snapshot.state;
    mode = state === 'recording' ? snapshot.mode : null;
    launchedByUs = !!snapshot.launchedByUs;
    startedAt = snapshot.startedAt;
    room = snapshot.room;
    for (const [id, tab] of Object.entries(snapshot.tabs ?? {})) tabs.set(Number(id), tab);
  }

  const persist = () =>
    saveSnapshot({ state, mode, launchedByUs, startedAt, room, tabs: Object.fromEntries(tabs) }).catch(() => {});

  function toIdle() {
    state = 'idle';
    mode = null;
    launchedByUs = false;
    startedAt = null;
    room = null;
  }

  async function connectWithLaunch(config) {
    try {
      await obs.connect(config);
      return true;
    } catch {
      if (!(await host.isObsRunning())) {
        await host.launchObs();
        launchedByUs = true;
      }
      for (let i = 0; i < CONNECT_RETRIES; i++) {
        await sleep(RETRY_DELAY_MS);
        try {
          await obs.connect(config);
          return true;
        } catch {}
      }
      return false;
    }
  }

  async function start() {
    state = 'starting';
    launchedByUs = false;
    room = tabs.values().next().value.room;
    await persist();
    try {
      if (!obs.connected && !(await connectWithLaunch(await host.getConfig()))) {
        notify(MSG_CONNECT_FAIL);
        startBlocked = true;
        toIdle();
        return;
      }
      const status = await obs.call('GetRecordStatus');
      if (status.outputActive) {
        mode = 'manual';
        state = 'recording';
        return;
      }
      const { scenes = [] } = await obs.call('GetSceneList');
      if (scenes.some((s) => s.sceneName === SCENE_NAME)) {
        await obs.call('SetCurrentProgramScene', { sceneName: SCENE_NAME });
      } else {
        notify(MSG_SCENE_MISSING);
      }
      await obs.call('StartRecord');
      mode = 'auto';
      startedAt = now().toISOString();
      state = 'recording';
    } catch (error) {
      notify(`Falha ao iniciar a gravação: ${error.message}`);
      startBlocked = true;
      toIdle();
    } finally {
      await persist();
    }
  }

  async function stop() {
    state = 'stopping';
    await persist();
    try {
      if (mode === 'auto') {
        if (!obs.connected) await obs.connect(await host.getConfig());
        const { outputPath } = await obs.call('StopRecord');
        await host.rename(outputPath, formatRecordingName(new Date(startedAt), room));
        if (launchedByUs) {
          obs.disconnect();
          await host.quitObs();
        }
      }
    } catch (error) {
      notify(`Falha ao finalizar a gravação: ${error.message}`);
    } finally {
      toIdle();
      await persist();
    }
  }

  async function evaluate() {
    for (;;) {
      if (state === 'idle' && tabs.size > 0 && !startBlocked) await start();
      else if (state === 'recording' && tabs.size === 0) await stop();
      else return;
    }
  }

  let chain = Promise.resolve();
  const kick = () => (chain = chain.then(evaluate).catch(() => {}));

  return {
    get state() {
      return state;
    },
    tabInCall(tabId, tabRoom) {
      if (!tabs.has(tabId)) startBlocked = false;
      tabs.set(tabId, { room: tabRoom, lastPing: now().getTime() });
      persist();
      return kick();
    },
    tabPing(tabId) {
      const tab = tabs.get(tabId);
      if (tab) tab.lastPing = now().getTime();
    },
    tabLeft(tabId) {
      if (tabs.delete(tabId)) persist();
      return kick();
    },
    checkTimeouts() {
      const limit = now().getTime() - PING_TIMEOUT_MS;
      for (const [id, tab] of tabs) if (tab.lastPing < limit) tabs.delete(id);
      persist();
      return kick();
    },
    idle() {
      return chain;
    },
  };
}
