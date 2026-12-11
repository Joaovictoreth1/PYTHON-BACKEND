"""
TaskFlow Backend API v2.0
=========================
API RESTful profissional construída com FastAPI, SQLAlchemy (SQLite) e Pydantic v2.

Recursos incluídos:
- Arquitetura relacional (Projetos 1:N Tarefas) com exclusão em cascata.
- Segurança via X-API-Key com comparação em tempo constante (secrets.compare_digest).
- Middleware de Rate Limiting por IP e Observabilidade (tempo de resposta nos headers).
- Paginação, filtros combinados, busca textual e endpoint de métricas (/api/v1/stats).
- Suíte de testes automatizados com pytest.
"""

import logging
import math
import os
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Security, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    func,
    text,
)
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, declarative_base, relationship, sessionmaker
from sqlalchemy.pool import StaticPool

# ==============================================================================
# 1. LOGGING E CONFIGURAÇÕES GERAIS
# ==============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("taskflow_api")

Base = declarative_base()


@dataclass(frozen=True)
class Settings:
    api_secret_key: str = field(default="", repr=False)
    database_url: str = "sqlite:///./taskflow_v2.db"
    rate_limit_max_requests: int = 120
    rate_limit_window_seconds: int = 60
    cors_origins: tuple[str, ...] = ()

    @classmethod
    def from_env(cls):
        return cls(
            api_secret_key=os.getenv("API_SECRET_KEY", ""),
            database_url=os.getenv("DATABASE_URL", cls.database_url),
            rate_limit_max_requests=int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "120")),
            rate_limit_window_seconds=int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60")),
            cors_origins=tuple(
                origin.strip()
                for origin in os.getenv("CORS_ORIGINS", "").split(",")
                if origin.strip()
            ),
        )

    def validate(self):
        if not self.api_secret_key.strip():
            raise ValueError("Defina API_SECRET_KEY antes de iniciar a API.")
        if self.rate_limit_max_requests < 1 or self.rate_limit_window_seconds < 1:
            raise ValueError(
                "RATE_LIMIT_MAX_REQUESTS e RATE_LIMIT_WINDOW_SECONDS devem ser positivos."
            )
        if "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS deve conter origens explícitas, sem '*'.")


def build_engine(database_url: str):
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return create_engine(url, hide_parameters=True)

    options = {"poolclass": StaticPool} if url.database in {None, "", ":memory:"} else {}
    engine = create_engine(
        url, connect_args={"check_same_thread": False}, hide_parameters=True, **options
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return engine


class RateLimiter:
    def __init__(self, limit: int, window: int, max_clients: int = 4096):
        self.limit = limit
        self.window = window
        self.max_clients = max_clients
        self.clients: OrderedDict[str, deque[float]] = OrderedDict()

    def retry_after(self, client: str, now: float) -> int | None:
        cutoff = now - self.window
        while self.clients:
            oldest = next(iter(self.clients.values()))
            if oldest[-1] > cutoff:
                break
            self.clients.popitem(last=False)

        history = self.clients.get(client)
        if history is None:
            if len(self.clients) >= self.max_clients:
                oldest = next(iter(self.clients.values()))
                return max(1, math.ceil(oldest[-1] + self.window - now))
            history = self.clients[client] = deque()
        while history and history[0] <= cutoff:
            history.popleft()
        if len(history) >= self.limit:
            return max(1, math.ceil(history[0] + self.window - now))
        history.append(now)
        self.clients.move_to_end(client)
        return None


# ==============================================================================
# 2. ENUMS E MODELOS RELACIONAIS (ORM)
# ==============================================================================


class TaskStatus(str, Enum):
    PENDENTE = "pendente"
    EM_ANDAMENTO = "em_andamento"
    REVISAO = "revisao"
    CONCLUIDA = "concluida"
    CANCELADA = "cancelada"


class TaskPriority(str, Enum):
    BAIXA = "baixa"
    MEDIA = "media"
    ALTA = "alta"
    URGENTE = "urgente"


class ProjectModel(Base):
    """Tabela de projetos que agrupam múltiplas tarefas (Relacionamento 1:N)."""

    __tablename__ = "projects"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    name = Column(String(120), nullable=False, unique=True, index=True)
    description = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    tasks = relationship(
        "TaskModel",
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class TaskModel(Base):
    """Tabela principal de tarefas."""

    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    project_id = Column(
        Integer,
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    title = Column(String(150), nullable=False, index=True)
    description = Column(Text, nullable=True)
    status = Column(
        SQLEnum(TaskStatus),
        default=TaskStatus.PENDENTE,
        nullable=False,
        index=True,
    )
    priority = Column(
        SQLEnum(TaskPriority),
        default=TaskPriority.MEDIA,
        nullable=False,
        index=True,
    )
    assignee = Column(String(100), nullable=True, index=True)
    due_date = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    project = relationship("ProjectModel", back_populates="tasks")


# ==============================================================================
# 3. SCHEMAS PYDANTIC v2 (VALIDAÇÃO E SERIALIZAÇÃO)
# ==============================================================================

ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=120)]
TaskTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=150)]
Assignee = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProjectName = Field(description="Nome único do projeto")
    description: str | None = Field(None, max_length=1000, description="Descrição do escopo")


class ProjectResponse(BaseModel):
    id: int
    name: str
    description: str | None
    created_at: datetime
    task_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class TaskBase(BaseModel):
    title: TaskTitle = Field(description="Título da tarefa")
    description: str | None = Field(None, max_length=2000, description="Detalhes técnicos")
    status: TaskStatus = Field(default=TaskStatus.PENDENTE)
    priority: TaskPriority = Field(default=TaskPriority.MEDIA)
    assignee: Assignee | None = Field(None, description="Responsável")
    due_date: datetime | None = Field(None, description="Prazo final em formato ISO 8601")
    project_id: int | None = Field(None, description="ID do projeto associado")

    normalize_due_date = field_validator("due_date")(as_utc)


class TaskCreate(TaskBase):
    model_config = ConfigDict(extra="forbid")


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TaskTitle | None = None
    description: str | None = Field(None, max_length=2000)
    status: TaskStatus | None = None
    priority: TaskPriority | None = None
    assignee: Assignee | None = None
    due_date: datetime | None = None
    project_id: int | None = None
    normalize_due_date = field_validator("due_date")(as_utc)

    @field_validator("title", "status", "priority")
    @classmethod
    def reject_null(
        cls, value: str | TaskStatus | TaskPriority | None
    ) -> str | TaskStatus | TaskPriority:
        if value is None:
            raise ValueError("O campo não pode ser nulo.")
        return value


class TaskResponse(TaskBase):
    id: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
    normalize_timestamps = field_validator("created_at", "updated_at")(as_utc)


class PaginatedTaskResponse(BaseModel):
    total: int
    skip: int
    limit: int
    items: list[TaskResponse]


class StatsResponse(BaseModel):
    total_projects: int
    total_tasks: int
    overdue_tasks: int
    by_status: dict[str, int]
    by_priority: dict[str, int]


class HealthResponse(BaseModel):
    status: str
    version: str
    database: str
    timestamp: datetime


# ==============================================================================
# 4. DEPENDÊNCIAS (SESSÃO DB E SEGURANÇA)
# ==============================================================================


def get_db(request: Request) -> Generator[Session, None, None]:
    with request.app.state.session_factory() as db:
        yield db


api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def verify_api_key(request: Request, x_api_key: Annotated[str | None, Security(api_key_header)]):
    """Valida a chave da API em tempo constante para prevenir timing attacks."""
    expected = request.app.state.settings.api_secret_key
    if x_api_key is None or not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Chave de API (X-API-Key) ausente ou inválida.",
            headers={"WWW-Authenticate": "APIKey"},
        )
    return x_api_key


# ==============================================================================
# 5. APLICAÇÃO FASTAPI E MIDDLEWARES (OBSERVABILIDADE + RATE LIMIT)
# ==============================================================================

router = APIRouter()


async def observability_and_rate_limit_middleware(request: Request, call_next):
    """Controla limite de requisições por IP e mede tempo de resposta."""
    client_ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    retry_after = request.app.state.rate_limiter.retry_after(client_ip, now)
    if retry_after is None:
        response = await call_next(request)
    else:
        response = JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": "Limite de requisições excedido. Tente novamente em instantes."},
            headers={"Retry-After": str(retry_after)},
        )

    elapsed_ms = (time.monotonic() - now) * 1000

    response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
    logger.info(
        "%s %s | Status: %d | IP: %s | Tempo: %.2fms",
        request.method,
        request.url.path,
        response.status_code,
        client_ip,
        elapsed_ms,
    )
    return response


async def global_exception_handler(request: Request, exc: Exception):
    logger.error("Erro não tratado em %s: %s", request.url.path, type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error": "Erro interno no servidor", "path": request.url.path},
    )


# ==============================================================================
# 6. ROTAS DE MONITORAMENTO E MÉTRICAS
# ==============================================================================


@router.get("/health", response_model=HealthResponse, tags=["Monitoramento"])
def health_check(db: Session = Depends(get_db)):
    """Verifica disponibilidade da API e conexão com o banco."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Banco de dados indisponível.") from None
    return HealthResponse(
        status="online",
        version="2.0.0",
        database="conectado",
        timestamp=datetime.now(timezone.utc),
    )


@router.get(
    "/api/v1/stats",
    response_model=StatsResponse,
    tags=["Monitoramento"],
    dependencies=[Depends(verify_api_key)],
)
def get_dashboard_stats(db: Session = Depends(get_db)):
    """Retorna indicadores consolidados de projetos e tarefas."""
    total_projects = db.query(func.count(ProjectModel.id)).scalar() or 0
    total_tasks = db.query(func.count(TaskModel.id)).scalar() or 0

    now_utc = datetime.now(timezone.utc)
    overdue_tasks = (
        db.query(func.count(TaskModel.id))
        .filter(
            TaskModel.due_date.isnot(None),
            TaskModel.due_date < now_utc,
            TaskModel.status.notin_([TaskStatus.CONCLUIDA, TaskStatus.CANCELADA]),
        )
        .scalar()
        or 0
    )

    status_rows = (
        db.query(TaskModel.status, func.count(TaskModel.id)).group_by(TaskModel.status).all()
    )
    priority_rows = (
        db.query(TaskModel.priority, func.count(TaskModel.id)).group_by(TaskModel.priority).all()
    )

    return StatsResponse(
        total_projects=total_projects,
        total_tasks=total_tasks,
        overdue_tasks=overdue_tasks,
        by_status={row[0].value: row[1] for row in status_rows},
        by_priority={row[0].value: row[1] for row in priority_rows},
    )


# ==============================================================================
# 7. ROTAS DE PROJETOS (CRUD)
# ==============================================================================


@router.post(
    "/api/v1/projects",
    response_model=ProjectResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Projetos"],
    dependencies=[Depends(verify_api_key)],
)
def create_project(project_in: ProjectCreate, db: Session = Depends(get_db)):
    project = ProjectModel(**project_in.model_dump())
    db.add(project)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(ProjectModel.id).filter(ProjectModel.name == project_in.name).first()
        if existing is None:
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Já existe um projeto chamado '{project_in.name}'.",
        ) from None
    db.refresh(project)

    return ProjectResponse(
        id=project.id,
        name=project.name,
        description=project.description,
        created_at=project.created_at,
        task_count=0,
    )


@router.get(
    "/api/v1/projects",
    response_model=list[ProjectResponse],
    tags=["Projetos"],
    dependencies=[Depends(verify_api_key)],
)
def list_projects(db: Session = Depends(get_db)):
    task_counts = (
        db.query(
            TaskModel.project_id,
            func.count(TaskModel.id).label("total"),
        )
        .filter(TaskModel.project_id.isnot(None))
        .group_by(TaskModel.project_id)
        .subquery()
    )
    projects = (
        db.query(ProjectModel, func.coalesce(task_counts.c.total, 0))
        .outerjoin(task_counts, task_counts.c.project_id == ProjectModel.id)
        .order_by(ProjectModel.created_at.desc(), ProjectModel.id.desc())
        .all()
    )
    return [
        ProjectResponse(
            id=p.id,
            name=p.name,
            description=p.description,
            created_at=p.created_at,
            task_count=task_count,
        )
        for p, task_count in projects
    ]


@router.delete(
    "/api/v1/projects/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Projetos"],
    dependencies=[Depends(verify_api_key)],
)
def delete_project(project_id: int, db: Session = Depends(get_db)):
    project = db.query(ProjectModel).filter(ProjectModel.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Projeto não encontrado.")
    db.delete(project)
    db.commit()
    return None


def validate_task_project(db: Session, project_id: int | None) -> None:
    if project_id is not None and db.get(ProjectModel, project_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Projeto ID {project_id} não encontrado.",
        )


def commit_task(db: Session, project_id: int | None) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        validate_task_project(db, project_id)
        raise


# ==============================================================================
# 8. ROTAS DE TAREFAS (CRUD + FILTROS + PAGINAÇÃO)
# ==============================================================================


@router.post(
    "/api/v1/tasks",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Tarefas"],
    dependencies=[Depends(verify_api_key)],
)
def create_task(task_in: TaskCreate, db: Session = Depends(get_db)):
    validate_task_project(db, task_in.project_id)

    new_task = TaskModel(**task_in.model_dump())
    db.add(new_task)
    commit_task(db, task_in.project_id)
    db.refresh(new_task)
    return new_task


@router.get(
    "/api/v1/tasks",
    response_model=PaginatedTaskResponse,
    tags=["Tarefas"],
    dependencies=[Depends(verify_api_key)],
)
def list_tasks(
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    status_filter: TaskStatus | None = Query(None, alias="status"),
    priority_filter: TaskPriority | None = Query(None, alias="priority"),
    project_id: int | None = Query(None),
    assignee: str | None = Query(None, min_length=1, max_length=100),
    search: str | None = Query(None, min_length=2, max_length=150),
    db: Session = Depends(get_db),
):
    query = db.query(TaskModel)

    if status_filter:
        query = query.filter(TaskModel.status == status_filter)
    if priority_filter:
        query = query.filter(TaskModel.priority == priority_filter)
    if project_id is not None:
        query = query.filter(TaskModel.project_id == project_id)
    if assignee:
        query = query.filter(TaskModel.assignee.icontains(assignee, autoescape=True))
    if search:
        query = query.filter(TaskModel.title.icontains(search, autoescape=True))

    total = query.count()
    items = (
        query.order_by(TaskModel.created_at.desc(), TaskModel.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    return PaginatedTaskResponse(total=total, skip=skip, limit=limit, items=items)


@router.get(
    "/api/v1/tasks/{task_id}",
    response_model=TaskResponse,
    tags=["Tarefas"],
    dependencies=[Depends(verify_api_key)],
)
def get_task(task_id: int, db: Session = Depends(get_db)):
    task = db.query(TaskModel).filter(TaskModel.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Tarefa {task_id} não encontrada.")
    return task


@router.patch(
    "/api/v1/tasks/{task_id}",
    response_model=TaskResponse,
    tags=["Tarefas"],
    dependencies=[Depends(verify_api_key)],
)
def update_task(task_id: int, task_in: TaskUpdate, db: Session = Depends(get_db)):
    task = db.query(TaskModel).filter(TaskModel.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Tarefa {task_id} não encontrada.")

    update_data = task_in.model_dump(exclude_unset=True)
    if "project_id" in update_data:
        validate_task_project(db, update_data["project_id"])
    for name, value in update_data.items():
        setattr(task, name, value)

    task.updated_at = datetime.now(timezone.utc)
    commit_task(db, task.project_id)
    db.refresh(task)
    return task


@router.delete(
    "/api/v1/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Tarefas"],
    dependencies=[Depends(verify_api_key)],
)
def delete_task(task_id: int, db: Session = Depends(get_db)):
    task = db.query(TaskModel).filter(TaskModel.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Tarefa {task_id} não encontrada.")
    db.delete(task)
    db.commit()
    return None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        settings.validate()
        engine = build_engine(settings.database_url)
        try:
            Base.metadata.create_all(bind=engine)
            application.state.settings = settings
            application.state.session_factory = sessionmaker(bind=engine, autoflush=False)
            application.state.rate_limiter = RateLimiter(
                settings.rate_limit_max_requests, settings.rate_limit_window_seconds
            )
            yield
        finally:
            engine.dispose()

    application = FastAPI(
        title="TaskFlow Backend API",
        description="API RESTful com projetos, tarefas, métricas e rate limiting.",
        version="2.0.0",
        lifespan=lifespan,
    )
    application.include_router(router)
    application.add_exception_handler(Exception, global_exception_handler)
    application.middleware("http")(observability_and_rate_limit_middleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["X-API-Key", "Content-Type"],
        expose_headers=["X-Process-Time-Ms", "Retry-After"],
    )
    return application


app = create_app()
