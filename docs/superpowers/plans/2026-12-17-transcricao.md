# Transcrição automática — plano

**Spec:** `docs/superpowers/specs/2026-12-17-transcricao-design.md` · execução nativa · branch `feat/transcricao`

## Review Focus
1. Nome com espaços/parênteses (`… Meet abc (2).mov`) → arquivos derivados com o mesmo nome. → teste em T2.
2. Servidor fora do ar / HTTP 5xx → sem `.txt`, `.log` com o erro, notificação de falha. → T2.
3. Processo destacado sobrevive ao fim do ajudante (Chrome encerra o host). → verificação real em T4.

### T1: `host/sse_to_text.py` — `main(stdin, stdout) -> int`
Testes (`host/test_sse_to_text.py`): deltas viram linhas aparadas; ignora linhas vazias/sem `data:`; `done` com texto usado só sem deltas;
evento de erro → retorno 1; sem nenhum evento → retorno 1.

### T2: `transcribe.sh <video>`
Teste `tests/transcribe.test.sh` com `ffmpeg` e `curl` falsos no PATH e `osascript` falso: nome com espaços e `(2)` gera `.m4a` e `.txt`
corretos; `.txt` existente → não chama `curl`; `curl` falhando → sem `.txt`, `.log` criado, notificação de falha; sem argumento → exit 2.

### T3: ajudante `post-process` + `host.postProcess` + recorder
- Python: `test_post_process_spawns_detached` (fake `popen` recebe `[<repo>/transcribe.sh, path]`, `start_new_session=True`); caminho inexistente → `ok: False`.
- JS: bridge mapeia `postProcess(path)` → `{cmd:'post-process', path}`; recorder chama `postProcess` com o caminho retornado por `rename`, antes de `quitObs`;
  falha em `postProcess` → aviso `Falha ao iniciar a transcrição: …` e o OBS ainda fecha.

### T4: verificação real
Rodar `transcribe.sh` num vídeo real de `~/Movies/Meetings`; depois uma reunião de teste ponta a ponta. `npm run test:all` verde.
