"""When a CI step failed: put what is needed to see why into annotations.

    python tests/e2e/diagnose.py [file with the output of the failed command]

One annotation with the state of the containers and the end of that output, then one per
service with the end of its log (without the requests that only fill it: static files, health
checks and the login attempts of the rate limit check).
"""
from __future__ import annotations

import sys
from pathlib import Path

from common import annotate, run


NOISE = ('"GET /static/', '"GET /health ', '"POST /api/v1/security/login ', '"POST /api/v1/security/refresh ')


def tail(text: str, lines: int = 40, width: int = 260) -> str:
    kept = [line for line in text.strip().splitlines() if not any(word in line for word in NOISE)]
    return "\n".join(line[:width] for line in kept[-lines:])


def main() -> None:
    state = run(["docker", "compose", "ps", "-a", "--format", "{{.Service}}: {{.State}} {{.Status}}"], timeout=120)
    message = f"containers:\n{state.stdout.strip() or state.stderr.strip()}"
    for name in sys.argv[1:]:
        path = Path(name)
        if path.exists():
            message += f"\n\nend of {path.name}:\n{tail(path.read_text(encoding='utf-8', errors='replace'), 45)}"
    annotate("error", "what failed", message)

    services = run(["docker", "compose", "ps", "-a", "--services"], timeout=120).stdout.split()
    for service in services[:10]:  # GitHub keeps ten annotations of a kind per step
        logs = run(["docker", "compose", "logs", "--no-color", "--no-log-prefix", "--tail", "400", service], timeout=120)
        annotate("warning", f"log of {service}", tail(f"{logs.stdout}\n{logs.stderr}", 35) or "(empty)")


if __name__ == "__main__":
    main()
