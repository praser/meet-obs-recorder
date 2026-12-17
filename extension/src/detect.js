// Classic script: loaded as a content script and, in tests, through node:vm.
(function () {
  const LEAVE_LABELS = ['Sair da chamada', 'Leave call'];
  const ROOM_RE = /^https:\/\/meet\.google\.com\/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:[/?#]|$)/;

  globalThis.MeetDetect = {
    LEAVE_LABELS,
    isInCall(root) {
      return LEAVE_LABELS.some((label) => root.querySelector(`button[aria-label="${label}"]`) !== null);
    },
    roomCodeFromUrl(url) {
      const match = ROOM_RE.exec(url);
      return match ? match[1] : null;
    },
  };
})();
