# The clean demo command line (Python argparse with argcomplete 3.9.1). The base is the plugin's pinned python-slim image (tools.lock.json);
# the wheel is installed by hash.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-input --require-hashes --no-deps -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY acme.py /usr/local/lib/acme/acme.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
WORKDIR /usr/local/lib/acme
CMD ["python3", "/usr/local/lib/acme/acme.py"]
