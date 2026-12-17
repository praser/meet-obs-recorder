# Meet → OBS Recorder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Chrome extension + native host that make OBS record every Google Meet call automatically, opening OBS when needed.

**Architecture:** A content script detects the in-call state on `meet.google.com` and reports to an MV3 service worker. The worker runs a state machine that talks to OBS over obs-websocket v5 and to a Python native messaging host that launches/quits OBS, reads the websocket config and renames the final file. `install.sh` wires the host into Chrome and enables the OBS websocket server.

**Tech Stack:** Chrome Manifest V3 (plain JS, no bundler, no npm deps), `node --test` (Node 24) for JS tests, Python 3 stdlib + `unittest` for the host, zsh for the installer.

**Spec:** `docs/superpowers/specs/2026-12-17-meet-obs-recorder-design.md`

## Global Constraints

- macOS, Google Chrome, OBS 33.0.2 with built-in obs-websocket v5 (rpcVersion 1), port from OBS config (today 4455).
- OBS websocket config: `~/Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json` (keys `server_enabled`, `server_port`, `server_password`, `auth_required`).
- Scene name: `Reunião` (exact).
- File name: `AAAA-MM-DD HH-MM Meet <room-code>.<ext>`, local time of recording start, same folder OBS wrote to, extension kept.
- Leave is confirmed only after 2 s without the leave button. OBS connect retries for up to 20 s after launch.
- OBS is quit only if the automation launched it, and only after `StopRecord` returned.
- A recording already active when a call starts is "manual": never stop, rename or quit for it.
- Native host name: `dev.local.meet_obs_recorder`. No third-party dependencies anywhere.
- All user-facing notification text in Portuguese.

## Review Focus

1. **Service worker killed mid-recording** (MV3 idles workers): state must be restored from `chrome.storage.session` and the call end must still stop, rename and quit. → test in Task 3 (`restores from snapshot and stops`), wiring in Task 5.
2. **Leaving and rejoining fast / new call while stopping**: the first recording finishes cleanly and a new one starts; nothing is lost. → Task 3 (`in-call during stopping starts a new recording after stop`).
3. **Tab closed, navigated away or crashed without clicking Sair**: recording stops (tab removal, URL change, or no ping for 60 s). → Task 3 (`ping timeout counts as leave`), Task 5 wiring.
4. **OBS closed by the user during a recording**: stop fails; user gets a notification, state returns to `idle`, no exception escapes. → Task 3 (`stop failure notifies and resets`).
5. **Rename target already exists** (two calls in the same minute in the same room): add ` (2)`, ` (3)`… never overwrite. → Task 4 (`test_rename_collision`).

---

### Task 1: Pure helpers — call detection and file name

**Files:**
- Create: `extension/src/detect.js`, `extension/src/filename.js`
- Test: `extension/test/detect.test.mjs`, `extension/test/filename.test.mjs`
- Create: `package.json` (`{"type":"module","scripts":{"test":"node --test extension/test/"}}`, private, no deps)

**Interfaces:**
- Produces (`detect.js`, classic script — sets `globalThis.MeetDetect` and, when `module` exists, `module.exports`; the test loads it via `createRequire`):
  - `MeetDetect.LEAVE_LABELS: string[]` = `["Sair da chamada", "Leave call"]`
  - `MeetDetect.isInCall(root: {querySelector(sel): Element|null}) -> boolean` — true if any `button[aria-label="<label>"]` exists for a label in the list.
  - `MeetDetect.roomCodeFromUrl(url: string) -> string|null` — matches `^https://meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:[/?#]|$)`.
- Produces (`filename.js`, ES module): `formatRecordingName(date: Date, room: string) -> string` (no extension).

- [ ] **Step 1: Write failing tests**
  - `isInCall` with fake root returning element for `button[aria-label="Sair da chamada"]` → true; for `"Leave call"` → true; returning null for all → false.
  - `roomCodeFromUrl("https://meet.google.com/abc-defg-hij?authuser=0")` → `"abc-defg-hij"`; `"https://meet.google.com/"` → null; `"https://meet.google.com/landing"` → null; `"https://evil.com/meet.google.com/abc-defg-hij"` → null.
  - `formatRecordingName(new Date(2026, 11, 17, 14, 3), "abc-defg-hij")` → `"2026-12-17 14-03 Meet abc-defg-hij"`; single-digit month/hour are zero-padded.
- [ ] **Step 2:** `npm test` → FAIL (modules missing).
- [ ] **Step 3:** Implement both files.
- [ ] **Step 4:** `npm test` → PASS.
- [ ] **Step 5:** `git init` already done; commit `feat: detecção de chamada e nome do arquivo`.

### Task 2: obs-websocket v5 client

**Files:**
- Create: `extension/src/obs-client.js` (ES module)
- Test: `extension/test/obs-client.test.mjs`

**Interfaces:**
- Produces: `createObsClient({ WebSocketImpl = globalThis.WebSocket } = {}) -> { connect({port: number, password: string}) -> Promise<void>, call(requestType: string, requestData?: object) -> Promise<object>, disconnect() -> void, onClose(cb: () => void) -> void, get connected(): boolean }`
- Protocol: connect to `ws://127.0.0.1:<port>`; on op 0 (Hello) send op 1 Identify `{rpcVersion: 1, authentication?}`; resolve on op 2. Auth when `d.authentication` present: `base64(sha256(base64(sha256(password + salt)) + challenge))` using `crypto.subtle`. Requests: op 6 `{requestType, requestId, requestData}`; response op 7 matched by `requestId`; reject with `Error(comment || code)` when `requestStatus.result === false`, else resolve `responseData ?? {}`. Socket close/error rejects connect and all pending calls. Connect timeout 3 s.

- [ ] **Step 1: Write failing tests** with a `FakeWebSocket` class (records `send`, test drives `onopen/onmessage/onclose`):
  - `identifies without auth` — Hello without `authentication` → sent Identify has no `authentication`, `connect()` resolves after op 2.
  - `computes auth string` — Hello with `{challenge:"c", salt:"s"}`, password `"p"` → `authentication` equals value computed in the test with `node:crypto` using the formula above.
  - `call resolves responseData` / `call rejects on failure status` (`{result:false, code:600, comment:"No source"}` → rejects with message `"No source"`).
  - `close rejects pending calls` and `onClose` callback fires.
  - `connect rejects when socket closes before Identified`.
- [ ] **Step 2:** `npm test` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `npm test` → PASS.
- [ ] **Step 5:** Commit `feat: cliente obs-websocket v5`.

### Task 3: Recorder state machine

**Files:**
- Create: `extension/src/recorder.js` (ES module)
- Test: `extension/test/recorder.test.mjs`

**Interfaces:**
- Consumes: Task 1 `formatRecordingName`; an `obs` object shaped like Task 2's client (tests use a fake).
- Produces: `createRecorder({ obs, host, notify, now = () => new Date(), sleep = ms => new Promise(r => setTimeout(r, ms)), saveSnapshot = async () => {}, snapshot = null }) -> { tabInCall(tabId: number, room: string) -> Promise<void>, tabPing(tabId: number) -> void, tabLeft(tabId: number) -> Promise<void>, checkTimeouts() -> Promise<void>, get state(): 'idle'|'starting'|'recording'|'stopping', idle() -> Promise<void> }`
  - `host`: `{ getConfig() -> Promise<{port, password}>, isObsRunning() -> Promise<boolean>, launchObs() -> Promise<void>, quitObs() -> Promise<void>, rename(path: string, base: string) -> Promise<{path: string}> }`
  - `notify(message: string) -> void`
  - Snapshot (persisted on every transition, plain JSON): `{ state, mode: 'auto'|'manual'|null, launchedByUs, startedAt: ISO string|null, room, tabs: {[tabId]: lastPingMs} }`. `idle()` resolves when no transition is in flight (for tests).
- Rules:
  - Start when the tab set goes from empty to non-empty. Sequence: `getConfig` → `obs.connect`; on failure: `launchedByUs = !(await isObsRunning())`, `launchObs()` if not running, retry connect every 1 s until 20 s, then notify `"Não foi possível conectar ao OBS. A reunião não está sendo gravada."` and go `idle`. Then `GetRecordStatus`; `outputActive` → mode `manual`, state `recording`. Else `GetSceneList`; if a scene named `Reunião` exists `SetCurrentProgramScene({sceneName:"Reunião"})`, otherwise notify `"Cena \"Reunião\" não encontrada no OBS; gravando a cena atual."`. `StartRecord`, mode `auto`, `startedAt = now()`.
  - Stop when the tab set becomes empty while `recording`. Mode `manual` → just `idle` (no OBS calls). Mode `auto` → `StopRecord` → `host.rename(outputPath, formatRecordingName(startedAt, room))` → if `launchedByUs`: `obs.disconnect()`, `host.quitObs()`. Any failure: notify `"Falha ao finalizar a gravação: <mensagem>"` and go `idle`.
  - Events during `starting`/`stopping` only update the tab set; when the transition ends, re-evaluate (start if tabs non-empty and idle, stop if empty and recording).
  - `checkTimeouts()` removes tabs whose last ping is older than 60 s, then re-evaluates.

- [ ] **Step 1: Write failing tests** (fake obs records calls and returns scripted responses; fake `sleep` resolves immediately; fake clock):
  - `starts recording with Reunião scene when OBS already open` — calls in order `GetRecordStatus, GetSceneList, SetCurrentProgramScene, StartRecord`; `launchObs` not called.
  - `launches OBS when connect fails, and quits it after stop` — first connect rejects, `isObsRunning` false → `launchObs` called; after `tabLeft` → `StopRecord`, `rename(outputPath, "2026-12-17 14-03 Meet abc-defg-hij")`, `quitObs` called.
  - `does not quit OBS it did not open`.
  - `gives up after 20 s and notifies` — connect always rejects → notify with the exact text, state `idle`.
  - `missing scene notifies and still records`.
  - `manual recording is left untouched` — `outputActive: true` → no `StartRecord`; on leave no `StopRecord`, no rename, no quit.
  - `two tabs: stops only when both left`.
  - `in-call during stopping starts a new recording after stop` (Review Focus 2).
  - `ping timeout counts as leave` (Review Focus 3).
  - `stop failure notifies and resets` — `StopRecord` rejects → notify `"Falha ao finalizar a gravação: …"`, state `idle` (Review Focus 4).
  - `restores from snapshot and stops` — recorder created with a `recording/auto/launchedByUs` snapshot and one tab; `tabLeft` → reconnects via `getConfig`+`connect`, then `StopRecord`, rename, quit (Review Focus 1).
- [ ] **Step 2:** `npm test` → FAIL.
- [ ] **Step 3:** Implement. Serialize transitions with a single promise chain.
- [ ] **Step 4:** `npm test` → PASS.
- [ ] **Step 5:** Commit `feat: máquina de estados da gravação`.

### Task 4: Native messaging host

**Files:**
- Create: `host/meet_obs_host.py`
- Test: `host/test_meet_obs_host.py`

**Interfaces:**
- Protocol: stdin/stdout, 4-byte little-endian length prefix + UTF-8 JSON; one request, one response, exit.
- Produces (Python):
  - `read_message(stream) -> dict | None`, `write_message(stream, obj: dict) -> None`
  - `handle(msg: dict, *, config_path: Path, run=subprocess.run) -> dict` — responses `{"ok": True, ...}` or `{"ok": False, "error": str}`; unknown command → `ok: False`.
  - Commands (`msg["cmd"]`):
    - `get-config` → `{"ok", "port", "password", "enabled"}` from the config file (`password` is `""` when `auth_required` is false).
    - `is-obs-running` → `{"ok", "running"}` via `pgrep -x OBS` exit code.
    - `launch-obs` → runs `["open", "-g", "-a", "OBS", "--args", "--minimize-to-tray", "--disable-shutdown-check"]`.
    - `quit-obs` → runs `["osascript", "-e", 'quit app "OBS"']`.
    - `rename` `{path, base}` → new name `base + original suffix` in the same directory; if taken, `base (2)`, `base (3)`…; returns `{"ok", "path"}`. Missing source → `ok: False`.
  - `main()` uses the real config path from Global Constraints.

- [ ] **Step 1: Write failing tests:** `test_roundtrip_framing` (BytesIO), `test_get_config` (temp file with port 4455/password), `test_get_config_no_auth`, `test_is_obs_running` (fake `run` returning code 0 / 1), `test_launch_obs_command` and `test_quit_obs_command` (assert exact argv), `test_rename` (`.../2026-12-17_14-03-22.mkv` → `2026-12-17 14-03 Meet abc-defg-hij.mkv`), `test_rename_collision` (target exists → ` (2)`; both exist → ` (3)`), `test_unknown_command`.
- [ ] **Step 2:** `python3 -m unittest discover -s host` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command → PASS.
- [ ] **Step 5:** Commit `feat: native host para abrir/fechar OBS e renomear`.

### Task 5: Extension wiring (manifest, content script, service worker)

**Files:**
- Create: `extension/manifest.json`, `extension/src/content.js`, `extension/src/background.js`, `extension/src/host-bridge.js`, `extension/icons/icon128.png` (simple generated icon), `scripts/extension-id.mjs`
- Test: `extension/test/host-bridge.test.mjs`

**Interfaces:**
- Consumes: Task 1 `MeetDetect`, Task 2 `createObsClient`, Task 3 `createRecorder`, Task 4 commands.
- Produces:
  - `createHostBridge(sendNativeMessage = (name, msg) => chrome.runtime.sendNativeMessage(name, msg))` → the `host` interface of Task 3; throws `Error(resp.error)` when `ok` is false.
  - Message protocol content → worker: `{type: "in-call", room}`, `{type: "left-call"}`, `{type: "ping"}` (worker reads `sender.tab.id`).
  - `scripts/extension-id.mjs <manifest.json>` prints the extension ID derived from `manifest.key` (sha256 of the DER public key, first 32 hex chars mapped `0-f → a-p`).
- Manifest: MV3, name "Meet → OBS Recorder", `key` = base64 DER public key of an RSA-2048 pair generated once with `openssl` (commit only the public key; discard private), `permissions: ["nativeMessaging", "notifications", "tabs", "storage", "alarms"]`, `background: {service_worker: "src/background.js", type: "module"}`, content script `["src/detect.js", "src/content.js"]` on `https://meet.google.com/*`, `run_at: document_idle`.
- `content.js`: MutationObserver on `document.body` + 1 s interval; sends `in-call` on transition false→true; sends `left-call` after 2 s continuously false; `ping` every 20 s while in call; on `pagehide` sends `left-call`.
- `background.js`: builds the recorder with `chrome.storage.session` snapshot (read at startup before handling messages), `notify` via `chrome.notifications.create` (title "Gravação do Meet"), routes messages; `tabs.onRemoved` → `tabLeft`; `tabs.onUpdated` with a `url` that has no room code → `tabLeft`; `chrome.alarms` every 1 min → `checkTimeouts()`.

- [ ] **Step 1: Write failing tests** for `createHostBridge`: maps each method to the exact `{cmd}` and native host name `dev.local.meet_obs_recorder`; rejects with host's error text. Add a test that `scripts/extension-id.mjs` on a fixture key returns 32 chars in `[a-p]`.
- [ ] **Step 2:** `npm test` → FAIL.
- [ ] **Step 3:** Implement the files listed above.
- [ ] **Step 4:** `npm test` → PASS; load `extension/` in `chrome://extensions` (developer mode) and confirm no errors on the extension card and the shown ID equals `node scripts/extension-id.mjs extension/manifest.json`.
- [ ] **Step 5:** Commit `feat: extensão do Chrome`.

### Task 6: Installer and README

**Files:**
- Create: `install.sh`, `README.md`
- Test: `tests/install.test.sh`

**Interfaces:**
- Consumes: Task 4 host, Task 5 `scripts/extension-id.mjs`.
- `install.sh` (zsh, `set -euo pipefail`, idempotent, respects `$HOME`):
  1. If `pgrep -x OBS` succeeds: print "Feche o OBS e rode de novo." and exit 1.
  2. In the obs-websocket config: set `server_enabled: true`; if `server_password` is empty, generate a 16-char random one and set `auth_required: true`; keep everything else.
  3. Write `host/meet-obs-host` launcher: shebang with absolute path of `command -v python3`, executes `meet_obs_host.py` by absolute path; `chmod +x`.
  4. Write `$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts/dev.local.meet_obs_recorder.json` with `name`, `description`, absolute `path` to the launcher, `type: "stdio"`, `allowed_origins: ["chrome-extension://<ID>/"]`.
  5. Print next steps (load extension, create scene "Reunião").
- README (Portuguese): what it does, install, loading the extension, creating the "Reunião" scene (macOS Screen Capture of the display or Chrome window with audio + Mic/Aux), troubleshooting (notifications, `chrome://extensions` service worker console), known limitation (first ~3–5 s lost when OBS has to open; recording consent is the user's responsibility).

- [ ] **Step 1: Write failing test** `tests/install.test.sh`: temp `HOME` with a fake OBS config (`server_enabled:false`, password set) and a fake `pgrep` on `PATH` returning 1 → after run: config has `server_enabled: true` and same password; host manifest exists with origin `chrome-extension://<ID>/` matching `extension-id.mjs`; launcher is executable. Second run succeeds and changes nothing (compare checksums). With fake `pgrep` returning 0 → exit 1.
- [ ] **Step 2:** `zsh tests/install.test.sh` → FAIL.
- [ ] **Step 3:** Implement `install.sh` and write README.
- [ ] **Step 4:** `zsh tests/install.test.sh` → PASS; add `"test:all": "npm test && python3 -m unittest discover -s host && zsh tests/install.test.sh"` to `package.json` and run it → PASS.
- [ ] **Step 5:** Commit `feat: instalador e README`.

### Task 7: Real install and end-to-end check

**Files:** none new (fixes go to the owning task's files).

- [ ] **Step 1:** With OBS closed, run `./install.sh` for real; load the extension; create scene "Reunião" in OBS (guided by README), close OBS.
- [ ] **Step 2:** Confirm the leave button labels in the live Meet UI (inspect `aria-label`); update `LEAVE_LABELS` + test if different.
- [ ] **Step 3:** Scenario checks with a test meeting (meet.new), each verified by a file in the OBS recordings folder with the expected name and playable content:
  - OBS closed → join: OBS opens, records; leave: file renamed, OBS quits.
  - OBS already open → join/leave: records, OBS stays open.
  - Waiting room only (don't join) → nothing recorded.
  - Close the tab mid-call → recording stops within ~3 s.
  - Manual recording running → join/leave: untouched.
- [ ] **Step 4:** `npm run test:all` → PASS. Commit any fixes.
