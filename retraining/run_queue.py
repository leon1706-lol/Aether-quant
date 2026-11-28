"""A queue of long runs that trains one after another until the list is finished (V6.7.2, `aq queue`).

A queue is a folder `ml/queue/<name>/` with `queue.json` (its runs in order, each a command, a status and its attempts) and one log per
run. `run_queue` takes the first waiting run, runs it to the end with its output in its log, and moves on: a run that exits 0 is done, a
failure is retried once by default and then recorded as failed without stopping the queue. One run at a time, so a 4 GB machine never
trains two models at once. The queue survives the shell that started it (`start_detached`), and a stopped queue continues where it was:
done runs are skipped, and a run that was running when the queue stopped is run again (the training commands resume their own
checkpoints). Only one runner works a queue at a time (`runner.json` holds its pid).

    python -m retraining.run_queue run ml/queue/screen      # what `aq queue run screen --detach` starts
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

STATUSES = ("waiting", "running", "done", "failed")
QUEUE_FILE, RUNNER_FILE, DONE_FILE = "queue.json", "runner.json", "queue.done"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load(folder: Path) -> dict[str, Any]:
    """A queue's record; an empty queue for a folder that has none yet."""
    path = Path(folder) / QUEUE_FILE
    if not path.exists():
        return {"name": Path(folder).name, "created": _now(), "runs": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save(folder: Path, queue: dict[str, Any]) -> None:
    """Writes the record through a temporary file, so a stop mid-write never leaves a torn queue."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f"{QUEUE_FILE}.tmp"
    temporary.write_text(json.dumps(queue, indent=1), encoding="utf-8", newline="\n")
    os.replace(temporary, folder / QUEUE_FILE)


def add(folder: Path, commands: Sequence[Sequence[str]], *, labels: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """Appends each command (an argv list) as a waiting run; returns the new runs. An empty command is refused."""
    queue = load(folder)
    added = []
    for index, command in enumerate(commands):
        if not command:
            raise ValueError("a queued run needs a command")
        number = len(queue["runs"]) + 1
        run = {"id": f"r{number:03d}", "label": (labels[index] if labels else None) or " ".join(command[:4]), "command": list(command),
               "status": "waiting", "attempts": 0, "added": _now(), "started": None, "ended": None, "exit": None}
        queue["runs"].append(run)
        added.append(run)
    save(folder, queue)
    return added


def read_commands(path: Path) -> list[list[str]]:
    """One command per non-empty, non-comment line of a text file, split as a shell would (`shlex`, POSIX rules; on Windows a backslash is kept)."""
    import shlex

    lines = Path(path).read_text(encoding="utf-8").splitlines()
    def split(line: str) -> list[str]:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=False)
        lexer.whitespace_split, lexer.commenters = True, ""
        if sys.platform == "win32":
            lexer.escape = ""  # a backslash is a path separator there
        return list(lexer)

    return [split(line) for line in lines if line.strip() and not line.lstrip().startswith("#")]


def recover(queue: dict[str, Any]) -> list[str]:
    """Runs left `running` by a stopped runner go back to `waiting` (their attempt is not counted); returns their ids."""
    recovered = []
    for run in queue["runs"]:
        if run["status"] == "running":
            run["status"], run["started"] = "waiting", None
            recovered.append(run["id"])
    return recovered


def next_run(queue: dict[str, Any]) -> dict[str, Any] | None:
    """The first waiting run, in queue order; None when nothing is waiting."""
    return next((run for run in queue["runs"] if run["status"] == "waiting"), None)


def summary(queue: dict[str, Any]) -> dict[str, Any]:
    """Counts per status and each run's id, label, status, attempts and exit code."""
    counts = {status: sum(1 for run in queue["runs"] if run["status"] == status) for status in STATUSES}
    rows = [{key: run.get(key) for key in ("id", "label", "status", "attempts", "exit", "started", "ended")} for run in queue["runs"]]
    return {"name": queue.get("name"), "counts": counts, "runs": rows, "finished": counts["waiting"] == 0 and counts["running"] == 0}


def retry(queue: dict[str, Any], run_id: str | None = None) -> list[str]:
    """Failed runs (or the one named) back to `waiting` with their attempts reset; returns their ids."""
    chosen = [run for run in queue["runs"] if run["status"] == "failed" and (run_id is None or run["id"] == run_id)]
    for run in chosen:
        run.update(status="waiting", attempts=0, exit=None, started=None, ended=None)
    return [run["id"] for run in chosen]


def pid_alive(pid: int | None) -> bool:
    """Whether a process with this pid is running (False for None or a pid that is gone)."""
    if not pid:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def runner_pid(folder: Path) -> int | None:
    """The pid of a runner working the queue now, or None."""
    path = Path(folder) / RUNNER_FILE
    if not path.exists():
        return None
    pid = json.loads(path.read_text(encoding="utf-8")).get("pid")
    return int(pid) if pid_alive(pid) else None


def run_queue(folder: Path, *, retries: int = 1, runner: Callable[..., Any] = subprocess.run, cwd: Path | None = None,
              log: Callable[[str], None] = print, alive: Callable[[int | None], bool] = pid_alive) -> dict[str, Any]:
    """Works the queue to its end: each waiting run in order, its output in `<folder>/<id>.log`, a failure retried `retries` times and
    then recorded as failed. Refuses a second runner (FileExistsError). Returns the final summary and writes `queue.done`."""
    folder = Path(folder)
    marker = folder / RUNNER_FILE
    if marker.exists() and alive(json.loads(marker.read_text(encoding="utf-8")).get("pid")):
        raise FileExistsError(f"{folder.name}: another runner is working this queue (pid in {marker})")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": os.getpid(), "started": _now()}), encoding="utf-8")
    (folder / DONE_FILE).unlink(missing_ok=True)
    try:
        queue = load(folder)
        for run_id in recover(queue):
            log(f"queue {folder.name}: {run_id} was running when the queue stopped: running it again")
        save(folder, queue)
        # the queue is read from disk before each run and before each result is written, so a run added or retried while another runs
        # (`aq queue add`, `aq queue retry`) is kept, never overwritten by this runner's older copy
        while (run := next_run(queue := load(folder))) is not None:
            run.update(status="running", started=_now(), attempts=int(run["attempts"]) + 1)
            save(folder, queue)
            log(f"queue {folder.name}: {run['id']} attempt {run['attempts']}: {' '.join(run['command'])}")
            with (folder / f"{run['id']}.log").open("a", encoding="utf-8") as handle:
                handle.write(f"\n=== {run['id']} attempt {run['attempts']} at {run['started']}\n")
                handle.flush()
                try:
                    code = runner(run["command"], cwd=str(cwd) if cwd else None, stdout=handle, stderr=subprocess.STDOUT, check=False).returncode
                except OSError as exc:
                    handle.write(f"could not start: {exc}\n")
                    code = 127
            queue = load(folder)
            run = next(item for item in queue["runs"] if item["id"] == run["id"])
            run.update(exit=int(code), ended=_now())
            if code == 0:
                run["status"] = "done"
            elif run["attempts"] <= retries:
                run["status"] = "waiting"
                log(f"queue {folder.name}: {run['id']} exited {code}: retrying")
            else:
                run["status"] = "failed"
                log(f"queue {folder.name}: {run['id']} failed after {run['attempts']} attempts (exit {code}); the queue goes on")
            save(folder, queue)
        result = summary(queue)
        (folder / DONE_FILE).write_text(json.dumps({"ended": _now(), **result["counts"]}), encoding="utf-8")
        log(f"queue {folder.name}: finished, {result['counts']['done']} done, {result['counts']['failed']} failed")
        return result
    finally:
        marker.unlink(missing_ok=True)


def start_detached(folder: Path, *, retries: int = 1, cwd: Path | None = None, python: str = sys.executable,
                   popen: Callable[..., Any] = subprocess.Popen) -> int:
    """Starts `python -m retraining.run_queue run FOLDER` in its own process group, its output in `<folder>/runner.log`, so it outlives the
    shell and the session that started it. Returns its pid."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    handle = (folder / "runner.log").open("a", encoding="utf-8")
    options: dict[str, Any] = {"cwd": str(cwd) if cwd else None, "stdout": handle, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP: a hidden console the runs inherit. DETACHED_PROCESS left the runner without one, so each
        # run opened a console window of its own, and closing that window ended the run and the queue (exit 0xC000013A).
        options["creationflags"] = 0x08000000 | 0x00000200
    else:
        options["start_new_session"] = True
    process = popen([python, "-m", "retraining.run_queue", "run", str(folder), "--retries", str(int(retries))], **options)
    handle.close()
    return int(process.pid)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Work a run queue to its end (what `aq queue run --detach` starts).")
    parser.add_argument("action", choices=["run"])
    parser.add_argument("folder")
    parser.add_argument("--retries", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        result = run_queue(Path(args.folder), retries=args.retries, cwd=Path.cwd())
    except FileExistsError as exc:
        print(f"aq: {exc}", file=sys.stderr)
        return 1
    return 0 if result["counts"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
