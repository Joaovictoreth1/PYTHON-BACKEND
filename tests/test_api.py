from dataclasses import replace
from datetime import datetime, timezone
from secrets import token_urlsafe
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from task_manager_api import RateLimiter, Settings, create_app, get_db

TASKS = "/api/v1/tasks"
PROJECTS = "/api/v1/projects"
STATS = "/api/v1/stats"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        api_secret_key=token_urlsafe(32),
        database_url=f"sqlite:///{tmp_path / 'taskflow.db'}",
    )


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), headers={"X-API-Key": settings.api_secret_key}) as client:
        yield client


def test_health_is_public_and_returns_timing(client):
    response = client.get("/health", headers={"X-API-Key": ""})
    assert response.status_code == 200
    assert response.json()["database"] == "conectado"
    assert float(response.headers["X-Process-Time-Ms"]) >= 0


def test_health_returns_503_when_database_is_unavailable(client):
    session = Mock()
    session.execute.side_effect = OperationalError("SELECT 1", {}, RuntimeError("offline"))
    client.app.dependency_overrides[get_db] = lambda: session
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"detail": "Banco de dados indisponível."}


@pytest.mark.parametrize("path", [TASKS, PROJECTS, STATS])
@pytest.mark.parametrize("key", [None, "chave-errada", "chavé-incorreta"])
def test_private_endpoints_require_api_key(settings, path, key):
    headers = {} if key is None else {"X-API-Key": key.encode("utf-8")}
    with TestClient(create_app(settings)) as client:
        response = client.get(path, headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "APIKey"


def test_openapi_declares_key_scheme(client):
    schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    assert schema["paths"][TASKS]["get"]["security"] == [{"APIKeyHeader": []}]
    assert "security" not in schema["paths"]["/health"]["get"]


def test_missing_key_blocks_startup_without_creating_db(settings, tmp_path, monkeypatch):
    monkeypatch.delenv("API_SECRET_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    with pytest.raises(ValueError, match="API_SECRET_KEY"), TestClient(create_app()):
        pytest.fail("Não deveria iniciar sem chave.")
    assert not (tmp_path / "taskflow.db").exists()


def test_invalid_limits_are_rejected_before_database_creation(settings, tmp_path):
    database = tmp_path / "taskflow.db"
    for invalid in (
        replace(settings, rate_limit_max_requests=0),
        replace(settings, rate_limit_window_seconds=-1),
    ):
        with (
            pytest.raises(ValueError, match="devem ser positivos"),
            TestClient(create_app(invalid)),
        ):
            pytest.fail("Não deveria iniciar com limites inválidos.")
        assert not database.exists()


def test_project_lifecycle_and_cascade(client):
    result = client.post(PROJECTS, json={"name": "  Plataforma Core  ", "description": "Infra"})
    assert result.status_code == 201
    project = result.json()
    project_id = project["id"]
    assert project["name"] == "Plataforma Core"
    assert client.post(PROJECTS, json={"name": project["name"]}).status_code == 409
    assert client.post(PROJECTS, json={"name": "  x  "}).status_code == 422
    assert client.get(PROJECTS).json()[0]["task_count"] == 0

    res_task = client.post(
        TASKS,
        json={
            "title": "Configurar pipeline CI/CD",
            "priority": "urgente",
            "assignee": " João Victor ",
            "project_id": project_id,
        },
    )
    assert res_task.status_code == 201
    assert res_task.json()["assignee"] == "João Victor"
    path = f"{TASKS}/{res_task.json()['id']}"
    assert client.get(PROJECTS).json()[0]["task_count"] == 1
    assert client.get(STATS).status_code == 200

    assert client.patch(path, json={"status": "concluida"}).json()["status"] == "concluida"
    assert client.patch(path, json={"project_id": -1}).status_code == 404
    assert client.get(path).json()["project_id"] == project_id
    assert client.patch(path, json={"project_id": None}).json()["project_id"] is None
    assert client.patch(path, json={"project_id": project_id}).status_code == 200

    unrelated = client.post(TASKS, json={"title": "Tarefa sem projeto"}).json()["id"]
    response = client.delete(f"{PROJECTS}/{project_id}")
    assert response.status_code == 204
    assert response.content == b""
    assert client.get(path).status_code == 404
    assert client.delete(f"{PROJECTS}/{project_id}").status_code == 404
    assert client.delete(f"{TASKS}/{unrelated}").status_code == 204


def test_task_validation_preserves_partial_update_semantics(client):
    result = client.post(TASKS, json={"title": "  Tarefa nova  ", "assignee": "Pessoa"})
    task = result.json()
    assert result.status_code == 201
    assert task["title"] == "Tarefa nova"
    path = f"{TASKS}/{task['id']}"
    assert client.post(TASKS, json={"title": "   "}).status_code == 422
    assert client.post(TASKS, json={"title": "Tarefa órfã", "project_id": 999}).status_code == 404
    assert client.patch(path, json={"title": "  x  "}).status_code == 422
    assert client.patch(path, json={"tittle": "Erro de digitação"}).status_code == 422
    for field in ("title", "status", "priority"):
        response = client.patch(path, json={field: None})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", field]
    assert (
        client.patch(path, json={"assignee": "  Outra pessoa  "}).json()["assignee"]
        == "Outra pessoa"
    )
    assert client.patch(path, json={"assignee": None}).json()["assignee"] is None
    assert client.get(path).json()["title"] == task["title"]


def test_filtering_pagination_and_literal_search(client):
    first = client.post(TASKS, json={"title": "Entrega 100%_real", "priority": "urgente"}).json()
    second = client.post(TASKS, json={"title": "Entrega 100Xyreal", "priority": "urgente"}).json()
    client.post(TASKS, json={"title": "Outra entrega", "priority": "baixa"})
    filters = {"priority": "urgente", "status": "pendente", "search": "ENTREGA", "limit": 1}
    page1 = client.get(TASKS, params=filters).json()
    page2 = client.get(TASKS, params={**filters, "skip": 1}).json()
    assert page1["total"] == page2["total"] == 2
    assert [page1["items"][0]["id"], page2["items"][0]["id"]] == [second["id"], first["id"]]
    literal = client.get(TASKS, params={"search": "%_"}).json()
    assert [row["id"] for row in literal["items"]] == [first["id"]]
    assert client.get(TASKS, params={"limit": 101}).status_code == 422


def test_assignee_filter_treats_percent_and_underscore_as_text(client):
    literal = client.post(TASKS, json={"title": "Literal", "assignee": "Time %_A"})
    similar = client.post(TASKS, json={"title": "Similar", "assignee": "Time XYZA"})
    assert literal.status_code == similar.status_code == 201
    response = client.get(TASKS, params={"assignee": "%_a"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert [task["id"] for task in payload["items"]] == [literal.json()["id"]]


def test_empty_page_still_reports_filtered_total(client):
    client.post(TASKS, json={"title": "Urgente", "priority": "urgente"})
    client.post(TASKS, json={"title": "Opcional", "priority": "baixa"})

    response = client.get(TASKS, params={"priority": "urgente", "skip": 1, "limit": 1})

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"] == []


def test_due_dates_and_overdue_stats_use_utc(client):
    response = client.post(
        TASKS, json={"title": "Prazo vencido", "due_date": "2000-01-02T01:00:00+03:00"}
    )
    assert response.status_code == 201
    task = response.json()
    actual = datetime.fromisoformat(task["due_date"].replace("Z", "+00:00"))
    assert actual == datetime(2000, 1, 1, 22, tzinfo=timezone.utc)
    stats = client.get(STATS).json()
    assert stats["overdue_tasks"] == 1
    assert stats["by_priority"] == {"media": 1}
    assert stats["by_status"] == {"pendente": 1}
    path = f"{TASKS}/{task['id']}"
    response = client.patch(
        path, json={"due_date": "2000-01-02T12:00:00-03:00", "status": "concluida"}
    )
    assert response.status_code == 200
    assert response.json()["due_date"] == "2000-01-02T15:00:00Z"
    assert client.get(STATS).json()["overdue_tasks"] == 0


def test_stats_returns_zero_totals_for_an_empty_database(client):
    response = client.get(STATS)
    assert response.status_code == 200
    assert response.json() == {
        "total_projects": 0,
        "total_tasks": 0,
        "overdue_tasks": 0,
        "by_status": {},
        "by_priority": {},
    }


def test_cancelled_tasks_are_excluded_from_overdue_stats(client):
    response = client.post(
        TASKS,
        json={"title": "Cancelada", "status": "cancelada", "due_date": "2000-01-01T00:00:00Z"},
    )
    assert response.status_code == 201

    stats = client.get(STATS).json()
    assert stats["total_tasks"] == 1
    assert stats["by_status"] == {"cancelada": 1}
    assert stats["overdue_tasks"] == 0


def test_sqlite_enforces_foreign_keys_even_outside_routes(client):
    with client.app.state.session_factory() as session:
        assert session.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "INSERT INTO tasks (title, project_id, status, priority, created_at, updated_at) "
                    "VALUES ('Órfã', 999, 'PENDENTE', 'MEDIA', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )


def test_rate_limit_headers_and_app_isolation(settings):
    settings = replace(settings, rate_limit_max_requests=1, rate_limit_window_seconds=60)
    for _ in range(2):
        with TestClient(create_app(settings)) as client:
            assert client.get("/health").status_code == 200
            blocked = client.get("/health")
            assert blocked.status_code == 429
            assert 1 <= int(blocked.headers["Retry-After"]) <= 60
            assert float(blocked.headers["X-Process-Time-Ms"]) >= 0


def test_rate_limiter_expires_ips_and_bounds_memory():
    limiter = RateLimiter(limit=2, window=10, max_clients=2)
    assert limiter.retry_after("a", 0) is None
    assert limiter.retry_after("b", 1) is None
    assert limiter.retry_after("a", 2) is None
    assert limiter.retry_after("a", 3) == 7
    assert limiter.retry_after("c", 3) == 8
    assert limiter.retry_after("c", 11) is None
    assert list(limiter.clients) == ["a", "c"]
    assert limiter.retry_after("a", 12) is None


def test_sliding_limit_expires_only_the_oldest_request_at_the_boundary():
    limiter = RateLimiter(limit=2, window=10)
    assert limiter.retry_after("client", 0) is None
    assert limiter.retry_after("client", 4) is None
    assert limiter.retry_after("client", 9.5) == 1
    assert limiter.retry_after("client", 10) is None
    assert limiter.retry_after("client", 10.5) == 4


def test_rejected_requests_do_not_extend_a_full_limiter_bucket():
    limiter = RateLimiter(limit=1, window=10, max_clients=1)
    assert limiter.retry_after("first", 0) is None
    assert limiter.retry_after("first", 8) == 2
    assert limiter.retry_after("new", 9) == 1
    assert limiter.retry_after("new", 10) is None
    assert list(limiter.clients) == ["new"]


def test_cors_is_opt_in(settings):
    origin = "http://localhost:5173"
    preflight = {
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "X-API-Key",
    }
    with TestClient(create_app(settings)) as client:
        denied = client.options(TASKS, headers=preflight)
        assert denied.status_code == 400
        assert "Access-Control-Allow-Origin" not in denied.headers
    with TestClient(create_app(replace(settings, cors_origins=(origin,)))) as client:
        allowed = client.options(TASKS, headers=preflight)
        assert allowed.status_code == 200
        assert allowed.headers["Access-Control-Allow-Origin"] == origin
        assert "Access-Control-Allow-Credentials" not in allowed.headers
