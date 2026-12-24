"""Container and namespace isolation for candidate execution.

This module closes the one item that has sat in "Still not fixed" in every
release notes section since 0.2.2:

    Candidates still share the filesystem, network, and user account with the
    runner. The environment allowlist withholds credentials; it is not a
    sandbox. Container/VM isolation remains the production-readiness blocker.

``execute._env_for`` withholds credentials by allowlist. That is a real defence
and it is not a boundary. A candidate test is model-written code chosen, in the
adversarial case, by whoever opened the pull request (premortem Defect 66: the
PR body reaches the generator prompt). Denylisting AST nodes in ``safety.py``
is, in that file's own words, a speed bump. The only version of this that holds
is to run the candidate somewhere it cannot reach the network, cannot write
outside the checkout, and cannot escalate.

Three backends, tried in this order:

``docker`` / ``podman``
    A container with ``--network none``, a read-only root filesystem, all
    capabilities dropped, ``no-new-privileges``, a pids limit, a memory limit,
    and exactly one writable bind: the checkout itself. Podman is preferred
    when both are present because rootless is the default there.

``bubblewrap``
    Unprivileged Linux namespaces. No daemon, no image pull, available on most
    CI images and in most hardened environments. Weaker than a container on
    filesystem confinement (the host root is bind-mounted read-only so the
    interpreter and its standard library remain reachable) and equally strong
    on the part that matters most, which is network egress.

``none``
    Direct execution, exactly as before this module existed.

The mode is chosen by configuration and the default is deliberately ``auto``:
isolate when a backend is available, fall back with a recorded warning when it
is not. ``required`` is the setting for running against untrusted pull requests
and it fails closed - if no backend is usable the run raises rather than
quietly degrading, because a sandbox that silently is not there is worse than
no sandbox at all. That is the same failure shape as Defect 22 (a failure to
measure reading as "nothing to do") and Defect 43 (an error and an empty result
sharing one return value), and it is the mistake this project keeps finding in
itself. It is not repeated here.

One rule governs every decision below: **isolation must never manufacture a
verdict.** A candidate that cannot start inside the sandbox is a NOTRUN, never
a FAIL. If the oracle's "fails on head" could be satisfied by the sandbox
refusing to launch the interpreter, then every sandbox misconfiguration would
read as a caught regression, and the product would be lying in the one direction
that matters. ``probe_backend`` exists to make that distinguishable before any
candidate runs.

Defects 72 and 73 below were both found by this repository's own CI, on the
only runners in the matrix that have a container engine installed. Seven jobs
were green because they never took the container path at all.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .config import DEFAULT_SANDBOX_IMAGE
from .diff import git_env

__all__ = [
    "SandboxUnavailable", "SandboxPlan", "detect_backend", "probe_backend",
    "plan", "MODES", "DEFAULT_IMAGE",
    "validate_image_ref", "load_runtime_image", "image_digest",
]

MODES = ("auto", "required", "off")

# A stock slim image. Chosen because it is small, it is official, and it has no
# third-party packages in it - the candidate is supposed to import the repository
# under test and the standard library, and nothing else. Overridable, because a
# repository whose tests need compiled extensions will need its own image.
DEFAULT_IMAGE = DEFAULT_SANDBOX_IMAGE
logger = logging.getLogger("jittest.sandbox")

# Ceilings, not targets. A candidate that needs more than this is not a unit
# test; a candidate that tries to exceed it is trying to hurt the runner.
_MEMORY = "2g"
_PIDS = "256"

# Where jittest itself lives on the host. A candidate is executed by
# jittest._minirunner (or by the vendored pytest shim), so this directory is on
# the candidate's PYTHONPATH. Inside a container it is not, unless it is mounted
# - which is Defect 72, found by this project's own CI on the only runner in the
# matrix that has a container engine installed.
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE_MOUNT = "/opt/jittest"


class SandboxUnavailable(RuntimeError):
    """No usable isolation backend, and the configuration requires one.

    Raised only in ``required`` mode. In ``auto`` mode the absence of a backend
    is a recorded warning, not an error.
    """


@dataclass
class SandboxPlan:
    """How a candidate will actually be executed.

    ``backend`` is what was selected. ``notes`` explains why, in a sentence fit
    to appear in a report - a user who believes their candidates are contained
    when they are not has been actively misled, so the fallback is always
    stated rather than merely implied by its absence.
    """
    backend: str = "none"
    image: str = DEFAULT_IMAGE
    notes: list[str] = field(default_factory=list)
    mode: str = "auto"
    # Option C (docs/RUNTIME-IMAGES.md). ``runtime_image`` is the digest-pinned
    # trusted image the maintainer declared on the base branch, or "" when the
    # run is under the stdlib-only Option-D contract. ``image_digest`` is the
    # digest the local engine actually reports for the image that will run -
    # "" means "unknown here", never "trusted".
    runtime_image: str = ""
    image_digest: str = ""

    @property
    def isolated(self) -> bool:
        return self.backend != "none"

    @property
    def network_denied(self) -> bool:
        """True only when egress is actually blocked by the backend."""
        return self.backend in ("docker", "podman", "bubblewrap")

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "backend": self.backend,
            "image": self.image if self.backend in ("docker", "podman") else None,
            "isolated": self.isolated,
            "network_denied": self.network_denied,
            "notes": list(self.notes),
            "runtime_image": self.runtime_image,
            "image_digest": self.image_digest,
        }


def _usable(binary: str, args: list[str]) -> bool:
    """Is this binary present and does it actually answer?

    ``shutil.which`` is not enough. A Docker CLI with no reachable daemon is on
    PATH and exits non-zero on every command, which is exactly the shape that
    would turn "isolated" into "every candidate fails to start" - and therefore,
    without the NOTRUN rule in this module's docstring, into fabricated catches.
    """
    if not shutil.which(binary):
        return False
    try:
        proc = subprocess.run(
            [binary, *args], capture_output=True, text=True,
            errors="replace", timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _bwrap_usable() -> bool:
    """Is bwrap present and capable of unsharing user namespaces?"""
    if not shutil.which("bwrap"):
        return False
    try:
        proc = subprocess.run(
            ["bwrap", "--unshare-user", "--uid", "65534", "--gid", "65534", "true"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_backend(preferred: str = "") -> str:
    """Return the best available backend name, or ``"none"``.

    Podman before Docker: rootless is podman's default, so the same command
    yields a stronger result there. ``preferred`` pins one backend for testing
    and for users who have both and want the other.
    """
    env_backend = os.getenv("JITTEST_SANDBOX_BACKEND", "").strip().lower()
    if env_backend == "none":
        return "none"

    if not preferred:
        preferred = env_backend

    candidates = ["podman", "docker", "bubblewrap"]
    if preferred:
        if preferred not in candidates:
            return "none"
        candidates = [preferred]

    for name in candidates:
        if name in ("podman", "docker") and _usable(name, ["info", "--format", "{{.ID}}"]):
            return name
        if name == "bubblewrap" and _bwrap_usable():
            return "bubblewrap"
    return "none"


def _image_present(backend: str, image: str) -> bool:
    """Is the image already in the local store? Never pulls."""
    return _usable(backend, ["image", "inspect", image])


def probe_backend(backend: str, image: str = DEFAULT_IMAGE) -> tuple[bool, str]:
    """Run a trivial command through the backend and confirm it succeeds.

    This is the guard against the failure mode named in the module docstring.
    Detection proves a binary answers; it does not prove a container can start,
    that the image is present, or that the kernel permits unprivileged user
    namespaces. Without this probe, all of those arrive later disguised as
    candidate failures, and a candidate failure on head is half of a catch.

    Returns ``(ok, detail)``. ``detail`` is empty on success.
    """
    if backend == "none":
        return True, ""

    if backend == "bubblewrap":
        import tempfile
        try:
            with tempfile.TemporaryDirectory(prefix="jittest-probe-") as pdir:
                pw = Path(pdir)
                cmd = _wrap_bwrap([_host_python(), "-c", "print('jittest-sandbox-ok')"], pw, {"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
                proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=5)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    return False, f"bubblewrap probe exited {proc.returncode}: " + (
                        detail[-1] if detail else "no output")
                if "jittest-sandbox-ok" not in proc.stdout:
                    return False, "bubblewrap probe produced no confirmation"
                return True, ""
        except subprocess.TimeoutExpired:
            return False, "bubblewrap probe timed out"
        except OSError as exc:
            return False, f"bubblewrap probe could not start: {exc}"

    if not _image_present(backend, image):
        return (
            False,
            f"{backend} image {image!r} is not present locally; run "
            f"'{backend} pull {image}' first",
        )

    argv = _probe_argv(backend, image)
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=20,
        )
    except subprocess.TimeoutExpired:
        return False, f"{backend} probe timed out"
    except OSError as exc:
        return False, f"{backend} probe could not start: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, f"{backend} probe exited {proc.returncode}: " + (
            detail[-1] if detail else "no output")
    if "jittest-sandbox-ok" not in proc.stdout:
        return False, f"{backend} probe produced no confirmation"
    return True, ""


def _container_user_args() -> list[str]:
    if sys.platform != "win32":
        uid = os.getuid()
        gid = os.getgid()
        if uid == 0:
            return ["--user", "65534:65534"]
        return ["-u", f"{uid}:{gid}"]
    return ["--user", "65534:65534"]


def _probe_argv(backend: str, image: str) -> list[str]:
    marker = "print('jittest-sandbox-ok')"
    if backend in ("docker", "podman"):
        return [
            backend, "run", "--rm", "--pull=never",
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", "256m",
            "--pids-limit", "64",
            *_container_user_args(),
            "--entrypoint", "", image,
            "python", "-c", marker,
        ]
    bwrap_cmd = [
        "bwrap",
        "--unshare-all",
        "--loopback",
        "--unshare-user",
        "--uid",
        "65534",
        "--gid",
        "65534",
        "--die-with-parent",
        "--new-session",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    for p in (
        "/usr", "/lib", "/lib64", "/bin",
        "/etc/alternatives", "/etc/ld.so.cache",
        "/etc/passwd", "/etc/group", "/etc/nsswitch.conf",
        "/etc/hosts", "/etc/resolv.conf", "/opt",
    ):
        if os.path.exists(p):
            bwrap_cmd.extend(["--ro-bind", p, p])
    py_host = _host_python()
    if sys.prefix and os.path.exists(sys.prefix) and not any(sys.prefix.startswith(b) for b in ("/usr", "/opt")):
        for parent in list(Path(sys.prefix).parents)[::-1]:
            if str(parent) != "/":
                bwrap_cmd.extend(["--dir", str(parent)])
        bwrap_cmd.extend(["--ro-bind", sys.prefix, sys.prefix])
    bwrap_cmd.extend(["--setenv", "PATH", os.environ.get("PATH", "/usr/bin:/bin")])
    bwrap_cmd.extend([py_host, "-c", marker])
    return bwrap_cmd


def _host_python() -> str:
    import sys
    return sys.executable or "python3"


def plan(mode: str, preferred: str = "", image: str = DEFAULT_IMAGE,
         probe: bool = True, runtime_image: str = "") -> SandboxPlan:
    """Decide how candidates will run, once per pipeline run.

    Called before any candidate executes so that a broken sandbox is a loud
    configuration error rather than a quiet run of NOTRUNs that the eval
    harness would later average into a catch rate.
    """
    mode = (mode or "auto").strip().lower()
    if mode not in MODES:
        logger.warning("Unknown sandbox mode %r; falling back to 'auto'", mode)
        mode = "auto"
    runtime_image = (runtime_image or "").strip()
    if runtime_image:
        # Option C: a digest-pinned trusted image replaces the stock image for
        # container backends. Callers validate the pin (validate_image_ref)
        # before it gets here; an unpinned ref never reaches this line.
        image = runtime_image

    if mode == "off":
        return SandboxPlan(backend="none", image=image, runtime_image=runtime_image, mode="off", notes=[
            "sandbox disabled by configuration: candidate tests share the "
            "filesystem, network and user account of this runner. Do not use "
            "this setting on pull requests from outside collaborators."])

    backend = detect_backend(preferred)
    if backend == "none":
        if mode == "required":
            raise SandboxUnavailable(
                "sandbox.mode is 'required' but no isolation backend is "
                "available. Install podman, docker or bubblewrap on this "
                "runner, or set sandbox.mode to 'auto' and accept that "
                "candidates run unconfined.")
        return SandboxPlan(backend="none", image=image, runtime_image=runtime_image, mode=mode, notes=[
            "no container or namespace backend found (looked for podman, "
            "docker, bubblewrap): candidates ran unconfined. Credentials were "
            "still withheld by the environment allowlist, but network egress "
            "and filesystem writes outside the checkout were not blocked."])

    if backend in ("docker", "podman"):
        pinned, pin_error = validate_image_ref(image)
        if not pinned:
            if mode == "required":
                raise SandboxUnavailable(
                    "sandbox.mode is 'required' but the selected container "
                    f"image is mutable: {pin_error}")
            if detect_backend("bubblewrap") == "bubblewrap":
                backend = "bubblewrap"
            else:
                return SandboxPlan(
                    backend="none",
                    image=image,
                    runtime_image=runtime_image,
                    mode=mode,
                    notes=[
                        f"{backend} image {image!r} was refused before probe "
                        "because it is not digest-pinned; candidates ran "
                        "unconfined. Configure name@sha256:<64 hex> or require "
                        "bubblewrap."
                    ],
                )

    # Defect 73. `docker run` pulls a missing image. In auto mode that turns
    # "isolate if you can" into an unannounced multi-hundred-megabyte download
    # in the middle of somebody's pull request, on a runner that may have no
    # registry access at all - and the failure would arrive disguised as
    # candidates that could not start. Auto isolates with what is already here;
    # `required` is where the user has asked for the image and a pull is the
    # expected cost of that request.
    if (mode == "auto" and backend in ("docker", "podman")
            and not _image_present(backend, image)):
        if detect_backend("bubblewrap") == "bubblewrap":
            # A namespace sandbox needs no image at all, so an absent image is
            # no reason to run unconfined when bwrap is right there.
            backend = "bubblewrap"
        else:
            return SandboxPlan(backend="none", image=image, runtime_image=runtime_image, mode=mode, notes=[
                f"{backend} is available but the image {image!r} is not "
                f"present locally; candidates ran unconfined rather than "
                f"triggering an unannounced image pull mid-run. Run "
                f"'{backend} pull {image}' once, or set sandbox mode to "
                f"'required' to accept the pull."])

    if probe:
        ok, detail = probe_backend(backend, image)
        if not ok:
            if mode == "required":
                raise SandboxUnavailable(
                    f"sandbox.mode is 'required' and {backend} is installed but "
                    f"not working: {detail}")
            return SandboxPlan(backend="none", image=image, runtime_image=runtime_image, mode=mode, notes=[
                f"{backend} was found but did not work ({detail}); candidates "
                f"ran unconfined. This is reported rather than retried because "
                f"a sandbox that fails to start makes every candidate look "
                f"like a failing test, and a failing test on head is half of "
                f"a catch."])

    note = (f"candidates executed under {backend} with network egress denied"
            if backend != "bubblewrap" else
            "candidates executed under bubblewrap namespaces with network "
            "egress denied and the host filesystem mounted read-only")
    digest = image_digest(backend, image) if backend in ("docker", "podman") else ""
    if runtime_image and backend in ("docker", "podman"):
        note += f" inside the maintainer-pinned runtime image {runtime_image}"
    elif runtime_image:
        note += (" (a runtime image was pinned but the selected backend is not a"
                 " container engine, so it was not used)")
    return SandboxPlan(backend=backend, image=image, mode=mode, notes=[note],
                       runtime_image=runtime_image, image_digest=digest)


def wrap(argv: list[str], workdir: Path | str, env: dict[str, str],
         sbx: SandboxPlan) -> tuple[list[str], dict[str, str]]:
    """Rewrite a candidate command so it runs inside the sandbox.

    Returns ``(argv, env)``. When the plan is unisolated both are returned
    unchanged, so the caller has exactly one code path.

    The container variants pass the environment through ``-e NAME=VALUE`` built
    from the allowlisted mapping the caller already computed. The allowlist is
    not re-derived here: two places deciding what a candidate may see is how
    one of them ends up wrong.
    """
    workdir = Path(workdir).resolve()
    if not sbx.isolated:
        return list(argv), dict(env)

    if sbx.backend in ("docker", "podman"):
        return _wrap_container(argv, workdir, env, sbx), {}
    return _wrap_bwrap(argv, workdir, env), dict(env)


def _strip_dir_prefix(path_str: str, base_dir: Path) -> str | None:
    """Return the slash-normalized tail under ``base_dir``, or None."""
    norm_path = path_str.replace("\\", "/")
    norm_base = str(base_dir).replace("\\", "/")
    if norm_path == norm_base:
        return ""
    prefix = norm_base if norm_base.endswith("/") else norm_base + "/"
    if not norm_path.startswith(prefix):
        return None
    tail = norm_path[len(prefix):].lstrip("/")
    if ".." in tail.split("/"):
        return None
    return tail


def _container_paths(argv: list[str], workdir: Path) -> list[str]:
    """Rewrite host paths under the checkout to their in-container location.

    The candidate file and the junit report are addressed by absolute host
    path. Inside the container the checkout is bound at ``/workspace``, so an
    unrewritten path is simply absent and the run becomes a collection error -
    i.e. a NOTRUN dressed as a failure, which is the exact confusion this module
    is written to prevent.
    """
    out = []
    for token in argv:
        tail = _strip_dir_prefix(token, workdir)
        if tail is not None:
            out.append("/workspace/" + tail if tail else "/workspace")
        elif token.startswith("--junitxml="):
            rhs = token.split("=", 1)[1]
            jtail = _strip_dir_prefix(rhs, workdir)
            if jtail is not None:
                out.append("--junitxml=/workspace/" + jtail if jtail else "--junitxml=/workspace")
            else:
                out.append(token)
        else:
            out.append(token)
    return out


def _container_pythonpath(value: str, workdir: Path) -> list[str]:
    """Translate a host PYTHONPATH into its in-container equivalent.

    Three cases, and the third is the one that matters. Paths under the
    checkout become paths under ``/workspace``. The jittest package root becomes
    the read-only mount. Anything else is a host path that simply does not exist
    in the image, and keeping it would leave a dead entry that silently changes
    what the candidate can import - so it is dropped rather than carried.
    """
    out: list[str] = []
    for part in value.split(os.pathsep):
        if not part:
            continue
        wtail = _strip_dir_prefix(part, workdir)
        if wtail is not None:
            out.append("/workspace/" + wtail if wtail else "/workspace")
            continue
        ptail = _strip_dir_prefix(part, _PACKAGE_ROOT)
        if ptail is not None:
            out.append(_PACKAGE_MOUNT + "/" + ptail if ptail else _PACKAGE_MOUNT)
    return out


CONTAINER_ALLOWLIST_ENV = frozenset({
    "PATH",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONNOUSERSITE",
    "PYTHONSAFEPATH",
    "PYTHONHASHSEED",
    "HOME",
    "LANG",
    "PYTHONPATH",
    "JITTEST_CHILD",
    "JITTEST_INSIDE_SANDBOX",
})


def _is_allowed_container_env(k: str) -> bool:
    return k in CONTAINER_ALLOWLIST_ENV


def _wrap_container(
    argv: list[str], workdir: Path, env: dict[str, str], sbx: SandboxPlan
) -> list[str]:
    import uuid

    container_name = f"jittest-{uuid.uuid4()}"
    cmd = [
        sbx.backend,
        "run",
        "--rm",
        "--name",
        container_name,
        "--network",
        "none",  # the whole point
        "--read-only",  # only the binds below are writable
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--cpus",
        "2",
        "--ulimit",
        "nofile=1024:1024",
        "--pids-limit",
        _PIDS,
        "--memory",
        _MEMORY,
        "--tmpfs",
        "/tmp:rw,exec,nosuid,nodev,size=512m",
        "-v",
        f"{workdir}:/workspace:rw",
        "-v",
        f"{_PACKAGE_ROOT}:{_PACKAGE_MOUNT}:ro",
        "-w",
        "/workspace",
        "--entrypoint",
        "",
    ]

    # User isolation: fallback to 65534:65534 (nobody:nogroup) when root or on non-POSIX
    cmd += _container_user_args()

    # Filter strictly by allowlist (env-file avoidance & credential protection)
    filtered_env = {k: v for k, v in env.items() if _is_allowed_container_env(k)}
    filtered_env["JITTEST_INSIDE_SANDBOX"] = "1"
    filtered_env.setdefault("HOME", "/tmp/jt-home")

    for name, value in sorted(filtered_env.items()):
        if name == "PATH":
            continue  # the image's PATH, not the host's
        if name == "PYTHONPATH":
            value = ":".join(_container_pythonpath(value, workdir))
        cmd += ["-e", f"{name}={value}"]

    inner = _container_paths(argv, workdir)
    # The host interpreter path is meaningless inside the image.
    if inner and (inner[0].endswith("python") or "python" in Path(inner[0]).name):
        inner[0] = "python"
    return [*cmd, sbx.image, *inner]


def _wrap_bwrap(argv: list[str], workdir: Path, env: dict[str, str]) -> list[str]:
    """Namespace isolation with no daemon and no image.

    Mounts essential directories read-only instead of host root /, denies network,
    clears host environment, and drops capabilities.
    """
    bwrap_cmd = [
        "bwrap",
        "--unshare-all",
        "--loopback",
        "--unshare-user",
        "--uid",
        "65534",
        "--gid",
        "65534",
        "--die-with-parent",
        "--new-session",  # no terminal-injection back at the host
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]

    # Mount essential system directories read-only instead of host root /
    system_binds = [
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/etc/alternatives",
        "/etc/ld.so.cache",
        "/etc/passwd",
        "/etc/group",
        "/etc/nsswitch.conf",
        "/etc/hosts",
        "/etc/resolv.conf",
        "/opt",
    ]
    for p in system_binds:
        if os.path.exists(p):
            bwrap_cmd.extend(["--ro-bind", p, p])

    if _PACKAGE_ROOT.exists() and not str(_PACKAGE_ROOT).startswith(("/usr", "/opt")):
        for parent in list(_PACKAGE_ROOT.parents)[::-1]:
            if str(parent) != "/":
                bwrap_cmd.extend(["--dir", str(parent)])
        bwrap_cmd.extend(["--ro-bind", str(_PACKAGE_ROOT), str(_PACKAGE_ROOT)])
    if sys.prefix and os.path.exists(sys.prefix) and not any(sys.prefix.startswith(b) for b in ("/usr", "/opt")):
        for parent in list(Path(sys.prefix).parents)[::-1]:
            if str(parent) != "/":
                bwrap_cmd.extend(["--dir", str(parent)])
        bwrap_cmd.extend(["--ro-bind", sys.prefix, sys.prefix])

    home_dir = "/tmp/jt-home"
    bwrap_cmd.extend(["--dir", home_dir, "--tmpfs", home_dir])
    for parent in list(workdir.parents)[::-1]:
        if str(parent) != "/":
            bwrap_cmd.extend(["--dir", str(parent)])
    bwrap_cmd.extend(["--dir", str(workdir)])
    bwrap_cmd.extend(["--bind", str(workdir), str(workdir)])
    bwrap_cmd.extend(["--chdir", str(workdir)])
    bwrap_cmd.append("--clearenv")

    filtered_env = {k: v for k, v in env.items() if _is_allowed_container_env(k) and k not in ("PATH", "HOME")}
    filtered_env["JITTEST_INSIDE_SANDBOX"] = "1"
    filtered_env["HOME"] = home_dir
    for k, v in sorted(filtered_env.items()):
        bwrap_cmd.extend(["--setenv", k, v])
    bwrap_cmd.extend(["--setenv", "PATH", env.get("PATH", os.environ.get("PATH", "/usr/bin:/bin"))])

    inner_argv = list(argv)
    if inner_argv and (inner_argv[0] == "python" or inner_argv[0].endswith("/python")):
        inner_argv[0] = _host_python()
    bwrap_cmd.extend(inner_argv)
    return bwrap_cmd



# --------------------------------------------------------------------------
# Option C: maintainer-declared trusted runtime image (docs/RUNTIME-IMAGES.md)
# --------------------------------------------------------------------------

_DIGEST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*@sha256:[0-9a-f]{64}$")


def validate_image_ref(ref: str) -> tuple[bool, str]:
    """Rule 1: a runtime image must be pinned by ``@sha256:<64 hex>``.

    A moving tag would let whoever controls the registry choose the code that
    executes a stranger's pull request. Returns ``(ok, error_text)``; the
    error text is stable so ``jittest explain`` can point at it.
    """
    ref = (ref or "").strip()
    if not ref:
        return False, "image_digest_required: runtime image reference is empty"
    if not _DIGEST_RE.match(ref):
        return False, (
            f"image_digest_required: runtime image {ref!r} is not pinned by "
            "@sha256:<64 hex digits>; tags are refused because they move")
    return True, ""


def _runtime_image_from_toml(text: str) -> str:
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return ""
    value = data
    for key in ("tool", "jittest", "runtime"):
        if not isinstance(value, dict):
            return ""
        value = value.get(key, {})
    image = value.get("image", "") if isinstance(value, dict) else ""
    return image.strip() if isinstance(image, str) else ""


def load_runtime_image(repo: Path | str, base_rev: str | None) -> tuple[str, list[str]]:
    """Rule 2: the *base branch* decides which runtime image is trusted.

    Precedence: ``git show <base>:pyproject.toml`` ``[tool.jittest.runtime].image``
    first (a head branch that edits the pin is exactly the attack the rule
    exists for), then the checkout's pyproject.toml when no base revision is
    known, then the ``JITTEST_RUNTIME_IMAGE`` environment variable. Returns
    ``(image_or_empty, notes)``; never raises and never runs the candidate.
    """
    repo = Path(repo)
    notes: list[str] = []
    base_image = ""
    base_seen = False
    if base_rev:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "show", f"{base_rev}:pyproject.toml"],
                capture_output=True, text=True, errors="replace",
                env=git_env(), timeout=10)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            base_seen = True
            base_image = _runtime_image_from_toml(proc.stdout)
    head_image = ""
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            head_image = _runtime_image_from_toml(pyproject.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            head_image = ""
    if base_seen:
        if head_image and head_image != base_image:
            notes.append(
                "runtime image: head branch modified [tool.jittest.runtime].image "
                f"({head_image!r}); head value ignored per Rule 2, base branch value "
                f"{base_image or '(none)'!r} governs")
        if base_image:
            return base_image, notes
    elif not base_rev and head_image:
        return head_image, notes
    elif base_rev and head_image:
        notes.append("runtime image: BASE config unavailable; HEAD image ignored per Rule 2")
    env_image = os.getenv("JITTEST_RUNTIME_IMAGE", "").strip()
    if env_image:
        notes.append("runtime image taken from JITTEST_RUNTIME_IMAGE")
        return env_image, notes
    return "", notes


def image_digest(backend: str, image: str) -> str:
    """The digest the local engine reports for ``image``. Never pulls, never raises.

    Empty means "not observable here", which the report states as such; it is
    never upgraded to a claim that the pinned digest was verified.
    """
    if backend not in ("docker", "podman") or not shutil.which(backend):
        return ""
    try:
        proc = subprocess.run(
            [backend, "image", "inspect", "-f", "{{.Id}}", image],
            capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()
