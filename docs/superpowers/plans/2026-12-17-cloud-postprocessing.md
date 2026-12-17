# Pós-processamento na nuvem Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Um serviço no homelab (`meet.rocketcode.sh`) recebe os vídeos gravados nos Macs, faz todo o pós-processamento (áudio, idioma, transcrição, armazenamento, links, webhooks) e tem painel com contas por convite e login por link no e-mail.

**Architecture:** `server/` é uma app FastAPI (API + painel Jinja2) e um worker em processo separado, ambos sobre uma SQLite (WAL) e o bucket do serviço no SeaweedFS. O worker reaproveita `host/pipeline.py`, `host/s3.py`, `host/sse_to_text.py` e a lógica de `host/webhooks.py`. No Mac, `host/cloud.py` (só stdlib) envia o vídeo em partes de 64 MB, retomável, e manda eventos com caixa de saída em disco; sem `cloud.env` tudo segue como no PR #5. A infra (CT, túnel, rota local) vai no repositório `homelab`.

**Tech Stack:** Servidor: Python 3.12, FastAPI, uvicorn, Jinja2, python-multipart, cryptography (Fernet), httpx (Resend), pytest; ffmpeg; Docker Compose. Mac: Python 3.9+ stdlib, zsh, JS MV3. Infra: Proxmox LXC Debian 13, túnel Cloudflare (CT 108), SeaweedFS (NAS).

**Spec:** `docs/superpowers/specs/2026-12-17-cloud-postprocessing-design.md`

## Global Constraints

- Branch `feat/cloud` (sai de `feat/webhooks`, PR #5). Infra no `homelab` em **worktree próprio a partir de `main`** (o checkout principal do homelab tem mudanças do usuário: não tocar).
- Público: só o dono e convidados. **Só o dono gera convites**; primeiro usuário (dono) criado por comando no CT.
- Login **sem senha**: link de uso único, **15 min**, enviado pelo **Resend**; mesma resposta para e-mail cadastrado ou não; limite por e-mail (**5/hora**) e por IP (**20/hora**). Convite: uso único, **7 dias**.
- Sessão: cookie `HttpOnly; Secure; SameSite=Lax`, **30 dias**, revogável ("sair de todos"). Formulários com token CSRF.
- Chave de envio: mostrada uma vez, guardada só como SHA-256; várias por usuário; revogáveis. Conta desativada → sessões e chaves param de valer; **dados mantidos**.
- Envio: partes de **64 MB** (64 × 1024 × 1024), corpo de cada requisição ≤ 100 MB; repetir parte é seguro; uploads parados há **7 dias** são abortados e limpos.
- Armazenamento **só no bucket do serviço**; chave `u/<user_id>/<meeting_id>/<nome do arquivo>`; identidade S3 do serviço (nunca a admin). Arquivos ficam até o usuário apagar a reunião.
- Links de download: `https://<host>/d/<token>`, HMAC com usuário, objeto e validade **7 dias**; streaming com `Range`.
- Webhooks por usuário: URL, método (padrão POST), cabeçalhos, eventos (lista ou `*`), segredo (cifrado com Fernet, chave no `.env`). Entrega: 3 tentativas, esperas 2 s e 8 s, timeout 10 s, `X-Meet-Signature: sha256=<hex>`. **Endereços privados, loopback, link-local, multicast, reservados, CGNAT e IPv4-mapeados bloqueados para todos**, checados no cadastro e a cada envio após resolver o DNS (conexão no IP checado); redirecionamentos não seguidos.
- Eventos e corpo iguais ao PR #5. No servidor: `files.video.path` = caminho original no Mac; `audio.path`/`transcript.path` = `null`; `url` sempre links do serviço. `upload.*` cobre: vídeo vindo do Mac (`upload.started` ao abrir, `upload.finished` ao completar) e áudio/transcrição gravados no bucket.
- STT padrão do servidor (URL, modelo, chave, cabeçalhos extras); por usuário: **idioma fixo opcional** (vazio = detectar) e, opcionalmente, **STT próprio** (Task 13). **Um trabalho por vez.**
- Mac: com `~/.config/meet-obs-recorder/cloud.env` (600; `MEET_CLOUD_URL`, `MEET_CLOUD_KEY`) o `webhooks.json`/`stt.env` locais são ignorados (aviso no log). Caixa de saída `~/Library/Application Support/meet-obs-recorder/outbox/`, eventos descartados após **7 dias**. Arquivo local nunca apagado. Cliente só stdlib, compatível com Python 3.9.
- Segredos (chaves de envio, segredos de webhook, chave Resend, credenciais S3, chave Fernet, tokens) nunca em log, URL de terceiros, argv ou git.
- Textos da interface em pt-BR.

## Review Focus

1. Um usuário acessando reunião, arquivo, upload, webhook ou chave de outro pelo id → 404 (não 403), em toda rota → testes `test_*_other_user_404` em T5, T7, T8.
2. SSRF: hostname que resolve para IP interno, IPv6 `::ffff:192.168.0.1`, `0.0.0.0`, redirecionamento 302 para interno, DNS que muda entre cadastro e envio → bloqueado sem conexão ao interno → T4.
3. Envio retomado: parte repetida, parte maior que 64 MB, `complete` com partes faltando, upload de outro usuário, Mac que reinicia no meio → T5 (servidor) e T9 (cliente).
4. Worker reiniciado no meio de um trabalho, Speaches fora do ar, vídeo sem trilha de áudio → trabalho volta à fila / falha com `*.failed` e não repete para sempre (máx. 3 tentativas) → T6.
5. Link de login reutilizado, expirado, de outro e-mail; falha do Resend; enumeração de e-mails pela resposta ou pelo tempo → T3.

---

### Task 1: `host/s3.py` — multipart, leitura com Range e remoção

**Files:** Modify `host/s3.py`; Test `host/test_s3.py`

**Interfaces:**
- Consumes: `_location`, `_sign`, `_amz_date`, `_enc`, `S3Error` existentes.
- Produces (todas com `now=None, connect=None, timeout=60`):
  - `create_multipart(storage, key) -> str` (UploadId, do XML `<UploadId>`).
  - `upload_part(storage, key, upload_id, part_number: int, body: Iterable[bytes] | file, size: int) -> str` (ETag com aspas como veio).
  - `complete_multipart(storage, key, upload_id, parts: list[tuple[int, str]]) -> None`.
  - `abort_multipart(storage, key, upload_id) -> None`.
  - `get_object(storage, key, *, range_header: str | None = None) -> S3Response` com `.status`, `.headers` (dict minúsculo), `.iter(chunk=1<<20)` e `.close()`.
  - `put_object` passa a aceitar `content_type=None`. `delete_object(storage, key) -> None` (404 conta como sucesso).
- Query assinada canônica: chaves ordenadas, valores `_enc`'ados (`partNumber=1&uploadId=...`; `uploads=` vazio para criar). Corpo de XML do `complete` com `Content-Length` exato; payload sempre `UNSIGNED-PAYLOAD`.

- [ ] **Step 1: Testes que falham** em `host/test_s3.py` (fake `connect` que grava `putrequest`/headers/corpo e devolve status/XML):
  - `test_create_multipart_parses_upload_id`: path `/bucket/k?uploads=` assinado; retorna `"abc"` de `<UploadId>abc</UploadId>`.
  - `test_upload_part_streams_and_returns_etag`: query `partNumber=3&uploadId=abc`, `Content-Length` = size, corpo enviado em pedaços, retorna `'"etag3"'`.
  - `test_complete_sends_ordered_xml`: partes fora de ordem saem ordenadas no XML; 200 com `<Error>` no corpo levanta `S3Error` (S3 pode responder 200 com erro).
  - `test_get_object_range`: cabeçalho `Range: bytes=0-99` enviado **fora** dos `SignedHeaders` (que seguem `host;x-amz-content-sha256;x-amz-date`); status 206 e `content-range` repassados.
  - `test_delete_object_404_ok`; `test_abort_multipart`.
  - `test_query_signature_matches_known_vector`: para `storage` e `now` fixos, assinatura de `create_multipart` igual ao valor calculado com botocore (comando no Step 2) e colado no teste.
- [ ] **Step 2: Rodar e ver falhar.** `python3 -m unittest discover -s host -p 'test_s3.py' -v`. Expected: erros por funções inexistentes. Para o vetor: `PYTHONPATH=host /opt/homebrew/Cellar/awscli/*/libexec/bin/python` com `import awscli.clidriver` antes de `from awscli.botocore.auth import S3SigV4Auth` (payload forçado a `UNSIGNED-PAYLOAD`), como na verificação do PR #5.
- [ ] **Step 3: Implementar** reaproveitando `_sign`; helper `_request(storage, method, key, *, query: dict, headers, body, size)` que monta canônico com query ordenada.
- [ ] **Step 4: Rodar.** Expected: todos os testes de `host/` passam (`python3 -m unittest discover -s host`).
- [ ] **Step 5: Teste de integração opcional** `host/test_s3_live.py`, pulado sem `MEET_S3_LIVE` (JSON de storage): multipart de 2 partes (5 MB + 1 byte), get com Range, delete. Rodar contra `docker run -p 127.0.0.1:19000:8333 chrislusf/seaweedfs server -s3` (imagem já baixada). Expected: OK.
- [ ] **Step 6: Commit** `feat(s3): multipart, leitura com Range e remoção`.

### Task 2: Esqueleto do servidor — config, banco, cifra

**Files:** Create `server/pyproject.toml`, `server/meetcloud/__init__.py`, `config.py`, `db.py`, `crypto.py`, `server/tests/conftest.py`, `server/tests/test_db.py`; Modify `package.json` (`test:server`: `cd server && python3.12 -m pytest -q`; incluir em `test:all`).

**Interfaces (produz):**
- `config.Settings` (lido de env, sem defaults para segredos): `BASE_URL`, `DB_PATH`, `DATA_KEY` (Fernet), `LINK_KEY` (HMAC de downloads/tokens), `RESEND_API_KEY`, `MAIL_FROM` (`Meet <meet@rocketcode.sh>`), `S3_*` (formato `storage` do `s3.py`), `STT_URL`, `STT_MODEL`, `STT_API_KEY`, `TMP_DIR`, `SECURE_COOKIES` (padrão true). `Settings.from_env(env) -> Settings`; ausência de obrigatório → `SystemExit` com o nome da variável.
- `db.connect(path) -> sqlite3.Connection` (WAL, `foreign_keys=ON`, `row_factory=Row`), `db.migrate(conn)` idempotente com `PRAGMA user_version`.
- Tabelas: `users(id, email UNIQUE COLLATE NOCASE, is_owner, active, language, created_at)`, `invites(id, token_hash, created_by, expires_at, used_at)`, `login_tokens(id, email, token_hash, expires_at, used_at)`, `sessions(id, user_id, token_hash, csrf, expires_at, revoked_at)`, `api_keys(id, user_id, key_hash, label, created_at, revoked_at)`, `rate_events(kind, subject, at)`, `meetings(id TEXT, user_id, room, url, mac_path, status, language, created_at, PK(user_id, id))`, `uploads(id, user_id, meeting_id, key, s3_upload_id, size, part_size, parts_json, status, updated_at)`, `jobs(id, user_id, meeting_id, status, attempts, error, updated_at)`, `webhooks(id, user_id, url, method, headers_enc, events_json, secret_enc)`, `deliveries(id, user_id, webhook_id, event, body, attempts, next_at, status)`.
- `crypto.seal(key, text) -> str`, `crypto.open_(key, token) -> str`; `crypto.token() -> str` (32 bytes urlsafe); `crypto.hash_token(t) -> str` (SHA-256 hex).
- `conftest`: fixtures `settings` (tmp DB, chaves fixas, `SECURE_COOKIES=False`), `conn`, `fake_s3` (objeto em memória com a mesma API da Task 1), `outbox_mail` (lista de e-mails "enviados").

- [ ] **Step 1: Testes que falham** (`test_db.py`): `test_migrate_idempotent` (duas vezes, `user_version` igual), `test_email_unique_case_insensitive`, `test_seal_roundtrip_and_tamper` (token alterado → exceção), `test_settings_missing_secret_names_variable`.
- [ ] **Step 2: Rodar.** `cd server && python3.12 -m pytest -q`. Expected: falha por módulos inexistentes.
- [ ] **Step 3: Implementar.** Dependências fixadas com `>=` mínimas no `pyproject.toml`; `host/` entra no `sys.path` via `meetcloud/__init__.py` (`Path(__file__).parents[2] / "host"`) — no container o Dockerfile copia `host/` para o mesmo lugar relativo.
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): esqueleto, banco e cifra`.

### Task 3: Contas — convite, login por link, sessões, chaves

**Files:** Create `server/meetcloud/auth.py`, `mail.py`, `app.py` (factory), `templates/{base,entrar,entrar_enviado,convite,erro}.html`, `admin.py` (CLI), `server/tests/test_auth.py`

**Interfaces:**
- Consumes: T2.
- Produces:
  - `app.create_app(settings, *, conn_factory, s3, mailer, clock=time.time) -> FastAPI`.
  - `mail.Mailer` com `send_login(email, link) -> None`; `ResendMailer(api_key, sender)` faz `POST https://api.resend.com/emails` (httpx, timeout 10 s); falha → exceção registrada no log sem a chave.
  - `auth.current_user(request) -> Row` (dependência; redireciona para `/entrar` em páginas, 401 em `/api`), `auth.api_user(request) -> Row` (Bearer = chave de envio), `auth.require_owner`, `auth.check_csrf(request, form)`.
  - `auth.rate_limited(conn, kind, subject, limit, window_s, now) -> bool` (registra e responde).
  - CLI: `python -m meetcloud.admin create-owner <email>` (falha se já há dono).
  - `MAIL_DRY_RUN=1` em `Settings`: usa `LogMailer`, que grava o link no log em vez de enviar (só para testes locais; recusado se `BASE_URL` começar com `https://`).
- Rotas: `GET/POST /entrar`; `GET /entrar/{token}` → mostra botão "Entrar" (POST `/entrar/{token}` consome; evita que pré-visualizadores de e-mail queimem o link); `POST /sair`; `POST /sair-de-todos`; `GET/POST /convite/{token}` (pede e-mail, envia link; conta nasce ao consumir o link de login com convite válido, convite marcado usado); `POST /dono/convites` (gera e mostra o link uma vez); `POST /chaves` (cria, mostra uma vez), `POST /chaves/{id}/revogar`; `POST /dono/usuarios/{id}/desativar`.

- [ ] **Step 1: Testes que falham** (`test_auth.py`, TestClient + `outbox_mail`):
  - `test_login_link_flow`: POST `/entrar` com e-mail do dono → 1 e-mail com link `BASE_URL/entrar/<t>`; GET mostra botão; POST consome → cookie de sessão `HttpOnly`, `SameSite=lax`; segundo POST no mesmo token → página "link inválido ou expirado".
  - `test_login_link_expires_after_15_min` (clock injetado 15 min + 1 s).
  - `test_unknown_email_same_response_no_mail`: corpo e status iguais ao do e-mail conhecido; nenhum e-mail enviado.
  - `test_login_rate_limits`: 6º pedido do mesmo e-mail em 1 h não envia; 21º do mesmo IP não envia; resposta continua igual.
  - `test_resend_failure_shows_generic_error_and_logs_without_key` (mailer que levanta; `caplog` sem `RESEND_API_KEY`).
  - `test_invite_single_use_and_7_days`: convite cria conta só após login; reutilizar convite → inválido; 7 dias + 1 s → inválido; convite não cria conta para e-mail já existente (só faz login).
  - `test_only_owner_creates_invites` (usuário comum → 404).
  - `test_logout_all_revokes_every_session`; `test_deactivated_user_session_and_keys_rejected`.
  - `test_api_key_shown_once_hashed_and_revocable`: banco só tem hash; Bearer funciona em `/api/ping`; revogada → 401.
  - `test_csrf_required_on_forms`: POST sem token → 403.
  - `test_create_owner_cli_once`.
- [ ] **Step 2: Rodar.** Expected: falhas por rotas inexistentes.
- [ ] **Step 3: Implementar.** Tokens via `crypto.token()`, guardados por `hash_token`; comparação em tempo constante; cookie `Secure` conforme `SECURE_COOKIES`; `/api/ping` → `{"ok": true}`.
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): contas por convite e login por link`.

### Task 4: Webhooks no servidor — bloqueio de rede interna e entrega

**Files:** Create `server/meetcloud/hooks.py`, `server/tests/test_hooks.py`

**Interfaces:**
- Consumes: T2; `webhooks.build_payload`, `webhooks.signed_headers`, `webhooks.RETRY_DELAYS`, `webhooks.TIMEOUT` (de `host/`).
- Produces:
  - `hooks.check_url(url, *, resolve=socket.getaddrinfo) -> list[str]` (IPs públicos) ou `BlockedURL` com motivo em pt-BR. Só `http`/`https`; recusa privados/loopback/link-local/multicast/reservados/`0.0.0.0`/CGNAT `100.64/10`/`::ffff:` mapeados/IPv6 ULA e qualquer resolução que inclua um interno.
  - `hooks.send(method, url, headers, body, *, resolve, connect) -> int`: resolve, checa, conecta no **IP checado** (Host e SNI do hostname), não segue redirecionamento (3xx = falha), timeout 10 s.
  - `hooks.emit(conn, user_id, event, data, *, now) -> None`: grava uma `delivery` por webhook do usuário que casa com o evento (corpo = `build_payload`, com `timestamp` de `data["timestamp"]` se vier do Mac).
  - `ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=1` em `Settings` desliga o bloqueio (teste ponta a ponta local); `Settings.from_env` levanta erro se estiver ligado com `BASE_URL` https.
  - `hooks.run_due(conn, settings, *, now, send) -> int`: entrega as vencidas; falha → `next_at` = agora + 2 s / 8 s; após 3 tentativas `status='failed'` + log (só esquema e host da URL).
- [ ] **Step 1: Testes que falham:** `test_blocks_private_and_special_addresses` (parametrizado: `127.0.0.1`, `10.0.0.1`, `192.168.0.241`, `169.254.1.1`, `100.64.0.1`, `0.0.0.0`, `::1`, `fd00::1`, `::ffff:192.168.0.1`, `ftp://x`), `test_blocks_if_any_resolved_ip_is_private`, `test_send_connects_to_checked_ip_not_new_lookup` (resolve devolve público na checagem; `connect` recebe esse IP mesmo que um segundo `resolve` devolvesse interno), `test_redirect_is_failure_and_not_followed`, `test_emit_filters_by_event_and_signs`, `test_retries_then_failed_logs_without_path_or_secret`, `test_mac_timestamp_preserved`, `test_allow_private_refused_with_https_base_url`.
- [ ] **Step 2: Rodar.** Expected: falha.
- [ ] **Step 3: Implementar** com `ipaddress` (`is_global` e checagens explícitas acima) e `http.client` (HTTPS com `server_hostname`).
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): webhooks com bloqueio de rede interna`.

### Task 5: API de envio em partes e de eventos

**Files:** Create `server/meetcloud/api.py`, `server/tests/test_api.py`; Modify `app.py` (registrar rotas)

**Interfaces:**
- Consumes: T1 (`create_multipart`, `upload_part`, `complete_multipart`, `abort_multipart`), T3 (`api_user`), T4 (`hooks.emit`).
- Produces (todas com Bearer):
  - `POST /api/uploads` JSON `{filename, size, mac_path, meeting:{id,room,url}}` → `{"upload_id", "part_size": 67108864, "parts": [...]}`. Idempotente por `(user, meeting.id, filename, size)`: devolve o upload aberto existente. Cria/atualiza `meetings`, emite `upload.started` (`upload.file="video"`).
  - `PUT /api/uploads/{id}/parts/{n}` corpo cru, `Content-Length` obrigatório, ≤ 64 MB, e exatamente `part_size` exceto a última (`size - (n-1)*part_size`) → `{"n", "etag"}`; repetição sobrescreve.
  - `GET /api/uploads/{id}` → `{"status", "parts":[n...], "meeting_status"}`.
  - `POST /api/uploads/{id}/complete` → 409 se faltam partes; senão completa, `status='complete'`, cria `job`, emite `upload.finished`.
  - `POST /api/events` `{event, timestamp, data}`; só `meeting.started|finished`, `recording.started|finished|failed` (outros → 400) → `hooks.emit`.
  - `api.cleanup_stale_uploads(conn, s3, *, now)` (aborta e apaga os parados > 7 dias) — chamado pelo worker.
- [ ] **Step 1: Testes que falham:** `test_upload_full_flow_creates_job`, `test_upload_start_idempotent`, `test_part_too_large_rejected_413`, `test_wrong_part_size_rejected_400`, `test_repeat_part_overwrites`, `test_complete_with_missing_parts_409`, `test_upload_other_user_404` (GET/PUT/complete com chave de outro usuário), `test_events_allowlist_and_timestamp_passthrough`, `test_stale_upload_aborted_after_7_days`, `test_no_key_401`.
- [ ] **Step 2: Rodar.** Expected: falha.
- [ ] **Step 3: Implementar** lendo o corpo de `request.stream()` e passando o iterador ao `upload_part` (sem carregar 64 MB na memória além do buffer do s3). Chave do objeto: `u/{user_id}/{meeting_id}/{filename}` com `filename` = nome base (sem `/`).
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): envio de vídeo em partes e eventos do Mac`.

### Task 6: Worker — fila, pipeline e limpeza

**Files:** Create `server/meetcloud/worker.py`, `server/tests/test_worker.py`; Modify `host/pipeline.py` só se precisar expor algo (sem mudar comportamento; testes de `host/` continuam verdes)

**Interfaces:**
- Consumes: T1, T4, T5 (`cleanup_stale_uploads`); `pipeline.Steps(stt, None, log)` (`extract_audio`, `detect_language`, `transcribe`), `pipeline.language_code`, `pipeline.api_language`.
- Produces:
  - `worker.process(conn, settings, job, *, s3, steps, links, now) -> None`: baixa o vídeo do bucket para `TMP_DIR/<job>/`, extrai, idioma (`users.language` se definido, senão detecção), transcreve, grava `.m4a` e `.txt` no bucket (`upload.*` com `file=audio|transcript`), atualiza `meetings.status/language`, emite os eventos do PR #5 e `processing.finished` com `files.{video,audio,transcript}.{path,url}` (path conforme Global Constraints; url = `links.make(user_id, key)`) e `transcription.{language, model}`. Apaga o diretório temporário sempre.
  - `worker.loop(settings)`: na partida, `jobs.status='running'` → `'queued'`; depois, em laço: `cleanup_stale_uploads` a cada hora, `hooks.run_due` a cada 1 s em thread própria, e **um** job `queued` por vez (o mais antigo). Falha → `attempts+1`; `attempts>=3` → `status='failed'` e `meetings.status='failed'`.
  - `python -m meetcloud.worker` (entrada do container).
- [ ] **Step 1: Testes que falham** (fake `steps`, `fake_s3`, `links` fake): `test_happy_path_events_and_payload` (ordem: `audio_extraction.started/finished`, `transcription.started/finished`, `upload.started/finished` ×2, `processing.finished`; `video.path` = `mac_path`; `audio.path` None; 3 urls), `test_user_language_overrides_detection`, `test_extract_failure_emits_failed_and_counts_attempt`, `test_three_failures_mark_failed_no_retry`, `test_running_job_requeued_on_start`, `test_tmp_dir_removed_on_failure`, `test_one_job_at_a_time` (dois queued → só um processado por iteração).
- [ ] **Step 2: Rodar.** Expected: falha.
- [ ] **Step 3: Implementar.** Download com `get_object().iter()` para arquivo; nunca carregar o vídeo na memória.
- [ ] **Step 4: Rodar.** Expected: PASS; `python3 -m unittest discover -s host` também PASS.
- [ ] **Step 5: Commit** `feat(server): worker de pós-processamento`.

### Task 7: Links de download

**Files:** Create `server/meetcloud/links.py`, `server/tests/test_links.py`; Modify `app.py`

**Interfaces:**
- Produces: `links.Links(settings)` com `make(user_id, key, *, now) -> str` (`{BASE_URL}/d/{token}`; token = base64url de `user_id|key|exp` + HMAC-SHA256 com `LINK_KEY`; 7 dias) e `verify(token, *, now) -> (user_id, key)` ou exceção. Rotas: `GET /d/{token}` (sem sessão) e `GET /reunioes/{meeting_id}/arquivo/{kind}` (`video|audio|transcript`, com sessão). Ambas fazem streaming do `get_object` repassando `Range`, `Content-Range`, `Content-Length`, `Accept-Ranges`, `Content-Type`, `Content-Disposition: attachment` com nome em `filename*=UTF-8''`.
- [ ] **Step 1: Testes que falham:** `test_link_roundtrip`, `test_link_tampered_404`, `test_link_expired_404`, `test_link_of_deleted_meeting_404`, `test_range_passthrough_206`, `test_panel_download_other_user_404`, `test_disposition_utf8_name` (nome com acento e "(2)").
- [ ] **Step 2: Rodar.** Expected: falha.
- [ ] **Step 3: Implementar** (`StreamingResponse`; usuário desativado → 404).
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): links de download assinados`.

### Task 8: Painel

**Files:** Create `server/meetcloud/panel.py`, `templates/{reunioes,reuniao,webhooks,chaves,conta,dono}.html`, `static/style.css`, `server/tests/test_panel.py`; Modify `app.py`

**Interfaces:**
- Consumes: T3–T7.
- Produces páginas (todas com sessão e CSRF nos POST):
  - `/` → lista de reuniões do usuário (data, sala, status, idioma, links de download).
  - `/reunioes/{id}` + `POST /reunioes/{id}/apagar` (apaga objetos do bucket e linhas; jobs pendentes cancelados).
  - `/webhooks` + criar/editar/apagar (URL validada por `hooks.check_url` com mensagem de erro na página; segredo e cabeçalhos cifrados; segredo nunca reexibido, só "definido").
  - `/chaves` (T3), `/conta` (idioma fixo: vazio ou código ISO de 2–3 letras; sair de todos).
  - `/dono` (só dono): convites, usuários com espaço usado (soma dos objetos), desativar, apagar dados de um usuário.
- [ ] **Step 1: Testes que falham:** `test_meetings_list_only_own`, `test_meeting_other_user_404`, `test_delete_meeting_removes_objects`, `test_webhook_private_url_rejected_with_message`, `test_webhook_secret_stored_encrypted_not_shown`, `test_webhook_other_user_404`, `test_language_validation`, `test_owner_page_404_for_non_owner`, `test_owner_deletes_user_data`.
- [ ] **Step 2: Rodar.** Expected: falha.
- [ ] **Step 3: Implementar** (HTML simples, sem JS obrigatório).
- [ ] **Step 4: Rodar.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(server): painel`.

### Task 9: Cliente no Mac — envio retomável, eventos e caixa de saída

**Files:** Create `host/cloud.py`, `host/test_cloud.py`; Modify `host/meet_obs_host.py`, `host/test_meet_obs_host.py`, `extension/src/background.js`, `extension/src/host-bridge.js`, `extension/test/host-bridge.test.mjs`

**Interfaces:**
- Consumes: API da T5.
- Produces:
  - `cloud.load_config(path=None) -> dict | None` (`MEET_CLOUD_URL`, `MEET_CLOUD_KEY`; mesmas regras de leitura do `stt.env`; `None` se ausente).
  - `cloud.upload(video, meeting, cfg, *, http, state_dir, sleep, notify, part_size=None) -> str` (upload_id; `part_size` vem da resposta do servidor, o parâmetro existe só para os testes): abre (idempotente), pergunta partes existentes, envia só as faltantes lendo 64 MB por vez do arquivo, completa; estado em `state_dir/<sha1(path)>.json`; erro de rede → até 5 tentativas com espera 5/15/60/300 s, depois deixa o estado para a próxima `flush` e notifica "Falha no envio: <nome>".
  - Após completar, consulta `GET /api/uploads/{id}` a cada 30 s por até 3 h (no mesmo processo destacado); `meeting_status=done` → notifica "Transcrição pronta: <nome>"; `failed` → "Falha na transcrição: <nome>".
  - `cloud.send_event(event, data, cfg, *, http, outbox_dir, now)`: tenta enviar; falha → grava em `outbox_dir`. `cloud.flush(cfg, ...)`: reenvia a caixa de saída (descarta > 7 dias) e retoma uploads pendentes; lock em `state_dir/flush.lock` (um flush por vez).
  - CLI destacada: `cloud.py upload <video> --meeting-json J`, `cloud.py event <name>` (data no stdin), `cloud.py flush`.
  - `meet_obs_host.handle`: com `cloud.load_config()` presente: `emit` → `spawn` de `cloud.py event`; `post-process` → `spawn` de `cloud.py upload` (não roda `transcribe.sh`); novo comando `cloud-flush` → `spawn` de `cloud.py flush`; log único "cloud.env presente: webhooks.json e stt.env locais ignorados". Sem config: comportamento do PR #5 (`cloud-flush` responde `{"ok": true}` sem fazer nada).
  - Extensão: `host.cloudFlush()` → `{cmd:'cloud-flush'}`; alarme `cloud-flush` a cada 10 min e no `onStartup`.
- [ ] **Step 1: Testes que falham** (`http` fake com servidor em memória que imita a T5, respondendo `part_size` de 1 KB; vídeos de teste de poucos KB): `test_upload_sends_only_missing_parts`, `test_resume_after_crash_mid_upload` (estado salvo após cada parte), `test_network_error_keeps_state_and_notifies`, `test_poll_notifies_ready`, `test_event_goes_to_outbox_when_offline_and_flush_resends_with_original_timestamp`, `test_outbox_drops_after_7_days`, `test_key_never_in_argv_or_log`, `test_flush_lock_prevents_parallel`; no host: `test_cloud_config_routes_emit_and_post_process`, `test_without_cloud_config_unchanged`; na extensão: mapeamento `cloudFlush`.
- [ ] **Step 2: Rodar.** `npm run test:all`. Expected: falhas novas.
- [ ] **Step 3: Implementar** com `http.client` (Bearer no cabeçalho; nunca em argv; Python 3.9 compatível — conferir com `/usr/bin/python3 -m unittest discover -s host`).
- [ ] **Step 4: Rodar.** Expected: PASS em `npm run test:all` e com `/usr/bin/python3`.
- [ ] **Step 5: Commit** `feat: cliente da nuvem no Mac`.

### Task 10: Instalador e README

**Files:** Modify `install.sh`, `tests/install.test.sh`, `README.md`

- [ ] **Step 1: Teste que falha** em `tests/install.test.sh`: com `MEET_CLOUD_URL` e `MEET_CLOUD_KEY` no ambiente (modo não interativo) o instalador cria `cloud.env` 600 com as duas linhas; sem elas e sem TTY não cria; arquivo existente nunca é sobrescrito; a chave não aparece na saída.
- [ ] **Step 2: Rodar.** `zsh tests/install.test.sh`. Expected: FAIL.
- [ ] **Step 3: Implementar**: interativo pergunta "Endereço do serviço (vazio para usar só no Mac)" e a chave com `read -s`.
- [ ] **Step 4: Rodar** `npm run test:all`. Expected: PASS.
- [ ] **Step 5: README**: seção "Serviço na nuvem" (como pedir convite, gerar chave, instalar, o que muda, eventos com `path`/`url` no servidor, privacidade: vídeos ficam no homelab até você apagar). Commit `feat: instalador e README do serviço na nuvem`.

### Task 11: Empacotamento e infra no homelab

**Files:** Create `server/Dockerfile`, `server/docker-compose.yml`, `server/.env.example`; no `homelab` (worktree a partir de `main`, branch `feat/meet-cloud`): `hosts/meet-cloud/{pct-create.sh,setup-ct.sh,docker-compose.yml,README.md}`, Modify `hosts/pve1/guest-memory.txt`, `hosts/pve1/cpu-pinning.txt`, `hosts/pve1/jobs.cfg`, `stacks/edge/proxy-hosts.README.md`

**Interfaces:**
- Imagem: `python:3.12-slim` + `ffmpeg`; copia `host/` e `server/`; usuário sem root; dois serviços no compose: `web` (`uvicorn meetcloud.app:main --factory --host 0.0.0.0 --port 8080 --proxy-headers`, `--forwarded-allow-ips` = IP do edge e do cloudflared) e `worker` (`python -m meetcloud.worker`); volume `data` (SQLite) e `tmp` (≥ 10 GB); `.env` 600 ao lado do compose.
- CT: próximo ID e IP livres (conferir `ssh pve1 pct list` e as reservas no roteador; seguir `hosts/n8n/pct-create.sh`), Debian 13, sem privilégio, `nesting=1,keyctl=1`, núcleos `0-3,8-11`, RAM 2048 MB, disco 24 GB no `local-lvm` (checar < 80% antes), `onboot`.
- `setup-ct.sh` gera `DATA_KEY` e `LINK_KEY` **uma vez** (como o n8n faz com a chave dele); `RESEND_API_KEY` e `S3_*` ficam como placeholders para o dono.
- Túnel: hostname público `meet.rocketcode.sh` → `http://<IP>:8080` (passo manual do dono no dashboard, documentado no README do host; registrar na tabela de `proxy-hosts.README.md` como "não se aplica" ao AdGuard, igual ao n8n). Sem rota local no edge. **Sem** Cloudflare Access. Uvicorn com `--timeout-keep-alive` e leitura ≥ 300 s.
- [ ] **Step 1:** `docker compose -f server/docker-compose.yml build` e subir local com `.env` de teste + SeaweedFS local + `MAIL_DRY_RUN=1` (T3). Expected: `/entrar` responde 200; worker loga "aguardando trabalhos".
- [ ] **Step 2:** Teste ponta a ponta local: criar dono (CLI), login pelo link do log, gerar chave, `host/cloud.py upload` de um vídeo de teste com nome acentuado contra `http://127.0.0.1:8080`, receptor de webhook local com `ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=1` (T4). Expected: `processing.finished` com 3 links que baixam arquivos idênticos.
- [ ] **Step 3:** Scripts do homelab escritos e revisados (sem executar contra o pve1 — criação do CT é ação do dono).
- [ ] **Step 4: Commit** em cada repositório (`feat(server): imagem e compose`; no homelab `feat(meet-cloud): CT, rota e documentação`).

### Task 13: STT com cabeçalhos extras e STT por conta

(Adendo do dono em 17/12; executar antes da Task 12.)

**Files:** Modify `host/pipeline.py`, `host/test_pipeline.py`, `server/meetcloud/{config,db,panel,worker}.py`, templates da conta, `server/.env.example`, `README.md`; Test `server/tests/test_stt_account.py`

**Interfaces:**
- Cabeçalhos extras: objeto JSON `{"Nome": "valor"}`. No Mac, linha `STT_HEADERS={...}` no `stt.env` (ou variável de ambiente); no servidor, `STT_HEADERS` no `.env` (opcional, padrão `{}`, `repr=False`).
- `pipeline.parse_headers(text) -> dict` valida: nomes só com caracteres de token (RFC 7230), sem `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`, `Content-Type`, `Authorization` (a chave vai em `STT_API_KEY`), comparação sem caixa; valores sem CR/LF/NUL; JSON inválido → erro claro sem ecoar valores.
- `Steps._with_auth` escreve chave **e** cabeçalhos extras no mesmo arquivo 600 (`curl -H @arquivo`); o arquivo é criado se houver qualquer um dos dois. Nada disso em argv ou log.
- Por conta: migração nova em `users`: `stt_url`, `stt_model`, `stt_key_enc`, `stt_headers_enc` (nulos = usar o STT do serviço). Painel `/conta`, seção "Transcrição": "STT do serviço" (padrão) ou "STT próprio" (URL, modelo obrigatório, chave só de escrita — vazio mantém a atual —, cabeçalhos: nomes listados, valores mascarados; editar substitui todos). URL validada com `hooks.check_url` (privados bloqueados, `allow_private` só pelo ajuste de teste) e exige `https` (http só com o ajuste de teste). CSRF; outro usuário nunca vê nem altera.
- Worker: com STT próprio, usa URL/modelo/chave/cabeçalhos da conta; **a cada uso** roda `check_url` e passa ao curl `--resolve host:porta:ip` com o IP checado, `--proto =https` (ou `=http,https` só no ajuste de teste) e sem `-L`. Falha → `transcription.failed` com mensagem fixa; log só com esquema+host. `transcription.model` nos eventos = modelo usado.
- [ ] **Step 1: Testes que falham:** `parse_headers` (válidos, proibidos, CR/LF, JSON ruim); arquivo de cabeçalhos com chave + extras, permissão 600, ausente do argv; `stt.env` com `STT_HEADERS`; conta salva STT próprio cifrado e a página não mostra chave nem valores; URL privada recusada no cadastro e no uso; worker usa o STT da conta com `--resolve` e o do serviço quando vazio; outro usuário → 404.
- [ ] **Step 2: Implementar.**
- [ ] **Step 3:** `npm run test:all` e `/usr/bin/python3 -m unittest discover -s host`. Expected: tudo passa.
- [ ] **Step 4: Commit:** `feat: cabeçalhos extras no STT e STT por conta`

### Task 12: Entrega ao dono

- [ ] Listar ao dono, em ordem, o que só ele faz: (1) SeaweedFS no ar → criar bucket `meet-cloud` e identidade do serviço (permissões só nesse bucket) e colocar no `.env`; (2) Resend: verificar `rocketcode.sh` (registros DNS onde o domínio estiver) e criar a chave de API; (3) rodar `hosts/meet-cloud/pct-create.sh`; (4) publicar `meet.rocketcode.sh` no túnel; (5) `python -m meetcloud.admin create-owner <email>`; (6) `./install.sh` no Mac com o endereço e a chave.
- [ ] Depois do dono: reunião real de ponta a ponta e um convite real.
- [ ] PRs: `meet-obs-recorder` (`feat/cloud` → `main`, depois do PR #5) e `homelab` (`feat/meet-cloud` → `main`).
