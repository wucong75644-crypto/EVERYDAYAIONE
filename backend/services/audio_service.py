"""Authenticated private audio. References never resolve through a network URL."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import io
import os
from pathlib import Path
import re
import stat
import uuid
import wave

from core.config import get_settings
from core.exceptions import AppException, ValidationError

PREFIX = "/audio/recordings/"
_TOKEN = re.compile(r"([0-9a-f]{32})-([0-9a-f]{64})")
# Keep the base64 provider request below the inline payload limit.
MAX_BYTES = 12 * 1024 * 1024
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


def _duration(data: bytes) -> float:
    if not 0 < len(data) <= MAX_BYTES:
        raise ValidationError("录音为空或超过 12 MB")
    try:
        with wave.open(io.BytesIO(data)) as media:
            samples = media.getnframes()
            rate = media.getframerate()
            if (media.getnchannels() == 1 and media.getsampwidth() == 2 and rate == 16000
                    and 0 < samples <= MAX_BYTES // 2 and media.getcomptype() == "NONE"
                    and 8 + int.from_bytes(data[4:8], "little") == len(data)
                    and len(media.readframes(samples)) == samples * 2):
                return samples / rate
    except (EOFError, wave.Error, ValueError, OSError):
        pass
    raise ValidationError("请使用完整的 16 kHz 单声道 PCM16 WAV 录音")


def _unavailable():
    return AppException("AUDIO_UNAVAILABLE", "录音不存在或已不可访问", 404)


def _configuration():
    return AppException("AUDIO_STORAGE_UNAVAILABLE", "录音存储未配置或不可用，请联系管理员", 503)


def _private_root():
    settings = get_settings()
    root = settings.audio_storage_root
    create = False
    if not root:
        # Settings defaults alone must never create a development store.
        home = Path(os.environ.get("HOME", ""))
        if not (os.environ.get("APP_ENV") == os.environ.get("ENVIRONMENT") == "development"
                and home.is_absolute() and home.name == "app-home" and home.is_dir()
                and Path(settings.file_workspace_root).resolve().parent == home.resolve().parent):
            raise _configuration()
        root = home / "recordings"
        create = True
    root = Path(root)
    if not root.is_absolute() or root == root.parent or ".." in root.parts:
        raise _configuration()
    for location in (settings.file_workspace_root, settings.skill_storage_root):
        if location:
            restricted = Path(location).resolve()
            if root.is_relative_to(restricted) or restricted.is_relative_to(root):
                raise _configuration()
    return root, create


@contextmanager
def _directory(user_id, org_id, *, upload=False):
    if not user_id:
        raise _unavailable()
    owner = sha256(f"{org_id or ''}\0{user_id}".encode()).hexdigest()
    fd = None
    try:
        root, create = _private_root()
        fd = os.open("/", _DIRECTORY)
        for index, path in enumerate(root.parts[1:], 1):
            if create and upload and index == len(root.parts) - 1:
                _mkdir(fd, path)
            parent, fd = fd, os.open(path, _DIRECTORY, dir_fd=fd)
            os.close(parent)
        root_info = os.fstat(fd)
        if root_info.st_mode & 0o022:
            raise _configuration()
        device = root_info.st_dev
        if upload:
            _mkdir(fd, owner)
        parent, fd = fd, os.open(owner, _DIRECTORY, dir_fd=fd)
        os.close(parent)
        info = os.fstat(fd)
        if info.st_dev != device or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise _configuration()
        yield fd
    except (OSError, RuntimeError):
        raise (_configuration() if upload else _unavailable()) from None
    finally:
        if fd is not None:
            os.close(fd)


def _mkdir(fd, name):
    try:
        os.mkdir(name, 0o700, dir_fd=fd)
    except FileExistsError:
        pass


def save_recording(user_id, org_id, data: bytes):
    duration = _duration(data)
    token = uuid.uuid4().hex + "-" + sha256(data).hexdigest()
    with _directory(user_id, org_id, upload=True) as directory:
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
        except OSError:
            os.unlink(token, dir_fd=directory)
            raise
    return dict(audio_url=PREFIX + token, duration=duration, size=len(data))


def read_recording(user_id, org_id, url, *, remove=False):
    match = _TOKEN.fullmatch(url.removeprefix(PREFIX)) if isinstance(url, str) and url.startswith(PREFIX) else None
    if not match:
        raise _unavailable()
    token = match.group()
    with _directory(user_id, org_id) as directory:
        fd = os.open(token, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_dev != os.fstat(directory).st_dev
                    or not 0 < info.st_size <= MAX_BYTES):
                raise _unavailable()
            data = source.read(MAX_BYTES + 1)
            if sha256(data).hexdigest() != match.group(2):
                raise _unavailable()
            duration = _duration(data)
            if remove:
                if os.stat(token, dir_fd=directory, follow_symlinks=False).st_ino != info.st_ino:
                    raise _unavailable()
                os.unlink(token, dir_fd=directory)
    return data, duration
