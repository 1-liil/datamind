# Python 标准库
import io
import json
import re
import uuid
from pathlib import Path
from zipfile import BadZipFile, is_zipfile
from openai import OpenAIError
from app.core.llm_client import generate_sql, generate_answer
# 第三方库
import pandas as pd
from fastapi import APIRouter, HTTPException, File, UploadFile
from fastapi.encoders import jsonable_encoder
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
from sqlmodel import select

# 项目内部模块
from app.api.deps import CurrentUser, SessionDep
from app.core.readonly_db import reader_engine
from app.core.sql_guard import UnsafeSQL, validate_sql
from app.models import Dataset, DatasetCreate, DatasetPublic, DatasetUpdate
from app.core.chart_builder import build_chart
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

    if row_count > 10000 or column_count > 50:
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
def query_dataset(
    dataset_id: uuid.UUID,
    request: SQLQueryRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 查询 Dataset，检查是否属于当前用户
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

    # 2. 数据集必须已经导入数据库
    if dataset.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Dataset is not ready",
        )

    # 3. 从可信的 Dataset ID 生成数据库表名
    table_name = f"ds_{dataset.id.hex}"

    # 4. 获取真实数据库表结构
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

    # 5. 使用 SQLGlot 校验 SQL
    try:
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

    # 6. 使用独立的只读数据库账号执行查询
    try:
        with reader_engine.connect() as connection:

            # 本次事务只读
            connection.exec_driver_sql(
                "SET TRANSACTION READ ONLY"
            )

            # 本次事务最长执行 3 秒
            connection.exec_driver_sql(
                "SET LOCAL statement_timeout = '3000ms'"
            )

            # 真正执行经过校验的 SQL
            result = connection.exec_driver_sql(
                safe_sql
            )

            rows = [
                dict(row)
                for row in result.mappings().all()
            ]

    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=400,
            detail="SQL execution failed or timed out",
        ) from exc

    # 7. 返回查询结果
    return {
        "dataset_id": str(dataset.id),
        "executed_sql": safe_sql,
        "row_count": len(rows),
        "rows": jsonable_encoder(rows),
    }

# 用户的自然语言问题
class AskRequest(BaseModel):
    question: str = PydanticField(
        min_length=1,
        max_length=500,
    )


@router.post("/{dataset_id}/ask")
def ask_dataset(
    dataset_id: uuid.UUID,
    request: AskRequest,
    session: SessionDep,
    current_user: CurrentUser,
):
    # 1. 检查数据集是否属于当前用户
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

    # 3. 调用 DeepSeek 生成候选 SQL
    try:
        generated_sql = generate_sql(
            question=request.question,
            table_name=table_name,
            columns=columns,
        )

    except (OpenAIError, ValueError, KeyError) as exc:
        raise HTTPException(
            status_code=502,
            detail="SQL generation failed",
        ) from exc

    # 4. 复用现有 SQL 查询接口的逻辑
    # 它会检查 SQL 并使用只读账号执行。
    query_result = query_dataset(
        dataset_id=dataset_id,
        request=SQLQueryRequest(sql=generated_sql),
        session=session,
        current_user=current_user,
    )


    # 5. 整理真实查询结果
    response = {
        "question": request.question,
        "generated_sql": generated_sql,
        "executed_sql": query_result["executed_sql"],
        "row_count": query_result["row_count"],
        "rows": query_result["rows"],
    }

    # 6. DeepSeek 根据真实数据生成中文分析
    response["answer"] = generate_answer(
        question=response["question"],
        rows=response["rows"],
        executed_sql=response["executed_sql"],
    )

    # 7. 根据查询结果自动生成图表配置
    response["chart"] = build_chart(
        rows=response["rows"]
    )

    # 8. 返回完整分析结果
    return response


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
