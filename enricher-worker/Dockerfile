FROM node:22-slim AS codex-download
# The platform package holds a static binary. Only that binary is copied, so Codex has no way to run code.
RUN npm install -g @openai/codex@0.180.0 \
  && cp "$(find /usr/local/lib/node_modules/@openai -type f -name codex -path '*vendor*')" /codex \
  && /codex --version

FROM python:3.11-slim AS worker

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .

CMD ["python", "enrich_memory.py"]

# Adds ChatGPT sign-in. Only the main enrichment worker needs it.
FROM worker AS with-codex
COPY --from=codex-download /codex /usr/local/bin/codex

FROM worker
