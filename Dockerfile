# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install package and runtime extras (OpenAI + Gmail + Firestore)
COPY pyproject.toml README.md ./
COPY src ./src
COPY config/boards.yaml ./config/boards.yaml
COPY config/regektai.example.yaml ./config/regektai.example.yaml
COPY config/candidate_profile.example.yaml ./config/candidate_profile.example.yaml

RUN pip install --upgrade pip && pip install ".[openai,gmail,gcp]"

# Run as non-root user (keep /app root-owned and read-only; runtime temp writes go to /tmp)
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENTRYPOINT ["regekt"]
CMD ["run", "--live-crawl", "--send-live"]
