"""Team keys. The gateway only ever sees their hashes.

Make one with: python -m switchyard.keys TEAM
"""

import secrets
import sys
from hashlib import sha256


def hash_key(key: str) -> str:
    # A plain hash is enough: these keys are 256 random bits, not passwords.
    return sha256(key.encode()).hexdigest()


def parse_keys(text: str) -> dict[str, str]:
    """Read "team:hash,team:hash" into {hash: team}. A team may have several keys."""
    keys = {}
    for entry in filter(None, (part.strip() for part in text.split(","))):
        team, _, digest = entry.partition(":")
        if len(digest) != 64:
            raise ValueError("SWITCHYARD_KEYS must look like team:sha256,team:sha256")
        keys[digest.lower()] = team
    return keys


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m switchyard.keys TEAM")
    new = "sy_" + secrets.token_urlsafe(32)
    print(f"Give this to the team, it is not stored anywhere:\n  {new}\n")
    print(f"Add this to SWITCHYARD_KEYS:\n  {sys.argv[1]}:{hash_key(new)}")
