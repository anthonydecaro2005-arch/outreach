FROM mcr.microsoft.com/devcontainers/python:3.11

# System deps
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

# Playwright (pin exact)
RUN pip install --no-cache-dir playwright==1.46.0 && playwright install chromium --with-deps

# App deps
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt psycopg2-binary

# App code
WORKDIR /app
COPY app /app

ENV PYTHONUNBUFFERED=1

# Healthcheck: app must implement `python -m main --health`
HEALTHCHECK --interval=30s --timeout=5s CMD python -m main --health || exit 1

# Default command
CMD ["python","-m","main"]
