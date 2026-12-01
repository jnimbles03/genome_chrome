# app/services/discovery_runner.py
# Bounded background website discovery for POST /api/batch/create

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# gunicorn runs with --timeout 120 (Dockerfile); discovery must be gone before
# that, including the grace period used to stop the child process.
_DEADLINE_CEILING_SECONDS = 110
_KILL_GRACE_SECONDS = 3


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


MAX_CONCURRENT_DISCOVERIES = _env_int("DISCOVERY_MAX_CONCURRENT", 2, 1, 4)
DISCOVERY_DEADLINE_SECONDS = _env_int(
    "DISCOVERY_DEADLINE_SECONDS", 90, 10, _DEADLINE_CEILING_SECONDS - _KILL_GRACE_SECONDS
)

_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DISCOVERIES)


class DiscoveryCapacityError(Exception):
    """Raised when every discovery slot on this instance is in use."""


def start_discovery(seed_url: str, max_forms: int, batch_name: str) -> str:
    """Reserve a discovery slot, store the batch, and crawl in the background.

    Raises DiscoveryCapacityError without touching the database or the
    network when no slot is free.
    """
    if not _slots.acquire(blocking=False):
        raise DiscoveryCapacityError()

    from app.services.storage import create_discovering_batch

    try:
        batch_id = create_discovering_batch(
            batch_name, config={"seed_url": seed_url, "max_forms": max_forms}
        )
        thread = threading.Thread(
            target=_run_discovery,
            args=(batch_id, seed_url, max_forms),
            name=f"discovery-{batch_id}",
            daemon=True,
        )
        thread.start()
    except BaseException:
        _slots.release()
        raise
    return batch_id


def _run_discovery(batch_id: str, seed_url: str, max_forms: int) -> None:
    from app.services.storage import end_discovery, finalize_discovery

    try:
        try:
            pdf_urls = discover_with_deadline(seed_url, max_forms, DISCOVERY_DEADLINE_SECONDS)
        except Exception as e:
            logger.error(f"Discovery failed for batch {batch_id} ({seed_url}): {e}")
            end_discovery(batch_id, "failed")
            return

        if not pdf_urls:
            logger.info(f"No PDFs found for batch {batch_id}")
            end_discovery(batch_id, "completed")
            return

        finalize_discovery(batch_id, pdf_urls)
        logger.info(f"Discovery complete for batch {batch_id}: {len(pdf_urls)} forms")
    except Exception as e:
        logger.error(f"Discovery bookkeeping failed for batch {batch_id}: {e}")
    finally:
        _slots.release()


def discover_with_deadline(seed_url: str, max_forms: int, deadline_seconds: float) -> List[str]:
    """Run hybrid discovery in a child process that is killed at the deadline.

    A separate process is the only way to stop blocking socket reads and the
    Playwright browser on time; thread-level timeouts cannot interrupt them.
    """
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(PROJECT_ROOT), env.get("PYTHONPATH", "")) if p
    )
    payload = json.dumps({
        "url": seed_url,
        "max_forms": max_forms,
        "deadline_seconds": deadline_seconds,
    })

    proc = subprocess.Popen(
        [sys.executable, "-m", "app.services.discovery_runner"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(payload.encode(), timeout=deadline_seconds)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise TimeoutError(f"discovery exceeded {deadline_seconds}s")
    except BaseException:
        _kill_group(proc)
        raise

    if proc.returncode != 0:
        raise RuntimeError(f"discovery process exited with status {proc.returncode}")
    result = json.loads(out.decode() or "{}")
    if "error" in result:
        raise RuntimeError(result["error"])
    return [u for u in result.get("pdf_urls", []) if isinstance(u, str)][:max_forms]


def _kill_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, _KILL_GRACE_SECONDS - 1), (signal.SIGKILL, 1)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _child_main() -> int:
    request = json.loads(sys.stdin.read())
    deadline_seconds = float(request["deadline_seconds"])
    started = time.monotonic()

    # Backstop in case the parent dies before it can kill this process.
    signal.alarm(int(deadline_seconds) + _KILL_GRACE_SECONDS)

    # The crawler prints progress; keep stdout for the JSON result only.
    result_out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)

    logging.basicConfig(level=logging.INFO)
    from app.services.hybrid_discover import discover_forms_smart

    try:
        pdf_urls = discover_forms_smart(
            url=request["url"],
            max_forms=int(request["max_forms"]),
            strategy="auto",
            max_seconds=deadline_seconds - (time.monotonic() - started),
        )
        result = {"pdf_urls": pdf_urls}
    except Exception as e:
        result = {"error": str(e)[:500]}

    result_out.write(json.dumps(result))
    result_out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_child_main())
