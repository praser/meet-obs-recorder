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

Serviços na nuvem costumam limitar o arquivo a 25 MB, o que dá cerca de 1 h 10 min de áudio no
formato gerado (mono, 48 kbit/s).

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
- **"Specified native messaging host not found":** rode `./install.sh` e recarregue a extensão.

## Desenvolvimento

```bash
npm run test:all
```
