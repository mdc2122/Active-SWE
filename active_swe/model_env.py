"""Create short-lived Docker env-files for model credentials."""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from typing import Iterator


def _env_line(name: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError(f"{name} cannot contain a newline")
    return f"{name}={value}\n"


@contextmanager
def model_env_file(api_key: str, base_url: str, model: str) -> Iterator[str]:
    """Yield a mode-0600 Docker env-file, then remove it.

    The file deliberately lives outside the task output mount. Docker receives
    only its pathname through ``--env-file``; the credential is never embedded
    in the generated container shell command or persisted in run artifacts.
    """
    fd, path = tempfile.mkstemp(prefix="active-swe-model-env-", text=True)
    try:
        os.fchmod(fd, 0o600)
        values = {
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_API_KEY": api_key,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        }
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            for name, value in values.items():
                stream.write(_env_line(name, value))
        yield path
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
