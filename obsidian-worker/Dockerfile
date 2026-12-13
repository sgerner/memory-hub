FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/config /app/status \
    && chown -R appuser:appuser /app

COPY --chown=appuser:appuser watch_obsidian.py .

USER appuser

CMD ["python", "watch_obsidian.py"]
