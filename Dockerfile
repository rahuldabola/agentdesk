FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-cache-dir .

COPY data ./data
COPY scripts ./scripts

# The MCP tool server is launched as a subprocess by the API, so both live in
# this image; only the HTTP port is exposed.
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"

# Ingest runs on every boot (free hosts have no persistent disk), but it reads
# the checked-in vectors in data/embeddings, so it makes no Gemini call and
# takes seconds. The API starts even if ingest fails: an exhausted embedding
# quota used to keep the server down, with the host restarting it in a loop.
CMD python -m scripts.ingest_docs || echo "ingest failed; starting the API without a fresh index"; \
    exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
