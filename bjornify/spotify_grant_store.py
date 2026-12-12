"""Private on-disk grant lifecycle shared by the bot and administrator CLI."""

import fcntl
import json
import os
import tempfile
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path


class GrantChanged(ValueError):
    """An OAuth operation was superseded while awaiting Spotify."""

    def __init__(self):
        super().__init__("The local Spotify grant changed. Start authorization again.")


def write_private_json(path, record):
    """Atomically replace a private file, including for a first authorization."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class GrantStore:
    """Keep grant writes conditional on the generation that started the work."""

    def __init__(self, path):
        self.path = Path(path)
        self.state_path = self.path.with_name(f".{self.path.name}.state")

    @contextmanager
    def _lock(self, purpose):
        lock = self.path.with_name(f".{self.path.name}.{purpose}.lock")
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def state(self):
        """Read the generation and local disconnect marker, without network I/O."""
        with suppress(FileNotFoundError), self.state_path.open(
            encoding="utf-8"
        ) as file:
            record = json.load(file)
            return record["generation"], record["disconnected"]
        return "", False

    def check(self, generation):
        """Cancel work opened before a disconnect or a newer authorization."""
        if self.state()[0] != generation:
            raise GrantChanged()

    def refresh_lock(self):
        """Serialize token rotation without delaying local disconnect."""
        return self._lock("refresh")

    def commit(self, generation, save, *, authorize=False):
        """Save only if the OAuth operation still owns its grant generation."""
        with self._lock("state"):
            self.check(generation)
            if not authorize and self.state()[1]:
                raise GrantChanged()
            result = save()
            if authorize:
                self._advance(disconnected=False)
            return result

    def _advance(self, *, disconnected):
        write_private_json(
            self.state_path,
            {"generation": uuid.uuid4().hex, "disconnected": disconnected},
        )

    def forget(self):
        """Invalidate all pending writers and remove the selected credentials."""
        with self._lock("state"):
            self._advance(disconnected=True)
            self.path.unlink(missing_ok=True)
            for temporary in self.path.parent.glob(f".{self.path.name}.*.tmp"):
                temporary.unlink(missing_ok=True)
