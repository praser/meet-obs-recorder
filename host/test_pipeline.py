import os
import tempfile
import unittest
from pathlib import Path

import pipeline as p

MEETING = {"id": "abc-defg-hij_2026-12-17T14:03:22-03:00", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"}


class FakeSteps:
    def __init__(self, language="pt", detected="portuguese", fail=None, upload_fail=()):
        self.language, self.detected, self.fail, self.upload_fail = language, detected, fail, set(upload_fail)
        self.calls = []

    def extract_audio(self, video, audio):
        self.calls.append("extract")
        if self.fail == "extract":
            raise RuntimeError("ffmpeg quebrou")
        Path(audio).write_text("audio")

    def detect_language(self, audio):
        self.calls.append("detect")
        return self.detected

    def transcribe(self, audio, part, language):
        self.calls.append(("transcribe", language))
        if self.fail == "transcribe":
            raise RuntimeError("HTTP 502")
        Path(part).write_text("Olá.\n")

    def upload(self, path):
        name = Path(path).suffix
        self.calls.append(("upload", name))
        if name in self.upload_fail:
            raise RuntimeError("AccessDenied")
        return f"https://s3/{Path(path).name}?sig"


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "2026-12-17 14-03 Meet abc-defg-hij (2).mov"
        self.video.write_text("video")
        self.base = self.video.with_suffix("")
        self.events, self.notes = [], []

    def tearDown(self):
        self.tmp.cleanup()

    def run_pipeline(self, steps, *, stt=None, storage=True, meeting=MEETING):
        stt = {"STT_LANGUAGE": "", "STT_MODEL": "m", **(stt or {})}
        return p.run(str(self.video), meeting, stt=stt, steps=steps, storage_enabled=storage,
                     emit=lambda e, d: self.events.append((e, d)), notify=self.notes.append)

    def names(self):
        return [e for e, _ in self.events]

    def test_happy_path_events_urls_and_language(self):
        steps = FakeSteps()
        self.assertEqual(self.run_pipeline(steps), 0)
        self.assertEqual(self.names(), [
            "audio_extraction.started", "audio_extraction.finished",
            "transcription.started", "transcription.finished",
            "upload.started", "upload.finished", "upload.started", "upload.finished", "upload.started", "upload.finished",
            "processing.finished"])
        self.assertEqual([c for c in steps.calls if c[0] == "upload"], [("upload", ".m4a"), ("upload", ".txt"), ("upload", ".mov")])
        final = self.events[-1][1]
        self.assertEqual(final["meeting"], MEETING)
        self.assertEqual(final["transcription"], {"language": "pt", "model": "m"})
        self.assertEqual(final["files"]["video"], {"path": str(self.video), "url": f"https://s3/{self.video.name}?sig"})
        self.assertTrue(final["files"]["transcript"]["url"].startswith("https://s3/"))
        self.assertEqual(self.events[4][1]["upload"], {"file": "audio"})
        self.assertIn(("transcribe", "pt"), steps.calls)
        self.assertEqual(Path(f"{self.base}.txt").read_text(), "Olá.\n")
        self.assertEqual(self.notes, [f"Transcrição pronta: {self.base.name}"])

    def test_fixed_language_skips_detection(self):
        steps = FakeSteps()
        self.run_pipeline(steps, stt={"STT_LANGUAGE": "en"})
        self.assertNotIn("detect", steps.calls)
        self.assertIn(("transcribe", "en"), steps.calls)
        self.assertEqual(self.events[-1][1]["transcription"]["language"], "en")

    def test_unknown_detection_reports_null_and_lets_service_detect(self):
        steps = FakeSteps(detected=None)
        self.run_pipeline(steps)
        self.assertIn(("transcribe", None), steps.calls)
        self.assertIsNone(self.events[-1][1]["transcription"]["language"])

    def test_unmapped_detected_language_is_reported_but_not_sent(self):
        steps = FakeSteps(detected="slovak")
        self.assertEqual(self.run_pipeline(steps), 0)
        self.assertIn(("transcribe", None), steps.calls)
        self.assertEqual(self.events[-1][1]["transcription"]["language"], "slovak")

    def test_stream_error_does_not_hang(self):
        import os, stat, subprocess, time
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text('#!/bin/sh\nprintf \'data: {"type":"error","message":"boom"}\\n\\n\'\nexec sleep 30\n')
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}:{old}"
        try:
            steps = p.Steps({**p.STT_DEFAULTS}, None, lambda m: None)
            audio = Path(self.tmp.name) / "a.m4a"
            audio.write_text("a")
            start = time.monotonic()
            with self.assertRaises(RuntimeError):
                steps.transcribe(str(audio), str(Path(self.tmp.name) / "a.txt.part"), "pt")
            self.assertLess(time.monotonic() - start, 10)
        finally:
            os.environ["PATH"] = old

    def test_extraction_failure(self):
        steps = FakeSteps(fail="extract")
        self.assertEqual(self.run_pipeline(steps), 1)
        self.assertEqual(self.names(), ["audio_extraction.started", "audio_extraction.failed"])
        self.assertEqual(self.events[-1][1]["error"], {"message": "ffmpeg quebrou"})
        self.assertIn("ffmpeg quebrou", Path(f"{self.base}.log").read_text())
        self.assertEqual(self.notes, [f"Falha na transcrição: {self.base.name}"])

    def test_transcription_failure_no_uploads(self):
        steps = FakeSteps(fail="transcribe")
        self.assertEqual(self.run_pipeline(steps), 1)
        self.assertEqual(self.names()[-1], "transcription.failed")
        self.assertNotIn("upload.started", self.names())
        self.assertFalse(Path(f"{self.base}.txt").exists())
        self.assertFalse(Path(f"{self.base}.txt.part").exists())

    def test_upload_failure_continues(self):
        steps = FakeSteps(upload_fail={".txt"})
        self.assertEqual(self.run_pipeline(steps), 0)
        failed = [d for e, d in self.events if e == "upload.failed"]
        self.assertEqual(failed[0]["upload"], {"file": "transcript"})
        self.assertEqual(failed[0]["error"], {"message": "AccessDenied"})
        final = self.events[-1][1]
        self.assertIsNone(final["files"]["transcript"]["url"])
        self.assertIsNotNone(final["files"]["video"]["url"])

    def test_without_storage_no_uploads(self):
        self.run_pipeline(FakeSteps(), storage=False)
        self.assertNotIn("upload.started", self.names())
        self.assertIsNone(self.events[-1][1]["files"]["video"]["url"])
        self.assertEqual(self.names()[-1], "processing.finished")

    def test_existing_transcript_does_nothing(self):
        Path(f"{self.base}.txt").write_text("já")
        steps = FakeSteps()
        self.assertEqual(self.run_pipeline(steps), 0)
        self.assertEqual((self.events, steps.calls), ([], []))

    def test_meeting_from_filename(self):
        self.assertEqual(p.meeting_from_filename(str(self.video)),
                         {"id": "abc-defg-hij_2026-12-17T14:03", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"})
        self.assertIsNone(p.meeting_from_filename("/x/Hey-Buddy-standup.mp4"))

    def test_language_code(self):
        self.assertEqual(p.language_code("portuguese"), "pt")
        self.assertEqual(p.language_code("English"), "en")
        self.assertEqual(p.language_code("pt"), "pt")
        self.assertEqual(p.language_code("klingon"), "klingon")
        self.assertIsNone(p.language_code(None))
        self.assertIsNone(p.language_code(""))

    def test_load_stt_config_rules(self):
        cfg = Path(self.tmp.name) / "stt.env"
        cfg.write_text('# c\nSTT_URL=https://x/v1\nSTT_MODEL="whisper-1"\nSTT_API_KEY=sk-1   # comentário\nOTHER=1\n')
        c = p.load_stt_config({"STT_MODEL": "env-model"}, cfg)
        self.assertEqual(c["STT_URL"], "https://x/v1")
        self.assertEqual(c["STT_MODEL"], "env-model")
        self.assertEqual(c["STT_API_KEY"], "sk-1")
        self.assertEqual(c["STT_STREAM"], "true")
        self.assertNotIn("OTHER", c)
        d = p.load_stt_config({}, Path(self.tmp.name) / "missing.env")
        self.assertEqual(d["STT_URL"], "https://stt.praser.nl/v1/audio/transcriptions")

    # ---------- extra STT headers ----------

    def test_parse_headers_valid(self):
        self.assertEqual(p.parse_headers(""), {})
        self.assertEqual(p.parse_headers("  "), {})
        self.assertEqual(p.parse_headers('{"CF-Access-Client-Id": "id-1", "X-Y": "v"}'),
                         {"CF-Access-Client-Id": "id-1", "X-Y": "v"})

    def test_parse_headers_rejects_without_echoing_values(self):
        bad = ['{"Host": "x"}', '{"content-LENGTH": "1"}', '{"Transfer-Encoding": "x"}', '{"connection": "x"}',
               '{"Content-Type": "x"}', '{"authorization": "Bearer SEGREDO"}', '{"Bad Name": "SEGREDO"}',
               '{"": "SEGREDO"}', '{"X": "a\\nb SEGREDO"}', '{"X": "a\\rb SEGREDO"}', '{"X": "a\\u0000b SEGREDO"}',
               '{"X": 1}', '["SEGREDO"]', '{"X": "SEGREDO"', 'SEGREDO']
        for text in bad:
            with self.assertRaises(ValueError, msg=text) as ctx:
                p.parse_headers(text)
            self.assertNotIn("SEGREDO", str(ctx.exception), text)

    def test_load_stt_config_headers_from_file_and_env(self):
        cfg = Path(self.tmp.name) / "stt.env"
        cfg.write_text('STT_HEADERS={"CF-Access-Client-Id": "id # 1", "CF-Access-Client-Secret": "s"}   # nota\n')
        c = p.load_stt_config({}, cfg)
        self.assertEqual(c["STT_HEADERS"], {"CF-Access-Client-Id": "id # 1", "CF-Access-Client-Secret": "s"})
        c = p.load_stt_config({"STT_HEADERS": '{"A": "b"}'}, cfg)
        self.assertEqual(c["STT_HEADERS"], {"A": "b"})
        c = p.load_stt_config({}, Path(self.tmp.name) / "missing.env")
        self.assertEqual(c["STT_HEADERS"], {})
        cfg.write_text("STT_HEADERS='{\"A\": \"b\"}'\n")
        self.assertEqual(p.load_stt_config({}, cfg)["STT_HEADERS"], {"A": "b"})

    def test_load_stt_config_bad_headers_fails_clearly(self):
        cfg = Path(self.tmp.name) / "stt.env"
        cfg.write_text('STT_HEADERS={"Host": "SEGREDO"}\n')
        with self.assertRaises(ValueError) as ctx:
            p.load_stt_config({}, cfg)
        self.assertIn("STT_HEADERS", str(ctx.exception))
        self.assertNotIn("SEGREDO", str(ctx.exception))
        with self.assertRaises(ValueError):
            p.load_stt_config({"STT_HEADERS": "{ruim"}, Path(self.tmp.name) / "missing.env")

    def test_header_file_has_key_and_extras_0600_not_in_argv(self):
        import stat
        stt = {**p.STT_DEFAULTS, "STT_API_KEY": "sk-segredo", "STT_HEADERS": {"CF-Access-Client-Id": "idv", "CF-Access-Client-Secret": "csv"}}
        steps = p.Steps(stt, None, lambda m: None)
        seen = {}

        def fn(header_file, config_file):
            seen["mode"] = stat.S_IMODE(os.stat(header_file).st_mode)
            seen["text"] = Path(header_file).read_text()
            seen["argv"] = steps._curl_args("/a.m4a", header_file, config_file)
            seen["file"] = header_file
        steps._with_auth(fn)
        self.assertEqual(seen["mode"], 0o600)
        self.assertEqual(seen["text"].splitlines(), ["Authorization: Bearer sk-segredo",
                                                     "CF-Access-Client-Id: idv", "CF-Access-Client-Secret: csv"])
        for secret in ("sk-segredo", "idv", "csv"):
            self.assertNotIn(secret, " ".join(seen["argv"]))
        self.assertIn(f"@{seen['file']}", seen["argv"])
        self.assertFalse(os.path.exists(seen["file"]))

    def test_header_file_created_with_only_extras_and_not_without_any(self):
        steps = p.Steps({**p.STT_DEFAULTS, "STT_HEADERS": {"X-A": "1"}}, None, lambda m: None)
        got = []
        steps._with_auth(lambda h, k: got.append(Path(h).read_text()))
        self.assertEqual(got, ["X-A: 1\n"])
        none = []
        p.Steps({**p.STT_DEFAULTS}, None, lambda m: None)._with_auth(lambda h, k: none.append(h))
        self.assertEqual(none, [None])

    def test_steps_refuse_invalid_headers_without_echo(self):
        steps = p.Steps({**p.STT_DEFAULTS, "STT_HEADERS": {"X": "a\nb SEGREDO"}}, None, lambda m: None)
        with self.assertRaises(ValueError) as ctx:
            steps._with_auth(lambda h, k: None)
        self.assertNotIn("SEGREDO", str(ctx.exception))

    def test_curl_args_hardening(self):
        args = p.Steps({**p.STT_DEFAULTS}, None, lambda m: None)._curl_args("/a.m4a", None, "/cfg")
        self.assertEqual(args[:2], ["curl", "-q"])
        self.assertIn("-g", args)
        self.assertEqual(args[args.index("--connect-timeout") + 1], "10")
        self.assertEqual(args[args.index("--max-time") + 1], "7200")
        self.assertEqual(args[args.index("--speed-limit") + 1], "1")
        self.assertEqual(args[args.index("--speed-time") + 1], "300")
        self.assertNotIn("--noproxy", args)
        own = p.Steps({**p.STT_DEFAULTS, "STT_MAX_TIME": "99", "STT_NOPROXY": True}, None, lambda m: None)
        args = own._curl_args("/a.m4a", None, "/cfg")
        self.assertEqual(args[args.index("--max-time") + 1], "99")
        self.assertEqual(args[args.index("--noproxy") + 1], "*")

    def test_main_bad_headers_returns_2_and_notifies_without_values(self):
        import io, contextlib
        cfg = Path(self.tmp.name) / "stt.env"
        cfg.write_text('STT_HEADERS={"Host": "SEGREDO"}\n')
        notes, old, old_notify = [], os.environ.get("STT_CONFIG"), p.notify
        os.environ["STT_CONFIG"] = str(cfg)
        p.notify = notes.append
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                self.assertEqual(p.main(["transcribe", str(self.video)]), 2)
        finally:
            p.notify = old_notify
            if old is None:
                del os.environ["STT_CONFIG"]
            else:
                os.environ["STT_CONFIG"] = old
        self.assertEqual(len(notes), 1)
        self.assertIn("STT_HEADERS", notes[0])
        self.assertNotIn("SEGREDO", notes[0] + err.getvalue())

    def test_curl_args_resolve_and_proto(self):
        steps = p.Steps({**p.STT_DEFAULTS, "STT_RESOLVE": "stt.example:443:[2001:db8::1]", "STT_PROTO": "=https"},
                        None, lambda m: None)
        args = steps._curl_args("/a.m4a", None, "/cfg")
        self.assertEqual(args[args.index("--resolve") + 1], "stt.example:443:[2001:db8::1]")
        self.assertEqual(args[args.index("--proto") + 1], "=https")
        self.assertNotIn("-L", args)
        plain = p.Steps({**p.STT_DEFAULTS}, None, lambda m: None)._curl_args("/a.m4a", None, "/cfg")
        self.assertNotIn("--resolve", plain)
        self.assertNotIn("--proto", plain)


if __name__ == "__main__":
    unittest.main()


class CurlHardeningTest(unittest.TestCase):
    """Final review: no curl -F text fields (file exfiltration), URL kept out of argv, scrubbed env."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_text_fields_use_form_string_never_F(self):
        stt = {**p.STT_DEFAULTS, "STT_MODEL": "@/proc/self/environ"}
        args = p.Steps(stt, None, lambda m: None)._curl_args("/a.m4a", None, "/cfg")
        self.assertEqual(args[args.index("--form-string") + 1], "model=@/proc/self/environ")
        self.assertNotIn("-F", [a for i, a in enumerate(args) if i + 1 < len(args) and args[i + 1].startswith("model=")])
        f_values = [args[i + 1] for i, a in enumerate(args) if a == "-F"]
        self.assertEqual(f_values, ["file=@/a.m4a"])

    def run_fake_curl(self, stt, *, stream=True, language="pt"):
        """Runs transcribe()/detect_language() with Popen/run captured; returns the calls (argv, env, files)."""
        from unittest import mock
        import subprocess
        calls = []

        def snapshot(argv):
            k = argv[argv.index("-K") + 1]
            h = argv[argv.index("-H") + 1][1:] if "-H" in argv else None
            return {"argv": list(argv), "config": Path(k).read_text(), "config_path": k,
                    "config_mode": os.stat(k).st_mode & 0o777, "header_path": h}

        class FakeProc:
            def __init__(self, argv, **kw):
                calls.append({**snapshot(argv), "env": kw.get("env", "unset"), "kind": "popen"})
                import io
                self.stdout = io.StringIO('data: {"type":"transcript.text.done","text":"oi"}\n\n')
                self.stderr = io.StringIO("")

            def wait(self):
                return 0

            def kill(self):
                pass

        def fake_run(argv, **kw):
            if argv[0] == "curl":
                calls.append({**snapshot(argv), "env": kw.get("env", "unset"), "kind": "run"})
                out = kw.get("stdout")
                if hasattr(out, "write"):
                    out.write("oi")
                return subprocess.CompletedProcess(argv, 0, stdout='{"language": "portuguese"}', stderr="")
            Path(argv[-1]).write_text("audio")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        steps = p.Steps(stt, None, lambda m: None)
        audio = Path(self.tmp.name) / "a.m4a"
        audio.write_text("a")
        with mock.patch.object(p.subprocess, "Popen", FakeProc), mock.patch.object(p.subprocess, "run", fake_run):
            steps.detect_language(str(audio))
            steps.transcribe(str(audio), str(Path(self.tmp.name) / "a.txt.part"), language)
        return calls

    def test_url_goes_in_0600_config_file_not_argv_and_file_removed(self):
        url = 'https://stt.example/v1/a"b\\c?token=SEGREDO-URL'
        calls = self.run_fake_curl({**p.STT_DEFAULTS, "STT_URL": url, "STT_API_KEY": "k"})
        self.assertEqual([c["kind"] for c in calls], ["run", "popen"])
        for call in calls:
            self.assertEqual(call["argv"][:2], ["curl", "-q"])
            self.assertNotIn("SEGREDO-URL", " ".join(call["argv"]))
            self.assertNotIn(url, call["argv"])
            self.assertEqual(call["config_mode"], 0o600)
            self.assertEqual(call["config"], 'url = "https://stt.example/v1/a\\"b\\\\c?token=SEGREDO-URL"\n')
            self.assertFalse(os.path.exists(call["config_path"]))
            self.assertFalse(os.path.exists(call["header_path"]))
            self.assertIn("--form-string", call["argv"])
            self.assertNotIn("model=" + p.STT_DEFAULTS["STT_MODEL"], [call["argv"][i + 1] for i, a in enumerate(call["argv"]) if a == "-F"])

    def test_curl_config_quoting_round_trips_with_real_curl(self):
        import shutil, subprocess
        if not shutil.which("curl"):
            self.skipTest("sem curl")
        target = Path(self.tmp.name) / 'a"b\\c'
        target.write_text("conteudo-ok")
        cfg = Path(self.tmp.name) / "k"
        cfg.write_text(p.curl_config_line("url", f"file://{target}"))
        r = subprocess.run(["curl", "-q", "-sS", "-K", str(cfg)], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "conteudo-ok"), r.stderr)

    def test_account_stt_curl_gets_minimal_env(self):
        os.environ["MEET_TEST_SECRET"] = "SEGREDO-ENV"
        self.addCleanup(os.environ.pop, "MEET_TEST_SECRET", None)
        calls = self.run_fake_curl({**p.STT_DEFAULTS, "STT_MINIMAL_ENV": True})
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["env"], {"PATH": os.environ.get("PATH", "/usr/bin:/bin")})

    def test_local_and_service_curl_keep_environment(self):
        calls = self.run_fake_curl({**p.STT_DEFAULTS})
        self.assertTrue(all(c["env"] == "unset" for c in calls))
