FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    COSMETIC_DB_PATH=/tmp/cosmetic_inci_query.db \
    COSMETIC_POLICY_PATH=/app/configs/cosmetic_policy.json

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "cosmetic_inci_query.server", "--host", "0.0.0.0", "--port", "8000"]
