import uuid
from datetime import UTC, datetime

from pydantic import EmailStr
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Relationship, SQLModel


def get_datetime_utc() -> datetime:
    return datetime.now(UTC)


# Shared properties
class UserBase(SQLModel):
    email: EmailStr = Field(unique=True, index=True, max_length=255)
    is_active: bool = True
    is_superuser: bool = False
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on creation
class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserRegister(SQLModel):
    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on update, all are optional
class UserUpdate(SQLModel):
    email: EmailStr | None = Field(default=None, max_length=255)
    is_active: bool | None = None
    is_superuser: bool | None = None
    full_name: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=128)


class UserUpdateMe(SQLModel):
    full_name: str | None = Field(default=None, max_length=255)
    email: EmailStr | None = Field(default=None, max_length=255)


class UpdatePassword(SQLModel):
    current_password: str = Field(min_length=8, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


# Database model, database table inferred from class name
class User(UserBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    hashed_password: str
    created_at: datetime | None = Field(default_factory=get_datetime_utc)
    items: list[Item] = Relationship(back_populates="owner", cascade_delete=True)


# Properties to return via API, id is always required
class UserPublic(UserBase):
    id: uuid.UUID
    created_at: datetime | None = None


class UsersPublic(SQLModel):
    data: list[UserPublic]
    count: int


# Shared properties
class ItemBase(SQLModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Properties to receive on item creation
class ItemCreate(ItemBase):
    pass


# Properties to receive on item update
class ItemUpdate(SQLModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Database model, database table inferred from class name
class Item(ItemBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    created_at: datetime | None = Field(default_factory=get_datetime_utc)
    owner_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE"
    )
    owner: User | None = Relationship(back_populates="items")


# Properties to return via API, id is always required
class ItemPublic(ItemBase):
    id: uuid.UUID
    owner_id: uuid.UUID
    created_at: datetime | None = None


class ItemsPublic(SQLModel):
    data: list[ItemPublic]
    count: int


# Generic message
class Message(SQLModel):
    message: str


# JSON payload containing access token
class Token(SQLModel):
    access_token: str
    token_type: str = "bearer"


# Contents of JWT token
class TokenPayload(SQLModel):
    sub: str | None = None


class NewPassword(SQLModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


# ============================
# 自己开发的知识库数据库模型
# ============================

class KnowledgeBase(SQLModel):
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1)


# 数据库中的 knowledge 表
class Knowledge(KnowledgeBase, table=True):
    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True
    )
    owner_id: uuid.UUID = Field(
        foreign_key="user.id",
        index=True,
        ondelete="CASCADE"
    )


# 用户添加知识时提交的数据
class KnowledgeCreate(KnowledgeBase):
    pass


# API 返回给用户的数据
class KnowledgePublic(KnowledgeBase):
    id: uuid.UUID

# ===================================
# DataMind Agent - Dataset 数据集模型
# ===================================


# 1. 数据集的公共属性
class DatasetBase(SQLModel):
    name: str = Field(
        min_length=1,
        max_length=255
    )

    description: str | None = Field(
        default=None,
        max_length=1000
    )


# 2. 真正的数据库表
class Dataset(DatasetBase, table=True):
    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True
    )

    file_name: str | None = Field(
        default=None,
        max_length=255
    )

    status: str = Field(
        default="pending",
        max_length=20
    )

    owner_id: uuid.UUID = Field(
        foreign_key="user.id",
        index=True,
        nullable=False,
        ondelete="CASCADE"
    )

    created_at: datetime = Field(
        default_factory=get_datetime_utc
    )


# 3. 创建数据集时，用户提交的数据
class DatasetCreate(DatasetBase):
    pass

# 用户修改数据集时允许提交的字段
class DatasetUpdate(SQLModel):
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255
    )

    description: str | None = Field(
        default=None,
        max_length=1000
    )


# 4. 返回给前端的数据
class DatasetPublic(DatasetBase):
    id: uuid.UUID
    file_name: str | None
    status: str
    created_at: datetime

# ==========================================
# DataMind Agent - SQL 查询执行记录
# ==========================================

class QueryExecution(SQLModel, table=True):
    __tablename__ = "query_execution"

    # 每条查询记录的唯一 ID
    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True,
    )

    # 关联的数据集
    dataset_id: uuid.UUID = Field(
        foreign_key="dataset.id",
        nullable=False,
        index=True,
        ondelete="CASCADE",
    )

    # 发起查询的用户
    user_id: uuid.UUID = Field(
        foreign_key="user.id",
        nullable=False,
        index=True,
        ondelete="CASCADE",
    )

    # 用户输入的自然语言问题
    question: str = Field(
        min_length=1,
        max_length=4000,
    )

    # DeepSeek 生成的 SQL
    # 如果模型生成失败，可以为 None
    generated_sql: str | None = Field(
        default=None,
    )

    # 查询状态
    # started / success / generation_failed
    # validation_failed / execution_failed
    status: str = Field(
        default="started",
        max_length=32,
        index=True,
    )

    # 整次 AI 问答的耗时，单位毫秒
    total_duration_ms: int | None = Field(
        default=None,
    )
    # DeepSeek 生成 SQL 的耗时
    generation_duration_ms: int | None = Field(
        default=None,
    )

    # SQLGlot 安全校验耗时
    validation_duration_ms: int | None = Field(
        default=None,
    )

    # PostgreSQL 查询执行耗时
    execution_duration_ms: int | None = Field(
        default=None,
    )

    # DeepSeek 生成中文分析结论的耗时
    answer_duration_ms: int | None = Field(
        default=None,
    )
    # 查询返回的行数
    row_count: int | None = Field(
        default=None,
    )

    # 查询失败时的错误信息
    error_message: str | None = Field(
        default=None,
    )

    # 记录创建时间
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        nullable=False,
        index=True,
    )

# ==========================================
# DataMind Agent - AgentRun 完整运行记录
# ==========================================

class AgentRun(SQLModel, table=True):
    """记录一次完整的 Agent 执行任务。"""

    __tablename__ = "agent_run"

    # 1. 运行记录唯一 ID
    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True,
    )

    # 2. 关联数据集
    dataset_id: uuid.UUID = Field(
        foreign_key="dataset.id",
        nullable=False,
        index=True,
        ondelete="CASCADE",
    )

    # 3. 发起任务的用户
    user_id: uuid.UUID = Field(
        foreign_key="user.id",
        nullable=False,
        index=True,
        ondelete="CASCADE",
    )

    # 3.5 多轮会话 ID（可选；同一 session_id 下的成功轮次构成短期 Memory）
    session_id: uuid.UUID | None = Field(
        default=None,
        index=True,
    )

    # 4. 用户提出的问题
    question: str = Field(
        min_length=1,
        max_length=4000,
    )

    # 5. Agent 运行状态
    # running / success / failed
    status: str = Field(
        default="running",
        max_length=32,
        index=True,
    )

    # 6. 最终回答
    answer: str | None = Field(
        default=None,
    )

    # 7. 失败原因
    error_message: str | None = Field(
        default=None,
    )

    # 8. 整次 Agent 运行耗时（毫秒）
    elapsed_ms: int | None = Field(
        default=None,
    )

    # 9. 模型使用量
    prompt_tokens: int | None = Field(
        default=None,
    )

    completion_tokens: int | None = Field(
        default=None,
    )

    total_tokens: int | None = Field(
        default=None,
    )

    # 10. 使用的模型名称
    model_name: str | None = Field(
        default=None,
        max_length=100,
    )

    # 11. 完整执行轨迹
    # 包含 Planner 决策、工具执行、耗时和 Token
    traces: list[dict] = Field(
        default_factory=list,
        sa_column=Column(
            JSONB,
            nullable=False,
            default=list,
        ),
    )

    # 12. SQL 查询历史
    # 保存每次 SQL 的执行摘要和必要结果预览
    query_history: list[dict] = Field(
        default_factory=list,
        sa_column=Column(
            JSONB,
            nullable=False,
            default=list,
        ),
    )

    # 13. 创建时间
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        nullable=False,
        index=True,
    )
