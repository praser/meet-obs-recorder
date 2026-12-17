# Pós-processamento na nuvem (homelab) — design

Data: 17/12/2026. Tamanho: projeto (serviço novo + mudanças no ajudante local + CT no homelab).
Base: branch `feat/webhooks` (PR #5), cujo pipeline e formato de eventos este serviço reaproveita.

## Intenção

A gravação continua no computador de cada pessoa (extensão do Chrome + OBS). **Todo o pós-processamento e
as configurações dele vão para um serviço central** rodando no homelab: extração de áudio, detecção de
idioma, transcrição, armazenamento, links de download e webhooks. Assim o usuário e seus conhecidos usam a
ferramenta sem manter Speaches, S3 e arquivos de configuração no próprio Mac.

Público: **só o dono e conhecidos convidados.** Não é um produto à venda.

## Objetivos, não-objetivos, anti-objetivos

Objetivos
- Ao fim de cada gravação, o ajudante local envia o **vídeo** ao serviço; o serviço faz o resto.
- Contas criadas pelos próprios usuários **mediante convite**; login **sem senha, por link enviado por
  e-mail** (Resend).
- Painel web por usuário: reuniões, downloads (vídeo, áudio, transcrição), webhooks, chave de envio.
- Webhooks com os **mesmos nomes de evento e o mesmo formato de corpo** do PR #5, agora disparados pelo
  serviço, com `files.*.url` apontando para links de download do serviço.
- Envio de arquivos grandes (1–3 GB) **retomável** e compatível com o limite de corpo do túnel Cloudflare.

Não-objetivos
- Cobrança, planos, cadastro aberto, termos de uso, alta disponibilidade.
- Gravação na nuvem (bot na chamada) ou captura fora do Mac/Chrome.
- Resumo por LLM, busca nas transcrições, compartilhamento de reunião entre usuários.
- Apps nativos ou aplicativo móvel.

Anti-objetivos
- Um usuário ver ou baixar qualquer coisa de outro.
- Expor o Speaches ou o SeaweedFS para fora de casa.
- Segredos (chaves de envio, segredos de webhook, credenciais S3, chave do Resend) em logs, URLs ou no git.
- Depender do serviço para gravar: se o serviço estiver fora, a gravação local acontece igual.

## Decisões do usuário (17/12/2026)

- Extensão e gravação ficam locais; pós-processamento e suas configurações vão para a nuvem.
- Usuários: só o dono e conhecidos. Hospedagem no homelab (abordagem A, abaixo).
- Contas: autocadastro **por convite**; **sem senha**, login por link no e-mail.
- E-mail: **Resend**.
- **Os vídeos também são enviados** ao servidor.
- **SeaweedFS:** está sendo criado em outra sessão. Este projeto assume que ele existe (testes usam um
  SeaweedFS em Docker local); **no fim, pedir ao dono para configurar** bucket e identidade do serviço.
- **Endereços internos bloqueados para todos:** webhooks não podem apontar para endereços
  privados, loopback, link-local ou o próprio homelab — nem os do dono (o n8n é chamado pelo endereço
  público). Checado no cadastro **e** a cada envio, após resolver o DNS (evita troca de DNS entre a
  checagem e o envio); redirecionamentos não são seguidos.
- **Vídeo pelo túnel Cloudflare: risco aceito.** Envio e download de vídeo passam pelo túnel; se a
  Cloudflare reclamar, muda-se depois.
- **STT com cabeçalhos extras e por conta** (adendo do mesmo dia): o STT pode exigir cabeçalhos extras
  (ex.: `CF-Access-Client-Id`/`CF-Access-Client-Secret`). Isso fica previsto na configuração do Mac
  (`stt.env`), no `.env` do servidor (STT padrão) e **por conta na nuvem**: cada conta pode usar o
  STT do serviço (padrão) ou o próprio (endereço, modelo, chave e cabeçalhos), configurado no painel.

## Abordagens consideradas

| Opção | Troca | Decisão |
|---|---|---|
| **A. Serviço próprio num CT do pve1**, reaproveitando o `pipeline.py`; só API e painel saem pelo túnel | custo zero, usa Speaches/SeaweedFS existentes; depende da casa estar no ar; código novo para manter | **escolhida** |
| B. Tudo no n8n (CT 113) | quase sem código; sem painel por usuário, mal com arquivos de GB, refaz em nós visuais a lógica já testada | descartada |
| C. Nuvem gerenciada (Fly.io + R2 + OpenAI STT) | independe da casa; custo mensal e por minuto, perde o Speaches | descartada (faria sentido se virasse produto) |

## Restrições conhecidas

- **Túnel Cloudflare limita o corpo de cada requisição a 100 MB** (plano Free). Vídeos de 1–3 GB exigem
  envio em partes.
- Speaches (`stt.praser.nl`) e SeaweedFS (`s3.praser.nl`) são **só rede interna** por decisão anterior
  (`homelab/docs/superpowers/specs/2026-12-16-speaches-transcription-design.md`, `…-seaweedfs-design.md`).
  O serviço os acessa por dentro; downloads saem pelo próprio serviço.
- Speaches compartilha a GPU com outros guests: **uma transcrição por vez**.
- pve1: RAM disputada (`homelab/hosts/pve1/guest-memory.txt`); `local-lvm` recusa guests acima de 80%.
  Os arquivos ficam no SeaweedFS (NAS, ~6,6 TB livres), não no disco do CT.
- Resend Free: 100 e-mails/dia, 3.000/mês; domínio `rocketcode.sh` precisa de registros DNS de verificação
  (SPF/DKIM) no Cloudflare, criados pelo dono.
- Ajudante local roda com o Python 3.9 do sistema quando o Homebrew não existe: o cliente continua só com
  biblioteca padrão.

## Como funciona

### No Mac (mudanças no que já existe)

- `install.sh` pede **endereço do serviço** e **chave de envio** (gerada no painel) e grava em
  `~/.config/meet-obs-recorder/cloud.env` (600). Sem esse arquivo, tudo continua como no PR #5 (pipeline
  local) — call do Claude, para não quebrar quem não usa o serviço.
- Eventos de reunião e gravação (`meeting.*`, `recording.*`) passam a ser enviados ao serviço (que os
  repassa aos webhooks do usuário) em vez de disparados localmente.
- Ao fim da gravação o ajudante **envia o vídeo em partes** (abaixo), em processo destacado, com o
  `meeting` junto. Notificações no Mac (call do Claude): **falha de envio** sempre; **transcrição pronta**
  só se der para saber sem processo residente novo (ver "Deixado ao construtor").
- O arquivo local nunca é apagado. Envio interrompido (Mac dormiu, rede caiu) **retoma** de onde parou na
  próxima tentativa; o ajudante tenta de novo ao iniciar e periodicamente.

### Envio em partes (retomável)

- `POST /api/uploads` com nome do arquivo, tamanho, `meeting` → o serviço abre um *multipart upload* no
  SeaweedFS e devolve `upload_id` e tamanho de parte (**64 MB**).
- `PUT /api/uploads/{id}/parts/{n}` com até 64 MB → o serviço repassa a parte ao SeaweedFS em streaming e
  guarda o ETag. Repetir uma parte é seguro.
- `GET /api/uploads/{id}` → quais partes já chegaram (para retomar).
- `POST /api/uploads/{id}/complete` → fecha o multipart e enfileira o processamento.
- Uploads abandonados há mais de 7 dias são abortados e limpos.

### No serviço

- **API** (envio, eventos, downloads) e **painel** no mesmo processo web; **worker** em processo separado
  com fila persistente, **um trabalho por vez**.
- Trabalho = o pipeline do PR #5 adaptado: baixa o vídeo do SeaweedFS para disco temporário → extrai áudio
  mono → detecta idioma (amostra de 30 s) → transcreve no Speaches → grava áudio e transcrição no SeaweedFS
  → dispara eventos. Mesmos eventos e payload: `audio_extraction.*`, `transcription.*`, `upload.*` (gravação de
  áudio e transcrição no bucket do serviço; o `upload.*` do vídeo marca o envio vindo do Mac), `processing.finished` com os três links e o idioma.
- Trabalho interrompido (reinício do CT) volta para a fila.
- **Armazenamento: obrigatoriamente o do serviço** (decisão do dono, 17/12/2026). Não há opção de o
  usuário trazer o próprio S3. Um bucket do serviço no SeaweedFS, chave `u/<user_id>/<meeting_id>/<arquivo>`,
  identidade S3 própria do serviço (nunca a admin). Os arquivos ficam **até o usuário apagar a reunião**
  no painel (call do Claude); apagar remove os objetos.
- **Links de download:** `https://<host>/d/<token>`, token assinado (HMAC) com usuário, objeto e validade
  (7 dias); o serviço lê do SeaweedFS em streaming, com suporte a `Range` (vídeo). No painel, os downloads
  usam a sessão.
- **Webhooks:** configurados por usuário no painel (URL, método, cabeçalhos, eventos, segredo), mesma
  entrega do PR #5 (3 tentativas, 10 s, assinatura `X-Meet-Signature`).

### Contas e acesso

- **Primeiro usuário = dono**, criado por comando no CT (não pelo navegador). Só o dono gera convites
  (call do Claude; o pedido foi "mediante convite").
- **Convite:** link de uso único, validade 7 dias, gerado no painel do dono. Quem abre informa o e-mail,
  recebe o link de login e a conta nasce ao primeiro acesso.
- **Login:** a pessoa digita o e-mail; o serviço envia pelo Resend um link de uso único, **15 min**. A
  resposta da tela é a mesma para e-mail cadastrado ou não. Limite de pedidos por e-mail e por IP.
  Sessão em cookie `HttpOnly; Secure; SameSite=Lax`, 30 dias, revogável ("sair de todos").
- **Chave de envio:** gerada no painel (mostrada uma vez), guardada só como hash; várias por usuário
  (um Mac cada), revogáveis.
- Dono pode desativar uma conta (desativa sessões e chaves) e ver o espaço usado por usuário.
- Segredos de webhook guardados **cifrados** no banco, com chave em `.env` 600.

### Infra no homelab

- CT novo no pve1 (Debian 13, sem privilégio), no molde de `homelab/hosts/n8n/`: `pct-create.sh`,
  `setup-ct.sh`, `docker-compose.yml`; IP fixo; núcleos fora dos do Wolf
  (`homelab/hosts/pve1/cpu-pinning.txt`); entrada em `guest-memory.txt` e no backup (`jobs.cfg`).
- Hostname público **`meet.rocketcode.sh`** (decisão do dono, 17/12/2026) pelo túnel do CT 108, **sem
  Cloudflare Access** (o envio do Mac usa a chave; o painel usa o login próprio). Fora de `praser.nl`, o
  AdGuard não intercepta: de casa também passa pelo Cloudflare, como o n8n em `coletafacildf.com.br`
  (`homelab/stacks/edge/proxy-hosts.README.md`) — sem rota local no edge.
- E-mails saem de `meet@rocketcode.sh`.
- Bucket e identidade do serviço no SeaweedFS; disco temporário do worker dimensionado para um vídeo de
  3 GB mais áudio.
- Registros DNS do Resend no Cloudflare (dono).

## Respostas a pontos do revisor (calls do Claude)

- **Base:** `feat/cloud` sai de `feat/webhooks` (PR #5, ainda não mesclado); o código compartilhado vem de lá.
- **Speaches** já responde em `stt.praser.nl` (verificado em 17/12/2026).
- **Mac sem acesso ao serviço:** eventos `meeting.*`/`recording.*` vão para uma caixa de saída em disco
  (`~/Library/Application Support/meet-obs-recorder/outbox/`) e são reenviados com o `timestamp` original
  na próxima vez que o ajudante rodar; descartados após 7 dias. Com `cloud.env` presente, o
  `webhooks.json` e o `stt.env` locais são **ignorados** (o ajudante avisa no log); não há migração automática.
- **Configurações por usuário vs. do servidor:** o servidor tem um STT padrão (URL, modelo, chave,
  cabeçalhos extras). Por usuário: idioma fixo opcional (vazio = detectar), webhooks e, opcionalmente,
  um STT próprio (URL, modelo, chave, cabeçalhos — chave e valores de cabeçalho cifrados, nunca
  mostrados de volta). O STT próprio segue o mesmo bloqueio de rede interna dos webhooks (checado no
  cadastro e a cada uso, conexão no IP checado, sem redirecionamento). Um trabalho por vez continua.
- **`files.*.path` nos webhooks do servidor:** `video.path` = caminho original no Mac (enviado no início
  do upload); `audio.path` e `transcript.path` = `null`. Os `url` são sempre os links do serviço.
- **Conta desativada:** dados mantidos; o dono pode apagá-los à parte no painel.

## Escolhas técnicas (calls do Claude)

- Código do serviço em `meet-obs-recorder/server/`; infra no repositório `homelab`.
- Python 3.12, FastAPI, SQLite (WAL), páginas renderizadas no servidor (Jinja2), sem SPA; ffmpeg no
  container. Fila na própria SQLite.
- Reaproveitar `host/s3.py` (acesso do serviço ao SeaweedFS), `host/webhooks.py` e a lógica de `host/pipeline.py` (extraindo o que for
  comum para o servidor importar).
- Cliente do Mac continua só com biblioteca padrão.

## Deixado ao construtor

- Esquema do banco, rotas do painel, layout das páginas (simples, em pt-BR).
- Política de novas tentativas do envio no Mac (backoff, quando retomar).
- Se e como avisar o Mac de "transcrição pronta" (resposta longa, consulta ao status depois do envio, ou
  apenas e-mail/webhook) — escolher o mais simples que não exija processo residente novo.
- IP e ID do CT, tamanho de disco e RAM dentro das restrições acima.
