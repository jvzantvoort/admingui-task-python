"""Run a command and log its output with Python's logging module.

Shows admingui_logging (next to this file): stages, log records with attributes, a
command's output as log records, an artifact, failure and Stop.
"""

import logging
import os
import pathlib
import platform
import shlex
import sys

import admingui_logging as ag

verbose = os.environ.get("VERBOSE") == "true"
log = ag.setup(level=logging.DEBUG if verbose else logging.INFO)


def main() -> int:
    with ag.stage("prepare"):
        command = os.environ.get("COMMAND", "df -h")
        try:
            argv = shlex.split(command)
        except ValueError as e:
            ag.die(f"Cannot split the command {command!r}: {e}", 2)
        if not argv:
            ag.die("No command given", 2)
        log.info("Running %s", argv[0], extra={"argv": argv})
        log.debug("Python %s on %s", platform.python_version(), platform.node(),
                  extra={"workdir": os.getcwd(), "executable": sys.executable})

    artifacts = pathlib.Path(os.environ.get("ADMINGUI_ARTIFACT_DIR", "."))
    with ag.stage("run"):
        ag.set_message(f"Running {argv[0]}")
        try:
            result = ag.run_command(argv, log, output=artifacts / "output.log")
        except OSError as e:  # not found, not executable
            ag.die(f"Cannot run {argv[0]}: {e.strerror}", 127)
        if result.returncode != 0:
            log.error("%s failed with exit status %d", argv[0], result.returncode,
                      extra={"exit_code": result.returncode})
            ag.stage_end("run", "FAILED", f"exit status {result.returncode}")
            ag.stage_skip("report", "the command failed")
            ag.set_message(f"{argv[0]} failed")
            return result.returncode

    with ag.stage("report"):
        lines = result.stdout_lines + result.stderr_lines
        log.info("%s printed %d %s in %.1f s", argv[0], lines,
                 "line" if lines == 1 else "lines", result.seconds,
                 extra={"stdout.lines": result.stdout_lines,
                        "stderr.lines": result.stderr_lines,
                        "duration_s": round(result.seconds, 3)})
        if result.stderr_lines:
            n = result.stderr_lines
            log.warning("%d %s printed on stderr", n, "line was" if n == 1 else "lines were")
        ag.stage_message("report", "output in output.log")
    ag.set_message(f"{argv[0]}: {lines} {'line' if lines == 1 else 'lines'} of output")
    ag.set_progress(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
