ARG PYTHON_VER=3.15

FROM python:${PYTHON_VER}-slim

RUN apt-get update && apt-get install -y --no-install-recommends git gcc \
    && rm -rf /var/lib/apt/lists/*

RUN /usr/local/bin/python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir pre-commit

ENV PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:${PATH}"
