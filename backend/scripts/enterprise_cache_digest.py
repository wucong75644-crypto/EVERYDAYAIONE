"""Read a reviewed, public-only wire prefix on stdin. No network or config changes."""
import json
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from services.enterprise_cache import approval_digest
    try:
        raw = sys.stdin.buffer.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError
        print(approval_digest(**json.loads(raw)))
    except (TypeError, ValueError, RecursionError):
        raise SystemExit('Invalid public prefix. Check format, size and dynamic content.') from None
