"""A throwaway PostgreSQL cluster built from locally installed binaries."""

import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path


def _find_bin_dir() -> Path:
    if configured := os.environ.get("PG_BIN"):
        return Path(configured)
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    candidates = [
        *Path("C:/Program Files/PostgreSQL").glob("*/bin"),
        *Path("/usr/lib/postgresql").glob("*/bin"),
    ]
    if not candidates:
        raise RuntimeError("PostgreSQL binaries not found; set PG_BIN")
    return max(candidates, key=lambda path: int(path.parent.name.split(".")[0]))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def temporary_cluster() -> Iterator[str]:
    """Yield an asyncpg URL for a new cluster; stop and delete it on exit."""
    binaries = _find_bin_dir()
    root = Path(tempfile.mkdtemp(prefix="factory-pg-"))
    data = root / "data"
    password = secrets.token_hex(16)
    password_file = root / "password"
    password_file.write_text(password, encoding="ascii")
    port = _free_port()
    try:
        subprocess.run(
            [str(binaries / "initdb"), "-D", str(data), "-U", "factory", "-E", "UTF8",
             "--auth=scram-sha-256", f"--pwfile={password_file}", "--no-sync"],
            check=True,
            capture_output=True,
        )  # fmt: skip
        options = f"-p {port} -c listen_addresses=127.0.0.1 -c fsync=off"
        if os.name != "nt":
            options += f" -k {root}"
        # No pipes here: the server inherits them and the call would never return.
        subprocess.run(
            [str(binaries / "pg_ctl"), "start", "-D", str(data), "-w",
             "-l", str(root / "server.log"), "-o", options],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            yield f"postgresql+asyncpg://factory:{password}@127.0.0.1:{port}/postgres"
        finally:
            subprocess.run(
                [str(binaries / "pg_ctl"), "stop", "-D", str(data), "-m", "immediate", "-w"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    finally:
        shutil.rmtree(root, ignore_errors=True)
