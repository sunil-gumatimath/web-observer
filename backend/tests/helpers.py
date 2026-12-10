"""Shared lightweight doubles and factories for backend unit tests."""

from __future__ import annotations

import io
import sys
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace
from typing import Any

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.db import Base


def sqlite_session_factory(
    db_url: str = "sqlite://",
) -> tuple[Engine, sessionmaker[Session]]:
    engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


@contextmanager
def sqlite_session(db_url: str = "sqlite://"):
    engine, factory = sqlite_session_factory(db_url)
    try:
        yield engine, factory
    finally:
        engine.dispose()


def make_request(
    method: str = "POST",
    path: str = "/",
    headers: list[tuple[bytes, bytes]] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 12345),
) -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": headers or [],
            "client": client,
        }
    )


def make_png(
    w: int = 16,
    h: int = 16,
    color: tuple[int, int, int] = (200, 200, 200),
    patch_box: tuple[int, int, int, int] | None = None,
    patch_color: tuple[int, int, int] = (0, 0, 255),
) -> bytes:
    img = Image.new("RGB", (w, h), color)
    if patch_box is not None:
        x0, y0, x1, y1 = patch_box
        for x in range(x0, x1):
            for y in range(y0, y1):
                img.putpixel((x, y), patch_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeScalars:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = list(rows or [])

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeDB:
    """Minimal SQLAlchemy session double for unit tests."""

    def __init__(
        self,
        *,
        rowcount: int = 1,
        scalars_rows: list[Any] | None = None,
        scalars_seq: list[list[Any]] | None = None,
        get_map: dict[Any, Any] | None = None,
        get_default: Any = None,
        scalar_value: Any = None,
    ) -> None:
        self.rowcount = rowcount
        self._scalars_rows = scalars_rows or []
        self._scalars_seq = list(scalars_seq or [])
        self._get_map = get_map or {}
        self._get_default = get_default
        self._scalar_value = scalar_value
        self.executed: list[Any] = []
        self.added: list[Any] = []
        self.commit_count = 0
        self.rollback_count = 0
        self.flush_count = 0

    def scalars(self, stmt: Any = None, *args: Any, **kwargs: Any) -> FakeScalars:
        rows = self._scalars_seq.pop(0) if self._scalars_seq else self._scalars_rows
        return FakeScalars(rows)

    def scalar(self, stmt: Any = None, *args: Any, **kwargs: Any) -> Any:
        return self._scalar_value

    def get(self, cls: Any, key: Any) -> Any:
        return self._get_map.get((cls, key), self._get_map.get(key, self._get_default))

    def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=self.rowcount)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        self.flush_count += 1

    def commit(self) -> None:
        self.commit_count += 1

    def rollback(self) -> None:
        self.rollback_count += 1

    def refresh(self, obj: Any) -> None:
        pass

    def expunge_all(self) -> None:
        pass

    def close(self) -> None:
        pass

    def __enter__(self) -> FakeDB:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def install_fake_playwright(monkeypatch: Any, launch_fn: Any) -> None:
    class _Chromium:
        def launch(self, **kw: Any) -> Any:
            return launch_fn(**kw)

    class _PW:
        chromium = _Chromium()

        def __enter__(self) -> _PW:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

    fake_sync_api = ModuleType("playwright.sync_api")
    fake_sync_api.TimeoutError = TimeoutError  # type: ignore[attr-defined]
    fake_sync_api.sync_playwright = lambda: _PW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
