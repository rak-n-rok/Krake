ARG PYTHON_VER=3.15

FROM python:${PYTHON_VER}-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN if [ -f /var/lib/dpkg/statoverride ]; then \
      sed -i '/messagebus/d' /var/lib/dpkg/statoverride; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends git gcc \
    && rm -rf /var/lib/apt/lists/*

RUN /usr/local/bin/python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir pre-commit

ENV PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:${PATH}"
