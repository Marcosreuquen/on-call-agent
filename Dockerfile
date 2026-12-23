FROM docker:28.5.1-cli AS docker-cli

FROM python:3.12.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/oncall/apps/agent-api
WORKDIR /opt/oncall

COPY requirements.txt requirements-sandbox.txt requirements.lock ./
RUN python -m pip install --no-cache-dir -c requirements.lock -r requirements.txt \
    && groupadd --gid 10001 oncall \
    && useradd --uid 10001 --gid 10001 --no-create-home oncall \
    && install -d -m 0700 -o oncall -g oncall /data

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY apps/agent-api/app ./apps/agent-api/app
COPY apps/booking-demo ./apps/booking-demo
COPY mcp-servers/incident-context ./mcp-servers/incident-context
COPY evals/datasets/osv ./evals/datasets/osv
COPY requirements-embeddings.lock ./

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
