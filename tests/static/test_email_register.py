"""Guard the form of address in shipped email copy."""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

INFORMAL_ADDRESS = re.compile(
    r'\b(?:ты|теб[яе]|тобо[йю]|тво(?:й|я|[её]|и|его|ей|ему|им|их|ими|ю|[её]м)|'
    r'давай|подтверди|открой|используй|отмени|смени|сообщай|проигнорируй|обратись|'
    r'продолжи|теряй|возвращайся|вернись|посмотри|бросай|начни|попробуй|'
    r'зайди|нажми|отправь|проверь|запомни|выбери|закончи|сделай|учись|'
    r'заходил[а]?|запрашивал[а]?|подавал[а]?|остановил(?:ся|ась)|прош[её]л|прошла(?=\s+\{\{))\b',
    re.IGNORECASE,
)


def test_email_templates_use_formal_address() -> None:
    for path in (ROOT / 'app/templates/emails').rglob('*'):
        if path.suffix not in {'.html', '.txt'}:
            continue
        for line, text in enumerate(path.read_text().splitlines(), 1):
            match = INFORMAL_ADDRESS.search(text)
            assert match is None, f'{path.relative_to(ROOT)}:{line}: {match.group()}'


def _subject_values(tree: ast.AST) -> Iterator[ast.expr]:
    """Find literal keyword, dictionary and assigned subjects, including f-strings."""
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == 'subject':
            yield node.value
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in {'subject', 'Subject'}:
                    yield value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == 'subject':
            if node.value is not None:
                yield node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, (ast.List, ast.Tuple)) and isinstance(node.value, (ast.List, ast.Tuple)):
                    pairs = zip(target.elts, node.value.elts)
                else:
                    pairs = [(target, node.value)]
                for name, value in pairs:
                    if isinstance(name, ast.Name) and name.id == 'subject':
                        yield value
                    elif isinstance(name, ast.Subscript) and isinstance(name.slice, ast.Constant):
                        if name.slice.value in {'subject', 'Subject'}:
                            yield value


def test_builtin_email_subjects_use_formal_address() -> None:
    for path in (ROOT / 'app').rglob('*.py'):
        for value in _subject_values(ast.parse(path.read_text(), filename=str(path))):
            for part in ast.walk(value):
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    match = INFORMAL_ADDRESS.search(part.value)
                    assert match is None, f'{path.relative_to(ROOT)}:{part.lineno}: {match.group()}'
