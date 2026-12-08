# version.py - the project version comes from git, not from a number typed in a file.
#
#   tagged commit            -> "8.41"
#   3 commits after the tag  -> "8.41-3-g1a2b3c4"
#   uncommitted local edits  -> "...-dirty"
#   no git / no .git folder  -> "?"
#
# Release = create a tag like v8.42 on GitHub (Releases -> Draft a new release).
# The leading "v" is stripped here because the web page already prints "v".
import os
import subprocess


def get_version():
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        out = subprocess.check_output(
            # safe.directory: wk.service runs as root, the repo belongs to pi;
            # without this git refuses with "dubious ownership".
            ["git", "-c", f"safe.directory={here}", "describe",
             "--tags", "--always", "--dirty"],
            cwd=here, stderr=subprocess.DEVNULL, text=True, timeout=5,
        ).strip()
    except Exception:
        return "?"
    if not out:
        return "?"
    return out[1:] if out[0] in "vV" and len(out) > 1 and out[1].isdigit() else out


__version__ = get_version()

if __name__ == "__main__":
    print(__version__)
