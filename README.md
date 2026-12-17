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
com o mesmo nome, o áudio mono (`.m4a`) e a transcrição (`.txt`) feita em `stt.praser.nl`
(faster-whisper large-v3, idioma detectado automaticamente). Um aviso do macOS mostra "Transcrição pronta" ou
"Falha na transcrição"; em caso de falha o erro fica em `<nome>.log`. Se o `.txt` já existir, nada é refeito.

Para qualquer outro vídeo (gravação manual, download do Meet):

```bash
./transcribe.sh ~/Downloads/arquivo.mp4
```

Outro servidor: `STT_URL=https://.../v1/audio/transcriptions ./transcribe.sh video.mp4`.
Forçar o idioma: `STT_LANGUAGE=pt ./transcribe.sh video.mp4`.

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
