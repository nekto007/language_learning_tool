FROM python:3.13-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies (copy only requirements first for better caching)
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-cache-dir -r requirements.txt

# Копируем только необходимые файлы и директории
# Не копируем аудиофайлы
COPY run.py .
COPY babel.cfg .
COPY cli.py .
COPY create_admin.py .
COPY convert_fb2_to_txt.py .
COPY app app/
# Interface catalogs: .mo files are excluded from the build context, compile them from .po
RUN pybabel compile -d app/translations
COPY config config/
COPY migrations migrations/
# Reviewed grammar packs are loaded explicitly by dry-run-first CLI commands.
COPY MOBILE_GRAMMAR_RECAPS_20261120.json MOBILE_GRAMMAR_RECAP_EXAMPLES_20261120.json MOBILE_GRAMMAR_SUPPLEMENTS_20261120.json MOBILE_GRAMMAR_EXERCISE_PROMPTS_20261120.json MOBILE_GRAMMAR_ADVANCED_RECAPS_20261120.json MOBILE_GRAMMAR_FUTURE_PERFECT_20261120.json ./
# Добавляем другие нужные файлы/папки, если необходимо

# Создаем директорию для аудио файлов, но НЕ копируем сами файлы
# Они будут монтироваться через volume
RUN mkdir -p /app/app/temp
RUN mkdir -p /app/app/static/audio
RUN mkdir -p /app/app/static/uploads/covers

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=run.py \
    FLASK_ENV=production

# Set permissions
#RUN chmod -R 755 /app

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", "--timeout", "600", "--graceful-timeout", "60", "run:app"]
