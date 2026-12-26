FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRUSTDESK_DB=/app/trustdesk.db \
    TRUSTDESK_LLM_PROVIDER=deterministic

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY trustdesk ./trustdesk
COPY static ./static
COPY data ./data
COPY scripts ./scripts

RUN python scripts/validate_pack.py && python scripts/seed_trustdesk.py --db /app/trustdesk.db

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
