# Meet → OBS: gravação automática de reuniões

## Intenção

Toda reunião do Google Meet feita no Google Chrome deve ser gravada pelo OBS
sem nenhuma ação manual: começa a gravar ao entrar na chamada, para ao sair.
O OBS não fica aberto o tempo todo; a automação o abre quando precisa.

## Objetivos

- Detectar a entrada real na chamada (não a sala de espera "Pronto para participar?").
- Abrir o OBS se estiver fechado, trocar para a cena "Reunião" e iniciar a gravação.
- Ao sair da chamada (botão Sair, fechar a aba, navegar para fora), parar a gravação.
- Fechar o OBS ao final **somente se** foi a automação que o abriu.
- Arquivo final com nome `AAAA-MM-DD HH-MM Meet <codigo-da-sala>.<ext>`, na pasta de gravações configurada no OBS.
- Avisar por notificação quando algo der errado (OBS não abriu, websocket recusou, cena ausente).

## Não-objetivos

- Outros navegadores ou outras plataformas (Zoom, Teams).
- Transcrição, upload ou pós-processamento das gravações.
- Publicação na Chrome Web Store (uso pessoal, extensão carregada em modo desenvolvedor).
- Montar a cena "Reunião" automaticamente (o usuário cria uma vez, com guia no README).

## Anti-objetivos (falha mesmo que "funcione")

- Gravar a sala de espera ou ficar gravando depois de sair da chamada.
- Interferir numa gravação iniciada manualmente (não parar, não renomear).
- Fechar um OBS que o usuário abriu por conta própria.
- Perder o arquivo de gravação por fechar o OBS antes de a gravação ser finalizada.

## Restrições

- macOS, Chrome, OBS 33.0.2 (obs-websocket v5 embutido; hoje **desligado**, com senha definida, porta 4455).
- Extensões do Chrome não abrem aplicativos: é necessário um *native messaging host*.
- Chrome inicia o host com PATH mínimo: o host usa caminho absoluto do interpretador.
- Os primeiros ~3–5 s da reunião não são gravados quando o OBS precisa ser aberto (aceito).

## Abordagens consideradas

- **A) Extensão + native messaging host (escolhida).** Detecção confiável pelo DOM da página, nada rodando fora de reuniões; custo: um passo de instalação (`install.sh`).
- B) Script em segundo plano consultando o Chrome via AppleScript a cada 2 s. Exige ligar "Permitir JavaScript de Apple Events" no Chrome (vale para qualquer script local), processo permanente, latência de detecção.
- C) Extensão + OBS aberto no login. Sem código para abrir o OBS, mas OBS aberto o dia todo — contra o pedido.

## Desenho

Projeto em `~/Projects/meet-obs-recorder`, três partes:

### 1. Content script (`meet.google.com/*`)
- Considera "em chamada" quando existe o botão de encerrar chamada (aria-label contendo "Sair da chamada" ou "Leave call"); observa com `MutationObserver` e confere a cada 1 s como reserva.
- Envia ao service worker `in-call`/`left-call` com o código da sala (extraído da URL). Saída só é confirmada após 2 s sem o botão (evita falsos positivos em re-renderizações).
- A lógica de detecção fica em função pura testável.

### 2. Service worker (Manifest V3)
- Máquina de estados: `idle → starting → recording → stopping → idle`. Grava enquanto houver ao menos uma aba em chamada; fechar a aba (`tabs.onRemoved`) conta como saída.
- Início: pede ao host a configuração do websocket (porta/senha lidas do `config.json` do OBS) → tenta conectar; se falhar, pede ao host para abrir o OBS e tenta conectar por até 20 s → `GetRecordStatus`: se já gravando, marca como "manual" e não faz nada → `SetCurrentProgramScene("Reunião")` (se a cena não existir, usa a atual e notifica) → `StartRecord`.
- Fim: `StopRecord` (devolve o caminho do arquivo) → pede ao host para renomear o arquivo → se a automação abriu o OBS, pede ao host para fechá-lo.
- Cliente obs-websocket v5 mínimo escrito à mão (Hello/Identify com autenticação SHA-256 via `crypto.subtle`, requests com id).
- Mantém o worker vivo durante a gravação (pings do content script a cada 20 s).

### 3. Native host (Python 3, caminho absoluto gravado pelo instalador)
- Protocolo de native messaging (mensagens JSON com prefixo de 4 bytes).
- Comandos: `get-config` (porta e senha do obs-websocket), `launch-obs` (`open -g -a OBS --args --minimize-to-tray --disable-shutdown-check`), `is-obs-running`, `quit-obs` (AppleScript `quit`), `rename` (renomeia o arquivo gravado para o padrão, sem sobrescrever).

### Instalação (`install.sh`)
- Pede para fechar o OBS se estiver aberto; liga `server_enabled` no `config.json` do obs-websocket mantendo a senha existente.
- Instala o manifesto do host em `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/` com o ID fixo da extensão (chave `key` no manifest da extensão para ID estável).
- README explica: carregar a extensão em `chrome://extensions` (modo desenvolvedor) e criar a cena "Reunião" (captura de tela/janela do Chrome com áudio + microfone).

## Testes

- Node (`node --test`): detecção de chamada, máquina de estados, autenticação do websocket, formatação do nome do arquivo.
- Python (`unittest`): framing do protocolo, leitura da config, renomeação.
- Verificação manual final: reunião de teste real (entrar, sair, fechar aba, gravação manual pré-existente, OBS já aberto vs fechado).

## Decisões deixadas ao construtor

- Seletores exatos do botão de sair (validar no Meet real e manter lista com fallback).
- Tempo de espera e intervalos de retry dentro dos limites acima.
