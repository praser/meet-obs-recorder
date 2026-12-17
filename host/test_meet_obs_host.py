import io
import json
import subprocess
import tempfile
import os
import unittest
from pathlib import Path
from unittest import mock

import meet_obs_host as h


def fake_run(code=0):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code)

    run.calls = calls
    return run


class HostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "config.json"
        # Hermetic: HOME is a temp dir and anything that would reach the real cloud service fails loudly.
        self.home = self.dir / "home"
        self.home.mkdir()
        for patcher in (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(h.cloud, "spawn", side_effect=AssertionError("cloud.spawn real chamado")),
            mock.patch.object(h.cloud, "log_line", side_effect=AssertionError("cloud.log_line real chamado")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("MEET_CLOUD_CONFIG", None)

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, **values):
        base = {"server_enabled": True, "server_port": 4455, "server_password": "secret", "auth_required": True}
        base.update(values)
        self.config.write_text(json.dumps(base))

    def test_roundtrip_framing(self):
        buf = io.BytesIO()
        h.write_message(buf, {"cmd": "x", "texto": "reunião"})
        buf.seek(0)
        self.assertEqual(h.read_message(buf), {"cmd": "x", "texto": "reunião"})
        self.assertIsNone(h.read_message(buf))

    def test_get_config(self):
        self.write_config()
        resp = h.handle({"cmd": "get-config"}, config_path=self.config)
        self.assertEqual(resp, {"ok": True, "port": 4455, "password": "secret", "enabled": True})

    def test_get_config_no_auth(self):
        self.write_config(auth_required=False)
        resp = h.handle({"cmd": "get-config"}, config_path=self.config)
        self.assertEqual(resp["password"], "")

    def test_is_obs_running(self):
        self.assertEqual(h.handle({"cmd": "is-obs-running"}, config_path=self.config, run=fake_run(0)), {"ok": True, "running": True})
        self.assertEqual(h.handle({"cmd": "is-obs-running"}, config_path=self.config, run=fake_run(1)), {"ok": True, "running": False})

    def test_launch_obs_command(self):
        run = fake_run()
        self.assertEqual(h.handle({"cmd": "launch-obs"}, config_path=self.config, run=run), {"ok": True})
        self.assertEqual(run.calls[-1], ["open", "-g", "-a", "OBS", "--args", "--minimize-to-tray", "--disable-shutdown-check"])

    def make_sentinels(self):
        # config lives at <obs_dir>/plugin_config/obs-websocket/config.json
        obs_dir = self.dir / "obs-studio"
        self.config = obs_dir / "plugin_config/obs-websocket/config.json"
        self.config.parent.mkdir(parents=True)
        sentinel = obs_dir / ".sentinel"
        sentinel.mkdir()
        files = [sentinel / "run_aaa", sentinel / "run_bbb"]
        for f in files:
            f.touch()
        other = sentinel / "keep.txt"
        other.touch()
        return files, other

    def test_launch_clears_stale_sentinels_when_obs_not_running(self):
        files, other = self.make_sentinels()
        h.handle({"cmd": "launch-obs"}, config_path=self.config, run=fake_run(1))
        self.assertFalse(any(f.exists() for f in files))
        self.assertTrue(other.exists())

    def test_launch_keeps_sentinels_when_obs_running(self):
        files, _ = self.make_sentinels()
        h.handle({"cmd": "launch-obs"}, config_path=self.config, run=fake_run(0))
        self.assertTrue(all(f.exists() for f in files))

    def quit_run(self, osascript_code, running_for, stderr=""):
        """pgrep says OBS is running for the first `running_for` checks, then gone."""
        calls, checks = [], [0]

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "pgrep":
                checks[0] += 1
                return subprocess.CompletedProcess(argv, 0 if checks[0] <= running_for else 1)
            if argv[0] == "osascript":
                return subprocess.CompletedProcess(argv, osascript_code, "", stderr)
            return subprocess.CompletedProcess(argv, 0, "", "")

        run.calls = calls
        return run

    def quit(self, run):
        return h.handle({"cmd": "quit-obs"}, config_path=self.config, run=run, sleep=lambda s: None)

    def test_quit_obs_command(self):
        run = self.quit_run(0, running_for=0)
        self.assertEqual(self.quit(run), {"ok": True})
        self.assertEqual(run.calls[0], h.QUIT_SCRIPT)
        self.assertNotIn("pkill", [c[0] for c in run.calls])

    def test_quit_obs_user_canceled_but_exits(self):
        # OBS answers the quit event with -128 and then closes by itself.
        run = self.quit_run(1, running_for=3, stderr="OBS got an error: User canceled. (-128)")
        self.assertEqual(self.quit(run), {"ok": True})
        self.assertNotIn("pkill", [c[0] for c in run.calls])

    def test_quit_obs_falls_back_to_sigterm(self):
        run = self.quit_run(1, running_for=h.QUIT_WAIT_S + 2, stderr="(-128)")
        self.assertEqual(self.quit(run), {"ok": True})
        self.assertIn(["pkill", "-TERM", "-x", "OBS"], run.calls)

    def test_quit_obs_reports_when_obs_stays(self):
        run = self.quit_run(1, running_for=10_000, stderr="execution error: User canceled. (-128)")
        resp = self.quit(run)
        self.assertFalse(resp["ok"])
        self.assertIn("-128", resp["error"])

    def test_rename(self):
        src = self.dir / "2026-12-17_14-03-22.mkv"
        src.write_text("video")
        resp = h.handle({"cmd": "rename", "path": str(src), "base": "2026-12-17 14-03 Meet abc-defg-hij"}, config_path=self.config)
        target = self.dir / "2026-12-17 14-03 Meet abc-defg-hij.mkv"
        self.assertEqual(resp, {"ok": True, "path": str(target)})
        self.assertEqual(target.read_text(), "video")
        self.assertFalse(src.exists())

    def test_rename_collision(self):
        base = "2026-12-17 14-03 Meet abc-defg-hij"
        (self.dir / f"{base}.mkv").write_text("first")
        src = self.dir / "a.mkv"
        src.write_text("second")
        resp = h.handle({"cmd": "rename", "path": str(src), "base": base}, config_path=self.config)
        self.assertEqual(resp["path"], str(self.dir / f"{base} (2).mkv"))
        src2 = self.dir / "b.mkv"
        src2.write_text("third")
        resp = h.handle({"cmd": "rename", "path": str(src2), "base": base}, config_path=self.config)
        self.assertEqual(resp["path"], str(self.dir / f"{base} (3).mkv"))
        self.assertEqual((self.dir / f"{base}.mkv").read_text(), "first")

    def test_rename_missing_source(self):
        resp = h.handle({"cmd": "rename", "path": str(self.dir / "nope.mkv"), "base": "x"}, config_path=self.config)
        self.assertFalse(resp["ok"])

    def test_rename_rejects_path_separator_in_base(self):
        src = self.dir / "a.mkv"
        src.write_text("v")
        resp = h.handle({"cmd": "rename", "path": str(src), "base": "../evil"}, config_path=self.config)
        self.assertFalse(resp["ok"])
        self.assertTrue(src.exists())

    def test_post_process_spawns_detached(self):
        video = self.dir / "2026-12-17 14-03 Meet abc-defg-hij.mov"
        video.write_text("v")
        spawned = []
        resp = h.handle({"cmd": "post-process", "path": str(video)}, config_path=self.config,
                        popen=lambda argv, **kw: spawned.append((argv, kw)))
        self.assertEqual(resp, {"ok": True})
        argv, kw = spawned[0]
        self.assertEqual(argv, [str(Path(h.__file__).resolve().parents[1] / "transcribe.sh"), str(video)])
        self.assertTrue(kw["start_new_session"])

    def test_post_process_passes_meeting(self):
        video = self.dir / "v.mov"
        video.write_text("v")
        spawned = []
        meeting = {"id": "abc-defg-hij_2026", "room": "abc-defg-hij"}
        h.handle({"cmd": "post-process", "path": str(video), "meeting": meeting}, config_path=self.config,
                 popen=lambda argv, **kw: spawned.append(argv))
        self.assertEqual(spawned[0][2:4], ["--meeting-json", json.dumps(meeting)])

    def test_post_process_missing_file(self):
        resp = h.handle({"cmd": "post-process", "path": str(self.dir / "nope.mov")}, config_path=self.config,
                        popen=lambda *a, **k: self.fail("should not spawn"))
        self.assertFalse(resp["ok"])

    def test_emit_spawns_webhook_delivery(self):
        spawned = []
        resp = h.handle({"cmd": "emit", "event": "meeting.started", "data": {"x": 1}}, config_path=self.config,
                        spawn_emit=lambda event, data: spawned.append((event, data)))
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(spawned, [("meeting.started", {"x": 1})])

    def test_cloud_config_routes_emit_and_post_process(self):
        video = self.dir / "v.mov"
        video.write_text("v")
        cfg = {"url": "https://meet.example.com", "key": "mk_secret"}
        cloud_calls, logs = [], []
        kw = dict(config_path=self.config, load_cloud=lambda: cfg, log=logs.append,
                  spawn_cloud=lambda kind, args, stdin: cloud_calls.append((kind, args, stdin)),
                  popen=lambda *a, **k: self.fail("transcribe.sh não deve rodar"),
                  spawn_emit=lambda *a: self.fail("webhooks locais ignorados"))
        meeting = {"id": "m1", "room": "abc-defg-hij"}
        self.assertEqual(h.handle({"cmd": "emit", "event": "meeting.started", "data": {"x": 1}}, **kw), {"ok": True})
        self.assertEqual(h.handle({"cmd": "post-process", "path": str(video), "meeting": meeting}, **kw), {"ok": True})
        self.assertEqual(h.handle({"cmd": "cloud-flush"}, **kw), {"ok": True})
        self.assertEqual(cloud_calls, [
            ("event", ["meeting.started"], json.dumps({"x": 1})),
            ("upload", [str(video), "--meeting-json", json.dumps(meeting)], None),
            ("flush", [], None),
        ])
        self.assertNotIn("mk_secret", json.dumps(cloud_calls))
        self.assertEqual([m for m in logs if "cloud.env presente" in m],
                         ["cloud.env presente: webhooks.json e stt.env locais ignorados"])

    def test_cloud_post_process_missing_file(self):
        resp = h.handle({"cmd": "post-process", "path": str(self.dir / "nope.mov")}, config_path=self.config,
                        load_cloud=lambda: {"url": "https://x.example", "key": "k"}, log=lambda m: None,
                        spawn_cloud=lambda *a: self.fail("should not spawn"))
        self.assertFalse(resp["ok"])

    def test_cloud_config_error_is_reported_without_key(self):
        def bad():
            raise h.cloud.ConfigError("cloud.env legível por outros")
        resp = h.handle({"cmd": "emit", "event": "x", "data": {}}, config_path=self.config, load_cloud=bad)
        self.assertEqual(resp, {"ok": False, "error": "cloud.env legível por outros"})

    def test_without_cloud_config_unchanged(self):
        video = self.dir / "2026-12-17 14-03 Meet abc-defg-hij.mov"
        video.write_text("v")
        popen_calls, emits, spawn_calls = [], [], []
        kw = dict(config_path=self.config, load_cloud=lambda: None,
                  spawn_cloud=lambda *a: spawn_calls.append(a),
                  popen=lambda argv, **k: popen_calls.append(argv),
                  spawn_emit=lambda e, d: emits.append((e, d)))
        self.assertEqual(h.handle({"cmd": "emit", "event": "meeting.started", "data": {"x": 1}}, **kw), {"ok": True})
        self.assertEqual(h.handle({"cmd": "post-process", "path": str(video)}, **kw), {"ok": True})
        self.assertEqual(h.handle({"cmd": "cloud-flush"}, **kw), {"ok": True})
        self.assertEqual(emits, [("meeting.started", {"x": 1})])
        self.assertEqual(popen_calls, [[str(Path(h.__file__).resolve().parents[1] / "transcribe.sh"), str(video)]])
        self.assertEqual(spawn_calls, [])

    def test_real_looking_cloud_env_outside_temp_home_is_never_read(self):
        real = self.dir / "realhome/.config/meet-obs-recorder"
        real.mkdir(parents=True)
        env = real / "cloud.env"
        env.write_text("MEET_CLOUD_URL=https://prod.example\nMEET_CLOUD_KEY=mk_prod\n")
        os.chmod(env, 0o600)
        self.assertEqual(h.cloud.config_path(), self.home / ".config/meet-obs-recorder/cloud.env")
        emits = []
        resp = h.handle({"cmd": "emit", "event": "meeting.started", "data": {}}, config_path=self.config,
                        spawn_emit=lambda e, d: emits.append(e))  # defaults: load_cloud, spawn_cloud, log
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(emits, ["meeting.started"])  # no cloud routing, no real spawn

    def test_unknown_command(self):
        resp = h.handle({"cmd": "format-disk"}, config_path=self.config)
        self.assertFalse(resp["ok"])


if __name__ == "__main__":
    unittest.main()
