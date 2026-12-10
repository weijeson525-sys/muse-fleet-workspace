#!/usr/bin/env python3
"""Token admin. Run inside container / on host with FWS_ROOT set.
Usage: admin.py issue <seat> | revoke <seat> | list
Issue prints the plaintext token ONCE; only its SHA-256 hash is stored."""
import sys
import server

if __name__ == "__main__":
    server.ensure_layout()
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "issue" and len(sys.argv) == 3:
        print(server.issue_token(sys.argv[2]))
    elif cmd == "revoke" and len(sys.argv) == 3:
        print("revoked" if server.revoke_token(sys.argv[2]) else "not found")
    elif cmd == "list":
        for seat, rec in sorted(server.load_tokens().items()):
            print(seat, "enabled" if rec.get("enabled") else "revoked", rec.get("created", ""))
    else:
        sys.exit(__doc__)
