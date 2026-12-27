# TaskFlow Backend API v2.0

API REST para gerenciar projetos e tarefas, com FastAPI, SQLAlchemy, Pydantic e SQLite por padrão.

## Instalação e execução local

Use Python 3.10 ou 3.12. Na raiz do repositório:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Copie a chave gerada para `API_SECRET_KEY` no seu `.env`. Depois execute:

```sh
.venv/bin/python -m uvicorn task_manager_api:app --env-file .env --reload
```

Abra <http://127.0.0.1:8000/docs> e use **Authorize** para testar as rotas privadas. Use `X-API-Key` com o valor de `API_SECRET_KEY` ao chamar essas rotas de outros clientes. A chave é compartilhada e dá acesso a todos os projetos e tarefas; não há contas nem permissões individuais. Não versione o `.env` e use HTTPS fora do ambiente local.

### Configuração

| Variável | Padrão | Uso |
| --- | --- | --- |
| `API_SECRET_KEY` | Obrigatória | Chave de acesso às rotas privadas. A API não inicia se estiver vazia. |
| `DATABASE_URL` | `sqlite:///./taskflow_v2.db` | URL SQLAlchemy. O banco padrão é criado no diretório de execução. |
| `RATE_LIMIT_MAX_REQUESTS` | `120` | Máximo de requisições por IP por janela. |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Duração da janela em segundos. |
| `CORS_ORIGINS` | Vazio | Origens explícitas separadas por vírgula, como `http://localhost:5173`. |

O limite é mantido em memória por processo. Respostas `429` incluem `Retry-After` em segundos.

## Endpoints

| Método | Rota | O que faz |
| --- | --- | --- |
| GET | `/health` | Verifica a conexão com o banco. Pública; retorna `503` se o banco estiver indisponível. |
| GET | `/api/v1/stats` | Retorna totais de projetos e tarefas, tarefas atrasadas e agrupamentos por status e prioridade. |
| POST | `/api/v1/projects` | Cria projeto com `name` e `description` opcional. |
| GET | `/api/v1/projects` | Lista projetos com contagem de tarefas. |
| DELETE | `/api/v1/projects/{project_id}` | Exclui o projeto e suas tarefas. |
| POST | `/api/v1/tasks` | Cria tarefa com `title` e outros campos opcionais, incluindo `project_id`. |
| GET | `/api/v1/tasks` | Lista tarefas com paginação e filtros. |
| GET | `/api/v1/tasks/{task_id}` | Consulta uma tarefa. |
| PATCH | `/api/v1/tasks/{task_id}` | Atualiza somente os campos enviados. |
| DELETE | `/api/v1/tasks/{task_id}` | Exclui uma tarefa. |

A listagem de tarefas aceita `skip`, `limit` (1 a 100), `status`, `priority`, `project_id`, `assignee` e `search` (título). A busca por título ou responsável trata `%` e `_` como texto literal. O prazo `due_date` aceita datas e horas no formato ISO 8601; horários sem fuso são interpretados como UTC.

A resposta inclui `items`, `total`, `skip` e `limit`. O `total` conta todos
os resultados que passam pelos filtros, mesmo quando a página pedida está
vazia. Por padrão, a API retorna até 10 tarefas, da mais recente para a mais
antiga.

## Testes e lint

Para executar somente os testes do limitador local, use
`.venv/bin/python -m pytest -q -k 'rate_limit or sliding_limit or limiter_bucket'`.
Esses testes não exigem uma chave de API real nem um banco de produção.

Os testes usam bancos SQLite descartáveis e não precisam de um servidor nem de um `.env`. O GitHub Actions executa as mesmas verificações com Python 3.10 e 3.12.

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
```
