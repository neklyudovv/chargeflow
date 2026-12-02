import ast
from pathlib import Path


violations = []
for path in Path("analytics").rglob("*.py"):
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            if name == "django" or name.startswith("django.") or name == "backend" or name.startswith("backend."):
                violations.append(f"{path}:{node.lineno}: {name}")

if violations:
    raise SystemExit("analytics service boundary violations:\n" + "\n".join(violations))
