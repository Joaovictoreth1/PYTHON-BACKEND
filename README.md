# TaskFlow Backend API v2.0

API RESTful para gerenciamento de projetos e tarefas, com FastAPI, SQLAlchemy e Pydantic v2.

## Funcionalidades

- CRUD Completo & Relacional: Projetos (1:N) e Tarefas com exclusão em cascata.
- Segurança & Rate Limiting: Autenticação via X-API-Key com validação criptográfica em tempo constante e limitação de requisições por IP (429 Too Many Requests).
- Observabilidade: Logs estruturados e cabeçalho X-Process-Time-Ms em todas as respostas.
- Métricas & Filtros:
- Paginação (skip/limit), busca textual, filtros combinados e dashboard consolidado em /api/v1/stats.
- Testes Integrados: Suíte automatizada de ponta a ponta embutida no próprio script.

## Executar localmente

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export API_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
.venv/bin/uvicorn task_manager_api:app --reload
```

Abra <http://127.0.0.1:8000/docs> para ver as rotas e <http://127.0.0.1:8000/health> para verificar a saúde da API. As rotas de projetos e tarefas exigem o cabeçalho `X-API-Key` com o valor de `API_SECRET_KEY`. Defina sua própria chave antes de expor o serviço e não a inclua no repositório.

Por padrão, a API cria `taskflow_v2.db` no diretório de execução. Use a variável `DATABASE_URL` para escolher outro banco.

Os prazos de tarefas (`due_date`) são normalizados para UTC. Se a data recebida
não informar um fuso, a API a interpreta como UTC.

## Testes de integração

Execute a suíte em um banco SQLite descartável, separado dos dados locais:

```sh
(
  test_dir=$(mktemp -d) || exit 1
  trap 'rm -f "$test_dir/test.db"; rmdir "$test_dir"' EXIT
  DATABASE_URL="sqlite:///$test_dir/test.db" .venv/bin/python task_manager_api.py
)
```
