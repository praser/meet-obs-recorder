# Configurar o SeaweedFS para o serviço na nuvem

O serviço (`server/`) guarda vídeos, áudios e transcrições num único bucket S3 do SeaweedFS, com chaves
`u/<user_id>/<meeting_id>/<arquivo>`. O armazenamento **não** é configurado no painel: é só o `.env` do
servidor. O SeaweedFS continua só na rede interna; quem fala com ele é o serviço, nunca o Mac nem o
navegador (os downloads passam por `https://meet.rocketcode.sh/d/<token>`).

## O que fazer no SeaweedFS

1. **Criar o bucket** (no `weed shell`, apontando para o master):

   ```
   s3.bucket.create -name meet-cloud
   ```

2. **Criar uma identidade só para o serviço**, com acesso apenas a esse bucket. Nunca use a identidade
   admin. As chaves geradas aqui vão para o `.env` do servidor e não devem ir para o repositório.

   ```
   s3.configure -user=meet-cloud -access_key=<ACCESS_KEY> -secret_key=<SECRET_KEY> \
     -buckets=meet-cloud -actions=Read,Write,List -apply
   ```

   `Read` cobre `GetObject` (com `Range`); `Write` cobre `PutObject`, `DeleteObject` e o envio em partes
   (`CreateMultipartUpload`, `UploadPart`, `CompleteMultipartUpload`, `AbortMultipartUpload`). `List` é
   opcional hoje, mas ajuda a inspecionar o bucket com a mesma chave. Não precisa de `Admin` nem de
   `Tagging`.

   Se a configuração do S3 vier de um `s3.json` (`weed s3 -config=...`) em vez do `s3.configure`, a
   identidade equivalente é:

   ```json
   {
     "name": "meet-cloud",
     "credentials": [{"accessKey": "<ACCESS_KEY>", "secretKey": "<SECRET_KEY>"}],
     "actions": ["Read:meet-cloud", "Write:meet-cloud", "List:meet-cloud"]
   }
   ```

3. **Liberar a rede**: o CT do serviço (web e worker) precisa alcançar a porta S3 do SeaweedFS
   (padrão `8333`). Mais nada precisa chegar nele.

4. **Preencher o `.env` do servidor** (veja `server/.env.example`):

   ```
   S3_ENDPOINT=http://<host-do-seaweedfs>:8333
   S3_BUCKET=meet-cloud
   S3_ACCESS_KEY_ID=<ACCESS_KEY>
   S3_SECRET_ACCESS_KEY=<SECRET_KEY>
   #S3_REGION=us-east-1   # padrão; o SeaweedFS aceita qualquer região
   #S3_ADDRESSING=path    # padrão; mantenha "path" no SeaweedFS
   ```

## O que não precisa configurar

- **Tamanho das partes**: o serviço usa partes de 64 MiB (abaixo do limite de 100 MB do Cloudflare e
  acima do mínimo de 5 MiB do S3). Nada a ajustar no SeaweedFS.
- **Limpeza de envios parados**: o worker aborta sozinho os multipart sem conclusão há mais de 7 dias.
  Não é preciso regra de ciclo de vida no bucket.
- **Expiração dos arquivos**: os arquivos ficam até o usuário apagar a reunião no painel. Os links de
  download valem 7 dias, mas são do serviço, não presigned do S3.
- **CORS e acesso público**: o bucket continua privado.

## Conferir

Depois de subir o serviço, um envio de teste pelo Mac deve criar objetos em
`meet-cloud/u/<user_id>/<meeting_id>/`, e o link de download do painel deve tocar o vídeo (isso usa
`Range`). Com `MEET_S3_LIVE` apontando para um JSON de storage, `host/test_s3_live.py` testa multipart,
`Range` e exclusão contra o bucket de verdade.
