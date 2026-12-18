# Meet → OBS Recorder

Grava automaticamente no OBS toda chamada do Google Meet feita no Google Chrome (macOS).

- Ao **entrar na chamada** (não na sala de espera), abre o OBS se estiver fechado, muda para a cena **Reunião** e começa a gravar.
- Ao **sair** (botão Sair, fechar a aba ou navegar para outra página), para a gravação e renomeia o arquivo para
  `AAAA-MM-DD HH-MM Meet <codigo-da-sala>.<ext>` na pasta de gravações do OBS.
- Fecha o OBS no final **somente se** foi a automação que o abriu.
- Se você já estiver gravando manualmente, não mexe em nada.
- Problemas (OBS não abriu, cena ausente, falha ao parar) aparecem como notificação do Chrome.

## Transcrição

Ao fim de cada gravação automática, o `transcribe.sh` roda em segundo plano e gera, ao lado do vídeo e
com o mesmo nome, o áudio mono (`.m4a`) e a transcrição (`.txt`). Um aviso do macOS mostra
"Transcrição pronta" ou "Falha na transcrição"; em caso de falha o erro fica em `<nome>.log`.
Se o `.txt` já existir, nada é refeito.

Para qualquer outro vídeo (gravação manual, download do Meet):

```bash
./transcribe.sh ~/Downloads/arquivo.mp4
```

### Serviço de transcrição

Funciona com qualquer serviço no formato da API da OpenAI (`POST /v1/audio/transcriptions`).
A configuração fica em `~/.config/meet-obs-recorder/stt.env` (criado pelo `install.sh`, permissão 600,
fora do repositório). O arquivo é lido, não executado. Variáveis de ambiente com o mesmo nome têm
prioridade (útil para um teste: `STT_LANGUAGE=pt ./transcribe.sh video.mov`); `STT_CONFIG` aponta
outro arquivo.

| Chave | Significado |
|---|---|
| `STT_URL` | endpoint `.../v1/audio/transcriptions` |
| `STT_MODEL` | modelo do serviço |
| `STT_API_KEY` | chave (enviada como `Authorization: Bearer`); vazio = sem autenticação |
| `STT_STREAM` | `true` = resposta em stream (SSE); `false` = texto de uma vez |
| `STT_LANGUAGE` | vazio = o serviço detecta; ou `pt`, `en`… |
| `STT_HEADERS` | cabeçalhos extras, um objeto JSON (veja abaixo); vazio = nenhum |

Speaches (padrão):

```
STT_URL=https://stt.praser.nl/v1/audio/transcriptions
STT_MODEL=Systran/faster-whisper-large-v3
STT_STREAM=true
```

OpenAI:

```
STT_URL=https://api.openai.com/v1/audio/transcriptions
STT_MODEL=gpt-4o-transcribe
STT_API_KEY=sk-...
STT_STREAM=true          # com whisper-1 use false
```

Groq:

```
STT_URL=https://api.groq.com/openai/v1/audio/transcriptions
STT_MODEL=whisper-large-v3
STT_API_KEY=gsk_...
STT_STREAM=false
```

Cabeçalhos extras (por exemplo, um serviço atrás do Cloudflare Access) vão em `STT_HEADERS`, uma linha
com um objeto JSON no `stt.env` (ou na variável de ambiente), com valores de exemplo aqui:

```
STT_HEADERS={"CF-Access-Client-Id": "<id>", "CF-Access-Client-Secret": "<segredo>"}
```

Não são aceitos `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`, `Content-Type` nem
`Authorization` (a chave é `STT_API_KEY`). Um `STT_HEADERS` inválido interrompe a transcrição com uma
mensagem clara, sem mostrar os valores. A chave e os cabeçalhos vão ao `curl` por um arquivo temporário
com permissão 600, nunca na linha de comando.

**Não coloque segredos na linha de comando** (`STT_API_KEY=... ./transcribe.sh`, `curl -H ...`): eles ficam
visíveis na lista de processos e no histórico do shell. Use o `stt.env` (permissão 600).

Serviços na nuvem costumam limitar o arquivo a 25 MB, o que dá cerca de 1 h 10 min de áudio no
formato gerado (mono, 48 kbit/s).

## Webhooks e arquivos na nuvem

Cada etapa do ciclo da reunião pode disparar webhooks para qualquer serviço da web, com links assinados
(que expiram) para baixar o vídeo, o áudio e a transcrição, e com o idioma da transcrição.
A configuração fica em `~/.config/meet-obs-recorder/webhooks.json` (criado pelo `install.sh`,
permissão 600, fora do repositório):

```json
{
  "storage": {
    "endpoint": "https://<conta>.r2.cloudflarestorage.com",
    "region": "auto",
    "bucket": "reunioes",
    "access_key_id": "...",
    "secret_access_key": "...",
    "prefix": "meet/",
    "addressing": "path",
    "url_expiry_days": 7
  },
  "webhooks": [
    {
      "url": "https://exemplo.com/hook",
      "method": "POST",
      "headers": {"Authorization": "Bearer ..."},
      "events": ["*"],
      "secret": "opcional"
    }
  ]
}
```

- **storage**: qualquer armazenamento compatível com S3. AWS S3: `"endpoint": "https://s3.<região>.amazonaws.com"`,
  `"region": "<região>"`, `"addressing": "virtual"`. MinIO: `"endpoint": "https://minio.exemplo:9000"`,
  `"region": "us-east-1"`. Links valem no máximo 7 dias. Com `"storage": null`, nada é enviado e os `url` vêm `null`.
- **webhooks**: `events` é uma lista de eventos ou `["*"]`; `method` padrão `POST`. Com `secret`, cada
  requisição leva `X-Meet-Signature: sha256=<HMAC-SHA256 do corpo>`.
- Entrega em segundo plano: timeout de 10 s, 3 tentativas. Falhas em
  `~/Library/Logs/meet-obs-recorder/webhooks.log`. Os eventos podem chegar fora de ordem: use `timestamp`.

| Evento | Quando |
|---|---|
| `meeting.started` / `meeting.finished` | você entra / sai da chamada |
| `recording.started` / `recording.finished` / `recording.failed` | gravação automática iniciada / arquivo pronto / falha |
| `audio_extraction.started` / `.finished` / `.failed` | extração do áudio mono |
| `transcription.started` / `.finished` / `.failed` | transcrição (inclui idioma e modelo) |
| `upload.started` / `.finished` / `.failed` | envio de cada arquivo (`upload.file`: `audio`, `transcript`, `video`) |
| `processing.finished` | fim de tudo, com os três links e o idioma |

Gravações manuais disparam só os eventos de reunião. Exemplo de corpo:

```json
{
  "event": "processing.finished",
  "timestamp": "2026-12-17T14:40:02-03:00",
  "meeting": {"id": "abc-defg-hij_2026-12-17T14:03:22-03:00", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"},
  "files": {
    "video": {"path": "/Users/.../2026-12-17 14-03 Meet abc-defg-hij.mov", "url": "https://...X-Amz-Signature=..."},
    "audio": {"path": "/Users/.../2026-12-17 14-03 Meet abc-defg-hij.m4a", "url": "https://..."},
    "transcript": {"path": "/Users/.../2026-12-17 14-03 Meet abc-defg-hij.txt", "url": "https://..."}
  },
  "transcription": {"language": "pt", "model": "Systran/faster-whisper-large-v3"}
}
```

Eventos `*.failed` trazem `"error": {"message": "..."}`; `upload.*` trazem `"upload": {"file": "..."}`.
O idioma vem de `STT_LANGUAGE` ou é detectado nos primeiros 30 s do áudio; `null` se o serviço não informar.

Verificando a assinatura (Python):

```python
import hashlib, hmac
esperado = "sha256=" + hmac.new(SEGREDO.encode(), corpo_bruto, hashlib.sha256).hexdigest()
assert hmac.compare_digest(esperado, request.headers["X-Meet-Signature"])
```

## Serviço na nuvem

Em vez de processar tudo no Mac, você pode usar o serviço em `https://meet.rocketcode.sh`: o Mac só
envia o vídeo e o serviço extrai o áudio, detecta o idioma, transcreve, guarda os arquivos, gera os links
e dispara os webhooks. O acesso é só por convite.

1. **Convite.** Peça um convite ao dono do serviço. Ele gera um link de uso único, válido por 7 dias;
   abra-o e crie sua conta.
2. **Entrar.** Não há senha: em `/entrar` informe seu e-mail e abra o link que chegar (uso único, vale
   15 min). A sessão dura 30 dias.
3. **Chave de envio.** Em `https://meet.rocketcode.sh/chaves` crie uma chave. Ela aparece uma única vez;
   copie na hora. Dá para ter várias e revogar qualquer uma.
4. **Instalar.** Rode `./install.sh`: ele pergunta o endereço do serviço (vazio = só no Mac) e a chave
   (não aparece enquanto você digita). Sem terminal, defina `MEET_CLOUD_URL` e `MEET_CLOUD_KEY` no ambiente.
   Ou crie `~/.config/meet-obs-recorder/cloud.env` com permissão 600:

   ```
   MEET_CLOUD_URL=https://meet.rocketcode.sh
   MEET_CLOUD_KEY=<sua chave>
   ```

   O instalador nunca sobrescreve um `cloud.env` existente e nunca mostra a chave. O endereço precisa ser
   `https` (exceto `localhost`) e o arquivo precisa ter permissão 600, senão é recusado.

**O que muda enquanto o `cloud.env` existir**

- O `webhooks.json` e o `stt.env` locais são **ignorados** (o log avisa). Webhooks e idioma passam a ser
  configurados no painel do serviço; os arquivos ficam no armazenamento do próprio serviço (o operador o
  configura no servidor, veja [docs/seaweedfs.md](docs/seaweedfs.md)); a transcrição usa o serviço de STT do servidor, a menos
  que você configure o seu (abaixo).
- **STT próprio.** Em `/conta`, na seção "Transcrição", escolha entre o STT do serviço e o seu: URL
  (`https`; endereços de rede interna são recusados), modelo, chave (só de escrita: em branco mantém a
  atual) e cabeçalhos extras (os nomes aparecem, os valores ficam mascarados; editar substitui todos).
  "Voltar ao STT do serviço" apaga tudo. O operador do serviço define o STT padrão e seus cabeçalhos extras
  em `STT_HEADERS` no `.env` do servidor (objeto JSON, opcional).
- O Mac envia o vídeo em partes de 64 MB, retomável. O arquivo local nunca é apagado.
- Os eventos têm o mesmo formato do PR #5, mas `files.video.path` é o caminho original no Mac,
  `audio.path` e `transcript.path` são `null`, e todo `url` é um link do serviço
  (`https://meet.rocketcode.sh/d/<token>`, válido por 7 dias).
- Se o serviço estiver fora do ar, os eventos ficam numa caixa de saída em
  `~/Library/Application Support/meet-obs-recorder/outbox/` e são reenviados depois; os que passam de
  7 dias são descartados.

**Privacidade.** Os vídeos, áudios e transcrições ficam no armazenamento do serviço até você apagar a
reunião no painel. Você só enxerga os seus.

**Voltar ao modo local.** Apague `~/.config/meet-obs-recorder/cloud.env`. Volta o comportamento descrito
acima (`stt.env` e `webhooks.json`).

## Requisitos

macOS, Google Chrome, OBS 28+ (testado com 33), `python3`, `node` e `ffmpeg` (Homebrew).

## Instalação

1. Feche o OBS e rode:

   ```bash
   ./install.sh
   ```

   Isso liga o servidor WebSocket do OBS (mantendo a senha existente, ou criando uma) e registra o
   ajudante local no Chrome.

2. No Chrome, abra `chrome://extensions`, ative **Modo do desenvolvedor**, clique em
   **Carregar sem compactação** e escolha a pasta `extension/` deste projeto. O ID mostrado deve ser
   o mesmo impresso pelo `install.sh`.

3. Abra o OBS e crie a cena **Reunião** (nome exato, com acento):
   - **+ Fonte → Captura de tela do macOS**: escolha a tela inteira ou a janela do Chrome, e em
     *Áudio* marque a captura do áudio do aplicativo/tela (é assim que a voz dos outros participantes entra).
   - **+ Fonte → Captura de entrada de áudio**: seu microfone.
   - Confira em *Configurações → Saída* a pasta e o formato de gravação.

   Depois pode fechar o OBS. Na primeira gravação o macOS pode pedir permissão de gravação de tela
   para o OBS.

Se mover a pasta do projeto, rode `./install.sh` de novo.

## Limitações conhecidas

- Quando o OBS precisa ser aberto, os primeiros ~3–5 s da reunião não são gravados.
- A detecção usa o botão "Sair da chamada" / "Leave call". Com o Meet em outro idioma, adicione o
  rótulo em `extension/src/detect.js` (`LEAVE_LABELS`).
- Avisar os participantes sobre a gravação é responsabilidade sua.

## Solução de problemas

- **Nada acontece:** em `chrome://extensions`, clique em *service worker* no card da extensão e veja o console.
- **"Não foi possível conectar ao OBS":** confira em OBS → *Ferramentas → Configurações do servidor WebSocket*
  que o servidor está ligado; rode `./install.sh` de novo com o OBS fechado.
- **"OBS is not ready to perform the request":** o OBS ainda estava carregando. A extensão agora espera ele
  terminar de carregar antes de gravar.
- A extensão espera até 60 s o OBS abrir e, se ele ainda não responder, continua tentando a cada 30 s
  enquanto você estiver na chamada; quando conseguir, avisa "Gravação iniciada com atraso". Se você
  iniciar a gravação à mão nesse meio-tempo, ela é finalizada automaticamente ao sair da chamada.
- **"Specified native messaging host not found":** rode `./install.sh` e recarregue a extensão.

## Desenvolvimento

```bash
npm run test:all
```
