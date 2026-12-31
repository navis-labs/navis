"""How migrations find models and revisions. Nothing here needs a database."""

import json
import shutil
import subprocess
import sys
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from navis.platform.database import Base, import_all_modules
from tests.support.app import UNREACHABLE_DATABASE_URL, make_settings

ROOT = Path(__file__).resolve().parents[2]
MODEL = """
from sqlalchemy.orm import Mapped, mapped_column
from navis.platform.database import Base


class Example(Base):
    __tablename__ = "examples"
    id: Mapped[int] = mapped_column(primary_key=True)
"""
LIST_TABLES = """
import json, navis
from navis.platform.database import Base, import_all_modules
import_all_modules(navis)
print(json.dumps(sorted(Base.metadata.tables)))
"""


def test_a_model_in_a_new_module_is_found_without_registering_it(tmp_path: Path) -> None:
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "src" / "navis", tmp_path / "navis", ignore=ignore)

    def tables() -> list[str]:
        result = subprocess.run(
            [sys.executable, "-c", LIST_TABLES],
            env={"PYTHONPATH": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(result.stdout)

    before = tables()
    module = tmp_path / "navis" / "example"
    module.mkdir()
    (module / "__init__.py").touch()
    (module / "models.py").write_text(MODEL)
    assert tables() == sorted([*before, "examples"])


def test_history_is_linear_and_starts_at_the_baseline() -> None:
    script = ScriptDirectory.from_config(Config(ROOT / "alembic.ini"))
    assert len(script.get_heads()) == 1
    assert script.get_bases() == ["0001_baseline"]


def test_migrations_force_row_level_security_on_every_table() -> None:
    """Alembic does not compare it with the models. Here, a new table without it fails."""
    config = Config(ROOT / "alembic.ini", output_buffer=StringIO())
    config.attributes["settings"] = make_settings(direct_database_url=UNREACHABLE_DATABASE_URL)
    command.upgrade(config, "head", sql=True)
    assert isinstance(config.output_buffer, StringIO)
    statements = config.output_buffer.getvalue().split(";")
    protected = {
        statement.split()[2]
        for statement in statements
        if "ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY" in statement
    }
    assert protected == set(Base.metadata.tables)


def test_modules_are_imported_in_order_and_failures_are_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("b_orders", "a_billing"):
        (tmp_path / name / "nested").mkdir(parents=True)
        for file in ("__init__.py", "models.py", "nested/__init__.py", "nested/tables.py"):
            (tmp_path / name / file).write_text("import order\norder.names.append(__name__)\n")
    order: Any = ModuleType("order")
    names: list[str] = []
    order.names = names
    package = ModuleType("example_package")
    package.__path__ = [str(tmp_path)]
    monkeypatch.setitem(sys.modules, "order", order)
    monkeypatch.setitem(sys.modules, "example_package", package)

    import_all_modules(package)
    modules = ["", ".models", ".nested", ".nested.tables"]
    assert names == [
        f"example_package.{name}{module}"
        for name in ("a_billing", "b_orders")
        for module in modules
    ]

    (tmp_path / "c_broken.py").write_text("import does_not_exist\n")
    with pytest.raises(ModuleNotFoundError, match="does_not_exist"):
        import_all_modules(package)
