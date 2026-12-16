# The buggy demo bot (the same program with the seeded flaws of app/) (aiogram 3.34.0). The base is the plugin's pinned python-slim image (tools.lock.json); the wheels are installed by hash, so the build can only get the files that
# were pinned (pytest is there because the plugin's seam tests run in the bot's own image). The program is copied to /usr/local/lib/acme; nothing here publishes a port.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-input --require-hashes --no-deps -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY app /usr/local/lib/acme/app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
WORKDIR /usr/local/lib/acme
CMD ["python3", "-m", "app.server"]
