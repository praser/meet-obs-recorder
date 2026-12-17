// Detects entering/leaving a Meet call and reports to the service worker.
(() => {
  const LEAVE_GRACE_MS = 2000;
  const PING_MS = 20_000;
  let inCall = false;
  let leaveTimer = null;
  let pingTimer = null;
  let scheduled = false;

  const send = (msg) => {
    try {
      chrome.runtime.sendMessage(msg).catch(() => {});
    } catch {
      // Extension reloaded: this content script is orphaned.
    }
  };

  function leave() {
    leaveTimer = null;
    inCall = false;
    clearInterval(pingTimer);
    send({ type: 'left-call' });
  }

  function check() {
    scheduled = false;
    if (MeetDetect.isInCall(document)) {
      clearTimeout(leaveTimer);
      leaveTimer = null;
      if (!inCall) {
        inCall = true;
        const room = MeetDetect.roomCodeFromUrl(location.href) ?? 'sem-codigo';
        send({ type: 'in-call', room });
        pingTimer = setInterval(() => send({ type: 'ping', room }), PING_MS);
      }
    } else if (inCall && !leaveTimer) {
      leaveTimer = setTimeout(leave, LEAVE_GRACE_MS);
    }
  }

  const scheduleCheck = () => {
    if (!scheduled) {
      scheduled = true;
      setTimeout(check, 250);
    }
  };

  new MutationObserver(scheduleCheck).observe(document.documentElement, { childList: true, subtree: true });
  setInterval(check, 1000);
  addEventListener('pagehide', () => {
    if (inCall) leave();
  });
  check();
})();
