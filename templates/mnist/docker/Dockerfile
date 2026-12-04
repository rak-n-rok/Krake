FROM python:3.8-slim-bookworm

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends procps && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /mnist
RUN mkdir -p ./checkpoint
COPY mnist_training.py .
COPY minio_client.py .

RUN pip3 install tensorflow==2.4.3 keras==2.4.3 boto3 loguru minio

ENTRYPOINT python ./mnist_training.py
