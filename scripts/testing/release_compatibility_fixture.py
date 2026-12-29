"""Only fake SSH calls this fixture, never the release implementation."""
import json
import time
import sys


def record(req):
    now = int(time.time())
    return dict(**({"approved_build":req["build"]} if req["build"] else {}),
                request=req, schema=1, issued=now, expires=now+120,
                db="1"*64, applied="2"*64, order="3"*64, inflight="4"*64,
                inventory="5"*64, review="6"*64,
                checks=["accepted","unknown","legacy","channel","post-migration",
                        "continuous","no-bypass"],
                consumers={r:[req["current"],req["target"]] for r in
                           ("api","actor","sync","wecom","scheduler","callback","retry")})


if __name__ == "__main__":
    print(json.dumps(record(json.load(sys.stdin))))
