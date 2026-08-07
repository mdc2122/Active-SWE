"""Run one self-contained Active-SWE evaluation task from end to end.

The recommended interface is one JSON file per evaluation task. That file owns
the task id, input, output root, image-pull concurrency, one or more models
being evaluated, exactly one Judge model, and each model's sample concurrency.
Separate evaluation jobs use separate JSON files, and the task id namespaces
the default output as ``<output.root>/<task-id>/<timestamp>/``.

This controller is intentionally independent of the outer Claude Code
session. It prepares data, checks the host, pulls the images referenced by the
selected JSONL, and runs one isolated evaluation per evaluation model.  The
Recorded and Potential stages use that evaluation model; the Judge stage
always uses the task's single Judge model.

API keys are read from environment variables and are never accepted as a
command-line argument or written to the run summary.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


DEFAULT_DATASET = "XLearning-SCU/Active-SWE"
DEFAULT_DATA_FILE = "data/Active-SWE.parquet"
DEFAULT_RUN_CONFIG = "config/evaluation.json"
DEFAULT_EVALUATION_CONFIG = "config/evaluation/models.json"
DEFAULT_JUDGE_CONFIG = "config/judge/models.json"
DEFAULT_MODEL_CONFIG = DEFAULT_EVALUATION_CONFIG  # Backward-compatible public constant.
DEFAULT_ENV_FILE = "config/.env"
DEFAULT_LIMIT = 0
DEFAULT_SAMPLE_CONCURRENCY = 4
DEFAULT_IMAGE_PULL_CONCURRENCY = 4
CONTAINER_CPU_LIMIT = 4
CONTAINER_MEMORY_GIB = 8
MODEL_CONFIG_FIELDS = {
    "id",
    "model",
    "base_url",
    "api_key_env",
    "api_key_file",
    "concurrency",
}
RUN_CONFIG_FIELDS = {
    "id",
    "input",
    "output",
    "execution",
    "evaluation_models",
    "judge_model",
}
RUN_INPUT_FIELDS = {"data", "limit"}
RUN_OUTPUT_FIELDS = {"root"}
RUN_EXECUTION_FIELDS = {"image_pull_concurrency"}
LOCAL_TOOLS_RELATIVE = Path("./.tools/claude/node_modules/.bin")


def now_tag() -> str:
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def resolve_project_root(explicit: str | None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("ACTIVE_SWE_PROJECT_ROOT"):
        candidates.append(Path(os.environ["ACTIVE_SWE_PROJECT_ROOT"]))
    candidates.append(Path.cwd())
    # The controller is installed from the top-level active_swe package.
    candidates.append(Path(__file__).resolve().parents[1])
    for candidate in candidates:
        candidate = candidate.expanduser().resolve()
        if (candidate / "pyproject.toml").is_file() and (candidate / "active_swe").is_dir():
            return candidate
    raise RuntimeError(
        "cannot locate the project root; set --project-root or "
        "ACTIVE_SWE_PROJECT_ROOT"
    )


def resolve_project_file(project_root: Path, value: str, default: str) -> Path:
    """Resolve a user-selected config file without requiring it to be in the project."""
    path = Path(value or default).expanduser()
    if not path.is_absolute():
        path = project_root / path
    return path.resolve()


def load_project_env(path: Path) -> int:
    """Load a model dotenv file without logging its path, names, or values."""
    if not path.is_file():
        return 0
    if os.name != "nt" and path.stat().st_mode & 0o077:
        print(
            "[CONFIG] warning: model environment file should have permission 0600",
            file=sys.stderr,
        )

    loaded = 0
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise RuntimeError(f"model environment file has an invalid entry on line {line_number}")
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise RuntimeError(f"model environment file has an invalid name on line {line_number}")
        if value[:1] in {'"', "'"}:
            if len(value) < 2 or value[-1] != value[0]:
                raise RuntimeError(f"model environment file has an invalid quote on line {line_number}")
            value = value[1:-1]
        if name not in os.environ:
            os.environ[name] = value
            loaded += 1
    print(f"[CONFIG] loaded {loaded} values from model environment file")
    return loaded


def discover_tools_dir(project_root: Path, explicit: str = "") -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for name in ("TOOLS_DIR", "CLAUDE_TOOLS_DIR"):
        if os.environ.get(name):
            candidates.append(os.environ[name])
    installed = shutil.which("claude")
    if installed:
        candidates.append(installed)
    candidates.append(str(project_root / LOCAL_TOOLS_RELATIVE))

    seen: set[str] = set()
    for raw in candidates:
        path = Path(raw).expanduser()
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_file() and path.name in {"claude", "claude.exe"} and os.access(path, os.X_OK):
            return str(path.resolve().parent)
        if path.is_dir():
            # Accept either the executable directory or an npm installation
            # prefix. The latter is what users normally pass after
            # ``npm install --prefix <prefix> @anthropic-ai/claude-code``.
            search_dirs = [
                path,
                path / "bin",
                path / "node_modules" / "@anthropic-ai" / "claude-code-linux-x64",
                path / "node_modules" / "@anthropic-ai" / "claude-code-darwin-arm64",
                path / "node_modules" / "@anthropic-ai" / "claude-code-darwin-x64",
                path / "node_modules" / "@anthropic-ai" / "claude-code-win32-x64",
                path / "node_modules" / ".bin",
            ]
            for directory in search_dirs:
                for name in ("claude", "claude.exe"):
                    binary = directory / name
                    if binary.is_file() and os.access(binary, os.X_OK):
                        # npm's .bin/claude is commonly a symlink. Mounting
                        # only that directory breaks the link inside the task
                        # container, so use the actual executable directory.
                        return str(binary.resolve().parent)
    return ""


def _can_elevate() -> bool:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    return bool(shutil.which("sudo") and subprocess.run(
        ["sudo", "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode == 0)


def _elevated(command: list[str]) -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return command
    return ["sudo", "-n", *command]


def _start_docker_service(dry_run: bool) -> bool:
    for command in (["systemctl", "start", "docker"], ["service", "docker", "start"]):
        code = run_command(_elevated(command), dry_run=dry_run)
        if code == 0:
            return True
    return False


def ensure_docker(auto_install: bool, dry_run: bool) -> None:
    """Ensure Docker CLI + daemon, installing system packages only when allowed.

    Docker is necessarily a host service; unlike Claude Code it cannot be
    meaningfully installed below the project directory.
    """
    def ready() -> bool:
        return bool(shutil.which("docker")) and subprocess.run(
            ["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0

    if ready() or dry_run:
        return
    if not auto_install:
        raise RuntimeError("Docker CLI/daemon is unavailable and automatic Docker setup is disabled")
    if not _can_elevate():
        raise RuntimeError(
            "Docker is unavailable. Automatic setup needs root or passwordless sudo because Docker requires "
            "a system daemon; rerun with suitable privilege or provide a reachable DOCKER_HOST."
        )

    if not shutil.which("docker"):
        if shutil.which("apt-get"):
            commands = [["apt-get", "update"], ["apt-get", "install", "-y", "docker.io"]]
        elif shutil.which("dnf"):
            commands = [["dnf", "install", "-y", "docker"]]
        elif shutil.which("yum"):
            commands = [["yum", "install", "-y", "docker"]]
        else:
            raise RuntimeError("Docker CLI is missing and no supported package manager (apt-get/dnf/yum) was found")
        for command in commands:
            if run_command(_elevated(command), dry_run=dry_run) != 0:
                raise RuntimeError("automatic Docker package installation failed")

    _start_docker_service(dry_run)
    if not ready():
        raise RuntimeError(
            "Docker was installed or detected but the daemon is still unavailable. "
            "Check Docker service status or set DOCKER_HOST to an available daemon."
        )


def ensure_claude_tools(
    project_root: Path, explicit: str, auto_install: bool, dry_run: bool
) -> str:
    """Find Claude Code or install a private copy under ``./.tools``."""
    found = discover_tools_dir(project_root, explicit)
    if found:
        return found
    if not auto_install:
        return ""

    npm = shutil.which("npm")
    if not npm:
        if not _can_elevate():
            raise RuntimeError(
                "Claude Code is missing and npm is unavailable. Automatic local installation needs npm; "
                "install Node.js/npm or rerun with root/passwordless sudo for automatic package setup."
            )
        if shutil.which("apt-get"):
            code = run_command(_elevated(["apt-get", "update"]), dry_run=dry_run)
            code = code or run_command(_elevated(["apt-get", "install", "-y", "nodejs", "npm"]), dry_run=dry_run)
        elif shutil.which("dnf"):
            code = run_command(_elevated(["dnf", "install", "-y", "nodejs", "npm"]), dry_run=dry_run)
        elif shutil.which("yum"):
            code = run_command(_elevated(["yum", "install", "-y", "nodejs", "npm"]), dry_run=dry_run)
        else:
            raise RuntimeError("Claude Code is missing and no supported package manager can install npm")
        if code:
            raise RuntimeError("automatic Node.js/npm installation failed")
        npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm is still unavailable after automatic setup")

    prefix = project_root / Path("./.tools/claude")
    prefix.mkdir(parents=True, exist_ok=True)
    code = run_command(
        [npm, "install", "--prefix", str(prefix), "@anthropic-ai/claude-code"],
        dry_run=dry_run,
    )
    if code:
        raise RuntimeError("automatic local Claude Code installation failed")
    found = discover_tools_dir(project_root, str(prefix / "node_modules" / ".bin"))
    if not found:
        raise RuntimeError(
            "Claude Code installation completed but no executable was found"
        )
    return found


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def slug(value: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-._") or "model"
    if len(clean) > 80:
        clean = clean[:80].rstrip("-._")
    return clean


def unique_slug(value: str, used: set[str]) -> str:
    base = slug(value)
    if base not in used:
        used.add(base)
        return base
    suffix = hashlib.sha1(value.encode()).hexdigest()[:8]
    result = f"{base}-{suffix}"
    used.add(result)
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def relative_cli_path(path: Path, project_root: Path) -> str:
    """Render a runtime path without placing an absolute path in a command log."""
    return os.path.relpath(path, project_root)


def validate_python_sources(project_root: Path) -> None:
    """Compile public Python source in memory without creating cache files."""
    roots = [project_root / "active_swe", project_root / "scripts", project_root / ".claude"]
    checked = 0
    for root in roots:
        for path in root.rglob("*.py"):
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
            checked += 1
    if checked == 0:
        raise RuntimeError("no Python source files were found")
    print(f"[SOURCE] compiled {checked} Python files in memory")


def printable_command(cmd: list[str]) -> str:
    """Hide runtime-resolved absolute paths from terminal and persistent logs."""
    displayed: list[str] = []
    for argument in cmd:
        if "=" in argument:
            name, value = argument.split("=", 1)
            if name in {"DATA", "OUTDIR", "WORKDIR"} or os.path.isabs(value):
                displayed.append(f"{name}=<runtime-path>")
                continue
        if os.path.isabs(argument):
            displayed.append("<runtime-path>")
        else:
            displayed.append(argument)
    return " ".join(displayed)


def run_command(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    log: Path | None = None,
    pid_file: Path | None = None,
    dry_run: bool = False,
) -> int:
    printable = printable_command(cmd)
    print(f"$ {printable}", flush=True)
    if dry_run:
        return 0
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"$ {printable}\n")
            stream.flush()
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)
            if pid_file:
                pid_file.write_text(str(proc.pid) + "\n", encoding="utf-8")
            code = proc.wait()
    else:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env)
        if pid_file:
            pid_file.write_text(str(proc.pid) + "\n", encoding="utf-8")
        code = proc.wait()
    return code


def ensure_hf_file(dataset: str, filename: str, target_dir: Path, dry_run: bool) -> Path:
    relative = Path(filename)
    if relative.is_absolute() or ".." in relative.parts:
        raise RuntimeError("data-file must be a repository-relative path")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.stat().st_size > 0:
        print("[DATA] using existing downloaded file")
        return target

    hf = shutil.which("hf")
    if hf:
        code = run_command(
            [hf, "download", dataset, filename, "--repo-type", "dataset", "--local-dir", str(target_dir)],
            dry_run=dry_run,
        )
    else:
        try:
            import huggingface_hub  # noqa: F401
        except ImportError:
            if dry_run:
                print("[DRY-RUN] would install huggingface_hub")
            else:
                install_code = run_command([sys.executable, "-m", "pip", "install", "--user", "huggingface_hub"])
                if install_code != 0:
                    raise RuntimeError("cannot install huggingface_hub for HF data download")
        downloader = (
            "from huggingface_hub import hf_hub_download; "
            "import sys; "
            "print(hf_hub_download(repo_id=sys.argv[1], filename=sys.argv[2], "
            "repo_type='dataset', local_dir=sys.argv[3]))"
        )
        code = run_command(
            [sys.executable, "-c", downloader, dataset, filename, str(target_dir)],
            dry_run=dry_run,
        )
        if code != 0 and not dry_run:
            raise RuntimeError(
                "Hugging Face download failed. Install `huggingface_hub` or `hf`, "
                "then retry; HF_TOKEN is read from the environment."
            )
    if dry_run:
        return target
    if code != 0 or not target.is_file():
        raise RuntimeError("Hugging Face file was not created")
    return target


def parquet_to_jsonl(source: Path, target: Path) -> Path:
    """Materialize a downloaded HF Parquet file for the JSONL-based harness."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "Parquet input requires pyarrow; run "
            "`python -m pip install pyarrow` before starting the evaluation"
        ) from exc

    target.parent.mkdir(parents=True, exist_ok=True)
    parquet_file = pq.ParquetFile(source)
    map_fields = {
        field.name for field in parquet_file.schema_arrow
        if pa.types.is_map(field.type)
    }
    # PyArrow may materialize a sparse JSON mapping as a wide struct when a
    # Parquet file was written from rows with different mapping keys. Keep the
    # JSONL representation sparse instead of writing thousands of
    # source-instance keys whose value is null on every unrelated row.
    sparse_mapping_fields = {"source_f2p", "source_p2p"}

    def json_default(value: Any) -> str:
        if isinstance(value, (dt.datetime, dt.date, dt.time)):
            return value.isoformat()
        raise TypeError(f"unsupported Parquet value type: {type(value).__name__}")

    with target.open("w", encoding="utf-8") as stream:
        for batch in parquet_file.iter_batches(batch_size=64):
            for row in batch.to_pylist():
                # Arrow maps are returned by to_pylist() as [(key, value), ...],
                # while the JSONL schema and validators use ordinary JSON objects.
                for name in map_fields:
                    value = row.get(name)
                    if isinstance(value, list):
                        row[name] = {str(key): item for key, item in value}
                for name in sparse_mapping_fields:
                    value = row.get(name)
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except json.JSONDecodeError as exc:
                            raise RuntimeError(
                                f"Parquet field {name} contains invalid JSON"
                            ) from exc
                    if isinstance(value, dict):
                        row[name] = {str(key): item for key, item in value.items() if item is not None}
                stream.write(
                    json.dumps(
                        row,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=json_default,
                    )
                    + "\n"
                )
    if target.stat().st_size == 0:
        raise RuntimeError("Parquet conversion produced an empty JSONL")
    print("[DATA] converted Parquet input to JSONL")
    return target


def normalize_data_file(data: Path, data_dir: Path) -> Path:
    if data.suffix.lower() != ".parquet":
        return data
    target = data_dir / f"{data.stem}.jsonl"
    if target.is_file() and target.stat().st_mtime >= data.stat().st_mtime and target.stat().st_size > 0:
        print("[DATA] using existing converted JSONL")
        return target
    return parquet_to_jsonl(data, target)


def materialize_run_input(source: Path, target: Path, limit: int) -> Path:
    """Write the exact JSONL input used by one run below its inputs directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with source.open(encoding="utf-8") as input_stream:
        with target.open("w", encoding="utf-8") as output_stream:
            for line in input_stream:
                if not line.strip():
                    continue
                if limit > 0 and rows >= limit:
                    break
                output_stream.write(line.rstrip("\n") + "\n")
                rows += 1
    if limit > 0 and rows < limit:
        raise RuntimeError(f"requested {limit} rows but the input contains only {rows}")
    if rows == 0:
        raise RuntimeError("input data contains no rows")
    print(f"[DATA] materialized {rows} run input rows")
    return target


def read_model_config(
    config_path: Path,
    *,
    role: str,
    default_concurrency: int,
) -> tuple[list[dict[str, Any]], Path]:
    entries: list[dict[str, Any]] = []
    config_path = config_path.expanduser().resolve()
    if not config_path.is_file():
        raise RuntimeError(f"{role} model config file was not found")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{role} model config contains invalid JSON") from exc
    if isinstance(raw, dict):
        unknown_top_level = set(raw) - {"models"}
        if unknown_top_level:
            raise RuntimeError(
                f"unknown {role} model config field(s): "
                + ", ".join(sorted(unknown_top_level))
            )
        raw = raw.get("models", [])
    if not isinstance(raw, list):
        raise RuntimeError(f"{role} model config must be a JSON list or {{\"models\": [...]}}")
    for item in raw:
        if not isinstance(item, dict) or not item.get("model"):
            raise RuntimeError(f"each {role} model config entry requires model")
        unknown = set(item) - MODEL_CONFIG_FIELDS
        if unknown:
            raise RuntimeError(
                f"{role} model {item.get('id') or item.get('model')} has unknown field(s): "
                + ", ".join(sorted(unknown))
            )
        model = str(item["model"]).strip()
        model_id = str(item.get("id") or model).strip()
        if not model or not model_id:
            raise RuntimeError(f"each {role} model config entry requires non-empty id and model")
        entries.append({
            "id": model_id,
            "model": model,
            "base_url": str(item.get("base_url", "")),
            "api_key_env": str(item.get("api_key_env", "")),
            "api_key_file": str(item.get("api_key_file", "")),
            "concurrency": item.get("concurrency", default_concurrency),
        })
    if not entries:
        raise RuntimeError(f"{role} model config contains no models")
    ids = [entry["id"] for entry in entries]
    duplicate_ids = sorted({model_id for model_id in ids if ids.count(model_id) > 1})
    if duplicate_ids:
        raise RuntimeError(f"duplicate {role} model id(s): " + ", ".join(duplicate_ids))
    return entries, config_path.parent


def resolve_model_credentials(
    entries: list[dict[str, Any]],
    *,
    args: argparse.Namespace,
    config_dir: Path | None,
    role: str,
    allow_global_overrides: bool,
) -> list[dict[str, Any]]:
    global_url = ""
    global_key_env = ""
    global_key_file = ""
    if allow_global_overrides:
        global_url = args.base_url or os.environ.get("BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL", "")
        global_key_env = args.api_key_env or os.environ.get("API_KEY_ENV", "")
        global_key_file = args.api_key_file or os.environ.get("API_KEY_FILE", "")
        if global_key_env and global_key_file:
            raise RuntimeError("choose either an API key environment variable or an API key file, not both")

    prompted_key = ""
    for entry in entries:
        try:
            entry["concurrency"] = int(entry["concurrency"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"{role} model {entry['model']} concurrency must be an integer") from exc
        if entry["concurrency"] < 1:
            raise RuntimeError(f"{role} model {entry['model']} concurrency must be positive")
        entry["base_url"] = entry["base_url"] or global_url
        entry["api_key_env"] = entry["api_key_env"] or global_key_env
        entry["api_key_file"] = entry["api_key_file"] or global_key_file
        if entry["api_key_env"] and entry["api_key_file"]:
            raise RuntimeError(
                f"{role} model {entry['model']} configures both api_key_env and api_key_file"
            )
        if allow_global_overrides and not entry["api_key_env"] and not entry["api_key_file"]:
            if os.environ.get("API_KEY"):
                entry["api_key_env"] = "API_KEY"
            elif os.environ.get("ANTHROPIC_AUTH_TOKEN"):
                entry["api_key_env"] = "ANTHROPIC_AUTH_TOKEN"
            elif os.environ.get("ANTHROPIC_API_KEY"):
                entry["api_key_env"] = "ANTHROPIC_API_KEY"
        if not entry["base_url"]:
            raise RuntimeError(f"missing base URL for {role} model {entry['model']}")
        if entry["api_key_env"]:
            key = os.environ.get(entry["api_key_env"], "")
            if not key:
                raise RuntimeError(
                    f"API key environment variable {entry['api_key_env']} is empty "
                    f"for {role} model {entry['model']}"
                )
        elif entry["api_key_file"]:
            key_path = Path(entry["api_key_file"]).expanduser()
            if not key_path.is_absolute() and config_dir is not None:
                key_path = config_dir / key_path
            try:
                key = key_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise RuntimeError(
                    f"cannot read API key file for {role} model {entry['model']}"
                ) from exc
            if not key:
                raise RuntimeError(f"API key file is empty for {role} model {entry['model']}")
        elif sys.stdin.isatty():
            if not prompted_key:
                prompted_key = getpass.getpass(f"{role.title()} model API key (input hidden): ").strip()
            key = prompted_key
            if not key:
                raise RuntimeError("API key cannot be empty")
        else:
            raise RuntimeError(
                f"missing API key for {role} model {entry['model']}; use an API key "
                "environment variable, --api-key-file/api_key_file, or an interactive terminal"
            )
        entry["api_key"] = key
    return entries


def load_models(args: argparse.Namespace) -> list[dict[str, Any]]:
    default_concurrency = getattr(args, "concurrency", DEFAULT_SAMPLE_CONCURRENCY)
    config_value = getattr(args, "evaluation_config", "") or getattr(args, "model_config", "")
    config_dir: Path | None = None
    if config_value:
        entries, config_dir = read_model_config(
            Path(config_value), role="evaluation", default_concurrency=default_concurrency
        )
    else:
        names = args.models or os.environ.get("MODELS", "") or args.model or os.environ.get("MODEL", "")
        entries = [{"id": name.strip(), "model": name.strip(), "base_url": "", "api_key_env": "", "api_key_file": "",
                    "concurrency": default_concurrency}
                   for name in names.split(",") if name.strip()]
    if not entries:
        raise RuntimeError(
            f"no evaluation model configured; create {DEFAULT_EVALUATION_CONFIG} or provide "
            "--models, --evaluation-config, --model, or MODEL"
        )

    ids = [entry["id"] for entry in entries]
    duplicate_ids = sorted({model_id for model_id in ids if ids.count(model_id) > 1})
    if duplicate_ids:
        raise RuntimeError("duplicate evaluation model id(s): " + ", ".join(duplicate_ids))

    selected_ids = list(getattr(args, "only_model", []) or [])
    if selected_ids:
        requested = set(selected_ids)
        missing = sorted(requested - set(ids))
        if missing:
            raise RuntimeError("unknown --only-model id(s): " + ", ".join(missing))
        entries = [entry for entry in entries if entry["id"] in requested]

    return resolve_model_credentials(
        entries,
        args=args,
        config_dir=config_dir,
        role="evaluation",
        allow_global_overrides=True,
    )


def load_judge(args: argparse.Namespace) -> dict[str, Any]:
    config_value = getattr(args, "judge_config", "")
    if not config_value:
        raise RuntimeError(
            f"no judge model configured; create {DEFAULT_JUDGE_CONFIG} or provide --judge-config"
        )
    entries, config_dir = read_model_config(
        Path(config_value),
        role="judge",
        default_concurrency=getattr(args, "concurrency", DEFAULT_SAMPLE_CONCURRENCY),
    )
    selected_id = str(getattr(args, "judge_model", "") or "").strip()
    if selected_id:
        selected = [entry for entry in entries if entry["id"] == selected_id]
        if not selected:
            raise RuntimeError(f"unknown --judge-model id: {selected_id}")
    elif len(entries) == 1:
        selected = entries
    else:
        raise RuntimeError("judge config contains multiple models; select one with --judge-model ID")
    return resolve_model_credentials(
        selected,
        args=args,
        config_dir=config_dir,
        role="judge",
        allow_global_overrides=False,
    )[0]


def load_run_config(
    args: argparse.Namespace,
) -> tuple[str, list[dict[str, Any]], dict[str, Any], dict[str, Any], Path]:
    """Load and validate one self-contained evaluation task.

    A task deliberately contains multiple ``evaluation_models`` but exactly
    one ``judge_model``. Model concurrency belongs to each model; input, output,
    and host-side execution controls belong to the task. This keeps a run
    reproducible from one config file and prevents a Judge from being mistaken
    for a model under test.
    """
    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        raise RuntimeError("evaluation task config file was not found")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("evaluation task config contains invalid JSON") from exc
    if not isinstance(raw, dict):
        raise RuntimeError("evaluation task config must be a JSON object")
    unknown = set(raw) - RUN_CONFIG_FIELDS
    if unknown:
        raise RuntimeError(
            "unknown evaluation task config field(s): " + ", ".join(sorted(unknown))
        )

    task_id = str(raw.get("id", "")).strip()
    if not task_id:
        raise RuntimeError("evaluation task config requires a non-empty id")
    input_raw = raw.get("input")
    output_raw = raw.get("output")
    execution_raw = raw.get("execution")
    evaluation_raw = raw.get("evaluation_models")
    judge_raw = raw.get("judge_model")
    for section_name, section, allowed_fields in (
        ("input", input_raw, RUN_INPUT_FIELDS),
        ("output", output_raw, RUN_OUTPUT_FIELDS),
        ("execution", execution_raw, RUN_EXECUTION_FIELDS),
    ):
        if not isinstance(section, dict):
            raise RuntimeError(f"evaluation task config requires one {section_name} object")
        section_unknown = set(section) - allowed_fields
        if section_unknown:
            raise RuntimeError(
                f"unknown evaluation task {section_name} field(s): "
                + ", ".join(sorted(section_unknown))
            )
    if not isinstance(evaluation_raw, list) or not evaluation_raw:
        raise RuntimeError("evaluation task config requires a non-empty evaluation_models list")
    if not isinstance(judge_raw, dict):
        raise RuntimeError("evaluation task config requires one judge_model object")

    def normalize(item: Any, role: str) -> dict[str, Any]:
        if not isinstance(item, dict) or not item.get("model"):
            raise RuntimeError(f"each {role} model entry requires model")
        item_unknown = set(item) - MODEL_CONFIG_FIELDS
        if item_unknown:
            raise RuntimeError(
                f"{role} model {item.get('id') or item.get('model')} has unknown field(s): "
                + ", ".join(sorted(item_unknown))
            )
        model = str(item["model"]).strip()
        model_id = str(item.get("id") or model).strip()
        if not model or not model_id:
            raise RuntimeError(f"each {role} model entry requires non-empty id and model")
        return {
            "id": model_id,
            "model": model,
            "base_url": str(item.get("base_url", "")),
            "api_key_env": str(item.get("api_key_env", "")),
            "api_key_file": str(item.get("api_key_file", "")),
            "concurrency": item.get("concurrency", args.concurrency),
        }

    evaluation_models = [normalize(item, "evaluation") for item in evaluation_raw]
    evaluation_ids = [entry["id"] for entry in evaluation_models]
    duplicates = sorted({model_id for model_id in evaluation_ids if evaluation_ids.count(model_id) > 1})
    if duplicates:
        raise RuntimeError("duplicate evaluation model id(s): " + ", ".join(duplicates))
    selected_ids = list(getattr(args, "only_model", []) or [])
    if selected_ids:
        requested = set(selected_ids)
        missing = sorted(requested - set(evaluation_ids))
        if missing:
            raise RuntimeError("unknown --only-model id(s): " + ", ".join(missing))
        evaluation_models = [entry for entry in evaluation_models if entry["id"] in requested]

    judge = normalize(judge_raw, "judge")
    evaluation_models = resolve_model_credentials(
        evaluation_models,
        args=args,
        config_dir=config_path.parent,
        role="evaluation",
        allow_global_overrides=False,
    )
    judge = resolve_model_credentials(
        [judge],
        args=args,
        config_dir=config_path.parent,
        role="judge",
        allow_global_overrides=False,
    )[0]
    data_path = str(input_raw.get("data", "")).strip()
    if not data_path:
        raise RuntimeError("evaluation task input requires a non-empty data path")
    config_limit = input_raw.get("limit", DEFAULT_LIMIT)
    if not isinstance(config_limit, int) or isinstance(config_limit, bool) or config_limit < 0:
        raise RuntimeError("evaluation task input limit must be a non-negative integer")
    output_root = str(output_raw.get("root", "")).strip()
    if not output_root:
        raise RuntimeError("evaluation task output requires a non-empty root path")
    image_pull_concurrency = execution_raw.get(
        "image_pull_concurrency", DEFAULT_IMAGE_PULL_CONCURRENCY
    )
    if (not isinstance(image_pull_concurrency, int)
            or isinstance(image_pull_concurrency, bool)
            or image_pull_concurrency < 1):
        raise RuntimeError(
            "evaluation task execution image_pull_concurrency must be a positive integer"
        )
    task_settings = {
        "data": data_path,
        "limit": config_limit,
        "output_root": output_root,
        "image_pull_concurrency": image_pull_concurrency,
    }
    return task_id, evaluation_models, judge, task_settings, config_path


def count_jsonl(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for line in path.open(encoding="utf-8") if line.strip())


def summarize_stage_outcomes(path: Path, stage: str) -> dict[str, Any]:
    """Return non-sensitive per-stage outcome counts for the run summary."""
    summary: dict[str, Any] = {"rows": 0, "parse_errors": 0}
    if not path.is_file():
        return summary

    status_counts: dict[str, int] = {}
    eval_error_counts: dict[str, int] = {}
    validation_counts: dict[str, int] = {}

    def increment(counts: dict[str, int], value: str) -> None:
        counts[value] = counts.get(value, 0) + 1

    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            summary["rows"] += 1
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                summary["parse_errors"] += 1
                continue
            if not isinstance(row, dict):
                summary["parse_errors"] += 1
                continue

            if stage in {"recorded", "potential"}:
                status = row.get("status")
                increment(
                    status_counts,
                    str(status) if status not in (None, "") else "missing",
                )
            elif stage == "judge":
                error = row.get("eval_error")
                increment(eval_error_counts, str(error) if error not in (None, "") else "none")
                validated = row.get("all_effective_bugs_validated_by_f2p")
                if isinstance(validated, bool):
                    increment(validation_counts, str(validated).lower())
                else:
                    increment(validation_counts, "missing")

    if status_counts:
        summary["status_counts"] = dict(sorted(status_counts.items()))
    if eval_error_counts:
        summary["eval_error_counts"] = dict(sorted(eval_error_counts.items()))
    if validation_counts:
        summary["all_effective_bugs_validated_by_f2p"] = dict(sorted(validation_counts.items()))
    return summary


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def validate_bridge_bundle(project_root: Path, image_report: Path) -> None:
    """Ensure every pulled image architecture has a bundled executable bridge."""
    report = read_json(image_report)
    if report is None or not isinstance(report.get("results"), list):
        raise RuntimeError("Docker image preflight report is missing or invalid")
    architectures = {
        item.get("architecture")
        for item in report["results"]
        if isinstance(item, dict) and item.get("status") != "failed"
    }
    bridges: dict[str, str] = {}
    for architecture in sorted(architectures):
        if architecture not in {"amd64", "arm64"}:
            raise RuntimeError("Docker image preflight reported an unsupported architecture")
        relative = Path("active_swe") / "bin" / f"linux-{architecture}" / "active-swe-api-socket-bridge"
        bridge = project_root / relative
        if not bridge.is_file() or not os.access(bridge, os.X_OK):
            raise RuntimeError(f"missing executable Recorded/Potential bridge for {architecture}")
        bridges[architecture] = relative.as_posix()
    report["bridges"] = bridges
    image_report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def make_env(entry: dict[str, Any], args: argparse.Namespace) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "MODEL": entry["model"],
        "BASE_URL": entry["base_url"],
        "API_KEY": entry["api_key"],
        "TOOLS_DIR": args.tools_dir,
        "CONCURRENCY": str(entry["concurrency"]),
        "ALLOW_NETWORK": "1" if args.allow_network else "0",
        "RESUME": "1" if args.resume else "0",
        "IMAGE_PULL_CONCURRENCY": str(args.image_pull_concurrency),
    })
    return env


def run_model(
    entry: dict[str, Any],
    judge_entry: dict[str, Any],
    *,
    args: argparse.Namespace,
    project_root: Path,
    data: Path,
    run_root: Path,
    output_slug: str,
) -> dict[str, Any]:
    model_root = run_root / "results" / output_slug
    work_root = run_root / "traces" / output_slug
    full = model_root / "full"
    log = model_root / "run.log"
    pid_file = model_root / "run.pid"
    model_root.mkdir(parents=True, exist_ok=True)
    evaluation_env = make_env(entry, args)
    judge_env = make_env(judge_entry, args)
    # Keep API_KEY in the environment, not in the command line or summary.
    result: dict[str, Any] = {
        "id": entry["id"],
        "model": entry["model"],
        "output_slug": output_slug,
        "concurrency": entry["concurrency"],
        "judge": {
            "id": judge_entry["id"],
            "model": judge_entry["model"],
            "concurrency": judge_entry["concurrency"],
        },
        "full": {},
    }

    if (full / "metrics.json").is_file() and not args.force:
        result["status"] = "already_complete"
        result["metrics_path"] = str((full / "metrics.json").relative_to(run_root))
        result["metrics"] = read_json(full / "metrics.json")
        return result

    def execute(outdir: Path, workdir: Path, limit: int) -> tuple[int, dict[str, Any]]:
        outdir.mkdir(parents=True, exist_ok=True)
        workdir.mkdir(parents=True, exist_ok=True)
        data_arg = relative_cli_path(data, project_root)
        recorded = outdir / "recorded.jsonl"
        potential = outdir / "potential.jsonl"
        judge = outdir / "judge.jsonl"
        metrics = outdir / "metrics.json"

        evaluation_common = [
            "--concurrency", str(entry["concurrency"]),
            "--max-turns", str(args.max_turns),
            "--claude-timeout-seconds", str(args.claude_timeout_seconds),
            "--limit", str(limit),
            "--model", entry["model"],
        ]
        judge_common = [
            "--concurrency", str(judge_entry["concurrency"]),
            "--max-turns", str(args.max_turns),
            "--claude-timeout-seconds", str(args.claude_timeout_seconds),
            "--limit", str(limit),
            "--model", judge_entry["model"],
        ]
        recorded_cmd = [
            sys.executable, "-m", "active_swe.run_recorded",
            "--input", data_arg,
            "--output", relative_cli_path(recorded, project_root),
            "--workdir", relative_cli_path(workdir / "recorded", project_root),
            *evaluation_common,
        ]
        potential_cmd = [
            sys.executable, "-m", "active_swe.run_potential",
            "--input", data_arg,
            "--result", relative_cli_path(recorded, project_root),
            "--output", relative_cli_path(potential, project_root),
            "--workdir", relative_cli_path(workdir / "potential", project_root),
            *evaluation_common,
        ]
        for command in (recorded_cmd, potential_cmd):
            if args.resume:
                command.append("--resume")
            if args.keep_original_git:
                command.append("--keep-original-git")
            if args.allow_network:
                command.append("--allow-network")

        validate_cmd = [
            sys.executable,
            "scripts/validate_potential_for_judge.py",
            relative_cli_path(potential, project_root),
            "--output",
            relative_cli_path(outdir / "potential_for_judge_validation.json", project_root),
        ]
        judge_cmd = [
            sys.executable, "-m", "active_swe.run_judge",
            "--input", relative_cli_path(potential, project_root),
            "--input-data", data_arg,
            "--output", relative_cli_path(judge, project_root),
            "--workdir", relative_cli_path(workdir / "judge", project_root),
            *judge_common,
            "--allow-network",
        ]
        if args.resume:
            judge_cmd.append("--resume")
        metrics_cmd = [
            sys.executable, "scripts/compute_metrics.py",
            "--input", data_arg,
            "--recorded", relative_cli_path(recorded, project_root),
            "--potential", relative_cli_path(potential, project_root),
            "--judge", relative_cli_path(judge, project_root),
            "--output", relative_cli_path(metrics, project_root),
            "--table",
        ]

        started = time.time()
        code = 0
        failed_stage = ""
        commands = [
            ("recorded", recorded_cmd, not args.allow_network, evaluation_env),
            ("potential", potential_cmd, not args.allow_network, evaluation_env),
            ("potential_validation", validate_cmd, False, evaluation_env),
            ("judge", judge_cmd, False, judge_env),
            ("metrics", metrics_cmd, False, evaluation_env),
        ]
        for stage, command, needs_tunnel, command_env in commands:
            if needs_tunnel:
                command = ["bash", "scripts/with_api_tunnel.sh", "--", *command]
            code = run_command(
                command,
                cwd=project_root,
                env=command_env,
                log=log,
                pid_file=pid_file,
                dry_run=args.dry_run,
            )
            if code:
                failed_stage = stage
                break
        stage_paths = {
            "recorded": outdir / "recorded.jsonl",
            "potential": outdir / "potential.jsonl",
            "judge": outdir / "judge.jsonl",
            "metrics": outdir / "metrics.json",
        }
        info: dict[str, Any] = {
            "exit_code": code,
            "failed_stage": failed_stage,
            "elapsed_seconds": round(time.time() - started, 1),
            "rows": {name: count_jsonl(path) for name, path in stage_paths.items() if path.suffix == ".jsonl"},
            "stage_outcomes": {
                name: summarize_stage_outcomes(path, name)
                for name, path in stage_paths.items()
                if path.suffix == ".jsonl"
            },
            "files": {
                name: str(path.relative_to(run_root))
                for name, path in stage_paths.items()
                if path.exists()
            },
            "metrics": read_json(stage_paths["metrics"]),
        }
        return code, info

    if args.smoke:
        smoke = model_root / "smoke"
        smoke_code, smoke_info = execute(smoke, work_root / "smoke", 5)
        result["smoke"] = smoke_info
        expected_smoke = [smoke / name for name in ("recorded.jsonl", "potential.jsonl", "judge.jsonl", "metrics.json")]
        if smoke_code != 0 or (not args.dry_run and not all(path.is_file() for path in expected_smoke)):
            result["status"] = "smoke_failed"
            return result

    full_code, full_info = execute(full, work_root / "full", args.limit)
    result["full"] = full_info
    result["metrics_path"] = str((full / "metrics.json").relative_to(run_root))
    result["status"] = "ok" if full_code == 0 else "full_failed"
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run one self-contained Active-SWE task: multiple evaluation models, "
            "exactly one Judge, input, execution controls, and task-scoped output."
        )
    )
    parser.add_argument("--project-root", default="")
    parser.add_argument(
        "--config",
        default="",
        help=(
            "Self-contained task JSON containing id, input, output, execution, "
            "evaluation_models, and judge_model (default: config/evaluation.json "
            "when present)."
        ),
    )
    parser.add_argument("--data", default="", help="Override input.data from the task config.")
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--data-file", default=DEFAULT_DATA_FILE)
    parser.add_argument("--models", default="", help="Comma-separated model names")
    parser.add_argument("--model", default="", help="Single model name")
    parser.add_argument(
        "--evaluation-config",
        "--model-config",
        dest="evaluation_config",
        default="",
        help=(
            "JSON list of models being evaluated (legacy alias: --model-config; "
            "default: config/evaluation/models.json when present)"
        ),
    )
    parser.add_argument(
        "--judge-config",
        default="",
        help="JSON list of judge models (default: config/judge/models.json when present)",
    )
    parser.add_argument(
        "--judge-model",
        default="",
        metavar="ID",
        help="Judge model id; required when the judge config contains multiple models.",
    )
    parser.add_argument(
        "--env-file",
        default="",
        help=(
            "Dotenv file supplying model credential variables; relative paths resolve "
            "from the project root (default: config/.env)"
        ),
    )
    parser.add_argument(
        "--only-model",
        action="append",
        default=[],
        metavar="ID",
        help="Run only this model config id; repeat to select multiple ids.",
    )
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="")
    parser.add_argument(
        "--api-key-file",
        default="",
        help="Read the API key from a local file; the value is never logged.",
    )
    parser.add_argument(
        "--tools-dir",
        default=os.environ.get("TOOLS_DIR", os.environ.get("CLAUDE_TOOLS_DIR", "")),
    )
    parser.add_argument(
        "--run-root",
        default="",
        help="Override the complete generated run directory, not only output.root.",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Override input.limit from the task config."
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run an additional five-row smoke flow before the requested full run (default: disabled).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_SAMPLE_CONCURRENCY,
        help="Fallback task concurrency for models without a config value (default: 4).",
    )
    parser.add_argument("--max-turns", type=int, default=300,
                        help="Maximum Claude Code turns per task (default: 300).")
    parser.add_argument("--claude-timeout-seconds", type=int, default=5400,
                        help="Maximum Claude Code wall time per task (default: 5400 / 90 min).")
    parser.add_argument(
        "--image-pull-concurrency",
        type=int,
        default=None,
        help="Override execution.image_pull_concurrency from the task config.",
    )
    parser.add_argument(
        "--auto-install-claude",
        action=argparse.BooleanOptionalAction,
        default=env_bool("ACTIVE_SWE_AUTO_INSTALL_CLAUDE", False),
        help="Install a missing Claude Code CLI below ./.tools (default: disabled).",
    )
    parser.add_argument(
        "--auto-install-docker",
        action=argparse.BooleanOptionalAction,
        default=env_bool("ACTIVE_SWE_AUTO_INSTALL_DOCKER", False),
        help="Attempt host Docker package/service setup when Docker is missing (default: disabled).",
    )
    parser.add_argument(
        "--allow-network",
        action=argparse.BooleanOptionalAction,
        default=env_bool("ALLOW_NETWORK", False),
        help="Use unrestricted Recorded/Potential networking for local debugging (default: disabled).",
    )
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Resume an interrupted run by skipping existing result rows (default: disabled).",
    )
    parser.add_argument("--force", action="store_true", help="Re-run a model even if metrics.json exists")
    parser.add_argument("--skip-install", action="store_true")
    parser.add_argument("--skip-pull", action="store_true")
    parser.add_argument("--keep-original-git", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Print and validate orchestration without running commands")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if (args.concurrency < 1 or args.max_turns < 1 or args.claude_timeout_seconds < 1):
        raise RuntimeError("concurrency values must be positive")
    if args.limit is not None and args.limit < 0:
        raise RuntimeError("limit must be non-negative")
    project_root = resolve_project_root(args.project_root or None)
    env_file = resolve_project_file(project_root, args.env_file, DEFAULT_ENV_FILE)
    load_project_env(env_file)

    if args.config:
        run_config = Path(args.config).expanduser()
        if not run_config.is_absolute():
            run_config = project_root / run_config
        args.config = str(run_config.resolve())
    else:
        default_run_config = project_root / DEFAULT_RUN_CONFIG
        if default_run_config.is_file():
            args.config = str(default_run_config.resolve())

    task_id = ""
    task_config_path: Path | None = None
    task_output_root = ""
    if args.config:
        conflicting = []
        if args.evaluation_config:
            conflicting.append("--evaluation-config")
        if args.judge_config:
            conflicting.append("--judge-config")
        if args.judge_model:
            conflicting.append("--judge-model")
        if args.models or args.model:
            conflicting.append("--models/--model")
        if conflicting:
            raise RuntimeError("--config cannot be combined with " + ", ".join(conflicting))
        task_id, models, judge, task_settings, task_config_path = load_run_config(args)
        if not args.data:
            args.data = task_settings["data"]
        if args.limit is None:
            args.limit = task_settings["limit"]
        if args.image_pull_concurrency is None:
            args.image_pull_concurrency = task_settings["image_pull_concurrency"]
        task_output_root = task_settings["output_root"]
    else:
        if args.evaluation_config:
            evaluation_config = Path(args.evaluation_config).expanduser()
            if not evaluation_config.is_absolute():
                evaluation_config = project_root / evaluation_config
            args.evaluation_config = str(evaluation_config.resolve())
        elif not (args.models or args.model or os.environ.get("MODELS") or os.environ.get("MODEL")):
            default_evaluation_config = project_root / DEFAULT_EVALUATION_CONFIG
            if default_evaluation_config.is_file():
                args.evaluation_config = str(default_evaluation_config.resolve())

        if args.judge_config:
            judge_config = Path(args.judge_config).expanduser()
            if not judge_config.is_absolute():
                judge_config = project_root / judge_config
            args.judge_config = str(judge_config.resolve())
        else:
            default_judge_config = project_root / DEFAULT_JUDGE_CONFIG
            if default_judge_config.is_file():
                args.judge_config = str(default_judge_config.resolve())
        if args.limit is None:
            args.limit = DEFAULT_LIMIT
        if args.image_pull_concurrency is None:
            args.image_pull_concurrency = DEFAULT_IMAGE_PULL_CONCURRENCY
        models = load_models(args)
        judge = load_judge(args)

    if args.image_pull_concurrency < 1:
        raise RuntimeError("image pull concurrency must be positive")

    requested_run_root = Path(
        args.run_root
        or os.environ.get("ACTIVE_SWE_RUN_ROOT", "")
        or (
            Path(task_output_root or "./runs") / slug(task_id) / now_tag()
            if task_id
            else Path("./runs") / now_tag()
        )
    ).expanduser()
    if not requested_run_root.is_absolute():
        requested_run_root = project_root / requested_run_root
    run_root = requested_run_root.resolve()
    input_dir = run_root / "inputs"
    run_root.mkdir(parents=True, exist_ok=True)

    if task_id:
        print(
            f"[PLAN] evaluation task id={task_id}; evaluation models={len(models)}; "
            f"output={run_root}"
        )

    # Model credentials were validated before package installation, dataset
    # download, or image pulls perform expensive work.
    for entry in models:
        concurrency = entry["concurrency"]
        print(
            f"[PLAN] model id={entry['id']} tasks={concurrency}; "
            f"container peak limits={concurrency * CONTAINER_CPU_LIMIT} CPU/"
            f"{concurrency * CONTAINER_MEMORY_GIB} GiB"
        )
    print(
        f"[PLAN] judge id={judge['id']} tasks={judge['concurrency']}; "
        f"container peak limits={judge['concurrency'] * CONTAINER_CPU_LIMIT} CPU/"
        f"{judge['concurrency'] * CONTAINER_MEMORY_GIB} GiB"
    )
    args.tools_dir = ensure_claude_tools(
        project_root, args.tools_dir, args.auto_install_claude, args.dry_run
    )
    if not args.tools_dir:
        raise RuntimeError(
            "Claude Code binary not found; set TOOLS_DIR or CLAUDE_TOOLS_DIR "
            "to a directory containing executable claude"
        )
    tools_path = Path(args.tools_dir)
    tools_binary = next(
        (tools_path / name for name in ("claude", "claude.exe")
         if (tools_path / name).is_file() and os.access(tools_path / name, os.X_OK)),
        None,
    )
    if not args.dry_run and tools_binary is None:
        raise RuntimeError("Claude binary is not executable in the selected tools directory")
    ensure_docker(args.auto_install_docker, args.dry_run)
    validate_python_sources(project_root)

    if not args.skip_install:
        code = run_command(
            [sys.executable, "-m", "pip", "install", "-e", "."],
            cwd=project_root,
            dry_run=args.dry_run,
        )
        if code:
            raise RuntimeError("project installation failed")
    data = Path(args.data).expanduser() if args.data else None
    if data is not None and not data.is_absolute():
        data = project_root / data
    if data is not None:
        data = data.resolve()
    if data is None:
        data = ensure_hf_file(args.dataset, args.data_file, project_root, args.dry_run)
    if args.dry_run and not data.is_file():
        print(f"[DRY-RUN] data would be downloaded to {args.data_file}")
        print("[DRY-RUN] rerun without --dry-run to download, validate, pull images, and start stages")
        return 0
    data = normalize_data_file(data, data.parent)
    if not args.dry_run and (not data.is_file() or data.stat().st_size == 0):
        raise RuntimeError("data file is missing or empty")
    selected = materialize_run_input(data, input_dir / "input.jsonl", args.limit)

    preflight = run_root / "traces" / "preflight"
    preflight.mkdir(parents=True, exist_ok=True)
    code = run_command(
        [
            sys.executable,
            "scripts/validate_data.py",
            relative_cli_path(selected, project_root),
            "--output",
            relative_cli_path(preflight / "data_validation.json", project_root),
        ],
        cwd=project_root,
        dry_run=args.dry_run,
    )
    if code:
        raise RuntimeError("data validation failed")
    if not args.skip_pull:
        image_report = preflight / "docker_images.json"
        code = run_command(
            [
                "bash",
                "scripts/download_images.sh",
                relative_cli_path(selected, project_root),
                str(args.image_pull_concurrency),
                "0",
                relative_cli_path(image_report, project_root),
            ],
            cwd=project_root,
            dry_run=args.dry_run,
        )
        if code:
            raise RuntimeError("one or more referenced Docker images failed to pull")
        if not args.dry_run:
            validate_bridge_bundle(project_root, image_report)

    used: set[str] = set()
    jobs = [(entry, unique_slug(entry["id"], used)) for entry in models]
    summary: dict[str, Any] = {
        "evaluation_id": task_id or None,
        "config_sha256": sha256(task_config_path) if task_config_path else None,
        "data_sha256": sha256(selected),
        "input_rows": count_jsonl(selected),
        "limit": args.limit,
        "smoke": args.smoke,
        "default_concurrency": args.concurrency,
        "max_turns": args.max_turns,
        "claude_timeout_seconds": args.claude_timeout_seconds,
        "allow_network": args.allow_network,
        "image_pull_concurrency": args.image_pull_concurrency,
        "image_report": "traces/preflight/docker_images.json" if not args.skip_pull else None,
        "judge": {
            "id": judge["id"],
            "model": judge["model"],
            "concurrency": judge["concurrency"],
        },
        "evaluation_models": [],
        "started_at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    results = [
        run_model(
            entry,
            judge,
            args=args,
            project_root=project_root,
            data=selected,
            run_root=run_root,
            output_slug=output_slug,
        )
        for entry, output_slug in jobs
    ]
    summary["evaluation_models"] = results
    summary["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
    summary_path = run_root / "results" / "summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(
        {"summary": "results/summary.json", "evaluation_models": results},
        ensure_ascii=False,
        indent=2,
    ))
    return 0 if all(item.get("status") in ("ok", "already_complete") for item in results) else 1


def cli() -> int:
    try:
        return main()
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
