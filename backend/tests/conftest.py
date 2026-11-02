
from collections.abc import Generator
import os

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete

from app.core.config import settings
from app.core.db import engine, init_db
from app.main import app
from app.models import Item, User

from tests.utils.user import authentication_token_from_email
from tests.utils.utils import get_superuser_token_headers


@pytest.fixture(scope="session", autouse=True)
def db() -> Generator[Session]:

    # 安全保护：禁止测试清理开发数据库
    if (
        engine.url.database != "app_test"
        or os.getenv("DATAMIND_ALLOW_DB_TESTS") != "YES"
    ):
        raise RuntimeError(
            "禁止在开发数据库运行带清理逻辑的测试！"
            "必须使用独立的 app_test 数据库，"
            "并显式开启测试清理。"
        )

    with Session(engine) as session:
        init_db(session)
        yield session

        # 仅允许清理独立测试数据库
        session.execute(delete(Item))
        session.execute(delete(User))
        session.commit()


@pytest.fixture(scope="module")
def client() -> Generator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def superuser_token_headers(
    client: TestClient,
) -> dict[str, str]:
    return get_superuser_token_headers(client)


@pytest.fixture(scope="module")
def normal_user_token_headers(
    client: TestClient,
    db: Session,
) -> dict[str, str]:
    return authentication_token_from_email(
        client=client,
        email=settings.EMAIL_TEST_USER,
        db=db,
    )
