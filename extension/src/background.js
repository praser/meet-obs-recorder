import './detect.js';
import { createObsClient } from './obs-client.js';
import { createHostBridge } from './host-bridge.js';
import { createRecorder } from './recorder.js';

const SNAPSHOT_KEY = 'recorder';

const host = createHostBridge();

const notify = (message) =>
  chrome.notifications.create({ type: 'basic', iconUrl: chrome.runtime.getURL('icons/icon128.png'), title: 'Gravação do Meet', message });

// Restore state before handling any event: the worker may have been restarted mid-recording.
const ready = chrome.storage.session.get(SNAPSHOT_KEY).then((stored) =>
  createRecorder({
    obs: createObsClient(),
    host,
    notify,
    snapshot: stored[SNAPSHOT_KEY] ?? null,
    saveSnapshot: (snapshot) => chrome.storage.session.set({ [SNAPSHOT_KEY]: snapshot }),
  }),
);

chrome.runtime.onMessage.addListener((msg, sender) => {
  const tabId = sender.tab?.id;
  if (tabId === undefined) return;
  ready.then((rec) => {
    if (msg.type === 'in-call') rec.tabInCall(tabId, msg.room);
    else if (msg.type === 'left-call') rec.tabLeft(tabId);
    else if (msg.type === 'ping') rec.tabPing(tabId, msg.room);
  });
});

chrome.tabs.onRemoved.addListener((tabId) => ready.then((rec) => rec.tabLeft(tabId)));

chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (change.url && !MeetDetect.roomCodeFromUrl(change.url)) ready.then((rec) => rec.tabLeft(tabId));
});

chrome.alarms.create('check-timeouts', { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'check-timeouts') ready.then((rec) => rec.checkTimeouts());
});

// Reenvia eventos pendentes e retoma envios para a nuvem (sem cloud.env o ajudante não faz nada).
const cloudFlush = () => host.cloudFlush().catch(() => {});
chrome.alarms.create('cloud-flush', { periodInMinutes: 10 });
chrome.runtime.onStartup.addListener(cloudFlush);
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'cloud-flush') cloudFlush();
});
