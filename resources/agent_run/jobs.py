"""Background jobs for shell commands and subagents.

A job runs independently of the agent turn: a shell command writes to an
unlinked temporary file (read incrementally with ``os.pread``), and a callable
job runs in a daemon thread. Jobs are tracked by a :class:`JobManager` that the
tools, the agent loop, the REPL notifier, and the ``/jobs`` command share.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

MAX_OUTPUT_CHARS = 20_000


def truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head_len = min(4000, limit // 3)
    tail_len = max(1000, limit - head_len - 80)
    head = text[:head_len]
    tail = text[-tail_len:]
    omitted = len(text) - head_len - tail_len
    return f"{head}\n… ({omitted} chars omitted) …\n{tail}"


def terminate_process(proc: subprocess.Popen[Any], grace: float = 1.0) -> None:
    """Stop a process started with start_new_session (its process group)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _decode_available(raw: bytes) -> tuple[str, int]:
    """Decode as much of *raw* as ends on a complete UTF-8 boundary."""
    if not raw:
        return "", 0
    for cut in range(0, min(4, len(raw)) + 1):
        piece = raw[: len(raw) - cut] if cut else raw
        try:
            return piece.decode("utf-8"), len(piece)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), len(raw)


@dataclass
class BackgroundJob:
    id: int
    kind: str  # "command" | "subagent"
    description: str
    started: float
    proc: subprocess.Popen[Any] | None = None
    log_fh: Any = None
    thread: threading.Thread | None = None
    finished: float | None = None
    returncode: int | None = None
    ok: bool = True
    output: str = ""
    done: bool = False
    notified: bool = False
    read_pos: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    def elapsed(self) -> float:
        end = self.finished if self.finished is not None else time.monotonic()
        return max(0.0, end - self.started)

    def status(self) -> str:
        if not self.done:
            return "running"
        if self.kind == "command":
            return f"done · exit {self.returncode}"
        return "done" if self.ok else "failed"


class JobManager:
    """Thread-safe registry of background shell commands and subagents."""

    def __init__(self) -> None:
        self._jobs: dict[int, BackgroundJob] = {}
        self._next_id = 1
        self._lock = threading.RLock()

    # -- registration ------------------------------------------------------ #

    def _add(self, job: BackgroundJob) -> BackgroundJob:
        with self._lock:
            job.id = self._next_id
            self._next_id += 1
            self._jobs[job.id] = job
        return job

    def start_command(
        self, command: str, cwd: str | os.PathLike[str]
    ) -> BackgroundJob:
        log = tempfile.TemporaryFile(mode="w+b", buffering=0)
        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError:
            log.close()
            raise
        job = BackgroundJob(
            id=0,
            kind="command",
            description=command,
            started=time.monotonic(),
            proc=proc,
            log_fh=log,
        )
        return self._add(job)

    def register_command(
        self,
        command: str,
        proc: subprocess.Popen[Any],
        log_fh: Any,
        started: float,
    ) -> BackgroundJob:
        """Adopt a foreground command that was moved to the background."""
        job = BackgroundJob(
            id=0,
            kind="command",
            description=command,
            started=started,
            proc=proc,
            log_fh=log_fh,
        )
        return self._add(job)

    def start_callable(
        self,
        kind: str,
        description: str,
        fn: Callable[[], str],
        meta: dict[str, Any] | None = None,
    ) -> BackgroundJob:
        job = BackgroundJob(
            id=0,
            kind=kind,
            description=description,
            started=time.monotonic(),
            meta=dict(meta or {}),
        )
        self._add(job)

        def runner() -> None:
            ok = True
            output = ""
            try:
                output = str(fn() or "")
            except Exception as exc:  # keep the job result informative
                ok = False
                output = f"{type(exc).__name__}: {exc}"
            with self._lock:
                job.output = output
                job.ok = ok
                job.done = True
                job.finished = time.monotonic()

        thread = threading.Thread(target=runner, daemon=True)
        job.thread = thread
        thread.start()
        return job

    # -- inspection -------------------------------------------------------- #

    def get(self, job_id: int) -> BackgroundJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def jobs(self) -> list[BackgroundJob]:
        with self._lock:
            return [self._jobs[key] for key in sorted(self._jobs)]

    def poll(self, job: BackgroundJob) -> None:
        if job.done:
            return
        if job.kind == "command" and job.proc is not None:
            rc = job.proc.poll()
            if rc is not None:
                with self._lock:
                    if not job.done:
                        job.returncode = rc
                        job.ok = rc == 0
                        job.done = True
                        job.finished = time.monotonic()

    def poll_all(self) -> None:
        for job in self.jobs():
            self.poll(job)

    def _size(self, job: BackgroundJob) -> int:
        if job.kind == "command" and job.log_fh is not None:
            try:
                return os.fstat(job.log_fh.fileno()).st_size
            except OSError:
                return 0
        return len(job.output)

    def read(
        self,
        job: BackgroundJob,
        full: bool = False,
        max_chars: int = MAX_OUTPUT_CHARS,
    ) -> str:
        """Read job output.

        ``full=False`` returns output produced since the previous incremental
        read (used by the job_output tool). ``full=True`` returns everything
        (used by notifications and ``/jobs output``) without moving the cursor.
        """
        with self._lock:
            if job.kind == "command" and job.log_fh is not None:
                try:
                    fd = job.log_fh.fileno()
                    total = os.fstat(fd).st_size
                    start = 0 if full else min(job.read_pos, total)
                    if total <= start:
                        return ""
                    want = total - start
                    if want > 4_000_000:
                        start = total - 4_000_000
                        want = 4_000_000
                    raw = os.pread(fd, want, start)
                except OSError:
                    return ""
                if full:
                    return truncate_output(raw.decode("utf-8", errors="replace"), max_chars)
                text, used = _decode_available(raw)
                job.read_pos = start + used
                return text
            text = job.output
            if full:
                return truncate_output(text, max_chars)
            chunk = text[job.read_pos :]
            job.read_pos = len(text)
            return chunk

    def wait(self, job: BackgroundJob, seconds: float) -> None:
        """Wait up to *seconds* for the job to finish (or the deadline to pass)."""
        if seconds <= 0:
            self.poll(job)
            return
        deadline = time.monotonic() + seconds
        while True:
            self.poll(job)
            if job.done or time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    def kill(self, job: BackgroundJob) -> str:
        if job.kind != "command" or job.proc is None:
            raise ValueError(f"job #{job.id} cannot be killed")
        if job.done or job.proc.poll() is not None:
            self.poll(job)
            return f"job #{job.id} already finished"
        terminate_process(job.proc)
        try:
            job.proc.wait(timeout=1.0)
        except Exception:
            pass
        self.poll(job)
        return f"job #{job.id} terminated"

    def take_completed(self) -> list[BackgroundJob]:
        """Return finished jobs that have not been reported yet."""
        self.poll_all()
        with self._lock:
            done = [
                job
                for job in self._jobs.values()
                if job.done and not job.notified
            ]
            done.sort(key=lambda item: item.id)
            for job in done:
                job.notified = True
            return done

    def running_count(self) -> int:
        self.poll_all()
        with self._lock:
            return sum(1 for job in self._jobs.values() if not job.done)

    def shutdown(self) -> None:
        for job in self.jobs():
            if job.kind == "command":
                if job.proc is not None and not job.done:
                    terminate_process(job.proc, grace=0.5)
                self.poll(job)
                fh = job.log_fh
                job.log_fh = None
                if fh is not None:
                    try:
                        fh.close()
                    except Exception:
                        pass
