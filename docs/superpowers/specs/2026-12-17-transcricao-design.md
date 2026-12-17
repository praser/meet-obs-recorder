# Transcrição automática das gravações

## Intenção
Ao fim de cada gravação automática do Meet, gerar ao lado do vídeo, com o mesmo nome, o áudio mono
(`.m4a`) e a transcrição em texto limpo (`.txt`), sem ação manual.

## Objetivos / não-objetivos
- Disparo só nas gravações automáticas (após a renomeação). Gravações manuais e downloads do Meet: rodar o script à mão.
- Nada é apagado. Se o `.txt` já existe, não refaz.
- Não bloqueia a automação de gravação: roda em segundo plano.

## Abordagens
- **Ajudante local inicia o script destacado após renomear (escolhida)**: sabe o momento exato e o nome final.
- Vigiar a pasta com launchd: pegaria gravações manuais, mas precisaria detectar arquivo ainda sendo escrito.
- Evento do OBS via script do OBS: só funciona com o OBS aberto e duplica a lógica de nome.

## Desenho
- `transcribe.sh <video>` (zsh): PATH inclui `/opt/homebrew/bin`; `ffmpeg -y -i V -vn -ac 1 -c:a aac -b:a 48k B.m4a`;
  `curl -NsS --fail-with-body $STT_URL -F file=@B.m4a -F model=Systran/faster-whisper-large-v3 -F language=pt -F stream=true`
  → `host/sse_to_text.py` → `B.txt.part` → `mv` para `B.txt` só no sucesso.
  `STT_URL` padrão `https://stt.praser.nl/v1/audio/transcriptions`.
- SSE do Speaches: linhas `data: {...}`; `type: transcript.text.delta` traz `delta` (um trecho; gravar `strip()` um por linha);
  `transcript.text.done` traz `text` (vazio na prática; usar só se nenhum delta veio). Evento com `type` contendo `error` → falha.
- Falha: mensagem em `B.log`, `.txt.part` removido, notificação "Falha na transcrição: <nome>". Sucesso: notificação
  "Transcrição pronta: <nome>". Notificações via `osascript display notification`.
- Ajudante: comando `post-process {path}` inicia `transcribe.sh path` com `start_new_session=True`, saídas em /dev/null, e responde na hora.
- Extensão: após `rename`, `host.postProcess(novoCaminho)`; erro aqui gera aviso "Falha ao iniciar a transcrição: …" e não impede fechar o OBS.

## Serviço configurável (adendo)
- Qualquer API no formato OpenAI (`POST .../v1/audio/transcriptions`, multipart `file`, `model`): Speaches, OpenAI, Groq, LocalAI.
  Serviços com API própria (Deepgram etc.) ficam fora.
- Arquivo `~/.config/meet-obs-recorder/stt.env` (permissão 600, fora do repositório; `STT_CONFIG` aponta outro).
  Linhas `CHAVE=valor`, só chaves `STT_*`, comentários `#`; o arquivo é lido, não executado.
  `STT_URL`, `STT_MODEL`, `STT_API_KEY` (vazio = sem autenticação), `STT_STREAM` (`true`/`false`), `STT_LANGUAGE` (vazio = detectar).
- Prioridade: variável de ambiente > arquivo > padrão (Speaches atual, stream ligado).
- Chave enviada como `Authorization: Bearer` via `-H @arquivo` (não aparece na lista de processos).
- `STT_STREAM=false`: `-F response_format=text`, resposta gravada direto no `.txt`.
- `install.sh` cria o arquivo com os valores atuais se não existir; nunca sobrescreve.
