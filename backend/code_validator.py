import ast

FORBIDDEN_CALLS = {
    "exec",
    "eval",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
}

FORBIDDEN_MODULES = {
    "subprocess",
    "os.system",
    "socket",
    "ctypes",
    "pickle",
    "multiprocessing",
}


class CodeValidationError(Exception):
    pass


def validate_source(source: str) -> None:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CodeValidationError(f"Syntax error: {exc.msg} at line {exc.lineno}") from exc

    if not _defines_fastapi_app(tree, source):
        raise CodeValidationError('Source must define a FastAPI instance named "app".')

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                base = alias.name.split(".")[0]
                if base in FORBIDDEN_MODULES or alias.name in FORBIDDEN_MODULES:
                    raise CodeValidationError(f"Import not allowed: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in FORBIDDEN_MODULES:
                raise CodeValidationError(f"Import not allowed: {node.module}")
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in FORBIDDEN_CALLS:
                raise CodeValidationError(f"Call not allowed: {name}")
            if name and any(name.startswith(f"{m}.") or name == m for m in FORBIDDEN_MODULES):
                raise CodeValidationError(f"Call not allowed: {name}")


def _defines_fastapi_app(tree: ast.AST, source: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "app":
                    return True
    return "app = FastAPI" in source or "app=FastAPI" in source


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts = []
        cur = func
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None