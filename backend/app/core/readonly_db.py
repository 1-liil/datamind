
import os

from sqlalchemy import create_engine

from app.core.config import settings
from app.core.db import engine as app_engine


# 1. 从环境变量中读取只读账号密码
reader_password = os.environ.get("DATAMIND_READER_PASSWORD")

if not reader_password:
    raise RuntimeError(
        "DATAMIND_READER_PASSWORD is not configured"
    )


# 2. 复用原有数据库地址，只替换账号和密码
reader_url = app_engine.url.set(
    username="datamind_reader",
    password=reader_password,
)


# 3. 创建独立的只读数据库引擎
reader_engine = create_engine(
    reader_url,
    pool_pre_ping=True,
    # The read path is the one that fans out under concurrency (each analysis
    # runs several queries), so its pool is the one that actually saturates.
    # Sized explicitly and tunable via env; a bounded pool_timeout turns
    # saturation into a fast, observable error instead of a hang.
    pool_size=settings.POOL_SIZE,
    max_overflow=settings.POOL_MAX_OVERFLOW,
    pool_timeout=settings.POOL_TIMEOUT_S,
    pool_recycle=settings.POOL_RECYCLE_S,
    connect_args={
        "options": (
            "-c default_transaction_read_only=on "
            "-c statement_timeout=3000"
        )
    },
)
