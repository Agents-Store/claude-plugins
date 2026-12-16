# The buggy demo full-screen program (Python curses) with tmux from the distribution, so the plugin's tmux driver has a terminal multiplexer in the image.
# The base is the plugin's pinned python-slim image (tools.lock.json); tmux comes from the base's own Debian archive (the build reads it once).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends tmux && rm -rf /var/lib/apt/lists/* && tmux -V
COPY acme_tui.py probe_queries.py /usr/local/lib/acme/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
WORKDIR /usr/local/lib/acme
CMD ["python3", "/usr/local/lib/acme/acme_tui.py"]
