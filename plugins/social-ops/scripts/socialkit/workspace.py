"""The brand's working folder `social/`: plan, drafts, reports, media, brand.md and channels.json."""
import json
import os
from pathlib import Path

BRAND_TEMPLATE = """# Brand

<!-- Filled by the setup-brand skill. -->

## Product
- Project path:
- Site:
- Language of posts:

## Voice

## Topics

## Never
- No claims the product cannot back.
- No prices or promises that are not on the site.

## Cadence
- Posts per week:
"""

DIRS = ("plan", "drafts", "reports", "media")


def init(root: Path) -> Path:
    """Create `<root>/social/` with its folders and starter files; never overwrite a file that exists."""
    ws = Path(root) / "social"
    ws.mkdir(parents=True, exist_ok=True)
    for name in DIRS:
        (ws / name).mkdir(exist_ok=True)
    starters = {
        "brand.md": BRAND_TEMPLATE,
        "channels.json": json.dumps({"brand": "", "channels": []}, indent=2) + "\n",
        ".gitignore": ".env\n",
    }
    for name, text in starters.items():
        path = ws / name
        if not path.exists():
            path.write_text(text)
    return ws


def find_workspace(dir_arg, environ=None) -> Path:
    """`--dir`, then `SOCIAL_DIR`, then `./social`."""
    environ = os.environ if environ is None else environ
    if dir_arg:
        return Path(dir_arg)
    if environ.get("SOCIAL_DIR"):
        return Path(environ["SOCIAL_DIR"])
    return Path.cwd() / "social"
