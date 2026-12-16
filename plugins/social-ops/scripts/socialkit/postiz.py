"""A small client of the Postiz public API v1 (`<POSTIZ_URL>/api/public/v1`).

Shapes, read in the Postiz code (v2.26.2, apps/backend/src/public-api/routes/v1/public.integrations.controller.ts):
- GET  /integrations → [{id, name, identifier, picture, disabled, profile, customer: {id, name}?}]
- POST /upload (multipart, field `file`) → the media row, with `id` and `path`
- POST /posts {type, shortLink, date, tags, posts: [{integration: {id}, value: [{content, image}], settings}]}
       → [{postId, integration}]; settings.__type is the channel's provider identifier
- GET  /posts?startDate&endDate → {posts: [{id, content, publishDate, state, error, releaseURL, integration}]}
The API key goes in the Authorization header as it is, without `Bearer`.

Every failure is a PostizError: status 0 when no answer came (timeout, reset), the HTTP status otherwise, the status
200 for a 2xx answer that is not what the API returns. Whether a write happened is the caller's question (week.py).
"""
import http.client
import json
import mimetypes
import os
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class PostizError(Exception):
    def __init__(self, status, body_excerpt):
        self.status = status
        self.body_excerpt = body_excerpt
        super().__init__(f"Postiz answered {status}: {body_excerpt}")


class HeadlessRefused(Exception):
    """A write to Postiz in a run without a person (SOCIAL_OPS_HEADLESS set)."""


def headless(environ=None) -> bool:
    environ = os.environ if environ is None else environ
    return environ.get("SOCIAL_OPS_HEADLESS", "") not in ("", "0", "false", "no")


def _urllib_opener(method, url, headers, body):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


# Provider settings Postiz requires per network on a new post.
def provider_settings(identifier: str) -> dict:
    settings = {"__type": identifier}
    if identifier.startswith("instagram"):
        settings["post_type"] = "post"
    if identifier == "x":
        settings["who_can_reply_post"] = "everyone"
        settings["post_type"] = "post"
    return settings


class PostizClient:
    def __init__(self, base_url: str, api_key: str, opener=None, environ=None):
        self.base = base_url.rstrip("/") + "/api/public/v1"
        self._key = api_key
        self._open = opener or _urllib_opener
        self._environ = environ

    def _refuse_if_headless(self):
        # The guard hook asks a person before a publish; in a run without a person the client itself refuses,
        # whatever command reached it.
        if headless(self._environ):
            raise HeadlessRefused("Postiz writes are refused in a run without a person (SOCIAL_OPS_HEADLESS)")

    def _request(self, method, path, body=None, headers=None):
        hdrs = {"Authorization": self._key, "Accept": "application/json"}
        hdrs.update(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        try:
            status, raw = self._open(method, self.base + path, hdrs, body)
        except (OSError, http.client.HTTPException) as err:  # URLError, timeouts and resets are OSErrors
            raise PostizError(0, f"no answer ({type(err).__name__})") from None
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        if status not in (200, 201):
            raise PostizError(status, self._mask(text[:300]))
        try:
            return json.loads(text) if text.strip() else None
        except ValueError:
            raise PostizError(status, "the answer is not JSON: " + self._mask(text[:120])) from None

    def _mask(self, text):
        return text.replace(self._key, "***") if self._key else text

    def integrations(self) -> list:
        return self._request("GET", "/integrations") or []

    def upload(self, path: Path, content: bytes = None) -> dict:
        """Upload a picture; `content`, when given, is sent instead of reading the file again."""
        self._refuse_if_headless()
        path = Path(path)
        boundary = "socialops" + uuid.uuid4().hex
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'.encode(),
            f"Content-Type: {ctype}\r\n\r\n".encode(),
            path.read_bytes() if content is None else content,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        media = self._request("POST", "/upload", body,
                              {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return {"id": media["id"], "path": media["path"]}

    def create_post(self, channel_id: str, identifier: str, date_iso: str, text: str, media: list) -> str:
        self._refuse_if_headless()
        payload = {
            "type": "schedule",
            "shortLink": False,
            "date": date_iso,
            "tags": [],
            "posts": [{
                "integration": {"id": channel_id},
                "value": [{"content": text, "image": [{"id": m["id"], "path": m["path"]} for m in media]}],
                "settings": provider_settings(identifier),
            }],
        }
        answer = self._request("POST", "/posts", payload)
        try:
            return str(answer[0]["postId"])
        except (TypeError, KeyError, IndexError):
            raise PostizError(200, "the answer has no postId") from None

    def posts(self, start_iso: str, end_iso: str) -> list:
        query = urllib.parse.urlencode({"startDate": start_iso, "endDate": end_iso})
        answer = self._request("GET", "/posts?" + query) or {}
        return answer.get("posts", [])
