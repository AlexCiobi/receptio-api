# One image, any host.
#
# Railway, Render, Fly and Cloud Run all take a Dockerfile, so the deployment
# target stays a decision we can change later rather than a rewrite. The nixpacks
# config next to this file is Railway's own path; both produce the same process.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY migrations ./migrations

# The platform picks the port; default is for running the image locally.
ENV PORT=8000
EXPOSE 8000

# Shell form so $PORT is expanded by the platform, not baked in at build.
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT}
