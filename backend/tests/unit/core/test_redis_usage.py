"""Every Redis client is built by app/core/redis_client.py, so every client has explicit timeouts."""
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[3]
ALLOWED = {Path("app/core/redis_client.py")}
FROM_URL = re.compile(r"\bfrom_url\s*\(")


def test_only_the_redis_helper_calls_from_url() -> None:
    sources = [*BACKEND.joinpath("app").rglob("*.py"), *BACKEND.joinpath("scripts").rglob("*.py")]
    offenders = [
        f"{path.relative_to(BACKEND).as_posix()}:{lineno}"
        for path in sources
        if path.relative_to(BACKEND) not in ALLOWED
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if FROM_URL.search(line)
    ]

    assert len(sources) > 20  # the scan found the source tree
    assert offenders == []
