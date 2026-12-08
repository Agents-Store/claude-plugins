"""Shared test helpers: import path of the toolkit and a fake HTTP opener."""
import json
import os
import sys

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


class FakeOpener:
    """Records every request; answers from a list of (status, body) or a callable."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = list(answers or [])

    def __call__(self, method, url, headers, body):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if callable(self.answers):
            return self.answers(method, url, headers, body)
        if not self.answers:
            return 200, b"{}"
        status, payload = self.answers.pop(0)
        if not isinstance(payload, (bytes, str)):
            payload = json.dumps(payload)
        return status, payload.encode() if isinstance(payload, str) else payload
