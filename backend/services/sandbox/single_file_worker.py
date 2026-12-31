"""One-shot, text-only entry point inside the dedicated read-only namespace."""
import hashlib
import os
from pathlib import Path
import sys


def inspect_mount():
    root = Path("/workspace")
    if not os.statvfs(root).f_flag & os.ST_RDONLY:
        raise PermissionError
    files = [p for p in root.rglob("*") if not p.is_dir()]
    if len(files) != 1 or not files[0].is_file() or files[0].is_symlink():
        raise PermissionError
    with files[0].open("rb") as reader:
        digest = hashlib.file_digest(reader, "sha256").hexdigest()
    return dict(network=os.readlink("/proc/self/ns/net"),
                path=str(files[0].relative_to(root)), sha256=digest)


if __name__ == "__main__":
    # nsjail can put its child into another process group. Bind the namespace
    # leader to the supervisor's lifetime even when the latter is killed.
    import ctypes
    import signal
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise PermissionError
    proof = inspect_mount()
    from services.sandbox.kernel_worker import kernel_main
    kernel_main("/workspace", "", "", int(sys.argv[1]), mount_proof=proof)
