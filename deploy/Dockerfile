FROM ghcr.io/nautechsystems/nautilus_trader:latest

USER root
RUN python -m pip install --no-cache-dir "nautilus_trader[okx]"

WORKDIR /strategies
