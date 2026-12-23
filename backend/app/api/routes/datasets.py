
# ==========================================
# 1. Python 标准库
# ==========================================
import asyncio
import io
import json
import logging
import queue
import re
import threading
import uuid
from collections.abc import Callable
from typing import Any, Literal

from pathlib import Path
from time import perf_counter
from zipfile import BadZipFile, is_zipfile


# ==========================================
# 2. 第三方库
# ==========================================
import pandas as pd

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from pydantic import BaseModel, Field as PydanticField

from sqlalchemy import (
    Integer,
    MetaData,
    Numeric,
    Table,
    func,
    inspect,
    select as sa_select,
)
from sqlalchemy.exc import NoSuchTableError, SQLAlchemyError

from sqlmodel import Session as SQLModelSession, select


# ==========================================
# 3. 项目内部模块
# ==========================================

# API 依赖
from app.api.deps import CurrentUser, SessionDep

# Agent Harness
from app.agent.budget import RunBudget
from app.agent.memory import build_conversation_history
from app.agent.orchestrator import AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools

# 数据库
from app.core.db import engine
from app.core.readonly_db import reader_engine

# AI 数据分析
from app.core.llm_client import generate_sql, generate_answer
from app.core.chart_builder import build_chart

# SQL 安全校验
from app.core.sql_guard import UnsafeSQL, validate_sql

# 数据模型
from app.models import (
    AgentRun,
    Dataset,
    DatasetCreate,
    DatasetPublic,
    DatasetUpdate,
    QueryExecution,
)

# 创建数据集路由
router = APIRouter(prefix="/datasets", tags=["datasets"])


# 1. 创建数据集
@router.post("/", response_model=DatasetPublic, status_code=201)
def create_dataset(
    dataset_in: DatasetCreate,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 把用户提交的数据转换为数据库对象
    dataset = Dataset(
        name=dataset_in.name,
        description=dataset_in.description,
        owner_id=current_user.id,
    )

    # 保存到数据库
    session.add(dataset)
    session.commit()
    session.refresh(dataset)

    return dataset


# 2. 查询当前用户的数据集
@router.get("/", response_model=list[DatasetPublic])
def read_datasets(
    session: SessionDep,
    current_user: CurrentUser,
):
    # 只查询属于当前登录用户的数据
    statement = select(Dataset).where(
        Dataset.owner_id == current_user.id
    )

    # 执行查询并获得结果
    datasets = session.exec(statement).all()

    return datasets

# 3. 按 ID 查询单个数据集
@router.get("/{dataset_id}", response_model=DatasetPublic)
def read_dataset(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 查询指定 ID 且属于当前用户的数据集
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == current_user.id,
    )

    dataset = session.exec(statement).first()

    # 查询不到就返回 404
    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    return dataset

# 4. 修改数据集
@router.patch("/{dataset_id}", response_model=DatasetPublic)
def update_dataset(
    dataset_id: uuid.UUID,
    dataset_in: DatasetUpdate,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 查询当前用户拥有的指定数据集
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == current_user.id,
    )

    dataset = session.exec(statement).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 只获取本次请求真正提交的字段
    update_data = dataset_in.model_dump(exclude_unset=True)

    # 3. name 不允许被设置为 null
    if "name" in update_data and update_data["name"] is None:
        raise HTTPException(
            status_code=422,
            detail="Dataset name cannot be null",
        )

    # 4. 更新对象属性
    for field, value in update_data.items():
        setattr(dataset, field, value)

    # 5. 保存数据库修改
    session.add(dataset)
    session.commit()
    session.refresh(dataset)

    return dataset

# 5. 删除数据集
@router.delete("/{dataset_id}", status_code=204)
def delete_dataset(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 查询当前用户拥有的数据集
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == current_user.id,
    )

    dataset = session.exec(statement).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 删除数据库记录
    session.delete(dataset)

    # 3. 提交事务
    session.commit()

    return

# 限制上传文件最大为 5 MB
MAX_FILE_SIZE = 5 * 1024 * 1024


# 6. 上传 CSV 并预览前五行

# 上传文件大小限制：5 MiB
MAX_FILE_SIZE = 5 * 1024 * 1024


# 根据 Pandas 的 dtype 判断列类型
def infer_column_type(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"

    if pd.api.types.is_integer_dtype(series):
        return "integer"

    if pd.api.types.is_float_dtype(series):
        return "float"

    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"

    return "string"


@router.post("/preview")
async def preview_dataset(
    _current_user: CurrentUser,
    file: UploadFile = File(...),
):
    # 1. 检查文件名和格式
    filename = file.filename or ""
    extension = filename.lower().rsplit(".", 1)[-1]

    if extension not in {"csv", "xlsx"}:
        raise HTTPException(
            status_code=400,
            detail="Only CSV and XLSX files are supported",
        )

    # 2. 限制读取大小
    try:
        contents = await file.read(MAX_FILE_SIZE + 1)
    finally:
        await file.close()

    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="File is too large",
        )

    # 3. 使用 Pandas 读取文件
    try:
        file_buffer = io.BytesIO(contents)

        if extension == "csv":
            df = pd.read_csv(
                file_buffer,
                encoding="utf-8-sig"
            )
        else:
            df = pd.read_excel(
                file_buffer,
                engine="openpyxl"
            )

    except (
        UnicodeDecodeError,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
        ValueError,
        BadZipFile,
    ):
        raise HTTPException(
            status_code=400,
            detail="Cannot parse uploaded file",
        )

    # 4. 检查表格结构
    if df.empty or len(df.columns) == 0:
        raise HTTPException(
            status_code=400,
            detail="File contains no data",
        )

    # 5. 提取列信息
    columns = []

    for column_name in df.columns:
        series = df[column_name]

        columns.append({
            "name": str(column_name),
            "type": infer_column_type(series),
            "dtype": str(series.dtype),
            "missing_count": int(series.isna().sum()),
        })

    # 6. 获取前五行，转换成 JSON 兼容格式
    preview_json = df.head(5).to_json(
        orient="records",
        date_format="iso",
        force_ascii=False,
    )
    preview = json.loads(preview_json)

    # 7. 返回结果
    return {
        "file_name": filename,
        "row_count": len(df),
        "column_count": len(df.columns),
        "columns": columns,
        "preview": preview,
        "preview_count": len(preview),
    }

# 原始文件保存目录
UPLOAD_DIR = Path("/app/uploads")


# 6. 上传文件并绑定到指定数据集
@router.post(
    "/{dataset_id}/file",
    response_model=DatasetPublic,
)
def upload_dataset_file(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
    file: UploadFile = File(...),
):
    # 1. 查询数据集，确认属于当前用户
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == current_user.id,
    )
    dataset = session.exec(statement).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 暂时禁止覆盖已上传的文件
    if dataset.file_name is not None:
        raise HTTPException(
            status_code=409,
            detail="Dataset already has a file",
        )

    # 3. 检查原始文件名和扩展名
    original_name = (file.filename or "").replace("\\", "/").split("/")[-1]
    extension = Path(original_name).suffix.lower()

    if extension not in {".csv", ".xlsx"}:
        raise HTTPException(
            status_code=400,
            detail="Only CSV and XLSX files are supported",
        )

    if len(original_name) > 255:
        raise HTTPException(
            status_code=400,
            detail="File name is too long",
        )

    # 4. 限制上传文件大小
    try:
        contents = file.file.read(MAX_FILE_SIZE + 1)
    finally:
        file.file.close()

    if not contents:
        raise HTTPException(
            status_code=400,
            detail="File is empty",
        )

    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="File is too large",
        )

    # 5. 基础格式检查
    if extension == ".csv":
        try:
            contents.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=400,
                detail="CSV must use UTF-8 encoding",
            )
    else:
        if not is_zipfile(io.BytesIO(contents)):
            raise HTTPException(
                status_code=400,
                detail="Invalid XLSX container",
            )

    # 6. 生成由后端控制的保存路径
    user_dir = UPLOAD_DIR / str(current_user.id)
    user_dir.mkdir(parents=True, exist_ok=True)

    saved_path = user_dir / f"{dataset.id}{extension}"

    # 7. 写入文件，禁止覆盖现有文件
    try:
        with saved_path.open("xb") as output:
            output.write(contents)
    except FileExistsError:
        raise HTTPException(
            status_code=409,
            detail="Stored file already exists",
        )
    except OSError:
        saved_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to save file",
        )

    # 8. 更新数据库中的文件信息
    dataset.file_name = original_name
    dataset.status = "uploaded"

    try:
        session.add(dataset)
        session.commit()
    except Exception:
        session.rollback()

        # 数据库保存失败时，尽量清理刚上传的文件
        saved_path.unlink(missing_ok=True)
        raise

    session.refresh(dataset)

    return dataset

@router.post("/{dataset_id}/import")
def import_dataset(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 查找当前用户自己的数据集
    statement = (
        select(Dataset)
        .where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
        .with_for_update()
    )

    dataset = session.exec(statement).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 只有已上传的文件才能导入
    if dataset.status != "uploaded" or not dataset.file_name:
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready for import",
        )

    # 3. 找到之前保存的原始文件
    extension = Path(dataset.file_name).suffix.lower()

    if extension not in {".csv", ".xlsx"}:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file format",
        )

    file_path = (
        UPLOAD_DIR
        / str(current_user.id)
        / f"{dataset.id}{extension}"
    )

    if not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Stored file not found",
        )

    if file_path.stat().st_size > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="Stored file is too large",
        )

    # 4. 使用 Pandas 读取数据
    try:
        if extension == ".csv":
            df = pd.read_csv(
                file_path,
                encoding="utf-8-sig",
            )
        else:
            df = pd.read_excel(
                file_path,
                engine="openpyxl",
            )

    except (
        UnicodeDecodeError,
        ValueError,
        BadZipFile,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
    ) as exc:
        raise HTTPException(
            status_code=400,
            detail="Failed to parse dataset",
        ) from exc

    # 5. 检查数据规模
    row_count, column_count = df.shape

    if row_count == 0 or column_count == 0:
        raise HTTPException(
            status_code=400,
            detail="Dataset contains no rows or columns",
        )

    if row_count > 30000 or column_count > 50:
        raise HTTPException(
            status_code=413,
            detail="Dataset exceeds import limits",
        )

    # 6. 第一版只允许简单的英文字段名
    for column in df.columns:
        if not isinstance(column, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,62}",
            column,
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid column name: {column}",
            )

    # 7. 根据数据集 UUID 生成数据库表名
    table_name = f"ds_{dataset.id.hex}"

    # 8. 导入 PostgreSQL 并更新状态
    try:
        df.to_sql(
            name=table_name,
            con=session.connection(),
            schema="analytics",
            if_exists="fail",
            index=False,
            chunksize=500,
        )

        dataset.status = "ready"
        session.add(dataset)
        session.commit()

    except Exception:
        session.rollback()
        raise

    session.refresh(dataset)

    return {
        "dataset_id": str(dataset.id),
        "status": dataset.status,
        "table_name": f"analytics.{table_name}",
        "row_count": row_count,
        "column_count": column_count,
    }

@router.get("/{dataset_id}/schema")
def get_dataset_schema(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 查询当前用户的数据集
    statement = select(Dataset).where(
        Dataset.id == dataset_id,
        Dataset.owner_id == current_user.id,
    )

    dataset = session.exec(statement).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 只有导入完成的数据集才允许查询结构
    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    # 3. 根据数据库中的 UUID 生成表名
    table_name = f"ds_{dataset.id.hex}"

    # 4. 查询 PostgreSQL 的表结构
    inspector = inspect(session.connection())

    if not inspector.has_table(table_name, schema="analytics"):
        raise HTTPException(
            status_code=404,
            detail="Analysis table not found",
        )

    columns = inspector.get_columns(
        table_name,
        schema="analytics",
    )

    # 5. 返回字段名称和数据库类型
    return {
        "dataset_id": str(dataset.id),
        "table_name": f"analytics.{table_name}",
        "columns": [
            {
                "name": column["name"],
                "type": str(column["type"]),
                "nullable": column["nullable"],
            }
            for column in columns
        ],
    }

# 定义接口接收的数据格式
class AggregateRequest(BaseModel):
    group_by: str
    metric: str
    limit: int = PydanticField(default=20, ge=1, le=100)


@router.post("/{dataset_id}/aggregate")
def aggregate_dataset(
    dataset_id: uuid.UUID,
    request: AggregateRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 只能查询当前用户自己的数据集
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 数据必须已经导入 PostgreSQL
    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    # 3. 根据数据集 UUID 获取实际数据表
    table_name = f"ds_{dataset.id.hex}"
    connection = session.connection()

    try:
        table = Table(
            table_name,
            MetaData(),
            schema="analytics",
            autoload_with=connection,
        )
    except NoSuchTableError:
        raise HTTPException(
            status_code=404,
            detail="Analysis table not found",
        )

    # 4. 确认请求中的字段确实存在
    allowed_columns = set(table.columns.keys())

    if (
        request.group_by not in allowed_columns
        or request.metric not in allowed_columns
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid column name",
        )

    group_column = table.c[request.group_by]
    metric_column = table.c[request.metric]

    # 5. SUM 只能对数值字段使用
    if not isinstance(metric_column.type, (Integer, Numeric)):
        raise HTTPException(
            status_code=400,
            detail="Metric column must be numeric",
        )

    # 6. 通过 SQLAlchemy 构造 SQL 查询
    total = func.sum(metric_column)

    statement = (
        sa_select(
            group_column.label("group_value"),
            total.label("total_sales"),
        )
        .group_by(group_column)
        .order_by(total.desc())
        .limit(request.limit)
    )

    # 7. 执行查询并获取结果
    result = connection.execute(statement).mappings().all()

    rows = [
        {
            "group": row["group_value"],
            "total_sales": row["total_sales"],
        }
        for row in result
    ]

    return {
        "dataset_id": str(dataset.id),
        "group_by": request.group_by,
        "metric": request.metric,
        "aggregation": "sum",
        "rows": jsonable_encoder(rows),
    }

# 请求体：用户需要提交一条 SQL 查询语句
class SQLQueryRequest(BaseModel):
    sql: str = PydanticField(
        min_length=1,
        max_length=3000,
    )


@router.post("/{dataset_id}/query")

# ============================================
# SQL 安全校验与只读执行：内部复用函数
# ============================================
def _run_sql_query(
    dataset_id: uuid.UUID,
    request: SQLQueryRequest,
    session: SessionDep,
    current_user: CurrentUser,
    stage_durations: dict[str, int] | None = None,
    presanitized_sql: str | None = None,
):
    """Execute a read-only query for one dataset.

    `presanitized_sql` lets the multi-table agent path supply a statement that
    has ALREADY passed the multi-table guard. The single-table guard is skipped
    only in that case, because the caller proved authorization against this same
    dataset; the read-only transaction and statement timeout still apply.
    When omitted, behaviour is exactly as before.
    """
    if stage_durations is None:
        stage_durations = {}

    # 1. 检查数据集所有权
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    # 2. 获取真实数据库表结构
    table_name = f"ds_{dataset.id.hex}"
    inspector = inspect(session.connection())

    if not inspector.has_table(
        table_name,
        schema="analytics",
    ):
        raise HTTPException(
            status_code=404,
            detail="Analysis table not found",
        )

    columns = inspector.get_columns(
        table_name,
        schema="analytics",
    )

    allowed_columns = {
        column["name"] for column in columns
    }

    # 3. SQLGlot 安全校验计时
    validation_started = perf_counter()

    try:
        if presanitized_sql is not None:
            # Already validated by the multi-table guard against this dataset's
            # authorization map. That guard also enforced single-statement,
            # read-only, allowed tables/columns and the row cap, and the
            # read-only transaction plus statement timeout below still apply.
            safe_sql = presanitized_sql
        else:
            safe_sql = validate_sql(
                sql=request.sql,
                table_name=table_name,
                allowed_columns=allowed_columns,
            )
    except UnsafeSQL as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    finally:
        stage_durations["validation_duration_ms"] = max(
            0,
            round(
                (perf_counter() - validation_started) * 1000
            ),
        )

    # 4. 使用原来的只读数据库账号执行 SQL
    try:
        with reader_engine.connect() as connection:
            connection.exec_driver_sql(
                "SET TRANSACTION READ ONLY"
            )

            connection.exec_driver_sql(
                "SET LOCAL statement_timeout = '3000ms'"
            )

            # 从真正执行 SQL 之前开始计时
            execution_started = perf_counter()

            try:
                result = connection.exec_driver_sql(
                    safe_sql
                )

                rows = [
                    dict(row)
                    for row in result.mappings().all()
                ]
            finally:
                stage_durations["execution_duration_ms"] = max(
                    0,
                    round(
                        (perf_counter() - execution_started)
                        * 1000
                    ),
                )

    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=400,
            detail="SQL execution failed or timed out",
        ) from exc

    # 5. 保持原来的返回结构不变
    return {
        "dataset_id": str(dataset.id),
        "executed_sql": safe_sql,
        "row_count": len(rows),
        "rows": jsonable_encoder(rows),
    }


# ============================================
# 原来的 /query 接口保留
# ============================================
@router.post("/{dataset_id}/query")
def query_dataset(
    dataset_id: uuid.UUID,
    request: SQLQueryRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    return _run_sql_query(
        dataset_id=dataset_id,
        request=request,
        session=session,
        current_user=current_user,
    )

# 用户的自然语言问题
class AskRequest(BaseModel):
    question: str = PydanticField(
        min_length=1,
        max_length=500,
    )

def finish_query_record(
    execution_id: uuid.UUID,
    *,
    status: str,
    started_at: float,
    generated_sql: str | None = None,
    row_count: int | None = None,
    error_message: str | None = None,
    generation_duration_ms: int | None = None,
    validation_duration_ms: int | None = None,
    execution_duration_ms: int | None = None,
    answer_duration_ms: int | None = None,
) -> None:
    """独立更新查询执行记录与阶段耗时。"""

    total_duration_ms = max(
        0,
        round((perf_counter() - started_at) * 1000),
    )

    try:
        with SQLModelSession(engine) as log_session:
            record = log_session.get(
                QueryExecution,
                execution_id,
            )

            if record is None:
                logging.getLogger(__name__).error(
                    "Query record not found: %s",
                    execution_id,
                )
                return

            record.status = status
            record.generated_sql = generated_sql
            record.row_count = row_count
            record.error_message = error_message

            record.total_duration_ms = total_duration_ms

            # 四个阶段的耗时
            record.generation_duration_ms = (
                generation_duration_ms
            )
            record.validation_duration_ms = (
                validation_duration_ms
            )
            record.execution_duration_ms = (
                execution_duration_ms
            )
            record.answer_duration_ms = (
                answer_duration_ms
            )

            log_session.add(record)
            log_session.commit()

    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to update query record: %s",
            execution_id,
        )


@router.post("/{dataset_id}/ask")

@router.post("/{dataset_id}/ask")
def ask_dataset(
    dataset_id: uuid.UUID,
    request: AskRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 检查数据集权限
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    # 2. 获取数据表结构
    table_name = f"ds_{dataset.id.hex}"

    inspector = inspect(session.connection())

    if not inspector.has_table(
        table_name,
        schema="analytics",
    ):
        raise HTTPException(
            status_code=404,
            detail="Analysis table not found",
        )

    columns = inspector.get_columns(
        table_name,
        schema="analytics",
    )

    if (
        not request.question.strip()
        or len(request.question) > 4000
    ):
        raise HTTPException(
            status_code=422,
            detail="Question must contain 1-4000 characters",
        )

    # 3. 创建查询历史记录
    started_at = perf_counter()
    execution_id = uuid.uuid4()

    record = QueryExecution(
        id=execution_id,
        dataset_id=dataset.id,
        user_id=current_user.id,
        question=request.question,
        status="started",
    )

    with SQLModelSession(engine) as log_session:
        log_session.add(record)
        log_session.commit()

    # 用于收集四个阶段的耗时
    stage_durations: dict[str, int] = {}

    generated_sql = None
    row_count = None
    stage = "generation"

    try:
        # 4. DeepSeek 生成 SQL，并统计耗时
        generation_started = perf_counter()

        try:
            generated_sql = generate_sql(
                question=request.question,
                table_name=table_name,
                columns=columns,
            )
        finally:
            stage_durations["generation_duration_ms"] = max(
                0,
                round(
                    (perf_counter() - generation_started)
                    * 1000
                ),
            )

        # 5. SQL 安全校验和只读执行
        # 内部会记录校验与数据库执行的耗时
        stage = "query"

        query_result = _run_sql_query(
            dataset_id=dataset_id,
            request=SQLQueryRequest(sql=generated_sql),
            session=session,
            current_user=current_user,
            stage_durations=stage_durations,
        )

        row_count = query_result["row_count"]

        # 6. 整理实际查询结果
        response = {
            "question": request.question,
            "generated_sql": generated_sql,
            "executed_sql": query_result["executed_sql"],
            "row_count": query_result["row_count"],
            "rows": query_result["rows"],
        }

        # 7. DeepSeek 生成中文解释，并统计耗时
        stage = "answer"
        answer_started = perf_counter()

        try:
            response["answer"] = generate_answer(
                question=response["question"],
                rows=response["rows"],
                executed_sql=response["executed_sql"],
            )
        finally:
            stage_durations["answer_duration_ms"] = max(
                0,
                round(
                    (perf_counter() - answer_started)
                    * 1000
                ),
            )

        # 8. 生成图表
        stage = "chart"

        response["chart"] = build_chart(
            rows=response["rows"],
        )

        # 9. 所有步骤成功，保存阶段耗时
        finish_query_record(
            execution_id,
            status="success",
            started_at=started_at,
            generated_sql=generated_sql,
            row_count=row_count,
            **stage_durations,
        )

        return response

    except HTTPException as exc:
        status_map = {
            "generation": "generation_failed",
            "query": "query_failed",
            "answer": "answer_failed",
            "chart": "chart_failed",
        }

        finish_query_record(
            execution_id,
            status=status_map.get(stage, "query_failed"),
            started_at=started_at,
            generated_sql=generated_sql,
            row_count=row_count,
            error_message=(
                f"HTTP {exc.status_code}: "
                f"{str(exc.detail)[:500]}"
            ),
            **stage_durations,
        )

        raise

    except Exception as exc:
        status_map = {
            "generation": "generation_failed",
            "query": "query_failed",
            "answer": "answer_failed",
            "chart": "chart_failed",
        }

        finish_query_record(
            execution_id,
            status=status_map.get(stage, "query_failed"),
            started_at=started_at,
            generated_sql=generated_sql,
            row_count=row_count,
            error_message=type(exc).__name__,
            **stage_durations,
        )

        if (
            stage == "generation"
            and isinstance(
                exc,
                (OpenAIError, ValueError, KeyError),
            )
        ):
            raise HTTPException(
                status_code=502,
                detail="SQL generation failed",
            ) from exc

        raise

@router.get("/{dataset_id}/preview")
def preview_saved_dataset(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    """预览已经上传或导入的数据集。"""

    # 1. 检查当前用户是否拥有该数据集
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 已上传但尚未导入：读取原始文件
    if dataset.status == "uploaded":
        if not dataset.file_name:
            raise HTTPException(
                status_code=409,
                detail="Dataset has no file",
            )

        extension = Path(dataset.file_name).suffix.lower()

        if extension not in {".csv", ".xlsx"}:
            raise HTTPException(
                status_code=400,
                detail="Unsupported file format",
            )

        file_path = (
            UPLOAD_DIR
            / str(dataset.owner_id)
            / f"{dataset.id}{extension}"
        )

        if not file_path.is_file():
            raise HTTPException(
                status_code=404,
                detail="Stored file not found",
            )

        if file_path.stat().st_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail="Stored file is too large",
            )

        try:
            if extension == ".csv":
                df = pd.read_csv(
                    file_path,
                    encoding="utf-8-sig",
                    nrows=10001,
                )
            else:
                df = pd.read_excel(
                    file_path,
                    engine="openpyxl",
                    nrows=10001,
                )

        except (
            UnicodeDecodeError,
            ValueError,
            BadZipFile,
            pd.errors.ParserError,
            pd.errors.EmptyDataError,
        ) as exc:
            raise HTTPException(
                status_code=400,
                detail="Cannot parse stored file",
            ) from exc

        if df.shape[0] > 10000 or df.shape[1] > 50:
            raise HTTPException(
                status_code=413,
                detail="Dataset exceeds preview limits",
            )

        return {
            "file_name": dataset.file_name,
            "row_count": len(df),
            "column_count": len(df.columns),
            "columns": [
                {
                    "name": str(name),
                    "type": infer_column_type(df[name]),
                    "dtype": str(df[name].dtype),
                    "missing_count": int(
                        df[name].isna().sum()
                    ),
                }
                for name in df.columns
            ],
            "preview": json.loads(
                df.head(5).to_json(
                    orient="records",
                    date_format="iso",
                    force_ascii=False,
                )
            ),
            "preview_count": min(len(df), 5),
        }

    # 3. 已导入：直接从 PostgreSQL 读取
    if dataset.status == "ready":
        table_name = f"ds_{dataset.id.hex}"

        try:
            # 使用项目已有的只读数据库连接
            with reader_engine.connect() as connection:
                inspector = inspect(connection)

                if not inspector.has_table(
                    table_name,
                    schema="analytics",
                ):
                    raise HTTPException(
                        status_code=404,
                        detail="Analysis table not found",
                    )

                # 通过 SQLAlchemy 反射数据表
                table = Table(
                    table_name,
                    MetaData(),
                    schema="analytics",
                    autoload_with=connection,
                )

                # 统计总行数
                total = connection.execute(
                    sa_select(func.count()).select_from(table)
                ).scalar_one()

                # 查询前五行
                sample = connection.execute(
                    sa_select(table).limit(5)
                ).mappings().all()

                # 统计每个字段的 NULL 数量
                null_counts = connection.execute(
                    sa_select(
                        *[
                            func.count()
                            .filter(col.is_(None))
                            .label(col.name)
                            for col in table.columns
                        ]
                    ).select_from(table)
                ).mappings().one()

                columns = []

                for col in table.columns:
                    db_type = str(col.type).upper()

                    if "INT" in db_type:
                        column_type = "integer"
                    elif any(
                        item in db_type
                        for item in (
                            "FLOAT",
                            "DOUBLE",
                            "NUMERIC",
                            "DECIMAL",
                            "REAL",
                        )
                    ):
                        column_type = "float"
                    elif any(
                        item in db_type
                        for item in ("DATE", "TIME")
                    ):
                        column_type = "datetime"
                    elif "BOOL" in db_type:
                        column_type = "boolean"
                    else:
                        column_type = "string"

                    columns.append({
                        "name": col.name,
                        "type": column_type,
                        "dtype": str(col.type),
                        "missing_count": int(
                            null_counts[col.name]
                        ),
                    })

        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=500,
                detail="Failed to preview analysis table",
            ) from exc

        return {
            "file_name": dataset.file_name or "",
            "row_count": total,
            "column_count": len(columns),
            "columns": columns,
            "preview": jsonable_encoder(
                [dict(row) for row in sample]
            ),
            "preview_count": len(sample),
        }

    # 4. 尚未上传的数据集
    raise HTTPException(
        status_code=409,
        detail="Dataset has not been uploaded",
    )

# ============================================
# DataMind Agent - 查询执行历史
# ============================================

@router.get("/{dataset_id}/executions")
def list_query_executions(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
    limit: int = 20,
    offset: int = 0,
):
    """
    查询某个数据集的 SQL 执行历史。
    仅允许数据集所有者查看。
    """

    # 1. 限制分页参数
    if not 1 <= limit <= 100:
        raise HTTPException(
            status_code=422,
            detail="limit must be between 1 and 100",
        )

    if offset < 0:
        raise HTTPException(
            status_code=422,
            detail="offset must be non-negative",
        )

    # 2. 检查数据集所有权
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 3. 只查询当前用户在该数据集上的记录
    filters = (
        QueryExecution.dataset_id == dataset_id,
        QueryExecution.user_id == current_user.id,
    )

    # 4. 统计记录总数
    total = session.exec(
        select(func.count())
        .select_from(QueryExecution)
        .where(*filters)
    ).one()

    # 5. 按创建时间倒序分页
    records = session.exec(
        select(QueryExecution)
        .where(*filters)
        .order_by(
            QueryExecution.created_at.desc(),
            QueryExecution.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    ).all()

    # 6. 只返回前端需要的字段
    items = [
        {
            "id": str(record.id),
            "question": record.question,
            "generated_sql": record.generated_sql,
            "status": record.status,
            "total_duration_ms": record.total_duration_ms,
            "generation_duration_ms": record.generation_duration_ms,
            "validation_duration_ms": record.validation_duration_ms,
            "execution_duration_ms": record.execution_duration_ms,
            "answer_duration_ms": record.answer_duration_ms,
            "row_count": record.row_count,
            "error_message": record.error_message,
            "created_at": record.created_at.isoformat(),
        }
        for record in records
    ]

    return {
        "dataset_id": str(dataset_id),
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": items,
    }

# ==========================================
# DataMind Agent - Agent Run History API
# ==========================================

@router.get("/{dataset_id}/agent/runs")
def list_agent_runs(
    dataset_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
    limit: int = 20,
    offset: int = 0,
):
    """查询指定数据集的 Agent 运行历史。"""

    # 1. 检查分页参数
    if not 1 <= limit <= 100:
        raise HTTPException(
            status_code=422,
            detail="limit must be between 1 and 100",
        )

    if offset < 0:
        raise HTTPException(
            status_code=422,
            detail="offset must be non-negative",
        )

    # 2. 检查数据集所有权
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 3. 查询当前用户在该数据集上的 Agent 记录
    filters = (
        AgentRun.dataset_id == dataset_id,
        AgentRun.user_id == current_user.id,
    )

    # 4. 统计记录数量
    total = session.exec(
        select(func.count())
        .select_from(AgentRun)
        .where(*filters)
    ).one()

    # 5. 按时间倒序分页
    records = session.exec(
        select(AgentRun)
        .where(*filters)
        .order_by(
            AgentRun.created_at.desc(),
            AgentRun.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    ).all()

    # 6. 整理返回数据
    items = [
        {
            "id": str(record.id),
            "question": record.question,
            "status": record.status,
            "answer": record.answer,
            "error_message": record.error_message,
            "elapsed_ms": record.elapsed_ms,
            "prompt_tokens": record.prompt_tokens,
            "completion_tokens": record.completion_tokens,
            "total_tokens": record.total_tokens,
            "model_name": record.model_name,
            "trace_count": len(record.traces or []),
            "sql_call_count": len(record.query_history or []),
            "created_at": record.created_at.isoformat(),
        }
        for record in records
    ]

    return {
        "dataset_id": str(dataset_id),
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": items,
    }

@router.get("/{dataset_id}/agent/runs/{run_id}")
def get_agent_run(
    dataset_id: uuid.UUID,
    run_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    """查询一次 Agent 运行的完整详情。"""

    # 1. 检查数据集所有权
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    # 2. 查询指定 Agent 运行记录
    record = session.exec(
        select(AgentRun).where(
            AgentRun.id == run_id,
            AgentRun.dataset_id == dataset_id,
            AgentRun.user_id == current_user.id,
        )
    ).first()

    if record is None:
        raise HTTPException(
            status_code=404,
            detail="Agent run not found",
        )

    # 3. 返回完整记录
    return {
        "id": str(record.id),
        "dataset_id": str(record.dataset_id),
        "question": record.question,
        "status": record.status,
        "answer": record.answer,
        "error_message": record.error_message,
        "elapsed_ms": record.elapsed_ms,
        "prompt_tokens": record.prompt_tokens,
        "completion_tokens": record.completion_tokens,
        "total_tokens": record.total_tokens,
        "model_name": record.model_name,
        "traces": record.traces or [],
        "query_history": record.query_history or [],
        "created_at": record.created_at.isoformat(),
    }
# ==========================================
# DataMind Agent - Agent Ask API
# ==========================================


# 1. Agent 请求的数据格式
class AgentAskRequest(BaseModel):
    question: str = PydanticField(
        min_length=1,
        max_length=500,
    )
    # V1.3: Optional multi-turn session ID. Passing the same session_id on
    # follow-up questions injects bounded structured summaries of prior
    # successful turns into the Planner context.
    session_id: uuid.UUID | None = None
    # V1.3: Optional online per-run budget overrides (None uses defaults).
    max_total_tokens: int | None = PydanticField(default=None, ge=500, le=200_000)
    max_cost_usd: float | None = PydanticField(default=None, gt=0.0, le=1.0)
    max_elapsed_ms: int | None = PydanticField(default=None, ge=1000, le=300_000)
    # Ablation switches. Defaults reproduce the production behaviour, so a
    # caller that sends only a question gets the same result as before.
    retrieval_strategy: Literal["full", "bm25", "vector", "rrf"] = "full"
    enable_repair: bool = True
    enable_evidence: bool = True


def update_agent_run_record(
    run_id: uuid.UUID,
    *,
    status: str,
    elapsed_ms: int,
    answer: str | None = None,
    error_message: str | None = None,
    model_name: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    traces: list[dict] | None = None,
    query_history: list[dict] | None = None,
) -> None:
    """
    使用独立 Session 更新 AgentRun。

    不依赖 API 主请求的数据库事务，
    避免主请求事务回滚时运行记录一起丢失。
    """

    with SQLModelSession(engine) as log_session:
        record = log_session.get(AgentRun, run_id)

        if record is None:
            raise RuntimeError(
                f"AgentRun not found: {run_id}"
            )

        record.status = status
        record.elapsed_ms = elapsed_ms
        record.answer = answer
        record.error_message = (
            error_message[:4000]
            if error_message
            else None
        )

        if model_name is not None:
            record.model_name = model_name

        record.prompt_tokens = prompt_tokens
        record.completion_tokens = completion_tokens
        record.total_tokens = total_tokens

        record.traces = jsonable_encoder(
            traces or []
        )

        record.query_history = jsonable_encoder(
            query_history or []
        )

        log_session.add(record)
        log_session.commit()


def sum_model_tokens(
    metrics: list[dict],
    field: str,
) -> int:
    """汇总多次模型调用的 Token 消耗。"""

    total = 0

    for item in metrics:
        if not isinstance(item, dict):
            continue

        try:
            total += int(item.get(field) or 0)
        except (TypeError, ValueError):
            continue

    return total

def _load_session_memory(
    *,
    session: SQLModelSession,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: uuid.UUID | None,
) -> list[dict[str, Any]]:
    """Load bounded structured history for a multi-turn session."""
    if session_id is None:
        return []
    prior_runs = session.exec(
        select(AgentRun)
        .where(
            AgentRun.dataset_id == dataset_id,
            AgentRun.user_id == user_id,
            AgentRun.session_id == session_id,
            AgentRun.status == "success",
        )
        .order_by(AgentRun.created_at.asc())
    ).all()
    return build_conversation_history(list(prior_runs))


def _build_run_budget(request: AgentAskRequest) -> RunBudget:
    return RunBudget(
        max_total_tokens=(
            request.max_total_tokens
            if request.max_total_tokens is not None
            else 30_000
        ),
        max_cost_usd=(
            request.max_cost_usd
            if request.max_cost_usd is not None
            else 0.05
        ),
        max_elapsed_ms=(
            request.max_elapsed_ms
            if request.max_elapsed_ms is not None
            else 60_000
        ),
    )


def _execute_agent_run(
    *,
    dataset: Dataset,
    request: AgentAskRequest,
    question: str,
    session: SQLModelSession,
    current_user: CurrentUser,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Shared execution core for both sync /agent/ask and SSE /agent/ask/stream."""
    conversation_history = _load_session_memory(
        session=session,
        dataset_id=dataset.id,
        user_id=current_user.id,
        session_id=request.session_id,
    )

    run_record = AgentRun(
        dataset_id=dataset.id,
        user_id=current_user.id,
        session_id=request.session_id,
        question=question,
        status="running",
        traces=[],
        query_history=[],
    )

    with SQLModelSession(engine) as log_session:
        log_session.add(run_record)
        log_session.commit()
        log_session.refresh(run_record)

    agent_run_id = run_record.id

    if on_event is not None:
        on_event(
            {
                "event": "run_started",
                "data": {
                    "agent_run_id": str(agent_run_id),
                    "dataset_id": str(dataset.id),
                    "session_id": (
                        str(request.session_id) if request.session_id else None
                    ),
                    "question": question,
                    "memory_turns": len(conversation_history),
                },
            }
        )

    started = perf_counter()
    planner = None

    try:
        table_name = f"ds_{dataset.id.hex}"

        planner = DeepSeekPlanner(
            table_name=table_name,
        )

        tools = DatasetAgentTools(
            dataset_id=dataset.id,
            session=session,
            current_user=current_user,
            retrieval_strategy=request.retrieval_strategy,
        )

        harness = AgentHarness(
            planner=planner,
            schema_tool=tools.get_schema,
            sql_tool=tools.execute_sql,
            enable_repair=request.enable_repair,
            enable_evidence=request.enable_evidence,
            max_steps=10,
            max_sql_calls=6,
            budget=_build_run_budget(request),
        )

        result = harness.run(
            question,
            conversation_history=conversation_history,
            on_event=on_event,
            cancel_check=cancel_check,
        )

        traces = [
            {
                "step": trace.step,
                "action": trace.action,
                "success": trace.success,
                "duration_ms": trace.duration_ms,
                "planner_duration_ms": trace.planner_duration_ms,
                "prompt_tokens": trace.prompt_tokens,
                "completion_tokens": trace.completion_tokens,
                "total_tokens": trace.total_tokens,
                "error_code": trace.error_code,
                "retrieval": trace.retrieval,
            }
            for trace in result.state.traces
        ]

        model_metrics = planner.call_metrics or []

        prompt_tokens = sum_model_tokens(model_metrics, "prompt_tokens")
        completion_tokens = sum_model_tokens(model_metrics, "completion_tokens")
        total_tokens = sum_model_tokens(model_metrics, "total_tokens")

        query_history = result.state.query_history or []

        elapsed_ms = round((perf_counter() - started) * 1000)

    except Exception as exc:
        elapsed_ms = round((perf_counter() - started) * 1000)

        try:
            update_agent_run_record(
                agent_run_id,
                status="failed",
                elapsed_ms=elapsed_ms,
                error_message=str(exc),
                model_name=(
                    getattr(planner, "model", None)
                    if planner is not None
                    else None
                ),
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "Failed to persist AgentRun failure: %s",
                agent_run_id,
            )

        raise

    agent_status = "success" if result.status == "success" else "failed"
    error_message = str(result.error) if result.error else None
    if result.error and result.state.last_error:
        error_message = (error_message or "") + " | " + result.state.last_error

    try:
        update_agent_run_record(
            agent_run_id,
            status=agent_status,
            elapsed_ms=elapsed_ms,
            answer=result.answer,
            error_message=error_message,
            model_name=planner.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            traces=traces,
            query_history=query_history,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to persist AgentRun result: %s",
            agent_run_id,
        )

    chart = None
    if result.status == "success" and isinstance(result.state.query_result, dict):
        rows = result.state.query_result.get("rows")
        if isinstance(rows, list):
            chart = build_chart(rows)

    return {
        "agent_run_id": str(agent_run_id),
        "session_id": str(request.session_id) if request.session_id else None,
        "dataset_id": str(dataset.id),
        "question": question,
        "status": result.status,
        "answer": result.answer,
        "error": result.error,
        "query_result": result.state.query_result,
        "query_history": query_history,
        "chart": chart,
        "elapsed_ms": elapsed_ms,
        "traces": traces,
        "model_metrics": model_metrics,
        "memory_turns": len(conversation_history),
        "budget": result.state.budget_summary,
    }


def _format_sse(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(jsonable_encoder(data), ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


# 2. Agent 分析接口（同步 JSON）

@router.post("/{dataset_id}/agent/ask")
def ask_dataset_with_agent(
    dataset_id: uuid.UUID,
    request: AgentAskRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    """
    使用 Agent Harness 分析指定数据集，
    支持多轮会话 Memory 与在线预算护栏，并持久化完整运行记录。
    """
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    question = request.question.strip()

    if not question:
        raise HTTPException(
            status_code=422,
            detail="Question cannot be empty",
        )

    return _execute_agent_run(
        dataset=dataset,
        request=request,
        question=question,
        session=session,
        current_user=current_user,
    )


# 3. Agent 分析接口（SSE 实时流式输出 + 客户端断开取消）

@router.post("/{dataset_id}/agent/ask/stream")
async def ask_dataset_with_agent_stream(
    dataset_id: uuid.UUID,
    request: AgentAskRequest,
    http_request: Request,
    session: SessionDep,
    current_user: CurrentUser,
):
    """
    以 Server-Sent Events (SSE) 实时推送 Agent 推理与执行进度。

    事件类型：
    - run_started: 任务初始化完成，返回 agent_run_id、session_id、已加载记忆轮数
    - step_started: 开始新一轮规划
    - step_completed: 单步动作完成（get_schema / execute_sql / finish）
    - budget_update: 实时 Token 与估算成本更新
    - budget_exceeded: 触发在线预算护栏
    - run_completed: 完整最终结果（结构与 /agent/ask 一致）
    - error: 未捕获异常
    """
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    question = request.question.strip()

    if not question:
        raise HTTPException(
            status_code=422,
            detail="Question cannot be empty",
        )

    event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
    cancel_event = threading.Event()
    dataset_snapshot = Dataset(
        id=dataset.id,
        name=dataset.name,
        description=dataset.description,
        file_name=dataset.file_name,
        status=dataset.status,
        owner_id=dataset.owner_id,
    )

    def _worker() -> None:
        try:
            with SQLModelSession(engine) as worker_session:
                final_payload = _execute_agent_run(
                    dataset=dataset_snapshot,
                    request=request,
                    question=question,
                    session=worker_session,
                    current_user=current_user,
                    on_event=event_queue.put,
                    cancel_check=cancel_event.is_set,
                )
            event_queue.put({"event": "run_completed", "data": final_payload})
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Streaming Agent run failed for dataset %s",
                dataset_id,
            )
            event_queue.put(
                {
                    "event": "error",
                    "data": {"message": str(exc)[:500]},
                }
            )
        finally:
            event_queue.put(None)

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()

    async def event_generator():
        try:
            while True:
                if await http_request.is_disconnected():
                    cancel_event.set()
                    break
                try:
                    item = event_queue.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.05)
                    continue
                if item is None:
                    break
                yield _format_sse(item["event"], item["data"])
        finally:
            cancel_event.set()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# 4. 查询多轮会话记忆摘要

@router.get("/{dataset_id}/agent/sessions/{session_id}")
def get_agent_session_memory(
    dataset_id: uuid.UUID,
    session_id: uuid.UUID,
    session: SessionDep,
    current_user: CurrentUser,
):
    """返回指定多轮会话中已沉淀的结构化记忆摘要（严格按用户与数据集隔离）。"""
    dataset = session.exec(
        select(Dataset).where(
            Dataset.id == dataset_id,
            Dataset.owner_id == current_user.id,
        )
    ).first()

    if dataset is None:
        raise HTTPException(
            status_code=404,
            detail="Dataset not found",
        )

    turns = _load_session_memory(
        session=session,
        dataset_id=dataset.id,
        user_id=current_user.id,
        session_id=session_id,
    )
    return {
        "dataset_id": str(dataset.id),
        "session_id": str(session_id),
        "turn_count": len(turns),
        "turns": turns,
    }
