"""Short-lived private workspace copies. Only content identity is shared, never grants."""
from hashlib import sha256
from time import time
from uuid import UUID

from oss2.exceptions import ServerError

from services.desktop_workspace_media import EXTENSIONS


def _matches(bucket, key, digest, size):
    meta = bucket.head_object(key)
    return (meta.content_length == size and
            meta.headers.get('x-oss-meta-content-sha256') == digest)


class PrivateSnapshots:
    """Called inside media_slot and the employee's workspace read lock.

    The same tenant, employee and bytes map to one private copy per six-hour
    window. OSS lifecycle on desktop-input/ must retain objects for at least a
    day. Local hints have bounded size and never include source paths or URLs.
    """
    def __init__(self, bucket):
        self.bucket = bucket
        self._recent = {}

    def stage(self, actor, path, size, mime, digest):
        owner = UUID(str(actor.org_id)).bytes + UUID(str(actor.user_id)).bytes
        identity = sha256(owner + bytes.fromhex(digest)).hexdigest()
        epoch = int(time()) // (6 * 3600)
        key = f'desktop-input/workspace/{epoch}/{identity}{EXTENSIONS[mime]}'
        if key in self._recent:
            return key
        # Only an exact metadata match can be reused after a restart. A
        # concurrent writer must never overwrite another worker's snapshot.
        exists = getattr(self.bucket, 'object_exists', None)
        if exists is not None and exists(key) is True:
            if not _matches(self.bucket, key, digest, size):
                raise ValueError('Private snapshot metadata changed')
        else:
            try:
                self.bucket.put_object_from_file(key, str(path), headers={
                    'Content-Type': mime, 'x-oss-object-acl': 'private', 'Cache-Control': 'private, no-store',
                    'x-oss-forbid-overwrite': 'true', 'x-oss-meta-content-sha256': digest,
                })
            except ServerError as exc:
                if exc.status != 409 or not _matches(self.bucket, key, digest, size):
                    raise
        if len(self._recent) >= 1024:
            self._recent.pop(next(iter(self._recent)))
        self._recent[key] = None
        return key
