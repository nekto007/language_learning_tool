import ast
import re
from pathlib import Path


_INFORMAL = re.compile(
    r'\b(?:ты|тебя|тебе|тобой|твой|твоя|твоё|твои|проверь|попробуй|введи|обратись|'
    r'выбери|войди|восстанови|открой|запроси|подтверди|подожди|исправь|создай|'
    r'нажми|заполни|добавь|перейди|повтори|укажи|разреши|отмени)\b',
    re.IGNORECASE,
)
_ERROR_HELPERS = {'AuthProblem', 'NativeLessonError', 'api_error'}


def test_native_error_messages_use_formal_russian():
    root = Path(__file__).resolve().parents[2] / 'app'
    paths = sorted((root / 'api').glob('*.py')) + [root / 'auth/deletion_access.py']
    failures = []
    calls = 0
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id in _ERROR_HELPERS:
                calls += 1
                messages = list(node.args[1:]) + [kw.value for kw in node.keywords if kw.arg in {'message', 'error'}]
            elif node.func.id == 'jsonify':
                messages = [kw.value for kw in node.keywords if kw.arg in {'message', 'error'}]
                for arg in node.args:
                    if isinstance(arg, ast.Dict):
                        messages.extend(value for key, value in zip(arg.keys, arg.values)
                                        if isinstance(key, ast.Constant) and key.value in {'message', 'error'})
            else:
                continue
            for message in messages:
                for part in ast.walk(message):
                    if (isinstance(part, ast.Constant) and isinstance(part.value, str)
                            and _INFORMAL.search(part.value)):
                        failures.append(f'{path.name}:{part.lineno}: {part.value}')
    assert calls
    assert not failures, '\n'.join(failures)
