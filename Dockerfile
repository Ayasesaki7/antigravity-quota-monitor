FROM python:3.12-slim

RUN groupadd -g 10001 app && useradd -u 10001 -g 10001 -m -s /sbin/nologin app

WORKDIR /app
COPY server.py index.html sync.ps1 sync.py ./
RUN mkdir -p /app/data && chown -R 10001:10001 /app

USER 10001
EXPOSE 8085

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8085/healthz', timeout=3).read()" || exit 1

CMD ["python3", "server.py"]
