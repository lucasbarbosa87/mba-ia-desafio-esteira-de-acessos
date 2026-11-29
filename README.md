# Esteira de acessos da Nimbus

O RH escreve o pedido de admissão ou de desligamento em português. Um agente Gemini lê o texto, o código confere os dados no diretório pelo MCP, e um workflow do Google ADK 2 aplica a política e provisiona os quatro sistemas em paralelo. O que é sensível espera a aprovação do gestor.

O modelo lê o pedido, a política decide o acesso, e o código garante que cada acesso aconteça uma vez só.

## Arquitetura

```
POST /pedidos ──► Runner (App + SqliteSessionService + PluginAuditoria)
                     │
START → preparar → extrator (LLM) → conferir ──┬─ "perguntar" ──► perguntar_rh ──► (volta ao extrator)
                                               │
                                               ├─ "admissao" ──► criar_email  ┐
                                               │                 criar_github │
                                               │                 criar_chat   ├─► juntar_admissao ──► concluir
                                               │                 criar_nuvem  │
                                               │                 aprovacao    ┘   (pausa só este ramo)
                                               │
                                               └─ "desligamento" ► revogar_email  ┐
                                                                   revogar_github ├─► juntar_desligamento ──► concluir
                                                                   revogar_chat   │
                                                                   revogar_nuvem  ┘
```

O grafo está em [`esteira/workflow.py`](esteira/workflow.py), no `Workflow(name="esteira", edges=[...])` do fim do arquivo.

| Nó | Tipo | O que faz e por quê |
|---|---|---|
| `preparar` | código | Pega o texto do RH e consulta `listar_times` e `listar_cargos` pelo MCP para montar o catálogo que vai no prompt. Assim o modelo vê os ids válidos sem ler o arquivo. |
| `extrator` | `LlmAgent` com `output_schema=PedidoExtraido` ([`esteira/agente.py`](esteira/agente.py)) | Único ponto com modelo. Devolve tipo, pessoa, time, cargo e nível, ou `null` quando o texto não diz. Usa `include_contents="none"` porque cada volta recebe o texto acumulado com as perguntas e respostas, e `temperature=0`. |
| `conferir` | código | Confere cada campo no diretório pelo MCP (`consultar_time`, `listar_cargos`, `consultar_colaborador`). Se falta dado ou o dado não existe, roteia para `perguntar`. Se está tudo certo, aplica a política e roteia para `admissao` ou `desligamento`. |
| `perguntar_rh` | código com `RequestInput` | Pausa o fluxo com uma pendência `dado_faltante`. Quando o RH responde, junta pergunta e resposta ao texto e volta ao extrator. É um ciclo no grafo, não um laço em Python. |
| `criar_*` (4 nós) | código, `retry_config` | Um nó por sistema, todos saindo do mesmo roteamento (fan-out). Atendem os acessos não sensíveis. |
| `aprovacao` | código com `RequestInput`, `rerun_on_resume=True` | Quinto ramo do fan-out. Sem sensíveis, termina na hora. Com sensíveis, pausa com uma pendência `aprovacao` que traz o gestor e a lista dos acessos. Na retomada, cria os sensíveis se o gestor aprovar, ou termina vazio se ele recusar. |
| `revogar_*` (4 nós) | código, `retry_config` | Fan-out do desligamento, um nó por sistema. |
| `juntar_*` | `JoinNode` | Espera todos os ramos. O pedido só conclui quando os quatro sistemas, e a aprovação quando há, terminaram. |
| `concluir` | código | Marca o pedido como `concluido` e registra o resumo na trilha. |

Arquivos do pacote:

- [`esteira/politica.py`](esteira/politica.py): política e regra do e-mail, código puro, com um self-check (`uv run python -m esteira.politica`).
- [`esteira/diretorio.py`](esteira/diretorio.py): cliente MCP do diretório, em `http://localhost:8765/mcp`.
- [`esteira/sistemas.py`](esteira/sistemas.py): chamadas aos quatro sistemas com conferência antes de cada escrita e repetição com backoff.
- [`esteira/auditoria.py`](esteira/auditoria.py): SQLite com pedidos, acessos e trilha, mais o `PluginAuditoria` do ADK.
- [`esteira/api.py`](esteira/api.py): FastAPI com o contrato, por cima de `Runner` e `App`.

Por que cada escolha:

- **Conferência em código, não pelo agente.** O enunciado permite os dois caminhos, desde que a conferência passe pelo MCP. Em código ela é determinística, gasta menos chamadas ao modelo e não sofre com o modelo pequeno que "devolve resposta vazia depois de chamar ferramenta".
- **Ramos paralelos no grafo, não um `asyncio.gather` escondido.** O `JoinNode` deixa a junção explícita. A pausa de um ramo (`aprovacao`) não trava os irmãos, então os não sensíveis já existem enquanto o gestor decide.
- **Estado do pedido fora da sessão do ADK.** As tabelas `pedidos`, `acessos` e `trilha` em `var/esteira.db` são o que a API devolve. A sessão do ADK, em `var/sessoes.db`, guarda só a execução do grafo para retomar. As duas sobrevivem a reinício.
- **Modelo.** Medi os modelos liberados nas frases do avaliador.
  - `gemini-2.5-*` responde 404, porque foi aposentado.
  - `gemini-flash-latest` respondeu 503 e chegou a 280 s numa chamada.
  - `gemini-3.1-flash-lite` (1,0 s), `gemini-3.5-flash` (2,4 s) e `gemini-3.5-flash-lite` (6,3 s) acertaram os 5 casos.
  - O padrão é `gemini-3.5-flash`, para validar, e usei `gemini-3.1-flash-lite` para desenvolver, porque as cotas são separadas.
  - O cliente repete 429 e 503 do Gemini com backoff (`http_options` em `agente.py`).

## Garantias

### Garantia 1: quem decide acesso é a política

- [`esteira/politica.py`](esteira/politica.py), função `acessos_previstos(time, nivel)`: soma os blocos `todos`, `por_time[time]` e `por_nivel[nivel]` de `dados/politica.json` e separa o que está em `sensiveis`.
- [`esteira/workflow.py`](esteira/workflow.py), em `conferir`: `pedido["acessos"] = acessos_previstos(info_time["id"], nivel_ok)`. Os nós `criar_*` e `aprovacao` só leem `node_input["acessos"]`.

**Por que não depende do modelo:** o `PedidoExtraido` não tem campo de acesso nenhum, então o modelo não tem como pedir, acrescentar ou tirar acesso. Ele entrega no máximo um id de time e de nível, e esses ids só passam depois de conferidos no diretório. Contra chute de time válido, `conferir` também exige que o time apareça no texto do RH (linha `citado = ...`). Nada é importado de `nimbus/`, e a política é lida do JSON.

### Garantia 2: nada sensível sem o gestor

- [`esteira/workflow.py`](esteira/workflow.py), nó `aprovacao`:
  - pausa com `RequestInput(interrupt_id="aprovacao", payload={"tipo": "aprovacao", "gestor": ..., "acessos_sensiveis": ...})`;
  - só chama `sistemas.adicionar_github` e `sistemas.atribuir_nuvem` para os sensíveis quando `resposta.get("aprovado") is True`;
  - registra `decisao_gestor` na trilha.
- O gestor vem de `consultar_time` pelo MCP, e não do modelo.
- O nó é o quinto ramo de `ramos_admissao`, ao lado dos quatro `criar_*`. A pausa trava só esse ramo, os não sensíveis seguem e o `JoinNode` segura a conclusão.
- **Reinício:** a sessão fica em `SqliteSessionService` ([`esteira/api.py`](esteira/api.py)) e a pendência fica na tabela `pedidos`. Depois do Ctrl+C, a resposta vira um `FunctionResponse` para `adk_request_input` com o mesmo id, e o ADK reconstrói o grafo a partir dos eventos salvos.
- **Resposta repetida:** em `responder`, a API consome a pendência (`salvar_pedido(pid, pendencia=None)`) antes de retomar. A segunda resposta com o mesmo id cai no `409`.

**Por que não depende do modelo:** o modelo nunca vê a lista de sensíveis nem a resposta do gestor. A decisão é um booleano validado na API (`422` se não for `true` ou `false`) e comparado com `is True` no código.

### Garantia 3: cada acesso acontece uma vez só

Fica em [`esteira/sistemas.py`](esteira/sistemas.py). Regra única: antes de cada tentativa de escrita, o código confere o estado real. As leituras não sofrem as falhas injetadas. Se o efeito já está lá, inclusive o de uma tentativa que gravou e respondeu `504`, não escreve de novo. `_insistir` repete com backoff exponencial, até 10 tentativas.

| Sistema | Defesa |
|---|---|
| E-mail (`criar_email`) | `409` conta como sucesso: a tentativa anterior criou. |
| GitHub (`adicionar_github`) | `PUT` é idempotente por contrato. |
| Chat (`adicionar_chat`) | `GET` dos membros antes de cada `POST`, e `Idempotency-Key` fixa por `pedido:canal:email`. |
| Nuvem (`atribuir_nuvem`) | Sem chave de idempotência: `GET /nuvem/papeis?email=` antes de cada `POST`. É isso que segura o `grava_e_falha`. |

Os nós de sistema também têm `retry_config=REPETIR` no workflow. Repetir o nó inteiro é seguro porque cada passo confere antes de escrever. Nada é criado repetido para limpar depois: no passo 8 do avaliador, o registro não tem nenhum efeito `duplicado`.

**Por que não depende do modelo:** a camada de sistemas recebe e-mail e listas prontas. O modelo nem sabe que ela existe.

### Garantia 4: os quatro sistemas em paralelo

- [`esteira/workflow.py`](esteira/workflow.py): `ramos_admissao = (criar_email, criar_github, criar_chat, criar_nuvem, aprovacao)` sai do roteamento `"admissao"` como fan-out e entra em `JoinNode(name="juntar_admissao")`. O mesmo vale para `ramos_desligamento`.
- Dentro de um sistema, os itens também saem juntos (`asyncio.gather` em `sistemas.py`). Na nuvem isso é seguro porque cada passo confere só o próprio papel.
- No `GET /admin/registro`, as escritas de uma admissão começam no mesmo milissegundo e terminam cerca de 800 ms depois, todas sobrepostas.

**Por que não depende do modelo:** a forma do grafo é fixa no código, e o modelo só decide a rota através de um campo (`tipo`) que o código confere.

### Garantia 5: desligamento não deixa sobra

- [`esteira/politica.py`](esteira/politica.py), `tudo_que_a_politica_concede()`: todos os times do GitHub e canais citados em qualquer bloco, inclusive `sensiveis`. É o escopo dos nós `revogar_*`.
- [`esteira/sistemas.py`](esteira/sistemas.py):
  - `remover_github` e `remover_chat` conferem cada time e canal do escopo e removem onde a pessoa está. O `DELETE` do chat remove todos os registros do e-mail, inclusive duplicados antigos.
  - `remover_nuvem` lista as atribuições pelo e-mail e remove cada uma pelo id. Assim, nunca toca atribuição de outra pessoa.
  - `remover_email` aceita `404` depois de um `504` que gravou.
- A pessoa precisa existir e estar ativa no diretório (`consultar_colaborador` em `conferir`). O e-mail usado é o do diretório, não um derivado do texto.
- Com um sistema fora do ar, `_insistir` repete até concluir. Foi o caso do passo 10, com e-mail indisponível 2 vezes.

**Por que não depende do modelo:** o modelo só identifica a pessoa. O que revogar sai da política e do estado real dos sistemas.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` lê a tabela `trilha` de `var/esteira.db`, que sobrevive a reinício. As etapas:

| Etapa | Conteúdo | Quem grava |
|---|---|---|
| `texto_rh` | texto livre de cada mensagem | `PluginAuditoria.on_user_message_callback` |
| `pedido_extraido` | o que o modelo devolveu | `conferir` |
| `pedido_estruturado` | pedido conferido, com e-mail, gestor e acessos | `conferir` |
| `pendencia_aberta` | cada pergunta ao RH ou pedido de aprovação, com a mensagem | plugin, ao ver o evento `adk_request_input` |
| `resposta_humana` | a resposta recebida | plugin |
| `decisao_gestor` | aprovado ou recusado, gestor e acessos em questão | nó `aprovacao` |
| `chamada_sistema` | cada tentativa HTTP com método, caminho e status (inclusive 503 e 504) | `sistemas._chamar` |
| `saida_no` | saída de cada nó do grafo | plugin, `on_event_callback` |
| `concluido`, `erro` | fim do pedido | `concluir` e `api._executar` |

### Limitações do framework encontradas e como contornei

1. **A saída do agente não chega ao plugin como saída de nó confiável.** O pedido extraído é gravado explicitamente por `conferir`, que recebe essa saída como `node_input`, em vez de depender só do plugin.
2. **Responder de novo um `RequestInput` já respondido faz o ADK rodar o nó outra vez.** Vi isso num spike: o nó de aprovação foi reexecutado. O 409 e o "nada muda" ficam na API, que consome a pendência antes de retomar.
3. **Retomada fora do `adk web`.** Uso `create_request_input_response` (`google.adk.workflow.utils._workflow_hitl_utils`), o mesmo helper que o ADK usa internamente, para montar o `FunctionResponse` de `adk_request_input`. O módulo é privado. Se ele sumir numa versão futura, basta montar `types.Part(function_response=types.FunctionResponse(id=..., name="adk_request_input", response=...))`.
4. **Nó gerador não pode dar `return valor`.** Nós com `RequestInput` emitem a saída com `yield Event(output=...)`.

## Como rodar

Pré-requisitos:

- Python 3.12 e [uv](https://docs.astral.sh/uv/).
- Chave do Google AI Studio.
- `google-adk==2.14.1`, fixado no `pyproject.toml`.

Variáveis do `.env`, a partir do `.env.example`:

| Variável | Valor |
|---|---|
| `GOOGLE_API_KEY` | chave do Google AI Studio |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE` |
| `GEMINI_MODEL` | modelo do agente, padrão `gemini-3.5-flash` |

```bash
cp .env.example .env        # preencha GOOGLE_API_KEY
uv sync
```

Três terminais, todos a partir da raiz do projeto:

```bash
uv run nimbus-sistemas                          # sistemas simulados em http://localhost:8100
uv run nimbus-diretorio                         # diretório MCP em http://localhost:8765/mcp
uv run uvicorn esteira.api:api --port 8000      # API da esteira em http://localhost:8000
```

Exemplo:

```bash
curl -s -X POST localhost:8000/pedidos -H 'Content-Type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

Os bancos ficam em `var/esteira.db` (pedidos e trilha) e `var/sessoes.db` (sessões do ADK). Para começar do zero, pare a API, apague os dois e chame `POST /admin/reset`.
