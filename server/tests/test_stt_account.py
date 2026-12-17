import json
import logging
import os
from dataclasses import replace

import pytest

import pipeline
from meetcloud import config, crypto, db, hooks, worker
from test_auth import add_user, clock, client, csrf_from, login, mailer, page_csrf  # noqa: F401
from test_panel import as_user, post
from test_worker import FakeLinks, FakeSteps, NOW, events, job_row, setup, user  # noqa: F401

OWN = "https://93.184.216.34/v1/audio/transcriptions"
KEY = "sk-minha-chave-secreta"
HEADERS = "CF-Access-Client-Id: id-secreto-123\nCF-Access-Client-Secret: valor-secreto-456"


def stt_form(**over):
    form = {"url": OWN, "model": "whisper-1", "key": KEY, "headers": HEADERS}
    form.update(over)
    return form


def save(c, **over):
    return post(c, "/conta/stt", stt_form(**over), page="/conta")


def row(conn, uid):
    return conn.execute("SELECT stt_url, stt_model, stt_key_enc, stt_headers_enc FROM users WHERE id=?", (uid,)).fetchone()


# ---------- migração e configuração ----------

def test_migration_adds_stt_columns(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    assert {"stt_url", "stt_model", "stt_key_enc", "stt_headers_enc"} <= cols


def test_settings_stt_headers(settings):
    env = {"BASE_URL": settings.BASE_URL, "DB_PATH": "x", "DATA_KEY": settings.DATA_KEY, "LINK_KEY": settings.LINK_KEY,
           "RESEND_API_KEY": "r",
           "S3_ENDPOINT": "e", "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "a", "S3_SECRET_ACCESS_KEY": "s",
           "STT_URL": "u", "STT_MODEL": "m", "STT_API_KEY": "k", "TMP_DIR": "t"}
    assert config.Settings.from_env(env).STT_HEADERS == {}
    assert config.Settings.from_env({**env, "STT_HEADERS": "{}"}).STT_HEADERS == {}
    got = config.Settings.from_env({**env, "STT_HEADERS": '{"CF-Access-Client-Id": "idsecreto"}'})
    assert got.STT_HEADERS == {"CF-Access-Client-Id": "idsecreto"}
    assert "idsecreto" not in repr(got)
    for bad in ('{"Host": "SEGREDO"}', "{ruim SEGREDO", '{"Authorization": "SEGREDO"}'):
        with pytest.raises(SystemExit) as exc:
            config.Settings.from_env({**env, "STT_HEADERS": bad})
        assert "STT_HEADERS" in str(exc.value) and "SEGREDO" not in str(exc.value)


# ---------- painel ----------

def test_save_own_stt_sealed_and_page_masks(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert save(ca).status_code == 303
    r = row(conn, a)
    assert (r["stt_url"], r["stt_model"]) == (OWN, "whisper-1")
    assert KEY not in r["stt_key_enc"] and "secret" not in r["stt_headers_enc"]
    assert crypto.open_(settings.DATA_KEY, r["stt_key_enc"]) == KEY
    assert json.loads(crypto.open_(settings.DATA_KEY, r["stt_headers_enc"])) == {
        "CF-Access-Client-Id": "id-secreto-123", "CF-Access-Client-Secret": "valor-secreto-456"}
    page = ca.get("/conta").text
    assert OWN in page and "whisper-1" in page
    assert "CF-Access-Client-Id" in page and "CF-Access-Client-Secret" in page and "••••" in page
    for secret in (KEY, "id-secreto-123", "valor-secreto-456"):
        assert secret not in page


def test_blank_key_and_headers_keep_current_and_edit_replaces(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    save(ca)
    before = row(conn, a)
    assert save(ca, model="outro", key="", headers="").status_code == 303
    after = row(conn, a)
    assert after["stt_model"] == "outro"
    assert after["stt_key_enc"] == before["stt_key_enc"] and after["stt_headers_enc"] == before["stt_headers_enc"]
    save(ca, key="", headers="X-Novo: v")
    after = row(conn, a)
    assert crypto.open_(settings.DATA_KEY, after["stt_key_enc"]) == KEY
    assert json.loads(crypto.open_(settings.DATA_KEY, after["stt_headers_enc"])) == {"X-Novo": "v"}
    save(ca, key="", headers="", clear_headers="1")
    assert row(conn, a)["stt_headers_enc"] == ""
    save(ca, key="", headers="", clear_key="1")
    assert row(conn, a)["stt_key_enc"] == ""


@pytest.mark.parametrize("over", [
    {"url": ""}, {"model": ""}, {"model": "   "},
    {"url": "https://10.0.0.5/x"}, {"url": "https://127.0.0.1/x"}, {"url": "https://[::ffff:192.168.0.1]/x"},
    {"url": "http://93.184.216.34/x"}, {"url": "ftp://93.184.216.34/x"},
    {"headers": "Host: x"}, {"headers": "authorization: Bearer SEGREDO"}, {"headers": "Content-Type: x"},
    {"url": "https://{a,b}.attacker.example/x"}, {"url": "https://a[1-2].attacker.example/x"},
    {"url": "https://[93.184.216.34]/x"},
    {"url": "https://user:pw@93.184.216.34/x"}, {"url": "https://user@93.184.216.34/x"},
    {"url": "https://under_score.example/x"}, {"url": "https://-a.example/x"}, {"url": "https://a..example/x"},
    {"headers": "sem dois pontos"}, {"headers": "X: a\x00b"},
])
def test_invalid_stt_refused(client, conn, outbox_mail, over):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    resp = save(ca, **over)
    assert resp.status_code == 400
    assert row(conn, a)["stt_url"] is None
    assert "SEGREDO" not in resp.text and KEY not in resp.text


def test_host_change_drops_stored_secrets_unless_reentered(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    save(ca)
    resp = save(ca, url="https://93.184.216.40/v1", key="", headers="")
    assert resp.status_code == 200 and "removidos" in resp.text
    r = row(conn, a)
    assert r["stt_url"] == "https://93.184.216.40/v1" and r["stt_key_enc"] == "" and r["stt_headers_enc"] == ""
    save(ca)
    save(ca, url="https://93.184.216.41/v1", key="nova", headers="")
    r = row(conn, a)
    assert crypto.open_(settings.DATA_KEY, r["stt_key_enc"]) == "nova" and r["stt_headers_enc"] == ""
    save(ca, url="https://93.184.216.41/outro/caminho", key="", headers="")  # same host: keeps
    assert crypto.open_(settings.DATA_KEY, row(conn, a)["stt_key_enc"]) == "nova"


def test_http_allowed_only_with_test_flag(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert save(ca, url="http://93.184.216.34/x").status_code == 400
    client.app.state.settings = replace(settings, ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=True)
    assert save(ca, url="http://127.0.0.1:9/x").status_code == 303
    assert row(conn, a)["stt_url"] == "http://127.0.0.1:9/x"


def test_rejected_url_not_logged(client, conn, outbox_mail, caplog):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    with caplog.at_level(logging.DEBUG):
        save(ca, url="https://10.1.2.3/segredo-no-caminho?token=abc")
    assert "segredo-no-caminho" not in caplog.text and "token=abc" not in caplog.text


def test_back_to_service_clears_all_four(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    save(ca)
    assert post(ca, "/conta/stt/servico", {}, page="/conta").status_code == 303
    r = row(conn, a)
    assert tuple(r) == (None, None, None, None)
    assert OWN not in ca.get("/conta").text


def test_stt_posts_require_csrf(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert ca.post("/conta/stt", data={**stt_form(), "csrf": "errado"}).status_code == 403
    assert ca.post("/conta/stt/servico", data={"csrf": "errado"}).status_code == 403
    assert ca.post("/conta/stt", data=stt_form()).status_code == 403
    assert row(conn, a)["stt_url"] is None


def test_other_user_never_sees_or_changes_stt(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b, cb = as_user(client, conn, outbox_mail, "b@example.com")
    save(ca)
    page = cb.get("/conta").text
    assert OWN not in page and "whisper-1" not in page and "CF-Access-Client-Id" not in page
    assert post(cb, "/conta/stt/servico", {}, page="/conta").status_code == 303
    assert row(conn, a)["stt_url"] == OWN
    save(cb, url="https://93.184.216.35/x", model="m-b", key="", headers="")
    assert row(conn, a)["stt_model"] == "whisper-1" and row(conn, b)["stt_model"] == "m-b"


# ---------- worker ----------

def own_stt(conn, settings, url=OWN, model="whisper-1", key=KEY, headers=None, uid=1):
    headers = headers if headers is not None else {"CF-Access-Client-Id": "idv"}
    conn.execute("UPDATE users SET stt_url=?, stt_model=?, stt_key_enc=?, stt_headers_enc=? WHERE id=?",
                 (url, model, crypto.seal(settings.DATA_KEY, key) if key else "",
                  crypto.seal(settings.DATA_KEY, json.dumps(headers)) if headers else "", uid))


def run_with(conn, settings, fake_s3, job_id, *, service=None, factory=None):
    service = service or FakeSteps()
    made = []

    def make_steps(stt):
        made.append(dict(stt))
        return (factory or (lambda s: FakeSteps()))(stt)

    worker.process(conn, settings, job_row(conn, job_id), s3=fake_s3, steps=service, links=FakeLinks(), now=NOW,
                   make_steps=make_steps)
    return service, made


def test_service_default_stt_passes_headers(settings):
    s = replace(settings, STT_HEADERS={"CF-Access-Client-Id": "idv"})
    stt = worker._stt(s)
    assert stt["STT_HEADERS"] == {"CF-Access-Client-Id": "idv"}
    assert stt["STT_URL"] == settings.STT_URL and "STT_RESOLVE" not in stt and "STT_PROTO" not in stt
    assert not stt.get("STT_MINIMAL_ENV")


def test_worker_service_stt_when_account_empty(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    service, made = run_with(conn, settings, fake_s3, job_id)
    assert made == []
    assert ("transcribe", "pt") in service.calls
    assert events(conn)[-1][1]["transcription"]["model"] == settings.STT_MODEL


def test_worker_uses_account_stt_with_resolve_and_proto(settings, conn, fake_s3, user, monkeypatch):
    checked = []

    def fake_check(url, *, resolve=None, allow_private=False):
        checked.append((url, allow_private))
        return ["93.184.216.34", "2001:db8::1"]
    monkeypatch.setattr(worker.hooks, "check_url", fake_check)
    own_stt(conn, settings, url="https://stt.cliente.example:8443/v1/audio/transcriptions")
    job_id = setup(conn, fake_s3)
    own = FakeSteps()
    service, made = run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert checked == [("https://stt.cliente.example:8443/v1/audio/transcriptions", False)]
    stt = made[0]
    assert stt["STT_URL"] == "https://stt.cliente.example:8443/v1/audio/transcriptions"
    assert stt["STT_MODEL"] == "whisper-1" and stt["STT_API_KEY"] == KEY
    assert stt["STT_HEADERS"] == {"CF-Access-Client-Id": "idv"}
    assert stt["STT_RESOLVE"] == "stt.cliente.example:8443:93.184.216.34"
    assert stt["STT_PROTO"] == "=https" and stt["STT_NOPROXY"] is True and int(stt["STT_MAX_TIME"]) > 0
    assert stt["STT_MINIMAL_ENV"] is True
    assert ("transcribe", "pt") in own.calls and not [c for c in service.calls if c[0] == "transcribe"]
    assert [c[0] for c in service.calls] == ["extract"]  # extraction stays on the service steps
    evs = events(conn)
    assert [e for e, _ in evs] == worker_ok_events()
    assert evs[-1][1]["transcription"]["model"] == "whisper-1"


def worker_ok_events():
    from test_worker import OK_EVENTS
    return OK_EVENTS


def test_worker_resolve_brackets_ipv6(settings, conn, fake_s3, user, monkeypatch):
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: ["2001:db8::1"])
    own_stt(conn, settings, url="https://stt.cliente.example/x")
    job_id = setup(conn, fake_s3)
    _, made = run_with(conn, settings, fake_s3, job_id)
    assert made[0]["STT_RESOLVE"] == "stt.cliente.example:443:[2001:db8::1]"


def test_worker_test_flag_allows_http_proto(settings, conn, fake_s3, user, monkeypatch):
    s = replace(settings, ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=True)
    seen = []
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: seen.append(kw) or ["127.0.0.1"])
    own_stt(conn, s, url="http://stt.local:9000/x")
    job_id = setup(conn, fake_s3)
    _, made = run_with(conn, s, fake_s3, job_id)
    assert made[0]["STT_PROTO"] == "=http,https" and seen == [{"allow_private": True}]


@pytest.mark.parametrize("url", ["https://10.0.0.5/x", "https://[::ffff:192.168.0.1]/x", "https://127.0.0.1/x"])
def test_worker_blocked_account_url_fails_without_connecting(settings, conn, fake_s3, user, url, caplog):
    own_stt(conn, settings, url=url)
    job_id = setup(conn, fake_s3)
    own = FakeSteps()
    with caplog.at_level(logging.DEBUG):
        run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert own.calls == []
    evs = events(conn)
    assert evs[-1][0] == "transcription.failed"
    assert evs[-1][1]["error"] == {"message": "falha na transcrição"}
    j = job_row(conn, job_id)
    assert j["attempts"] == 1 and j["status"] == "queued"
    assert KEY not in caplog.text and "/x" not in caplog.text
    assert "idv" not in json.dumps([b for _, b in evs])


def test_worker_checks_url_on_every_use_dns_change(settings, conn, fake_s3, user, monkeypatch):
    answers = [["93.184.216.34"], ["10.0.0.9"]]

    def fake_check(url, **kw):
        ips = answers.pop(0)
        if ips[0].startswith("10."):
            raise hooks.BlockedURL("rede interna")
        return ips
    monkeypatch.setattr(worker.hooks, "check_url", fake_check)
    own_stt(conn, settings, url="https://stt.cliente.example/x")
    job_id = setup(conn, fake_s3)
    _, made = run_with(conn, settings, fake_s3, job_id)
    assert len(made) == 1
    conn.execute("UPDATE jobs SET status='queued'")
    own = FakeSteps()
    run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert own.calls == []
    assert [e for e, _ in events(conn)][-1] == "transcription.failed"


def test_worker_own_stt_failure_is_fixed_message_and_logs_only_host(settings, conn, fake_s3, user, monkeypatch, caplog):
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: ["93.184.216.34"])
    own_stt(conn, settings, url="https://stt.cliente.example/caminho-secreto?t=1")
    job_id = setup(conn, fake_s3)
    with caplog.at_level(logging.DEBUG):
        run_with(conn, settings, fake_s3, job_id, factory=lambda s: FakeSteps(fail_transcribe=True))
    evs = events(conn)
    assert evs[-1][0] == "transcription.failed" and evs[-1][1]["error"] == {"message": "falha na transcrição"}
    assert job_row(conn, job_id)["attempts"] == 1
    assert "https://stt.cliente.example" in caplog.text
    for leak in ("caminho-secreto", KEY, "t=1", "Speaches"):
        assert leak not in caplog.text, leak


def test_worker_account_stt_keeps_fixed_language(settings, conn, fake_s3, user, monkeypatch):
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: ["93.184.216.34"])
    conn.execute("UPDATE users SET language='english'")
    own_stt(conn, settings, url="https://stt.cliente.example/x")
    job_id = setup(conn, fake_s3)
    own = FakeSteps(detected="pt")
    run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert ("detect",) not in own.calls and ("transcribe", "en") in own.calls
    assert events(conn)[-1][1]["transcription"] == {"language": "en", "model": "whisper-1"}


def test_worker_other_accounts_stt_not_used(settings, conn, fake_s3, user, monkeypatch):
    conn.execute("INSERT INTO users(id, email, created_at) VALUES (2, 'b@x.com', ?)", (NOW,))
    own_stt(conn, settings, uid=2)
    job_id = setup(conn, fake_s3)
    _, made = run_with(conn, settings, fake_s3, job_id)
    assert made == []


@pytest.mark.parametrize("url", ["https://{a,b}.attacker.example/x", "https://a[1-2].attacker.example/x",
                                 "https://user:pw@stt.cliente.example/x", "https://user@stt.cliente.example/x",
                                 "https://under_score.example/x"])
def test_worker_refuses_glob_and_userinfo_urls_before_resolving(settings, conn, fake_s3, user, monkeypatch, url):
    called = []
    monkeypatch.setattr(worker.hooks, "check_url", lambda u, **kw: called.append(u) or ["93.184.216.34"])
    own_stt(conn, settings, url=url)
    job_id = setup(conn, fake_s3)
    own = FakeSteps()
    run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert called == [] and own.calls == []
    assert events(conn)[-1][0] == "transcription.failed"
    assert job_row(conn, job_id)["attempts"] == 1


# ---------- revisão final: modelo, ambiente do curl e idioma detectado ----------

@pytest.mark.parametrize("model", ["@/etc/passwd", "<x", "-x", "@/proc/self/environ", " ", "a b", "x" * 201,
                                   "modelo\nnovo", "a;b"])
def test_panel_rejects_unsafe_model(client, conn, outbox_mail, model):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    resp = save(ca, model=model)
    assert resp.status_code == 400
    assert row(conn, a)["stt_url"] is None


@pytest.mark.parametrize("model", ["whisper-1", "Systran/faster-whisper-large-v3", "org/model:v1.5+x", "a" * 200])
def test_panel_accepts_normal_models(client, conn, outbox_mail, model):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert save(ca, model=model).status_code == 303
    assert row(conn, a)["stt_model"] == model


@pytest.mark.parametrize("model", ["@/proc/self/environ", "<x", "-x", None])
def test_worker_refuses_malicious_stored_model_without_curl(settings, conn, fake_s3, user, monkeypatch, model):
    called = []
    monkeypatch.setattr(worker.hooks, "check_url", lambda u, **kw: called.append(u) or ["93.184.216.34"])
    monkeypatch.setattr(pipeline.subprocess, "Popen", lambda *a, **k: called.append("curl"))
    own_stt(conn, settings, model=model)
    job_id = setup(conn, fake_s3)
    own = FakeSteps()
    _, made = run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert made == [] and own.calls == [] and called == []
    evs = events(conn)
    assert evs[-1][0] == "transcription.failed" and evs[-1][1]["error"] == {"message": "falha na transcrição"}
    assert job_row(conn, job_id)["attempts"] == 1


def test_account_stt_popen_gets_scrubbed_env_and_no_url_in_argv(settings, conn, fake_s3, user, monkeypatch):
    """Ponta a ponta com o Steps real (worker._own_steps): só o PATH chega ao curl do STT próprio."""
    import io
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "segredo-do-servico")
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: ["93.184.216.34"])
    conn.execute("UPDATE users SET language='pt'")  # sem detecção: só a chamada em streaming
    own_stt(conn, settings, url="https://stt.cliente.example/v1/x?t=segredo-na-url")
    job_id = setup(conn, fake_s3)
    seen = []

    class FakePopen:
        def __init__(self, argv, **kw):
            config = argv[argv.index("-K") + 1]
            seen.append({"argv": argv, "env": kw.get("env"), "config": open(config).read()})
            self.stdout = io.StringIO('data: {"type":"transcript.text.done","text":"oi"}\n\n')
            self.stderr = io.StringIO("")

        def wait(self):
            return 0

        def kill(self):
            pass
    monkeypatch.setattr(pipeline.subprocess, "Popen", FakePopen)
    service = FakeSteps()
    worker.process(conn, settings, job_row(conn, job_id), s3=fake_s3, steps=service, links=FakeLinks(), now=NOW)
    assert [e for e, _ in events(conn)][-1] == "processing.finished"
    assert len(seen) == 1
    assert seen[0]["env"] == {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    assert "segredo-na-url" not in " ".join(seen[0]["argv"]) and "segredo-na-url" in seen[0]["config"]
    assert "--form-string" in seen[0]["argv"] and "model=whisper-1" in seen[0]["argv"]


@pytest.mark.parametrize("detected, stored, reported", [
    ("x" * 500, "", None), ("Português<script>", "", None), ("PT_BR", "", None),
    ("portuguese", "pt", "pt"), ("pt-br", "pt-br", "pt-br"), ("slovak", "slovak", "slovak"),
])
def test_detected_language_from_account_stt_is_capped(settings, conn, fake_s3, user, monkeypatch, detected,
                                                      stored, reported):
    monkeypatch.setattr(worker.hooks, "check_url", lambda url, **kw: ["93.184.216.34"])
    own_stt(conn, settings)
    job_id = setup(conn, fake_s3)
    own = FakeSteps(detected=detected)
    run_with(conn, settings, fake_s3, job_id, factory=lambda s: own)
    assert conn.execute("SELECT language FROM meetings").fetchone()[0] == stored
    assert events(conn)[-1][1]["transcription"]["language"] == reported
