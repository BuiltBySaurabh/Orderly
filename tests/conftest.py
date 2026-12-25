from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db import get_engine
from app.models import Base


@pytest.fixture
def catalog_engine() -> Iterator[Engine]:
    engine = get_engine()
    schema_name = f"test_catalog_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema_name))

    isolated = engine.execution_options(schema_translate_map={None: schema_name})
    try:
        Base.metadata.create_all(isolated)
        yield isolated
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema_name, cascade=True))
