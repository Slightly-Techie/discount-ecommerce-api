# syntax=docker/dockerfile:1
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install only Python packages that have been on PyPI for at least 7 days, so a
# hijacked or broken release has a week to be caught before it is deployed.
# The base image's pip is too old for this option, so pip is pinned first.
ENV PIP_UPLOADED_PRIOR_TO=P7D
COPY requirements.txt ./
RUN pip install "pip==26.3.1" && pip install -r requirements.txt

COPY . .

# Copy sample_env to .env if .env does not exist
RUN [ ! -f .env ] && cp sample_env .env || true

# Add entrypoint script
COPY entrypoint.sh /entrypoint.sh
# Strip Windows CRLF line endings (they break the shebang) and make executable
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"] 