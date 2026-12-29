"""Bind an independent, lock-scoped compatibility decision to one Git release."""
import fnmatch
import hashlib
import os
import json
from pathlib import Path
import re
import subprocess
import secrets
import sys
import time

ROLES = ("api", "actor", "sync", "wecom", "scheduler", "callback", "retry")
CHECKS = ["accepted", "unknown", "legacy", "channel", "post-migration",
          "continuous", "no-bypass"]
DIGESTS = {"db", "applied", "order", "inflight", "inventory", "review"}


def require(ok):
    if not ok:
        raise ValueError("unverified release")


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs))
    return data


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL).decode().strip()


def file_digest(path):
    require(not path.is_symlink() and path.is_file())
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def artifact(scope):
    """Manifest of the trees sent by sync_backend and sync_frontend, after build."""
    roots = {}
    if scope != "frontend":
        roots["backend"] = ("venv", "__pycache__", "*.pyc", ".env*", "*.log",
                            "*.db", "*.sqlite", "*.sqlite3", ".pytest_cache", ".coverage")
        roots["deploy"] = (".env*", "config.env")
    if scope != "backend":
        roots["frontend/dist"] = ("node_modules", ".env", ".env.local")

    def walk(folder, patterns):
        require(folder.resolve() == Path.cwd() / folder)
        for path in sorted(folder.iterdir()):
            if any(fnmatch.fnmatchcase(path.name, rule) for rule in patterns):
                continue
            if path.parts[0] == "backend":
                if (str(path) == "backend/external/mediacrawler"
                        or path.parent == Path("backend/scripts") and
                        (path.name.startswith("xl_update_lab.") or path.name == "xl_update_store.py")):
                    continue
                if path.name in ("coverage", "tmp", "outputs") and path.is_dir() and not path.is_symlink():
                    continue
            require(not path.is_symlink())
            if path.is_dir():
                yield from walk(path, patterns)
            else:
                yield str(path), path.stat().st_mode & 0o777, file_digest(path)

    result = []
    for name, patterns in roots.items():
        folder = Path(name)
        require(folder.is_dir())
        entries = list(walk(folder, patterns))
        require(entries)
        result.extend(entries)
    return digest(canonical(result).encode())


def skill_payload(kind):
    if kind == "chat":
        target = Path(os.environ["EVERYDAYAI_RELEASE_C1_CHAT"])
        require(target.is_file() and not target.is_symlink())
        source = Path("examples/skills/catalog/platform/chat-image-orchestration/v3/SKILL.md")
        require(source.resolve() == Path.cwd() / source)
        return (json.dumps({"target": json.loads(target.read_bytes()),
                            "source": source.read_text(encoding="utf-8")}) + "\n").encode()
    require(kind == "reference")
    source = Path("examples/skills/catalog/platform/reference-image-prompts/v5/SKILL.md")
    require(source.resolve() == Path.cwd() / source)
    return source.read_bytes()


def switch_material(commit, source, direction):
    pins = {
        "v5": "2154af793bce45d8ed4aa7390a0f96a832ea0004d70493ee64d6839b15a4b7bf",
        "v7": "6e8d6b878679551cc4b2d36c025f2ade38de2f1213569929c42b4a3a2361f5eb",
    }
    require(direction in pins and re.fullmatch("codex/task/[A-Za-z0-9_.-]+", source))
    require(re.fullmatch("[0-9a-f]{40}", commit) and commit == git("rev-parse", "HEAD"))
    ref = "refs/heads/" + source
    require(ref == git("symbolic-ref", "HEAD"))
    require(not git("--no-optional-locks", "status", "--porcelain",
                    "--untracked-files=all", "--ignore-submodules=none"))
    require(all(row[0] != "S" and not row[0].islower()
                for row in git("ls-files", "-v", "-z").split("\0") if row))
    git_dir = Path(git("rev-parse", "--absolute-git-dir"))
    for state in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply",
                  "rebase-merge", "sequencer", "index.lock"):
        require(not (git_dir / state).exists())
    require(git("ls-remote", "--exit-code", "--refs", "origin", ref) == commit + "\t" + ref)

    def blob(path):
        require(Path(path).resolve() == Path.cwd() / path)
        data = subprocess.check_output(["git", "cat-file", "blob", commit + ":" + path])
        require(data == Path(path).read_bytes())
        return data

    raw = blob(f"examples/skills/catalog/platform/reference-image-prompts/{direction}/SKILL.md")
    require(digest(raw) == pins[direction])
    return dict(commit=commit, source=source, direction=direction, raw=raw.decode("utf-8"),
                publisher=digest(blob("deploy/publish-reference-prompts-skill.py")))


def switch_request(commit, source, direction):
    evidence = sys.stdin.buffer.read(1025)
    require(len(evidence) <= 1024)
    owner, marker = evidence.decode("ascii").split("\n", 1)
    require(re.fullmatch("[0-9]{14}-[0-9]+-[0-9]+-[0-9]+", owner))
    material = switch_material(commit, source, direction)
    prefix = f"commit={commit}\nmode=preview\nsource={source}\nrecorded_at="
    require(re.fullmatch(re.escape(prefix) + r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", marker))
    return dict(material, owner=owner)


def skill_manifest():
    return {"chat": digest(skill_payload("chat")) if os.environ["EVERYDAYAI_RELEASE_C1_CHAT"] else None,
            "reference": digest(skill_payload("reference"))
            if os.environ["EVERYDAYAI_RELEASE_C1_REFERENCE"] == "true" else None}


def request(phase, current, target, mode, source, host, app, *args):
    require(phase in ("before","final"))
    require(mode in ("main", "preview", "rollback") and source and host and app)
    require(all(re.fullmatch("[0-9a-f]{40}", x) for x in (current, target)))
    require(target == git("rev-parse", "HEAD"))
    require(not git("-c", "core.fileMode=false", "diff", "--no-ext-diff",
                    "--no-textconv", "--name-only", target, "--"))
    caller = Path(__file__).resolve().parent
    executor = Path("deploy/deploy.sh")
    require("# TASK_RELEASE_COMPATIBILITY=1" in executor.read_text().splitlines())
    require("# TASK_RELEASE_MAINTENANCE=1" in executor.read_text().splitlines())
    for file in (executor, Path("deploy/release-coordination.sh"),
                 Path("deploy/verify-production-database.py")):
        trusted = caller / file.name
        require(file.is_file() and not file.is_symlink() and not trusted.is_symlink()
                and file.read_bytes() == trusted.read_bytes())
    migration_files = []
    for index, arg in enumerate(args):
        if arg == "--migration-file":
            name = args[index+1]
            require(re.fullmatch(r"backend/migrations/[0-9]{3}_[a-zA-Z0-9_]+\.sql", name))
            path = Path(name)
            require(path.resolve() == Path.cwd() / path and path.is_file())
            require(git("rev-parse", target + ":" + name) == git("hash-object", name))
            migration_files.append([name, digest(path.read_bytes())])
    scope = ("frontend" if "--frontend-only" in args else
             "backend" if "--backend-only" in args else "full")
    require(scope != "frontend" or not migration_files)
    lock = sys.stdin.buffer.read(256)
    require(re.fullmatch(b"[A-Za-z0-9-]{1,255}", lock))
    skills = skill_manifest()
    require(canonical(skills) == os.environ["EVERYDAYAI_RELEASE_C1_SKILLS"])
    return dict(build=artifact(scope) if phase == "final" else None,
                full_test=os.environ["EVERYDAYAI_RELEASE_C1_FULL"],
                reference_skill=os.environ["EVERYDAYAI_RELEASE_C1_REFERENCE"],
                skills=skills,
                current=current, target=target, mode=mode, source=source,
                environment=digest(canonical([host, app]).encode()), scope=scope,
                artifact=git("rev-parse", target + "^{tree}"),
                executor=digest(executor.read_bytes()), lock=digest(lock),
                migrations=migration_files, options=list(args))


def verify(expected, record, now):
    require(type(record) is dict)
    if expected["build"] is not None:
        require(record.get("approved_build") == expected["build"])
        record = {k:v for k,v in record.items() if k != "approved_build"}
    require(set(record) == DIGESTS | {
        "schema", "request", "issued", "expires", "consumers", "checks"})
    require(type(record["schema"]) is int and record["schema"] == 1)
    require(canonical(record["request"]) == canonical(expected))
    start, end = record["issued"], record["expires"]
    require(type(start) is int and type(end) is int and start <= now < end <= start + 300)
    require(all(re.fullmatch("[a-f0-9]{64}", record[k]) for k in DIGESTS))
    require(record["checks"] == CHECKS)
    require(record["consumers"] == {
        r: [expected["current"], expected["target"]] for r in ROLES})
    # A new observation may have a new freshness window, not different facts.
    facts = {k:v for k,v in record.items() if k not in ("issued", "expires")}
    facts["request"] = dict(expected, build=None)
    return digest(canonical(facts).encode())


def maintenance_checks(phase, scope):
    require(phase in ("drain", "start", "verify", "resume"))
    require(scope in ("frontend", "backend", "full"))
    checks = ["owner", "same-environment", "bound-build", "durable-session"]
    if scope == "frontend":
        require(phase != "start")
        checks += ["frontend-only", "backend-untouched"]
    else:
        checks += ["old-reconnect-denied", "callbacks-recoverable", "ledger-matched"]
    if phase != "resume":
        checks += ["maintenance-closed"]
    if phase == "drain" and scope != "frontend":
        checks += ["all-four-stopped", "children-empty", "sessions-empty", "scheduler-drained"]
        checks += ["halt-" + role for role in ROLES]
    if phase == "start":
        checks += ["only-target-admitted", "migrations-verified", "consumption-paused"]
    if phase in ("verify", "resume"):
        checks += ["same-version-healthy", "skills-matched", "no-duplicate-effects"]
    if phase == "resume":
        checks += ["candidate-matched" if scope == "full" else "partial-no-candidate",
                   "admission-restored"]
    return checks


def challenge(phase, request, decision):
    maintenance_checks(phase, request["scope"])
    for value in (request["build"], request["environment"], request["lock"], decision):
        require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
    return dict(phase=phase, request=request, decision=decision, nonce=secrets.token_hex(24))


def verify_maintenance(expected, proof, now):
    # Only the trusted remote manager may supply these observations. It must
    # enforce ordering and continuous fencing independently of this process.
    require(type(proof) is dict and set(proof) == {
        "schema", "challenge", "issued", "expires", "checks"})
    require(type(proof["schema"]) is int and proof["schema"] == 1)
    require(canonical(proof["challenge"]) == canonical(expected))
    start, end = proof["issued"], proof["expires"]
    require(type(start) is int and type(end) is int and start <= now < end <= start + 60)
    require(proof["checks"] == maintenance_checks(expected["phase"], expected["request"]["scope"]))


if __name__ == "__main__":
    try:
        if sys.argv[1] == "switch-check":
            switch_material(*sys.argv[2:])
        elif sys.argv[1] == "switch-request":
            print(canonical(switch_request(*sys.argv[2:])))
        elif sys.argv[1] == "switch-ack":
            _, _, commit, direction = sys.argv
            require(sys.stdin.buffer.read(256) ==
                    f"SKILL_SWITCH_CONFIRMED {commit} {direction}\n".encode("ascii"))
        elif sys.argv[1] == "skills":
            print(canonical(skill_manifest()))
        elif sys.argv[1] == "send":
            kind = sys.argv[2]
            data = skill_payload(kind)
            require(digest(data) == json.loads(os.environ["EVERYDAYAI_RELEASE_C1_SKILLS"])[kind])
            sys.stdout.buffer.write(data)
        elif sys.argv[1] == "challenge":
            print(canonical(challenge(sys.argv[2], json.loads(sys.argv[3]), sys.argv[4])))
        elif sys.argv[1] == "maintenance":
            response = sys.stdin.buffer.read(65537)
            require(len(response) <= 65536)
            verify_maintenance(json.loads(sys.argv[2]), json.loads(response, object_pairs_hook=unique),
                               int(time.time()))
        elif sys.argv[1] == "request":
            print(canonical(request(*sys.argv[2:])))
        else:
            require(sys.argv[1] == "verify" and len(sys.argv) == 3)
            response = sys.stdin.buffer.read(65537)
            require(len(response) <= 65536)
            print(verify(json.loads(sys.argv[2]), json.loads(response, object_pairs_hook=unique),
                         int(time.time())))
    except (ValueError, OSError, IndexError, KeyError, TypeError, subprocess.SubprocessError):
        sys.exit("C1 兼容依据无效，拒绝切换")
