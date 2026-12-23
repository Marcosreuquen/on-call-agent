"""Generate distinct local Compose secrets without printing or replacing values."""
import os
from pathlib import Path
from secrets import token_urlsafe


def initialize(directory: Path):
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise SystemExit("The secret directory must be private (0700) and must not be a symlink.")
    for name in ("api_token", "db_admin_password", "db_app_password"):
        path = directory / name
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        except FileExistsError:
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"Expected a regular secret file at {path}.")
            print(f"Preserved {path}")
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as secret:
            os.fchmod(secret.fileno(), 0o444)
            secret.write(token_urlsafe(32) + "\n")
        print(f"Created {path}")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    directory = Path(os.environ.get("ONCALL_SECRET_DIR", ".secrets"))
    initialize(root / directory)
