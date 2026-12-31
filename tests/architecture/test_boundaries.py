"""Architecture rules, and proof that breaking one is detected.

The rules themselves are declared in pyproject.toml under [tool.importlinter].
"""

import ast
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

import pytest
from packaging.requirements import Requirement

import navis

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "navis"
CLI = ROOT / "packages" / "cli" / "src" / "navis_cli"
SDK = ROOT / "packages" / "sdk" / "src" / "navis_sdk"
PACKAGES = (SOURCE, CLI, SDK)


def lint_imports(*source_roots: Path) -> subprocess.CompletedProcess[str]:
    program = "import sys; from importlinter.cli import lint_imports_command as run; run()"
    return subprocess.run(
        [sys.executable, "-c", program, "--no-cache", str(ROOT / "pyproject.toml")],
        cwd=source_roots[0],
        env={"PYTHONPATH": os.pathsep.join(map(str, source_roots))},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """A copy of the source tree that a test may damage."""
    for package in PACKAGES:
        ignored = shutil.ignore_patterns("__pycache__")
        shutil.copytree(package, tmp_path / package.name, ignore=ignored)
    return tmp_path


def test_the_source_tree_follows_every_contract() -> None:
    result = lint_imports(*(package.parent for package in PACKAGES))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5 kept, 0 broken" in result.stdout


@pytest.mark.parametrize(
    ("file", "statement", "contract"),
    [
        ("navis/platform/config/settings.py", "import navis.app.factory", "Modules depend only"),
        ("navis/platform/health/router.py", "import navis.iam.api", "Modules depend only"),
        ("navis/app/lifecycle.py", "import navis.iam.models", "Other modules use IAM"),
        ("navis/app/lifecycle.py", "from navis.iam import transactions", "Other modules use IAM"),
        ("navis/platform/logging/context.py", "import navis.platform.health", "Platform packages"),
        (
            "navis/platform/logging/redaction.py",
            "def late() -> None:\n    import navis.platform.logging.setup",
            "No import cycles",
        ),
        ("navis_sdk/client.py", "import navis.platform.config", "Clients and the server"),
        ("navis_cli/mcp_server.py", "import navis.iam.api", "Clients and the server"),
        ("navis_cli/main.py", "from navis_sdk.client import Navis", "Clients and the server"),
        ("navis_sdk/client.py", "import navis_cli.storage", "Clients and the server"),
        ("navis/app/factory.py", "import navis_sdk", "Clients and the server"),
    ],
)
def test_a_forbidden_import_is_detected(
    copy: Path, file: str, statement: str, contract: str
) -> None:
    target = copy / file
    target.write_text(f"{target.read_text()}\n\n{statement}\n")
    result = lint_imports(copy)
    assert result.returncode != 0
    broken = [line for line in result.stdout.splitlines() if " BROKEN" in line]
    assert any(line.startswith(contract) for line in broken)


def test_other_modules_may_use_the_public_interface_of_iam(copy: Path) -> None:
    target = copy / "navis" / "app" / "lifecycle.py"
    target.write_text(f"{target.read_text()}\n\nimport navis.iam.api\n")
    result = lint_imports(copy)
    assert result.returncode == 0, result.stdout


def test_a_new_module_must_be_given_a_place_in_the_architecture(copy: Path) -> None:
    package = copy / "navis" / "undeclared"
    package.mkdir()
    (package / "__init__.py").write_text("")
    result = lint_imports(copy)
    assert result.returncode != 0
    assert "undeclared" in result.stdout


def test_every_source_directory_is_a_package() -> None:
    """Without `__init__.py`, migrations and the rules above silently skip a directory."""
    directories = {path.parent for package in PACKAGES for path in package.rglob("*.py")}
    assert [path for path in directories if not (path / "__init__.py").is_file()] == []


@pytest.mark.parametrize(
    ("project", "sources"),
    [
        (ROOT, [SOURCE, ROOT / "migrations"]),
        (ROOT / "packages" / "cli", [CLI]),
        (ROOT / "packages" / "sdk", [SDK]),
    ],
    ids=["server", "cli", "sdk"],
)
def test_only_declared_dependencies_are_imported(project: Path, sources: list[Path]) -> None:
    """Catches reliance on transitive packages and on anything outside this project."""
    metadata = tomllib.loads((project / "pyproject.toml").read_text())["project"]
    allowed = {Requirement(item).name.lower() for item in metadata["dependencies"]}
    # Starlette is FastAPI's public foundation, and FastAPI pins a compatible version.
    if "fastapi" in allowed:
        allowed.add("starlette")
    # Our own packages are linked, not installed, so their names are not found that way.
    ours = {"navis_cli": ["navis-cli"], "navis_sdk": ["navis-sdk"]}
    distributions = {**packages_distributions(), **ours}

    undeclared: set[str] = set()
    for path in (path for source in sources for path in source.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in (name.split(".")[0] for name in names):
                if name == sources[0].name or name in sys.stdlib_module_names:
                    continue
                if not allowed & {item.lower() for item in distributions.get(name, [])}:
                    undeclared.add(f"{path.relative_to(ROOT)}: {name}")
    assert not undeclared


def test_the_package_under_test_is_this_repository() -> None:
    """The previous backend used the same package name, so make sure it is not picked up."""
    assert Path(navis.__file__).resolve().parent == SOURCE
