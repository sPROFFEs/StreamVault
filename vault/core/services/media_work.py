"""Coordinate live conversion and optional cache work on a shared volume."""
from contextlib import ExitStack, contextmanager
import fcntl
import logging
import os
from pathlib import Path

from config import settings

logger = logging.getLogger(__name__)


@contextmanager
def _lease(name, flags):
    directory = Path(settings.DATA_ROOT) / 'runtime' / 'media-work'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep fixed inodes so separately opened descriptors always contend.
    fd = os.open(directory / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, flags)
        yield
    finally:
        os.close(fd)


@contextmanager
def active_playback_conversion():
    with ExitStack() as leases:
        try:
            leases.enter_context(_lease('playback', fcntl.LOCK_SH))
        except OSError:
            logger.warning('Playback coordination lock unavailable')
        yield


@contextmanager
def idle_cache_work():
    """Admit one optional cache job and always let new playback start."""
    exclusive = fcntl.LOCK_EX | fcntl.LOCK_NB
    with ExitStack() as leases:
        try:
            leases.enter_context(_lease('cache', exclusive))
            # Release the test lock immediately. A new live conversion must
            # never have to wait for an already-admitted job to complete.
            with _lease('playback', exclusive):
                pass
        except OSError:
            yield False
        else:
            yield True
