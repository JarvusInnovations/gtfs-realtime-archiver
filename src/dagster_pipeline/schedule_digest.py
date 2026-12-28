"""Fingerprint a GTFS schedule zip in a child process.

Digesting holds the feed's tables in memory, so one very large feed can use
more than the run worker has. The kernel then kills the process using the most
memory. In its own process that is only this feed's digest: the caller gets a
ScheduleDigestError and goes on to the next feed. The process also gives all
its memory back when it exits.

This module imports little on purpose: each child process imports it afresh.
"""

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path


class ScheduleDigestError(Exception):
    """The digest process died before it returned a fingerprint."""


def digest_zip(path: Path) -> str:
    """Return the gtfs-digester fingerprint of the schedule zip at path."""
    # Not imported at module level: the caller never needs it
    from gtfs_digester import GTFSArchive

    return GTFSArchive.from_zip(path).fingerprint.root_hash


def digest_zip_in_subprocess(path: Path) -> str:
    """Run digest_zip in a new process and return its result.

    An exception raised by the digest is raised here unchanged. If the process
    dies without one, for example killed for memory, raises ScheduleDigestError.
    """
    # spawn: a fork would copy the caller's threads' locks and its memory
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
        try:
            return pool.submit(digest_zip, path).result()
        except BrokenProcessPool as e:
            raise ScheduleDigestError(
                "the digest process was killed, most likely because it ran out of memory"
            ) from e
