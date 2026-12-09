"""Records what the pinned yq says about each fixture project here; run by hand, never by a test (it starts the yq container).

    python3 -B -I record.py [fixture-name ...]

For every folder it copies the sources into a temporary project (`@PARENT@` becomes the temporary parent folder), runs
`compose_read.yq_argv` on each file and writes `<file>.json` (what yq printed, project paths written back as `@ROOT@` and
`@PARENT@`) or, when yq exits with an error, `<file>.err.json` (`code` and the tail of `stderr`). The pinned image must be
installed (`provision.py install --tool yq`).
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "skills/deep-qa/scripts"))
import compose_read  # noqa: E402
import provision  # noqa: E402

RUN = "20261209-000000-abcd"


def main(names):
    lock = provision.load_lock()
    for folder in sorted(p for p in HERE.iterdir() if p.is_dir() and (not names or p.name in names)):
        with tempfile.TemporaryDirectory(prefix="yq-record.") as parent:
            parent = os.path.realpath(parent)
            root = os.path.join(parent, "root")
            sources = [p for p in folder.rglob("*") if p.is_file() and not p.name.endswith(".json")]
            for source in sources:
                target = Path(root) / source.relative_to(folder)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source.read_text().replace("@PARENT@", parent))
            for source in sources:
                relative = source.relative_to(folder)
                argv = compose_read.yq_argv(Path(root) / relative, lock=lock, run_id=RUN)
                done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
                clean = lambda text: text.replace(root, "@ROOT@").replace(parent, "@PARENT@")
                if done.returncode == 0:
                    (folder / (str(relative) + ".json")).write_text(clean(done.stdout))
                else:
                    record = {"code": done.returncode, "stderr": clean(done.stderr).strip()[-300:]}
                    (folder / (str(relative) + ".err.json")).write_text(json.dumps(record, indent=2) + "\n")
                print(folder.name, relative, done.returncode)


if __name__ == "__main__":
    main(sys.argv[1:])
