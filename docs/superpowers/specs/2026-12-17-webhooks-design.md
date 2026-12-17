# Webhooks e arquivos na nuvem

## Intenção
Avisar qualquer serviço da web, por webhook, a cada etapa do ciclo de uma reunião, com links para baixar
o vídeo, o áudio e a transcrição e com o idioma da transcrição, para que automações externas
(resumos, atas, CRM, Slack…) usem o resultado sem acesso ao Mac.

## Objetivos
- Webhooks configuráveis (URL, método, cabeçalhos, eventos, segredo para assinatura) para todos os eventos do ciclo, incluindo falhas.
- Arquivos enviados para um armazenamento compatível com S3; o webhook leva links assinados que expiram.
- Idioma da transcrição no corpo (detectado ou fixado).

## Não-objetivos
- Corpo da requisição personalizável por modelo (template). O corpo é um JSON fixo e documentado.
- Garantia de ordem de entrega entre eventos (cada um traz `timestamp`).
- Envio multipart para arquivos acima de 5 GB (limite de um PUT único).
- Gravações manuais: só os eventos de reunião.

## Anti-objetivos
- Atrasar ou quebrar a gravação por causa de webhook ou envio.
- Expor chaves (S3, segredo do webhook) na lista de processos, no repositório ou nos logs.
- Links públicos sem expiração.

## Abordagens consideradas (arquivos)
- **S3 compatível com links assinados (escolhida)**: funciona com o Mac desligado, links privados e com expiração; exige bucket e chave.
- Mac servindo por túnel: sem envio, mas depende do Mac ligado e expõe um servidor local.
- Google Drive: link direto exige compartilhamento público sem expiração e é pouco confiável para downloads automáticos.

## Configuração
`~/.config/meet-obs-recorder/webhooks.json` (permissão 600, criado pelo `install.sh` sem webhooks nem storage; nunca sobrescrito):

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
    { "url": "https://exemplo.com/hook", "method": "POST", "headers": {"Authorization": "Bearer x"},
      "events": ["*"], "secret": "opcional" }
  ]
}
```
- Sem `storage`: nada é enviado e os `url` vêm `null`. `url_expiry_days` máximo 7 (limite do SigV4).
- `events`: nomes exatos ou `"*"`. `method` padrão `POST`. Com `secret`, cabeçalho `X-Meet-Signature: sha256=<HMAC-SHA256 do corpo>`.

## Eventos
| Evento | Origem | Quando |
|---|---|---|
| `meeting.started` / `meeting.finished` | extensão | aba entra / sai da chamada |
| `recording.started` / `recording.finished` / `recording.failed` | extensão | `StartRecord` ok / arquivo renomeado / falha ao iniciar ou parar |
| `audio_extraction.started` / `.finished` / `.failed` | pipeline | ffmpeg |
| `transcription.started` / `.finished` / `.failed` | pipeline | serviço STT |
| `upload.started` / `.finished` / `.failed` | pipeline | um por arquivo (`upload.file`: `video`, `audio`, `transcript`) |
| `processing.finished` | pipeline | fim de tudo; traz todos os links e o idioma |

Ordem do pipeline (após `recording.finished`): extrair áudio → transcrever → enviar áudio → enviar transcrição →
enviar vídeo (o maior por último, para a transcrição chegar antes) → `processing.finished`.
Falha num envio não impede os seguintes; `processing.finished` sai sempre que a transcrição terminou, com `url: null` no que falhou.

## Corpo (JSON, `Content-Type: application/json`)
```json
{
  "event": "transcription.finished",
  "timestamp": "2026-12-17T14:40:02-03:00",
  "meeting": {"id": "abc-defg-hij_2026-12-17T14:03:22-03:00", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"},
  "files": {
    "video": {"path": "/Users/…/2026-12-17 14-03 Meet abc-defg-hij.mov", "url": null},
    "audio": {"path": "…m4a", "url": null},
    "transcript": {"path": "…txt", "url": null}
  },
  "transcription": {"language": "pt", "model": "Systran/faster-whisper-large-v3"},
  "upload": {"file": "video"},
  "error": {"message": "…"}
}
```
Campos ausentes em eventos onde não se aplicam (`upload` só em `upload.*`, `error` só em `*.failed`).
`files.*.url` é preenchido assim que o arquivo é enviado; eventos seguintes já levam os links existentes.
Rodando `transcribe.sh` à mão: `meeting` derivado do nome do arquivo quando segue o padrão, senão `null`.

## Idioma
- `STT_LANGUAGE` definido: usado e reportado.
- Vazio: envia os primeiros 30 s com `response_format=verbose_json`, lê `language`, e transcreve o arquivo inteiro com esse idioma.
  Se o serviço não devolver idioma: transcreve com detecção automática e reporta `null`.
- Speaches devolve nomes (`portuguese`) ou códigos; o corpo usa o código ISO 639-1 quando reconhecível (`pt`), senão o valor recebido.

## Entrega
- Ajudante local: comando `emit {event, data}` responde na hora e inicia um processo destacado que entrega.
- Pipeline: chama o mesmo entregador (`host/webhooks.py`) destacado.
- Timeout 10 s, 3 tentativas (espera 2 s, 8 s), sucesso = HTTP 2xx. Falhas em `~/Library/Logs/meet-obs-recorder/webhooks.log` (sem cabeçalhos nem segredos).

## Envio S3
- Python stdlib, AWS Signature V4: PUT único com `x-amz-content-sha256: UNSIGNED-PAYLOAD`, corpo em streaming do arquivo;
  link de download por URL pré-assinada (GET). Endereçamento `path` (padrão) ou `virtual`.
- Chave do objeto: `<prefix><nome do arquivo>`.
- Credenciais lidas do arquivo de configuração, nunca passadas na linha de comando.
