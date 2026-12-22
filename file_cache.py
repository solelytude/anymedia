"""Time-limited source cache and bounded Telegram download retries."""
import asyncio
import errno
import hashlib
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

logger = logging.getLogger("anymedia.cache")
CACHE_TTL_SECONDS = 10 * 60
CACHE_DIR = Path(os.getenv("ANYVID_CACHE_DIR", str(Path(tempfile.gettempdir()) / "anyvid_cache")))
ACTIVE_PATHS = set()


def _cache_path(file_unique_id, file_id, cache_dir=None):
    key = str(file_unique_id or file_id)
    return Path(cache_dir or CACHE_DIR) / (hashlib.sha256(key.encode()).hexdigest() + ".bin")


def cleanup_expired_cache(cache_dir=None, ttl_seconds=CACHE_TTL_SECONDS, now=None):
    directory = Path(cache_dir or CACHE_DIR)
    if not directory.exists():
        return 0
    current = time.time() if now is None else float(now)
    removed = 0
    for path in directory.iterdir():
        if path in ACTIVE_PATHS or not path.is_file():
            continue
        try:
            if current - path.stat().st_mtime >= ttl_seconds:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def mark_completed(path):
    """Start the retention window at completion, not at download."""
    path = Path(path)
    if path.exists():
        os.utime(path, None)


# A conservative application-managed budget, not the host filesystem capacity.
# Set ANYMEDIA_STORAGE_BUDGET_BYTES to the actual volume quota if different.
def storage_budget_bytes():
    try:
        return max(1, int(os.getenv("ANYMEDIA_STORAGE_BUDGET_BYTES", str(1024 ** 3))))
    except ValueError:
        return 1024 ** 3


def managed_storage_usage(directory=None):
    directory = Path(directory or CACHE_DIR)
    if not directory.exists():
        return 0
    total = 0
    for path in directory.iterdir():
        try:
            if path.is_file() and path.suffix in {".bin", ".part"}:
                total += path.stat().st_size
        except OSError:
            pass
    return total


def disk_wait_seconds(required, directory=None, now=None, protected=()):
    """Reclaim oldest inactive cache immediately under pressure; never evict active files.

    required is additional space (including output headroom). The budget is an
    application limit, not a claim about the host filesystem's actual quota.
    """
    directory = Path(directory or CACHE_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    protected = set(protected) | ACTIVE_PATHS
    required = max(0, int(required))
    budget = storage_budget_bytes()
    def available():
        return min(shutil.disk_usage(directory).free,
                   max(0, budget - managed_storage_usage(directory)))
    if available() >= required:
        return 0
    candidates = []
    for path in directory.glob("*.bin"):
        if path in protected:
            continue
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    for _, path in sorted(candidates):
        try:
            path.unlink()
            logger.info("Evicted retained cache under disk pressure: %s", path.name)
        except OSError:
            continue
        if available() >= required:
            return 0
    return None


async def get_cached_telegram_file(bot, file_id, file_unique_id=None,
                                   cache_dir=None, ttl_seconds=CACHE_TTL_SECONDS):
    directory = Path(cache_dir or CACHE_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    path = _cache_path(file_unique_id, file_id, directory)
    if path.exists():
        try:
            if time.time() - path.stat().st_mtime < ttl_seconds and path.stat().st_size > 0:
                return path, True
        except OSError:
            pass
        path.unlink(missing_ok=True)
    partial = path.with_suffix(".part")
    for attempt in range(4):
        partial.unlink(missing_ok=True)
        stage = "get_file"
        ACTIVE_PATHS.add(partial)
        try:
            telegram_file = await bot.get_file(file_id)
            stage = "download"
            await telegram_file.download_to_drive(custom_path=str(partial))
            if not partial.exists() or partial.stat().st_size == 0:
                raise OSError("Telegram download produced an empty file")
            os.replace(partial, path)
            return path, False
        except asyncio.CancelledError:
            partial.unlink(missing_ok=True)
            raise
        except Exception as exc:
            partial.unlink(missing_ok=True)
            transient = isinstance(exc, (NetworkError, TimedOut, RetryAfter, OSError))
            if isinstance(exc, (BadRequest, Forbidden)) or getattr(exc, "errno", None) == errno.ENOSPC:
                transient = False
            logger.warning("Download stage=%s attempt=%s type=%s errno=%s",
                           stage, attempt + 1, type(exc).__name__, getattr(exc, "errno", None))
            if not transient or attempt == 3:
                raise
            delay = 2 ** (attempt + 1)
            if isinstance(exc, RetryAfter):
                delay = max(delay, float(exc.retry_after))
            await asyncio.sleep(min(delay, 30))
        finally:
            ACTIVE_PATHS.discard(partial)

def clean_storage(cache_dir=None):
    """Remove retained source files, never touching active jobs or the database."""
    directory = Path(cache_dir or CACHE_DIR)
    count = freed = 0
    if not directory.exists():
        return count, freed
    for path in directory.iterdir():
        if path in ACTIVE_PATHS or path.suffix not in {".bin", ".part"} or not path.is_file():
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            count += 1
            freed += size
        except OSError:
            logger.warning("Could not remove cached file %s", path.name)
    return count, freed
