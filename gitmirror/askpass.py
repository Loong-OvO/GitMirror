#!/usr/bin/env python3
"""Git invokes this helper only for an individual authenticated command."""
import os
import sys

if __name__ == "__main__":
    prompt = sys.argv[1] if len(sys.argv) > 1 else ""
    if not prompt.startswith("Password for "):
        sys.exit(1)
    print(os.environ["GITMIRROR_PASSWORD"])
