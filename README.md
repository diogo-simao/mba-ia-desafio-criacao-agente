# Assistente virtual do Residencial Aurora

API em Python com Google ADK. Pelo chat, o morador reserva áreas comuns, cancela as próprias reservas, autoriza visitantes e tira dúvidas sobre o regulamento. O modelo conduz a conversa e o código decide o que é permitido: as regras estão nas tools e no banco de dados, e continuam valendo com qualquer texto que o morador escreva.

## Arquitetura

```
POST /sessoes/{id}/mensagens ──► aurora_assistant
                                  ├─ transfere ─► reservations_specialist ─┐
                                  ├─ transfere ─► visitors_specialist ─────┼─► tools ─► var/condominio.db
                                  └─ AgentTool ─► regulations_specialist ──► read_chapter ─► dados/regulamento.md

POST /sessoes/{id}/confirmacoes ─► Runner ─► especialista que pediu a confirmação
GET  /apartamentos/{numero}/... ─► var/condominio.db, sem passar pelo modelo
```

| Agente | O que faz | Como é acionado | Por quê |
| --- | --- | --- | --- |
| `aurora_assistant` (principal) | Recebe toda mensagem nova e escolhe o especialista. Não lê nem grava dados do condomínio. | Raiz do `App` | Um ponto de entrada, com um prompt curto que só distribui trabalho. |
| `reservations_specialist` | Lista, consulta disponibilidade, reserva e cancela. | Subagente, por transferência | A confirmação pausa a execução, e a resposta precisa voltar para o agente que a pediu. Num subagente, os eventos ficam na sessão do morador e o Runner acha esse agente. |
| `visitors_specialist` | Lista e autoriza visitantes. | Subagente, por transferência | O mesmo motivo. Separado das reservas, cada agente vê só as tools do próprio assunto. |
| `regulations_specialist` | Lê um capítulo e responde a dúvida. | `AgentTool` do principal | O `AgentTool` roda numa sessão própria, em memória, que é descartada. O capítulo fica nela e a sessão do morador recebe só a resposta. |

O código fica em `aurora/`:

| Arquivo | Conteúdo |
| --- | --- |
| `agents.py` | Agentes, instruções e configuração do Gemini |
| `tools.py` | Tools dos especialistas, apartamento da sessão e pedido de confirmação |
| `condominium.py` | Regras de negócio e gravação em SQLite |
| `regulations.py` | Divisão do regulamento em capítulos |
| `chat.py` | Runner, sessões, confirmações pendentes e retomada |
| `api.py` | Rotas do contrato |
| `restore.py` | Comando de restauração |

Decisões que valem explicar:

- **ADK 2.16.1, versão exata no `pyproject.toml`.** O enunciado relata que, na 2.2.0 e na 2.9.1, o agente escolhido na retomada mudava conforme a configuração. O changelog da 2.12.0 traz correções nesse ponto: a resposta vai para o subagente que pediu, mesmo sem a retomada do `App` ligada, e a tool confirmada roda uma vez por aprovação.
- **Volta ao principal bloqueada nos subagentes** (`disallow_transfer_to_parent`). Sem isso, a mensagem seguinte iria direto para o último especialista que respondeu. Assim, toda mensagem nova começa no principal. Os subagentes ainda podem transferir um para o outro, para pedidos que misturam reserva e visitante.
- **SQLite em dois arquivos, sem serviço externo.** `var/condominio.db` guarda reservas e visitantes. `var/sessoes.db` é do `SqliteSessionService` do ADK. A documentação do ADK cita o `DatabaseSessionService` e o `VertexAiSessionService` como não suportados na confirmação de tools, e por isso nenhum dos dois é usado.
- **Um processo por vez na API.** A trava que serializa as mensagens de uma mesma sessão fica em memória. A exclusividade das reservas não depende dela: quem garante é o banco, inclusive entre processos.

## Garantias

### 1. Cobrança ou acesso só com confirmação

- **Onde:** `_require_confirmation`, em [aurora/tools.py](aurora/tools.py), chamada por `reserve_area` (quando a área tem taxa) e por `authorize_visitor` (sempre). O `409` e a retomada estão em `Chat.confirm` e `pending_confirmations`, em [aurora/chat.py](aurora/chat.py).
- **Por que não depende do modelo:** a tool só grava quando `tool_context.tool_confirmation` chega aprovado. Esse campo é preenchido pelo ADK a partir da resposta que a rota de confirmações envia ao Runner. Ele não é argumento da tool, então o modelo não tem como escrevê-lo, e uma mensagem do tipo "já estou confirmando" é só texto. A taxa vem de `dados/areas.json`.
- **Uma única vez:** `pending_confirmations` lê os eventos gravados. Um `id` desconhecido, já respondido ou de outra sessão recebe `409` antes de chegar ao Runner. Além disso, a reserva guarda o identificador da chamada na coluna `operacao`, que é única, e repetir a mesma chamada não grava de novo.
- **Aceita, mas não executada:** a confirmação só sai da lista quando a tool devolve o resultado. Se a execução cair no meio, ela continua pendente e pode ser respondida de novo. Se o Runner terminar sem executar a ação, `Chat.confirm` gera erro em vez de responder `200`.

### 2. Cada sessão pertence a um apartamento

- **Onde:** `Chat.create`, em [aurora/chat.py](aurora/chat.py), grava o apartamento no estado da sessão, e `_apartment`, em [aurora/tools.py](aurora/tools.py), lê. São os únicos pontos que escrevem e que leem esse valor para acessar dados.
- **Por que não depende do modelo:** nenhuma tool tem parâmetro de apartamento. Se o modelo mandar um mesmo assim, o ADK descarta o argumento, porque ele não existe na função. As consultas e o cancelamento filtram pelo apartamento da sessão em `Condominium.reservations`, `Condominium.visitors` e `Condominium.cancel`, em [aurora/condominium.py](aurora/condominium.py).
- **Agenda sem dono:** `Condominium.is_free` devolve só verdadeiro ou falso. O código e o apartamento de quem reservou nunca saem do banco, então não há o que vazar para a conversa.

### 3. Nada se perde no reinício

- **Onde:** `SqliteSessionService`, criado em `Chat.__init__` ([aurora/chat.py](aurora/chat.py)), e `Condominium`, em [aurora/condominium.py](aurora/condominium.py).
- **Por que não depende do modelo:** cada evento e cada gravação vão para o disco na hora. As confirmações pendentes são recalculadas a partir dos eventos, então uma confirmação pedida antes do reinício pode ser aprovada depois. Os dados iniciais entram só na criação do banco (`_prepare`), e reiniciar não desfaz nada.
- **Códigos:** cancelar marca a linha, sem apagar. Como `codigo` é chave primária e `_unused_code` procura em todas as linhas, o código de uma reserva cancelada não volta.

### 4. O regulamento é consultado, não carregado

- **Onde:** `create_main_agent` e `_limit_regulations_answer`, em [aurora/agents.py](aurora/agents.py), e `regulations_tool`, em [aurora/tools.py](aurora/tools.py).
- **Por que não depende do modelo:** o capítulo é lido dentro do `AgentTool`, numa sessão em memória separada, que é descartada. Na sessão do morador entram só a pergunta e a resposta, e o código corta a resposta em 1.500 caracteres. A instrução do principal não traz o regulamento, e a do especialista traz só o índice com os títulos.
- **Limite por mensagem:** `read_chapter` devolve um capítulo por vez e no máximo três por mensagem. Um pedido para copiar o regulamento inteiro para nesse limite.

### 5. Dois moradores, uma reserva

- **Onde:** o índice único parcial `uma_reserva_ativa_por_area_e_data`, em `SCHEMA`, e o `INSERT` de `Condominium.reserve`, em [aurora/condominium.py](aurora/condominium.py).
- **Por que não depende do modelo:** o banco recusa uma segunda reserva ativa para a mesma área e data no instante da gravação. `reserve` não confere a agenda antes: se o `ON CONFLICT ... DO NOTHING` não gravou nenhuma linha, a data já estava ocupada, e a tool devolve isso como resposta normal.
- **A conferência que existe antes** serve só para não pedir confirmação de uma data que já se sabe ocupada. Sem ela, a garantia continua de pé.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/)
- Uma chave do [Google AI Studio](https://aistudio.google.com/apikey)

### Configuração

```bash
cp .env.example .env
uv sync
```

| Variável | Obrigatória | Conteúdo |
| --- | --- | --- |
| `GOOGLE_API_KEY` | sim | Chave do Google AI Studio |
| `MAIN_MODEL` | não | Modelo do agente principal. Padrão: `gemini-3.5-flash-lite` |
| `SPECIALIST_MODEL` | não | Modelo dos especialistas. Padrão: `gemini-3.5-flash-lite` |

O padrão é um modelo disponível no plano gratuito e indicado pelo Google para subagentes e uso em volume. O limite do plano é por modelo, então usar modelos diferentes nas duas variáveis divide o consumo. Quando o Gemini recusa por limite de uso, a API tenta de novo por cerca de um minuto, e a resposta pode demorar. Se ainda assim falhar, responde `503`.

### Restaurar os dados iniciais

```bash
uv run python -m aurora.restore
```

Volta reservas e visitantes ao conteúdo de `dados/` e apaga as sessões, porque elas falam de reservas que deixam de existir. Pode rodar com a API no ar.

### Subir a API

```bash
uv run uvicorn aurora.api:app --port 8000
```

A API responde em `http://localhost:8000`. Ctrl+C encerra, e o mesmo comando sobe de novo com tudo preservado.

### Testes

Os testes usam um modelo simulado, que tenta furar as regras de propósito. Não precisam de chave.

```bash
uv run pytest
```

O fluxo do avaliador também pode rodar inteiro, incluindo o reinício. Ele usa a porta 8000 e restaura os dados antes de começar:

```bash
uv run python -m tests.evaluator_flow
```

Com `--fake`, o mesmo fluxo usa o modelo simulado.
