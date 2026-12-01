# A Ponte: um agente A2A com MCP por dentro

Implementação do desafio **A Ponte** (MBA Engenharia de Software com IA — MCP e A2A): um servidor MCP stateless em Streamable HTTP (spec `2026-07-28`, SDK oficial `mcp==2.3.0`) com ciclo completo de MRTR (`input_required` / `requestState`) e um agente A2A v1.0 (JSON-RPC 2.0 sobre HTTP) determinístico que consome o servidor MCP por dentro e expõe a capacidade `reservar-sala` por fora.

## Como rodar

Pré-requisito: **Python 3.10 ou superior**.

A partir de um clone limpo do repositório:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

### 1. Subir o servidor MCP (Terminal 1)

Gere e exporte a chave de integridade `REQUEST_STATE_SECRET` (mínimo de 32 bytes de aleatoriedade; nunca coloque o valor no código nem no repositório) e inicie o servidor na porta `7301` com o `stderr` visível:

```bash
source .venv/bin/activate
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
python3 servidor-mcp/server.py
```

Para testar a sobrevivência do `requestState` a reinicializações do servidor MCP, basta reiniciar `python3 servidor-mcp/server.py` mantendo o mesmo `REQUEST_STATE_SECRET` exportado no ambiente.

### 2. Subir o agente A2A (Terminal 2)

```bash
source .venv/bin/activate
python3 agente/server.py
```

O agente sobe por padrão em `http://127.0.0.1:7300` (Agent Card em `GET /.well-known/agent-card.json` e JSON-RPC em `POST /a2a`) e se comunica via HTTP com o servidor MCP em `http://127.0.0.1:7301/mcp`.

### 3. Executar o validador (Terminal 3)

Com os dois processos recém-iniciados:

```bash
source .venv/bin/activate
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

## Onde a ponte acontece

A tradução entre o estado stateless do MCP (MRTR) e o estado nomeado da Task do A2A acontece em `agente/ponte.py` e `agente/mcp_client.py`. Quando `reservar_sala` retorna `resultType == "input_required"`, o método `PonteAgente._aplicar_resultado_mcp` (`agente/ponte.py`, linhas 298–313) intercepta a resposta crua do servidor MCP, extrai a chave da elicitation e a lista ordenada de alternativas via `_extrair_alternativas_de_elicitation` (`agente/ponte.py`, linhas 94–108), guarda o `requestState` opaco e os argumentos originais em `task.pending_mrtr` (`PendingMRTR`, nunca serializado em `TaskRecord.to_a2a_dict`) e chama `_manter_pausada` (`agente/ponte.py`, linhas 352–357), colocando a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>`. Quando o cliente A2A envia o `SendMessage` de continuação referenciando o mesmo `taskId`, `PonteAgente._continuar_task` (`agente/ponte.py`, linhas 230–289, em especial linhas 261–278) traduz `escolha=recusar` em `action: "decline"` ou `escolha=<id>` em `action: "accept"` e reenvia o `tools/call` por meio de `StatelessMCPClient.call_tool` (`agente/mcp_client.py`, linhas 117–139), ecoando `inputResponses` e o `requestState` sem modificação enquanto `StatelessMCPClient._request` (`agente/mcp_client.py`, linha 81) atribui um novo `id` JSON-RPC via contador monotônico (`itertools.count(1)`).

## Decisões técnicas

- **Proteção do `requestState`**: no servidor MCP (`servidor-mcp/server.py`), o `MCPServer` (`mcp==2.3.0`) é configurado com `RequestStateSecurity(keys=[segredo], ttl=600.0)`, que usa o codec nativo `AESGCMRequestStateCodec` (cifra autenticada **AES-256-GCM** com chave derivada via **HKDF-SHA256** a partir de `REQUEST_STATE_SECRET`). Além de confidencialidade e integridade (rejeitando adulterações com `-32602`), o `RequestStateBoundary` do SDK vincula no envelope o método, o nome da tool, o digest dos argumentos e o `audience` do servidor — rejeitando tanto tokens adulterados quanto retries com argumentos modificados, e mantendo tokens válidos após reinicializações do processo desde que o mesmo `REQUEST_STATE_SECRET` esteja presente no ambiente.
- **Expiração do `requestState`**: TTL de **600 segundos (10 minutos)** (`REQUEST_STATE_TTL_SECONDS = 600.0`), dentro da janela exigida de 5 a 30 minutos.
- **Armazenamento do estado das Tasks**: guardado em memória no agente em `PonteAgente._tasks: dict[str, TaskRecord]` (`agente/ponte.py`), isolando cada Task pausada por `taskId` (permitindo múltiplas Tasks em `TASK_STATE_INPUT_REQUIRED` simultaneamente sem troca de `requestState`). O campo interno `pending_mrtr` nunca é incluído em `TaskRecord.to_a2a_dict()`, garantindo que o `requestState` jamais vaze nas respostas A2A.
- **Cliente MCP stateless sem callback de elicitation**: `StatelessMCPClient` (`agente/mcp_client.py`) fala diretamente Streamable HTTP (`2026-07-28`) enviando `_meta` obrigatório, capability `{"elicitation": {"form": {}}}`, headers espelhados (`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`) e `traceparent` com o mesmo `trace-id` recebido no header HTTP do A2A (gerando novo `span-id`). Isso garante que o agente receba o `input_required` cru para pausar a Task A2A, descobrindo tools via `tools/list` e lendo `politica://uso` antes da primeira chamada de tool, sem regras de negócio duplicadas e sem uso de LLM.

## Saída do validador

```text
trace-id desta execucao: efb371489f15112fd80b14d23f507832
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
