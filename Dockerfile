# Receipts runtime image.
#
#   docker build -t receipts .
#   docker run --rm --network none -v "$PWD:/repo" receipts check --repo /repo --base origin/main
#
# Run with --network none: Receipts executes the PR's tests, which are untrusted
# code. Install the project's own test dependencies in a derived image
# (FROM receipts ... RUN pip install -r requirements-dev.txt) so no network is
# needed at check time.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/receipts
COPY pyproject.toml README.md ./
COPY irtg ./irtg
RUN pip install . pytest

# Non-root: a malicious test can at most damage the mounted checkout.
RUN useradd --create-home --uid 10001 receipts \
 && git config --system --add safe.directory '*' \
 && git config --system core.autocrlf false
USER receipts
WORKDIR /repo

ENTRYPOINT ["receipts"]
CMD ["--help"]
