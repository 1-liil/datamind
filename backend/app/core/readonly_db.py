
import os

from sqlalchemy import create_engine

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
    connect_args={
        "options": (
            "-c default_transaction_read_only=on "
            "-c statement_timeout=3000"
        )
    },
)
