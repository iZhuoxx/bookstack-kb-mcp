FROM python:3.13-slim
WORKDIR /app
# Optional: a corporate proxy/inspection CA. Put *.crt files in ./certs/ (empty is fine).
COPY certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates >/dev/null 2>&1 || true
ENV PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kb_mcp ./kb_mcp
EXPOSE 8080
CMD ["python", "-m", "kb_mcp", "serve"]
