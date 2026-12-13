import os
from pathlib import Path


class StateError(Exception):
    """The state folder cannot be used; the message says which folder and why."""

    def __init__(self, folder, reason):
        super().__init__(f"cannot use the state folder {folder}: {reason}")


def state_home() -> Path:
    home = os.environ.get("TRIO_HOME") or Path.home() / ".local" / "state" / "trio"
    return Path(home).absolute()


def state_dir() -> Path:
    d = state_home()
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)   # an existing folder keeps its mode
    except OSError as e:
        raise StateError(d, e.strerror or e) from None
    return d


def config_path() -> Path:
    return Path(os.environ.get("TRIO_CONFIG")
                or Path.home() / ".config" / "trio" / "config.toml")


def db_path() -> Path:
    return state_dir() / "trio.db"


def _job_file(job_id, suffix: str) -> Path:
    logs = state_dir() / "logs"
    try:
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as e:
        raise StateError(state_home(), e.strerror or e) from None
    return logs / f"{job_id}{suffix}"


def log_path(job_id) -> Path:
    return _job_file(job_id, ".log")


def err_path(job_id) -> Path:
    return _job_file(job_id, ".err")


def schema_path(job_id) -> Path:
    return _job_file(job_id, ".schema.json")


def alive_path(job_id) -> Path:
    return _job_file(job_id, ".alive")


def cancel_path(job_id) -> Path:
    return _job_file(job_id, ".cancel")


def clear_runner_files(job_id) -> None:
    for path in (alive_path, cancel_path):
        try:
            path(job_id).unlink(missing_ok=True)
        except (OSError, StateError):
            pass   # a broken logs folder must not mask the job's outcome
