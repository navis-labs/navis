"""Declarative base shared by every module's models, and how migrations find them."""

import pkgutil
from datetime import datetime
from importlib import import_module
from types import ModuleType
from typing import ClassVar

from sqlalchemy import DateTime, MetaData
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    # Explicit names keep generated migrations deterministic and reversible.
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    # A timestamp without a time zone is ambiguous, so it is never the default.
    type_annotation_map: ClassVar = {datetime: DateTime(timezone=True)}


def import_all_modules(package: ModuleType) -> None:
    """Import every module of a package, in name order, so that no model can be missed.

    A model that is never imported is invisible to Alembic, which would then report that
    models and migrations agree.
    """
    for module in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
        import_module(module.name)
