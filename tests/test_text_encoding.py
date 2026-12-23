"""Every text-mode file call in apolaki/ names its encoding.

Without one, Python uses the locale's: cp1252 on most Windows installs, so a curly quote or a non-Latin name written on
Linux reads back wrong or crashes there."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "apolaki"


def _mode(call: ast.Call, position: int):
    for k in call.keywords:
        if k.arg == "mode":
            return k.value.value if isinstance(k.value, ast.Constant) else None
    if len(call.args) > position:
        arg = call.args[position]
        return arg.value if isinstance(arg, ast.Constant) else None
    return "r"


def calls_without_encoding(root: Path) -> list[str]:
    found = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or any(k.arg == "encoding" for k in node.keywords):
                continue
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr in ("read_text", "write_text"):
                found.append(f"{path.relative_to(root.parent).as_posix()}:{node.lineno} {fn.attr}")
            elif (isinstance(fn, ast.Name) and fn.id == "open") or (isinstance(fn, ast.Attribute) and fn.attr == "open"):
                mode = _mode(node, 1 if isinstance(fn, ast.Name) else 0)
                if not (isinstance(mode, str) and "b" in mode):
                    found.append(f"{path.relative_to(root.parent).as_posix()}:{node.lineno} open")
    return found


def test_every_text_mode_file_call_names_its_encoding():
    assert calls_without_encoding(ROOT) == []


def test_the_check_finds_a_call_without_an_encoding(tmp_path):
    pkg = tmp_path / "apolaki"
    pkg.mkdir()
    (pkg / "m.py").write_text(
        'from pathlib import Path\n'
        'Path("a").read_text()\n'
        'Path("a").write_text("x", encoding="utf-8")\n'
        'open("a")\n'
        'open("a", "rb")\n'
        'Path("a").open("w")\n',
        encoding="utf-8")
    assert calls_without_encoding(pkg) == ["apolaki/m.py:2 read_text", "apolaki/m.py:4 open", "apolaki/m.py:6 open"]
