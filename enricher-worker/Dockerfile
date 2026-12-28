FROM node:22-slim AS codex-download
# The platform package holds a static binary. Only that binary is copied, so Codex has no way to run code.
RUN npm install -g @openai/codex@0.180.0 \
  && cp "$(find /usr/local/lib/node_modules/@openai -type f -name codex -path '*vendor*')" /codex \
  && /codex --version

FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
# Lets the worker use a ChatGPT subscription.
COPY --from=codex-download /codex /usr/local/bin/codex

CMD ["python", "enrich_memory.py"]
