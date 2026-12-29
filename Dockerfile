FROM python:3.12-slim

WORKDIR /srv

# The `claude` CLI is only needed with LLM_PROVIDER=claude_code_cli:
#   docker compose build --build-arg INSTALL_CLAUDE_CLI=true
ARG INSTALL_CLAUDE_CLI=false
RUN if [ "$INSTALL_CLAUDE_CLI" = "true" ]; then \
        apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
        && curl -fsSL https://claude.ai/install.sh | bash \
        && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*; \
    fi
ENV PATH="/root/.local/bin:${PATH}"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY config.yaml .

ENV PYTHONUNBUFFERED=1
