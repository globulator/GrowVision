"""AST-аудит сторонних импортов и проверка импорта точек входа в .venv."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_PACKAGES = {"server", "shared", "edge_agent"}
EXCLUDED_PARTS = {".venv", "__pycache__", "tests"}
IMPORT_TO_PACKAGE = {
    "PIL": "pillow",
    "cv2": "opencv-python-headless",
    "dotenv": "python-dotenv",
    "yaml": "pyyaml",
}
OPTIONAL_RPI_IMPORTS = {"gpiozero", "lgpio"}


def _normalize_pkg_name(name: str) -> str:
    """Приводит имя пакета к нормализованному виду PEP 503."""
    return name.strip().lower().replace("_", "-")


def _parse_requirements(req_path: Path) -> set[str]:
    """Читает имена пакетов из requirements.txt."""
    packages: set[str] = set()
    for raw_line in req_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pkg = re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0]
        if pkg:
            packages.add(_normalize_pkg_name(pkg))
    return packages


def _collect_third_party_imports(
    target_dirs: list[Path], *, allow_optional_rpi: bool
) -> tuple[set[str], list[str]]:
    """Собирает сторонние рантайм-импорты из указанных директорий через AST."""
    packages: set[str] = set()
    rpi_module_level_violations: list[str] = []

    def _record_module(mod_name: str, file_path: Path, in_function: bool) -> None:
        top = mod_name.split(".")[0]
        if not top or top in sys.stdlib_module_names or top in LOCAL_PACKAGES:
            return
        if allow_optional_rpi and top in OPTIONAL_RPI_IMPORTS:
            if not in_function:
                rel = file_path.relative_to(REPO_ROOT)
                rpi_module_level_violations.append(f"{rel}: {top}")
            return
        mapped = IMPORT_TO_PACKAGE.get(top, top)
        packages.add(_normalize_pkg_name(mapped))

    def _walk(node: ast.AST, file_path: Path, *, in_function: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.iter_child_nodes(node):
                _walk(child, file_path, in_function=True)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                _record_module(alias.name, file_path, in_function)
            return
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                _record_module(node.module, file_path, in_function)
            return
        for child in ast.iter_child_nodes(node):
            _walk(child, file_path, in_function=in_function)

    for root_dir in target_dirs:
        for py_file in sorted(root_dir.rglob("*.py")):
            rel_parts = py_file.relative_to(REPO_ROOT).parts
            if any(part in EXCLUDED_PARTS for part in rel_parts):
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            _walk(tree, py_file, in_function=False)

    return packages, rpi_module_level_violations


def test_server_requirements_cover_ast_imports() -> None:
    """Все сторонние импорты server/ и shared/ объявлены в server/requirements.txt."""
    imported, _ = _collect_third_party_imports(
        [REPO_ROOT / "server", REPO_ROOT / "shared"],
        allow_optional_rpi=False,
    )
    declared = _parse_requirements(REPO_ROOT / "server" / "requirements.txt")
    missing = sorted(imported - declared)
    assert not missing, f"Отсутствуют в server/requirements.txt: {missing}"


def test_edge_agent_requirements_cover_ast_imports() -> None:
    """Все обязательные импорты edge_agent/ и shared/ объявлены в edge_agent/requirements.txt."""
    imported, rpi_violations = _collect_third_party_imports(
        [REPO_ROOT / "edge_agent", REPO_ROOT / "shared"],
        allow_optional_rpi=True,
    )
    assert not rpi_violations, (
        "Опциональные RPi-модули нельзя импортировать на уровне модуля: "
        f"{rpi_violations}"
    )
    declared = _parse_requirements(REPO_ROOT / "edge_agent" / "requirements.txt")
    missing = sorted(imported - declared)
    assert not missing, f"Отсутствуют в edge_agent/requirements.txt: {missing}"


@pytest.mark.parametrize(
    ("venv_dir_name", "module_name"),
    [
        ("server", "server.main"),
        ("edge_agent", "edge_agent.main"),
    ],
)
def test_venv_entrypoint_imports(venv_dir_name: str, module_name: str) -> None:
    """Точки входа server.main и edge_agent.main импортируются в своих .venv без ModuleNotFoundError."""
    python_bin = REPO_ROOT / venv_dir_name / ".venv" / "bin" / "python"
    assert python_bin.is_file(), f"Интерпретатор не найден: {python_bin}"

    proc = subprocess.run(
        [str(python_bin), "-c", f"import {module_name}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Импорт {module_name} через {python_bin} завершился с кодом {proc.returncode}: "
        f"{proc.stderr.strip()}"
    )
    assert "ModuleNotFoundError" not in proc.stderr
