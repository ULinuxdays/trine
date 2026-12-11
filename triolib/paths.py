import os
from pathlib import Path


def state_dir() -> Path:
    d = Path(os.environ.get("TRIO_HOME") or Path.home() / ".local" / "state" / "trio")
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return Path(os.environ.get("TRIO_CONFIG")
                or Path.home() / ".config" / "trio" / "config.toml")


def db_path() -> Path:
    return state_dir() / "trio.db"


def _job_file(job_id, suffix: str) -> Path:
    logs = state_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / f"{job_id}{suffix}"


def log_path(job_id) -> Path:
    return _job_file(job_id, ".log")


def err_path(job_id) -> Path:
    return _job_file(job_id, ".err")


def schema_path(job_id) -> Path:
    return _job_file(job_id, ".schema.json")
