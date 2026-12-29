FROM python:3.12-slim

WORKDIR /app

# Exact, hashed versions. Regenerate with the command at the top of requirements.lock.
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY pyproject.toml README.md ./
COPY sales_ivr ./sales_ivr
COPY config.yaml ./config.yaml
RUN pip install --no-cache-dir --no-deps .

RUN useradd --uid 10001 --no-create-home app && mkdir -p /app/data && chown app /app/data
USER 10001

ENV SALES_IVR_CONFIG_PATH=/app/config.yaml
ENV PULSE_LEDGER_PATH=/app/data/pulse_usage.jsonl
ENV METRICS_PORT=8001
EXPOSE 8000
EXPOSE 8001

CMD ["uvicorn", "sales_ivr.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
