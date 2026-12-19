FROM python:3.12-slim

# System libraries needed by OpenCV headless and Pillow
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV PORT=8080

# Install dependencies first for Docker layer caching
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# --locked: build with the exact dependency versions the tests ran against
RUN uv sync --locked --no-dev

EXPOSE 8080

CMD ["uv", "run", "--locked", "--no-dev", "ebay-lister-server"]
