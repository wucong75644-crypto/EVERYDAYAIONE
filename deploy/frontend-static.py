"""Prepare the public Vite output, never the checkout or service configuration."""
import hashlib
import re
import stat
import sys
from html.parser import HTMLParser
from pathlib import Path


class Entrypoints(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "src" in attrs:
            path, suffix = attrs["src"], ".js"
        elif tag == "link" and attrs.get("rel") == "stylesheet":
            path, suffix = attrs.get("href"), ".css"
        else:
            return
        # Only these validated pathname characters can be sent over SSH.
        if not re.fullmatch(r"/assets/[a-zA-Z0-9_./-]+", path or "") or not path.endswith(suffix):
            raise ValueError("Unexpected frontend entry URL")
        self.paths.add(path)


def prepare(root):
    files, directories = {}, []

    def visit(path):
        info = path.lstat()
        if path.name.startswith(".") or path.name == "node_modules":
            raise ValueError("Unexpected private build entry")
        if stat.S_ISDIR(info.st_mode):
            directories.append(path)
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            files["/" + path.relative_to(root).as_posix()] = path
        else:
            raise ValueError("Unsafe frontend build entry")

    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("Expected a real dist directory")
    visit(root)
    parser = Entrypoints()
    parser.feed(files["/index.html"].read_text(encoding="utf-8"))
    parser.close()
    if not any(url.endswith(".js") for url in parser.paths):
        raise ValueError("Missing frontend entry script")
    probes = []
    for url in ["/", "/login", *sorted(parser.paths)]:
        path = files["/index.html" if url in ("/", "/login") else url]
        if not path.stat().st_size:
            raise ValueError("Empty frontend entry")
        probes.append(hashlib.sha256(path.read_bytes()).hexdigest() + ":" + url)
    # rsync -p preserves these exact modes, including the dist root. Do not
    # relax the process umask, which protects logs and private configuration.
    for path in files.values():
        path.chmod(0o644)
    for path in reversed(directories):
        path.chmod(0o755)
    return probes


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "prepare":
        sys.exit("Usage: frontend-static.py prepare frontend/dist")
    print(" ".join(prepare(Path(sys.argv[2]))))
