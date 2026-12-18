"""admingui_logging: admingui log records and status from Python's logging module.

Copy this file next to a Python task. It uses only the standard library (Python 3.9 or
later).

    import logging
    import admingui_logging as ag

    log = ag.setup()                     # the root logger writes to $ADMINGUI_LOG_FILE
    log.info("Fetched %d invoices", n, extra={"invoice.count": n})   # extra: attributes

    with ag.stage("fetch", "Fetch data"):   # RUNNING; SUCCESS, or FAILED on an exception
        ag.stage_progress("fetch", 0.4)
        result = ag.run_command(["df", "-h"])   # each output line is a log record
    ag.stage_skip("upload", "dry run")
    ag.set_message("Done")
    ag.set_progress(1)
    ag.die("cannot continue", 3)          # a FATAL record, fail the stage, exit 3

Every logger, including those of libraries the task uses, writes to the log file once
setup() has run. Records are tagged with the stage started last. Levels map to admingui's
severities: DEBUG, INFO, WARNING (WARN), ERROR and CRITICAL (FATAL); ag.TRACE is below
DEBUG. Keys passed in extra= become the record's attributes; an exception logged with
log.exception() or exc_info= becomes exception.type, exception.message and
exception.stacktrace.

The status (stage states, message, progress) is written to $ADMINGUI_STATUS_FILE,
atomically, on every change; the stages declared in task.yaml ($ADMINGUI_STAGES) start as
PENDING. Stop (SIGTERM) raises ag.Stopped in the main thread, so "with stage" blocks end
FAILED and finally clauses run; the task exits with status 143.

Outside admingui (no $ADMINGUI_LOG_FILE), log lines are printed to stderr and the status
functions do nothing, so a script can be tried by hand. The task contract
("admingui contract") describes the formats.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Iterator, Sequence
from typing import IO, Any, Optional, Union

__all__ = [
    "TRACE", "Stopped", "CommandResult", "setup", "stage", "stage_start", "stage_end",
    "stage_skip", "stage_message", "stage_progress", "set_message", "set_progress",
    "run_command", "die",
]

TRACE = 5
logging.addLevelName(TRACE, "TRACE")

_STAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STAGE_STATES = ("SUCCESS", "FAILED", "SKIPPED")

# Attributes every LogRecord has; anything else on a record came from extra=.
_RECORD_FIELDS = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message", "asctime", "stage", "taskName",
}


def _now() -> str:
    return _timestamp(time.time())


def _timestamp(t: float) -> str:
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _severity(levelno: int) -> str:
    for limit, name in ((TRACE, "TRACE"), (logging.DEBUG, "DEBUG"), (logging.INFO, "INFO"),
                        (logging.WARNING, "WARN"), (logging.ERROR, "ERROR")):
        if levelno <= limit:
            return name
    return "FATAL"


def _attributes(record: logging.LogRecord) -> dict[str, Any]:
    attrs = {k: v for k, v in vars(record).items() if k not in _RECORD_FIELDS}
    if record.exc_info and record.exc_info[0] is not None:
        etype, evalue, tb = record.exc_info
        attrs["exception.type"] = etype.__name__
        attrs["exception.message"] = str(evalue)
        attrs["exception.stacktrace"] = "".join(traceback.format_exception(etype, evalue, tb))
    if record.name != "root":
        attrs.setdefault("logger", record.name)
    return attrs


class JSONFormatter(logging.Formatter):
    """Formats a record as one line of admingui's log format (the log-record schema)."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "time": _timestamp(record.created),
            "severity_text": _severity(record.levelno),
            "body": record.getMessage(),
        }
        sid = getattr(record, "stage", None)
        if sid:
            out["stage"] = sid
        attrs = _attributes(record)
        if attrs:
            out["attributes"] = attrs
        return json.dumps(out, ensure_ascii=False, default=str)


class PlainFormatter(logging.Formatter):
    """Formats a record for a terminal, as the bash library does outside admingui."""

    def format(self, record: logging.LogRecord) -> str:
        line = f"{_timestamp(record.created)[11:23]} {_severity(record.levelno):<5}"
        sid = getattr(record, "stage", None)
        if sid:
            line += f" [{sid}]"
        line += " " + record.getMessage()
        attrs = _attributes(record)
        stack = attrs.pop("exception.stacktrace", None)
        attrs.pop("logger", None)
        if attrs:
            line += " " + " ".join(f"{k}={v}" for k, v in attrs.items())
        if stack:
            line += "\n" + stack.rstrip()
        return line


class _StageFilter(logging.Filter):
    """Tags records with the current stage, unless extra= gave one."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "stage"):
            record.stage = _status.current
        return True


class Stopped(SystemExit):
    """Raised in the main thread when admingui stops the run (SIGTERM)."""

    def __init__(self) -> None:
        super().__init__(143)


# A Stop that arrives while the main thread updates the status or writes a log line is
# held back until it is done, so that neither is left half-written and a stage never
# stays RUNNING because Stopped was raised just after it started.
_held = threading.local()
_stop_pending = False


def _on_term(signum: int, frame: Any) -> None:
    global _stop_pending
    if getattr(_held, "depth", 0):
        _stop_pending = True
        return
    raise Stopped()


@contextlib.contextmanager
def _hold_stop() -> Iterator[None]:
    global _stop_pending
    _held.depth = getattr(_held, "depth", 0) + 1
    try:
        yield
    finally:
        _held.depth -= 1
    if _held.depth == 0 and _stop_pending and threading.current_thread() is threading.main_thread():
        _stop_pending = False
        raise Stopped()


def setup(level: int = logging.DEBUG, name: Optional[str] = None,
          handle_stop: bool = True) -> logging.Logger:
    """Sends all logging to admingui and returns a logger.

    The logger is named after the task ($ADMINGUI_TASK) unless a name is given. With
    handle_stop, SIGTERM raises Stopped. Uncaught exceptions and warnings are logged.
    """
    path = os.environ.get("ADMINGUI_LOG_FILE")
    handler: logging.Handler
    if path:
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
        handler.setFormatter(JSONFormatter())
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(PlainFormatter())
    handler.addFilter(_StageFilter())
    emit = handler.emit

    def held_emit(record: logging.LogRecord) -> None:
        with _hold_stop():
            emit(record)

    handler.emit = held_emit  # type: ignore[method-assign]
    logging.basicConfig(level=level, handlers=[handler], force=True)
    logging.captureWarnings(True)
    log = logging.getLogger(name or os.environ.get("ADMINGUI_TASK") or "task")

    def excepthook(etype: type[BaseException], evalue: BaseException, tb: Any) -> None:
        if issubclass(etype, KeyboardInterrupt):
            sys.__excepthook__(etype, evalue, tb)
            return
        log.critical("Uncaught %s: %s", etype.__name__, evalue, exc_info=(etype, evalue, tb))
        if _status.current:
            stage_end(_status.current, "FAILED", f"{etype.__name__}: {evalue}")

    sys.excepthook = excepthook
    if handle_stop and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_term)
    return log


class _Status:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.current: Optional[str] = None  # stage for log records
        self.message: Optional[str] = None
        self.progress: Optional[float] = None
        self.stages: dict[str, dict[str, Any]] = {}
        for sid in os.environ.get("ADMINGUI_STAGES", "").split():
            self.stages[sid] = {"id": sid, "state": "PENDING"}

    def get(self, sid: str) -> dict[str, Any]:
        if not _STAGE_ID.match(sid):
            raise ValueError(f'invalid stage ID {sid!r} (letters, digits, ".", "_" and "-")')
        return self.stages.setdefault(sid, {"id": sid, "state": "PENDING"})

    def write(self) -> None:
        path = os.environ.get("ADMINGUI_STATUS_FILE")
        if not path:
            return
        doc: dict[str, Any] = {"schema_version": 1, "updated_at": _now()}
        if self.message is not None:
            doc["message"] = self.message
        if self.progress is not None:
            doc["progress"] = self.progress
        doc["stages"] = [{k: v for k, v in s.items() if v is not None}
                         for s in self.stages.values()]
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        os.replace(tmp, path)


_status = _Status()


def _fraction(p: Union[float, int, str]) -> float:
    if isinstance(p, str) and p.endswith("%"):
        p = float(p[:-1]) / 100
    p = float(p)
    if not 0 <= p <= 1:
        raise ValueError(f"progress must be between 0 and 1, or a percentage: {p}")
    return p


def stage_start(sid: str, name: Optional[str] = None) -> None:
    """The stage is RUNNING, and later log records are tagged with it."""
    with _status.lock, _hold_stop():
        s = _status.get(sid)
        if name is not None:
            s["name"] = name
        s.update(state="RUNNING", started_at=_now(), ended_at=None, progress=None)
        _status.current = sid
        _status.write()


def stage_end(sid: str, state: str = "SUCCESS", message: Optional[str] = None) -> None:
    """Ends the stage: SUCCESS (the default), FAILED or SKIPPED."""
    if state not in _STAGE_STATES:
        raise ValueError(f"stage state must be SUCCESS, FAILED or SKIPPED, not {state!r}")
    with _status.lock, _hold_stop():
        s = _status.get(sid)
        s.update(state=state, ended_at=_now())
        if message is not None:
            s["message"] = message
        if state == "SUCCESS":
            s["progress"] = None
        if _status.current == sid:
            _status.current = None
        _status.write()


def stage_skip(sid: str, message: Optional[str] = None) -> None:
    stage_end(sid, "SKIPPED", message)


def stage_message(sid: str, message: str) -> None:
    with _status.lock, _hold_stop():
        _status.get(sid)["message"] = message
        _status.write()


def stage_progress(sid: str, progress: Union[float, int, str]) -> None:
    """Sets a stage's progress: 0 to 1, or a percentage such as "40%"."""
    with _status.lock, _hold_stop():
        _status.get(sid)["progress"] = _fraction(progress)
        _status.write()


def set_message(message: str) -> None:
    """Sets the run's overall message."""
    with _status.lock, _hold_stop():
        _status.message = message
        _status.write()


def set_progress(progress: Union[float, int, str]) -> None:
    """Sets the run's overall progress: 0 to 1, or a percentage such as "40%"."""
    with _status.lock, _hold_stop():
        _status.progress = _fraction(progress)
        _status.write()


@contextlib.contextmanager
def stage(sid: str, name: Optional[str] = None) -> Iterator[None]:
    """Runs a block as a stage: SUCCESS, or FAILED if it raises (Stopped: "stopped").

    A stage the block ended itself (stage_end, stage_skip, die) is left as it is.
    """
    try:
        stage_start(sid, name)  # a Stop during it is raised here, inside the try
        yield
    except BaseException as e:
        if _status.stages.get(sid, {}).get("state") == "RUNNING":
            if isinstance(e, Stopped):
                logging.getLogger(__name__).warning("Stopped")
                stage_end(sid, "FAILED", "stopped")
            elif not isinstance(e, SystemExit):
                stage_end(sid, "FAILED", f"{type(e).__name__}: {e}")
            else:
                stage_end(sid, "FAILED", f"exit status {e.code}")
        raise
    if _status.stages[sid]["state"] == "RUNNING":
        stage_end(sid)


@dataclasses.dataclass
class CommandResult:
    returncode: int
    """The exit status; 128+n if the command was killed by signal n."""
    stdout_lines: int
    stderr_lines: int
    seconds: float


def run_command(argv: Sequence[str], logger: Optional[logging.Logger] = None,
                stdout_level: int = logging.INFO, stderr_level: int = logging.WARNING,
                output: Optional[Union[str, "os.PathLike[str]", IO[str]]] = None,
                **popen: Any) -> CommandResult:
    """Runs a command and logs every line it prints, with the attribute stream (stdout or
    stderr), at stdout_level or stderr_level. With output (a path or a text file), the
    lines are also written there. Further keyword arguments go to subprocess.Popen, for
    example cwd= or env=. The command is not run by a shell: pass ["sh", "-c", "..."]
    for that.
    """
    log = logger or logging.getLogger(os.environ.get("ADMINGUI_TASK") or "task")
    current = _status.current  # reader threads log with the stage the command ran in
    counts = {"stdout": 0, "stderr": 0}
    write_lock = threading.Lock()
    with contextlib.ExitStack() as stack:
        out: Optional[IO[str]] = None
        if isinstance(output, (str, os.PathLike)):
            out = stack.enter_context(open(output, "a", encoding="utf-8"))
        elif output is not None:
            out = output

        started = time.monotonic()
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, errors="replace",
                                bufsize=1, **popen)

        def read(pipe: IO[str], name: str, level: int) -> None:
            for line in pipe:
                line = line.rstrip("\r\n")
                counts[name] += 1
                log.log(level, "%s", line, extra={"stream": name, "stage": current})
                if out is not None:
                    with write_lock:
                        out.write(line + "\n")

        readers = [threading.Thread(target=read, args=(proc.stdout, "stdout", stdout_level),
                                    daemon=True),
                   threading.Thread(target=read, args=(proc.stderr, "stderr", stderr_level),
                                    daemon=True)]
        for t in readers:
            t.start()
        try:
            rc = proc.wait()
        except BaseException:
            # Stopped: the command got SIGTERM too, as part of the task's process group.
            with contextlib.suppress(OSError):
                proc.terminate()
            raise
        for t in readers:
            t.join()
        if out is not None:
            out.flush()
    if rc < 0:
        rc = 128 - rc
    return CommandResult(rc, counts["stdout"], counts["stderr"], time.monotonic() - started)


def die(message: str, status: int = 1) -> None:
    """Logs a FATAL record, fails the current stage and exits."""
    logging.getLogger(os.environ.get("ADMINGUI_TASK") or "task").critical("%s", message)
    if _status.current:
        stage_end(_status.current, "FAILED", message)
    sys.exit(status)
