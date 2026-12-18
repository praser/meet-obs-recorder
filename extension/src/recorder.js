import { formatRecordingName } from './filename.js';

export const SCENE_NAME = 'Reunião';
// A cold OBS start (first launch after boot or an update) can take well over 20 s.
const CONNECT_RETRIES = 60;
const RETRY_DELAY_MS = 1000;
// obs-websocket answers 207 (NotReady) while OBS is still loading, even after the handshake.
const OBS_NOT_READY = 207;
const READY_POLLS = 60;
// After a failed start, try again while the call lasts (on pings and the minute alarm).
const START_RETRY_MS = 30_000;
const PING_TIMEOUT_MS = 60_000;
const FINALIZE_POLLS = 10;
const MSG_CONNECT_FAIL = 'Não foi possível conectar ao OBS. A reunião não está sendo gravada.';
const MSG_SCENE_MISSING = `Cena "${SCENE_NAME}" não encontrada no OBS; gravando a cena atual.`;
const MSG_LATE_START = 'Gravação iniciada com atraso: o OBS demorou a responder.';
const MSG_ADOPTED = 'A gravação iniciada no OBS será finalizada automaticamente ao sair da chamada.';

const pad = (n) => String(n).padStart(2, '0');

// Local time with offset, e.g. 2026-12-17T14:03:22-03:00.
export function isoLocal(date) {
  const offset = -date.getTimezoneOffset();
  const sign = offset >= 0 ? '+' : '-';
  const abs = Math.abs(offset);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:` +
    `${pad(date.getMinutes())}:${pad(date.getSeconds())}${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
}

export function makeMeeting(room, joinedAt) {
  return { id: `${room}_${isoLocal(joinedAt)}`, room, url: `https://meet.google.com/${room}` };
}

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
  let meeting = null;
  // Set after a failed start: later attempts only connect (never relaunch OBS) and stay quiet.
  let retrying = false;
  let retryAt = 0;
  const tabs = new Map(); // tabId -> { room, lastPing, meeting }

  if (snapshot) {
    // A transition interrupted by a worker restart: 'stopping' retries the stop,
    // 'starting' is treated as never started.
    state = snapshot.state === 'stopping' ? 'recording' : snapshot.state === 'starting' ? 'idle' : snapshot.state;
    mode = state === 'recording' ? snapshot.mode : null;
    launchedByUs = !!snapshot.launchedByUs;
    startedAt = snapshot.startedAt;
    room = snapshot.room;
    meeting = snapshot.meeting ?? null;
    retrying = state === 'idle' && !!snapshot.retrying;
    for (const [id, tab] of Object.entries(snapshot.tabs ?? {})) tabs.set(Number(id), tab);
  }

  const persist = () =>
    saveSnapshot({ state, mode, launchedByUs, startedAt, room, meeting, retrying, tabs: Object.fromEntries(tabs) }).catch(() => {});

  // Webhooks are fire-and-forget: they never delay or break recording.
  const fire = (event, data) => {
    try {
      Promise.resolve(host.emit?.(event, data)).catch(() => {});
    } catch {}
  };

  function toIdle() {
    state = 'idle';
    mode = null;
    launchedByUs = false;
    startedAt = null;
    room = null;
    meeting = null;
  }

  async function connectWithLaunch(config) {
    try {
      await obs.connect(config);
      return true;
    } catch {
      const launchIfGone = async () => {
        if (!(await host.isObsRunning())) {
          await host.launchObs();
          launchedByUs = true;
        }
      };
      await launchIfGone();
      for (let i = 0; i < CONNECT_RETRIES; i++) {
        await sleep(RETRY_DELAY_MS);
        // OBS may still have been exiting (fast rejoin after a quit) when we checked. The native
        // message on every pass also keeps the service worker alive through a long OBS start.
        if (!launchedByUs) await launchIfGone();
        else await host.isObsRunning();
        try {
          await obs.connect(config);
          return true;
        } catch {}
      }
      return false;
    }
  }

  // First failure of a meeting notifies; retries fail silently until one works.
  function startFailed(message) {
    if (!retrying) {
      notify(message);
      fire('recording.failed', { meeting, error: { message } });
    }
    retrying = true;
    retryAt = now().getTime() + START_RETRY_MS;
    const keepLaunched = launchedByUs;
    toIdle();
    launchedByUs = keepLaunched; // still ours to quit once a retry records
  }

  async function connectForRetry(config) {
    if (!(await host.isObsRunning())) return false;
    try {
      await obs.connect(config);
      return true;
    } catch {
      return false;
    }
  }

  // The WebSocket server is up before OBS has finished loading scenes and outputs.
  async function recordStatusWhenReady() {
    for (let i = 0; ; i++) {
      try {
        return await obs.call('GetRecordStatus');
      } catch (error) {
        if (error.code !== OBS_NOT_READY || i >= READY_POLLS) throw error;
      }
      await sleep(RETRY_DELAY_MS);
      await host.isObsRunning(); // keeps the service worker alive while OBS loads
    }
  }

  async function start() {
    const isRetry = retrying;
    state = 'starting';
    if (!isRetry) launchedByUs = false;
    ({ room, meeting } = tabs.values().next().value);
    await persist();
    try {
      if (!obs.connected) {
        const config = await host.getConfig();
        const ok = isRetry ? await connectForRetry(config) : await connectWithLaunch(config);
        if (!ok) {
          startFailed(MSG_CONNECT_FAIL);
          return;
        }
      }
      const status = await recordStatusWhenReady();
      if (status.outputActive) {
        if (isRetry) {
          // Started by hand after our attempt failed: it is this meeting's recording, so it ends with the call.
          mode = 'auto';
          startedAt = new Date(now().getTime() - (status.outputDuration ?? 0)).toISOString();
          state = 'recording';
          retrying = false;
          notify(MSG_ADOPTED);
          fire('recording.started', { meeting });
          return;
        }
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
      if (isRetry) notify(MSG_LATE_START);
      retrying = false;
      fire('recording.started', { meeting });
    } catch (error) {
      startFailed(`Falha ao iniciar a gravação: ${error.message}`);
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
        // StopRecord returns before the file is finalized; wait for the output to go inactive.
        for (let i = 0; i < FINALIZE_POLLS; i++) {
          if (!(await obs.call('GetRecordStatus')).outputActive) break;
          await sleep(RETRY_DELAY_MS);
        }
        const renamed = await host.rename(outputPath, formatRecordingName(new Date(startedAt), room));
        fire('recording.finished', {
          meeting,
          files: {
            video: { path: renamed.path, url: null },
            audio: { path: null, url: null },
            transcript: { path: null, url: null },
          },
        });
        try {
          await host.postProcess(renamed.path, meeting);
        } catch (error) {
          notify(`Falha ao iniciar a transcrição: ${error.message}`);
        }
        if (launchedByUs) {
          obs.disconnect();
          await host.quitObs();
        }
      }
    } catch (error) {
      notify(`Falha ao finalizar a gravação: ${error.message}`);
      fire('recording.failed', { meeting, error: { message: error.message } });
    } finally {
      toIdle();
      await persist();
    }
  }

  async function evaluate() {
    for (;;) {
      if (state === 'idle' && tabs.size > 0 && (!retrying || now().getTime() >= retryAt)) await start();
      else if (state === 'recording' && tabs.size === 0) await stop();
      else {
        if (state === 'idle' && tabs.size === 0 && retrying) {
          // The call ended without a recording: the next one starts afresh.
          retrying = false;
          launchedByUs = false;
          persist();
        }
        return;
      }
    }
  }

  let chain = Promise.resolve();
  const kick = () => (chain = chain.then(evaluate).catch(() => {}));

  return {
    get state() {
      return state;
    },
    tabInCall(tabId, tabRoom) {
      const existing = tabs.get(tabId);
      let tabMeeting = existing?.meeting;
      if (!existing) {
        retrying = false;
        retryAt = 0;
        tabMeeting = makeMeeting(tabRoom, now());
        fire('meeting.started', { meeting: tabMeeting });
      }
      tabs.set(tabId, { room: tabRoom, lastPing: now().getTime(), meeting: tabMeeting });
      persist();
      return kick();
    },
    tabPing(tabId, tabRoom) {
      const tab = tabs.get(tabId);
      // Unknown tab: it was dropped by a false timeout (sleep, throttling) but is still in the call.
      if (!tab) return tabRoom ? this.tabInCall(tabId, tabRoom) : chain;
      tab.lastPing = now().getTime();
      persist();
      return retrying ? kick() : chain;
    },
    tabLeft(tabId) {
      const tab = tabs.get(tabId);
      if (tab) {
        tabs.delete(tabId);
        fire('meeting.finished', { meeting: tab.meeting });
        persist();
      }
      return kick();
    },
    checkTimeouts() {
      const limit = now().getTime() - PING_TIMEOUT_MS;
      for (const [id, tab] of tabs) {
        if (tab.lastPing < limit) {
          tabs.delete(id);
          fire('meeting.finished', { meeting: tab.meeting });
        }
      }
      persist();
      return kick();
    },
    idle() {
      return chain;
    },
  };
}
