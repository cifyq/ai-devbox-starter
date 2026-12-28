"""Import check for the runner images: copy exactly the files each Dockerfile COPYs and import the entry modules.

Run directly (``python3 studio/runner/tests/image_imports.py``) or through test_image_imports.py. The COPY lines are
parsed from the Dockerfiles, so the check cannot drift from what the images contain.
"""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
IMAGES = (
    # (Dockerfile, stage or None for the whole file, modules imported with only the copied files)
    ("studio/runner/Dockerfile", None, ("broker",)),
    ("Dockerfile", "studio-job", ("job", "native", "plans", "verification", "merge_delivery", "staging", "agent_job", "agent_cli", "agent_trace", "egress", "verification_cli")),
)


def copy_lines(dockerfile, stage):
    """(sources, destination) for each COPY instruction of the stage, ignoring --from copies."""
    text = (ROOT / dockerfile).read_text().replace("\\\n", " ")
    current, found = None, []
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if words[0].upper() == "FROM":
            current = words[words.index("AS") + 1] if "AS" in words else None
        elif words[0].upper() == "COPY" and (stage is None or current == stage):
            args = [word for word in words[1:] if not word.startswith("--")]
            if not any(word.startswith("--from=") for word in words[1:]):
                found.append((args[:-1], args[-1]))
    return found


def build_image(dockerfile, stage, target):
    """Copy the stage's files to target as the image would have them. Returns the number of files copied."""
    count = 0
    for sources, destination in copy_lines(dockerfile, stage):
        for source in sources:
            path = ROOT / source
            if not path.is_file():
                continue
            name = destination[2:] if destination.startswith("./") and not destination.endswith("/") and len(destination) > 2 \
                else path.name
            shutil.copy(path, target / name)
            count += 1
    return count


def check(dockerfile, stage, modules):
    """Import errors, as a list of strings, for the modules in an isolated copy of the image files."""
    errors = []
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory)
        if not build_image(dockerfile, stage, target):
            return [f"{dockerfile}: no COPY lines found for stage {stage}"]
        for module in modules:
            code = f"import sys; sys.path.insert(0, {directory!r}); import {module}"
            call = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=directory, capture_output=True, timeout=60)
            if call.returncode:
                errors.append(f"{dockerfile} ({stage or 'all'}): import {module} failed: "
                              + call.stderr.decode(errors="replace").strip().splitlines()[-1])
    return errors


def main():
    errors = [error for dockerfile, stage, modules in IMAGES for error in check(dockerfile, stage, modules)]
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
