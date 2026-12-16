import os
from dataclasses import dataclass

from verilays.checks import ConfigError
from verilays.systems.base import SystemCheck


@dataclass(kw_only=True)
class DBCheck(SystemCheck):
    """The settings every database check shares. Each database adds where the record lives
    (PostgresCheck and MySQLCheck add `table`) and its own variable prefix (VERILAYS_POSTGRES)."""
    db: str | None = None
    url_env: str | None = None
    duplicate_window: str = "1m"
    exists: bool = True
    expected: dict | None = None

    def __post_init__(self):
        super().__post_init__()
        if self.db is not None and self.url_env is not None:
            raise ValueError("pass db or url_env, not both")
        # A URL here would save its password in the action store.
        if self.url_env is not None and "://" in self.url_env:
            raise ValueError("url_env is the variable's name, like 'DATABASE_URL', not the URL")

    def read_env(self, prefix):
        """The variable holding the database's URL, and the URL, for the worker.

        url_env="DATABASE_URL" → DATABASE_URL; db="crm" → <prefix>_CRM; neither → <prefix>.
        """
        env = prefix
        if self.url_env is not None:
            env = self.url_env
        elif self.db is not None:
            env = f"{prefix}_{self.db.upper()}"
        if env not in os.environ:
            raise ConfigError(f"{env} is not set; set it to the URL of the database to check")
        return env, os.environ[env]
