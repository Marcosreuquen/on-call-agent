import ast
import asyncio
import difflib
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from app.config.settings import BOOKING, Settings
from app.domain.incidents import Blocked, Fix, Reproduction
from app.observability.redaction import redact

SOURCE = "app/main.py"
REGRESSION = "tests/test_oncall_timeout.py"
# Ignore pytest configuration inherited from the host monorepo.
TEST_PREFIX = ("-m", "pytest", "-c", "/dev/null", "--rootdir=.", "-q", "-p", "no:cacheprovider")
TIMEOUT_DETAIL = "Booking provider timed out"
BASELINE_MARKER = "timeout_http_status: expected 504, got 500"


@dataclass
class TestResult:
    stage: str
    command: list[str]
    backend: str
    exit_code: int
    output: str

    def public(self):
        return asdict(self)


def snapshot(root: Path) -> dict[str, str]:
    files = {}
    for dirname in ("app", "tests"):
        directory = root / dirname
        if directory.is_symlink() or not directory.is_dir():
            raise Blocked("The Booking snapshot requires real app and tests directories.")
        for path in sorted(directory.glob("*.py")):
            if path.is_symlink() or not path.is_file():
                raise Blocked("The Booking snapshot contains a file outside the supported layout.")
            files[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8")
    return files


def copy_snapshot(root: Path, files: dict[str, str]):
    for name, contents in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        path.chmod(0o644)
        path.parent.chmod(0o755)


def add_regression(root: Path, plan: Reproduction):
    path = root / REGRESSION
    if path.exists():
        raise Blocked("The reserved regression test already exists in the source snapshot.")
    path.write_text(
        "from fastapi.testclient import TestClient\n\n"
        "from app.main import app\n\n\n"
        "def test_provider_timeout_returns_public_error():\n"
        "    client = TestClient(app, raise_server_exceptions=False)\n"
        f'    response = client.post("/bookings", json={{"reference": {plan.reference!r}}})\n'
        f"    assert response.status_code == {plan.expected_status}, (\n"
        f'        f"timeout_http_status: expected {plan.expected_status}, got {{response.status_code}}"\n'
        "    )\n"
        f'    assert response.json() == {{"detail": {TIMEOUT_DETAIL!r}}}\n',
        encoding="utf-8",
    )
    path.chmod(0o644)


def _validate_timeout_handler(original: str, proposed: str):
    try:
        before, after = ast.parse(original), ast.parse(proposed)
    except SyntaxError:
        raise Blocked("The model proposed invalid Python.") from None

    def normalize(tree):
        for entry in tree.body:
            if isinstance(entry, ast.ImportFrom):
                optional = {"fastapi": "HTTPException", "provider": "ProviderTimeout"}.get(entry.module)
                if entry.level == int(entry.module == "provider"):
                    entry.names = [alias for alias in entry.names
                                   if (alias.name, alias.asname) != (optional, None)]
        endpoint = next((entry for entry in tree.body
                         if isinstance(entry, ast.FunctionDef) and entry.name == "create_booking"), None)
        if endpoint is None:
            raise Blocked("The booking endpoint must be preserved.")
        body, endpoint.body = endpoint.body, []
        return ast.dump(tree), body

    def shape(body: list[ast.stmt]):
        return ast.dump(ast.Module(body=body, type_ignores=[]))

    old_tree, old_body = normalize(before)
    new_tree, new_body = normalize(after)
    expected = ast.parse(
        "try:\n"
        "    return reserve(booking.reference)\n"
        "except ProviderTimeout:\n"
        f"    raise HTTPException(status_code=504, detail={TIMEOUT_DETAIL!r}) from None\n"
    ).body
    if (old_tree != new_tree or shape(old_body) != shape(expected[0].body)
            or shape(new_body) != shape(expected)):
        raise Blocked("Only the approved ProviderTimeout handler is permitted on the booking route.")

    tree = ast.parse(proposed)
    imports = {(entry.level, entry.module, alias.name, alias.asname)
               for entry in tree.body if isinstance(entry, ast.ImportFrom) for alias in entry.names}
    required = {(0, "fastapi", "HTTPException", None), (1, "provider", "ProviderTimeout", None)}
    if not required <= imports:
        raise Blocked("The timeout handler requires HTTPException and ProviderTimeout imports.")


def apply_fix(root: Path, original: dict[str, str], fix: Fix, max_files: int):
    paths = [entry.path for entry in fix.files]
    if paths != [SOURCE] or len(paths) + 1 > max_files:
        raise Blocked("Change exceeds the permitted files or file budget.")
    content = fix.files[0].content
    if redact(content) != content:
        raise Blocked("Potential sensitive content in the proposed file.")
    _validate_timeout_handler(original[SOURCE], content)
    (root / SOURCE).write_text(content.rstrip() + "\n", encoding="utf-8")


def changes(root: Path, before: dict[str, str]):
    after = snapshot(root)
    modified = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if set(modified) != {SOURCE, REGRESSION}:
        raise Blocked("Validated snapshot has an unexpected set of changes.")
    diff = "".join(
        line for name in modified for line in difflib.unified_diff(
            before.get(name, "").splitlines(keepends=True), after[name].splitlines(keepends=True),
            fromfile=f"a/{name}" if name in before else "/dev/null", tofile=f"b/{name}",
        )
    )
    return modified, diff, {name: after[name] for name in modified}


async def _container_cleanup(name: str, docker: str, env):
    cleanup = await asyncio.create_subprocess_exec(
        docker, "rm", "-f", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        await asyncio.wait_for(cleanup.wait(), timeout=3)
    except TimeoutError:
        if cleanup.returncode is None:
            cleanup.kill()
        await cleanup.wait()


def sandbox_mount_source(root: Path, settings: Settings) -> Path:
    if settings.sandbox_mount_root is None:
        return root
    if not settings.sandbox_mount_root.is_absolute():
        raise Blocked("The dedicated Docker daemon requires an absolute sandbox mount root.")
    try:
        relative = root.resolve().relative_to(settings.data.resolve())
    except ValueError:
        raise Blocked("The sandbox snapshot is outside the configured worker data directory.") from None
    return settings.sandbox_mount_root / relative


async def run_tests(root: Path, settings: Settings, stage: str, seconds: float,
                    execution_id: str) -> TestResult:
    args = [*TEST_PREFIX, REGRESSION if stage in {"baseline", "regression"} else "tests"]
    env = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "PYTHONUTF8": "1"}
    container_name = None
    if settings.mode == "connected":
        docker = shutil.which("docker")
        if docker is None:
            raise Blocked("Connected mode requires Docker and a prebuilt sandbox image.")
        root.chmod(0o755)
        container_name = f"oncall-{execution_id[:12]}-{uuid4().hex[:10]}"
        host_env = {key: os.environ[key] for key in ("HOME", "PATH", "DOCKER_HOST", "DOCKER_CONTEXT",
                                             "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")
                    if key in os.environ}
        source = sandbox_mount_source(root, settings)
        if "," in str(source):
            raise Blocked("The Docker sandbox mount path cannot contain commas.")
        cmd = [docker, "run", "--rm", "--name", container_name, "--pull=never", "--network=none",
               "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
               "--cpus=1", "--memory=256m", "--pids-limit=48", "--workdir=/work", "--init",
               "--tmpfs=/tmp:rw,noexec,nosuid,size=16m", "--env=PYTHONDONTWRITEBYTECODE=1",
               "--env=PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
               "--mount", f"type=bind,source={source},target=/work,readonly",
               "--entrypoint=/usr/bin/timeout", settings.sandbox_image, "--kill-after=2s",
               f"{seconds:.3f}s", "python", *args]
        backend, env = "docker_no_network", host_env
    else:
        if set(snapshot(root)) != set(snapshot(BOOKING)) | {REGRESSION}:
            raise Blocked("Unexpected files in local demo snapshot.")
        cmd, backend = [sys.executable, *args], "trusted_demo_host"

    process = await asyncio.create_subprocess_exec(
        *cmd, cwd=root, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with asyncio.timeout(seconds + (0.5 if container_name else 0)):
            output, _ = await process.communicate()
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.communicate()
        if container_name:
            await _container_cleanup(container_name, docker, env)
        raise
    text = redact(output.decode("utf-8", "replace").replace(str(root), "<sandbox>"))[-4500:]
    if container_name and process.returncode in {124, 125, 126, 127, 137}:
        raise Blocked(f"Docker sandbox could not complete tests (exit {process.returncode}). "
                      "Check the daemon, local image, permissions and resource limits.")
    return TestResult(stage, ["python", *args], backend, process.returncode, text)
