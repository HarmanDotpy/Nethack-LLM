FROM python:3.10-slim-bookworm
RUN pip install --no-cache-dir pytest==8.4.1
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /workspace
