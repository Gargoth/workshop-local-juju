"""Container-side script that replaces a directory's contents from a tar stream on stdin.

Must remain strictly Python-stdlib-only with no ``workshop_local_juju`` imports because its source
is piped into ``python3 -c`` inside running workload containers.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import tarfile


def extract_into(dest: str) -> None:
    """Clear dest contents in-place, extract a stdin tar stream, and preserve non-root ownership.

    Clearing contents in-place (instead of deleting and recreating dest) keeps Kubernetes volume
    mountpoints intact and preserves the existing owner/mode for non-root Pebble services.
    """
    uid = 0
    gid = 0
    if os.path.exists(dest):
        st = os.stat(dest)
        uid, gid = st.st_uid, st.st_gid
        for entry in os.scandir(dest):
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
    else:
        os.makedirs(dest, mode=0o755, exist_ok=True)

    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        archive.extractall(dest, filter="data")

    if uid or gid:
        for root, dirs, files in os.walk(dest):
            for name in (*dirs, *files):
                with contextlib.suppress(PermissionError):
                    os.lchown(os.path.join(root, name), uid, gid)


if __name__ == "__main__":
    extract_into(sys.argv[1])
