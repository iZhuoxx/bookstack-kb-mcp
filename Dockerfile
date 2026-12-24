FROM python:3.13-slim
WORKDIR /app
# Optional: a corporate proxy/inspection CA. Put *.crt files in ./certs/ (empty is fine).
COPY certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates >/dev/null 2>&1 || true
# pip and uv both trust the system bundle, which now includes any CA from ./certs.
ENV PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv
RUN pip install --no-cache-dir uv==0.11.32
# Install exactly the versions in uv.lock (fails if the lock is out of date).
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project --no-cache
ENV PATH="/app/.venv/bin:$PATH"
COPY kb_mcp ./kb_mcp
COPY mcp_gateway ./mcp_gateway
EXPOSE 8080 8090
CMD ["python", "-m", "kb_mcp", "serve"]
