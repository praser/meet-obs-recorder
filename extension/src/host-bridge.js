export const HOST_NAME = 'dev.local.meet_obs_recorder';

export function createHostBridge(sendNativeMessage = (name, msg) => chrome.runtime.sendNativeMessage(name, msg)) {
  async function send(msg) {
    const resp = await sendNativeMessage(HOST_NAME, msg);
    if (!resp?.ok) throw new Error(resp?.error ?? 'Sem resposta do ajudante local');
    return resp;
  }

  return {
    async getConfig() {
      const { port, password, enabled } = await send({ cmd: 'get-config' });
      if (!enabled) throw new Error('Servidor WebSocket do OBS desligado; rode install.sh novamente');
      return { port, password };
    },
    async isObsRunning() {
      return (await send({ cmd: 'is-obs-running' })).running;
    },
    async launchObs() {
      await send({ cmd: 'launch-obs' });
    },
    async quitObs() {
      await send({ cmd: 'quit-obs' });
    },
    async postProcess(path, meeting) {
      await send({ cmd: 'post-process', path, meeting });
    },
    async emit(event, data) {
      await send({ cmd: 'emit', event, data });
    },
    async cloudFlush() {
      await send({ cmd: 'cloud-flush' });
    },
    async rename(path, base) {
      return { path: (await send({ cmd: 'rename', path, base })).path };
    },
  };
}
