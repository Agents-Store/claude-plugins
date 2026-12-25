# The buggy demo MCP server (FastMCP 4.2.9). The base is the plugin's pinned python-slim image (tools.lock.json); the
# wheels are installed by hash, so the build can only get the files that were pinned.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-input --require-hashes --no-deps -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY server.py server_wire.py /usr/local/lib/acme/
COPY docs /usr/local/lib/acme/docs
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
WORKDIR /usr/local/lib/acme
CMD ["python3", "/usr/local/lib/acme/server.py"]
