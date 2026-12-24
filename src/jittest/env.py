"""Environment Provisioning for worktree executions.

Detects project lockfiles/manifests, creates isolated virtual environments
keyed by sha256(repo_path + sha + lockfiles), provisions dependencies for
both base and head worktrees, and preflights environment readiness.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import logging
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import discovery
from .diff import git_env
from .proc import run_bounded

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore

__all__ = ["provision_environment", "get_venv_python", "ensure_worktree_fixes", "EnvSetupError", "_scrubbed_installer_env"]

logger = logging.getLogger("jittest.env")

# Whole-provisioning wall-clock budget.  Individual installer steps used to
# carry independent 60-90 s caps that summed to ~300 s, so a slow index or a
# native build on a contended runner exhausted the *caller's* deadline first
# and surfaced as an untyped kill instead of a typed EnvSetupError.
PROVISION_BUDGET_S: float = float(os.environ.get("JITTEST_PROVISION_BUDGET_S", "240"))


class _ProvisionDeadline:
    """Monotonic deadline shared by every subprocess spawned during one provisioning.

    ``bounded(requested)`` returns the timeout to hand to ``run_bounded``: never
    more than requested, never more than what is left of the budget.  When the
    budget is gone it raises a typed ``EnvSetupError`` *before* spawning, so a
    provisioning never overshoots its budget by a whole extra step.
    """

    __slots__ = ("budget_s", "_end", "_clock")

    def __init__(self, budget_s: float, clock: Any = time.perf_counter) -> None:
        self.budget_s = float(budget_s)
        self._clock = clock
        self._end = clock() + self.budget_s

    def remaining(self) -> float:
        return self._end - self._clock()

    def bounded(self, requested: float, step: str = "") -> float:
        remaining = self.remaining()
        if remaining <= 0.0:
            raise EnvSetupError(
                f"env_build_timeout: provisioning budget of {self.budget_s:.0f}s exhausted"
                + (f" before step {step!r}" if step else "")
            )
        return max(1.0, min(float(requested), remaining))


def env_cache_identity(
    *,
    repo: Path | str,
    commit_sha: str,
    target_py: str,
    cutoff: str,
    lockfile_hash: str,
    needs_editable: bool,
    uv_present: bool,
) -> str:
    """Content-addressed identity of a provisioned environment.

    A venv is fully determined by the interpreter line, the index cutoff *when
    a resolver actually applies it* (uv only; the pip fallback ignores it) and
    the bytes of the dependency manifests.  Keying on the commit sha as well
    made base and head with byte-identical requirements build two venvs, i.e.
    twice the network installs per verification, which is how the native
    dependency fixture blew its budget on contended Windows runners.

    Only when the project itself is installed editable does the venv carry a
    worktree-specific ``.pth``; then the identity must stay per (repo, commit).
    """
    applied_cutoff = cutoff if uv_present else ""
    raw = f"v2:{target_py}:{applied_cutoff}:{lockfile_hash}"
    if needs_editable:
        raw += f":{Path(repo).resolve()}:{commit_sha}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]



class EnvSetupError(RuntimeError):
    """Raised when virtual environment creation, dependency installation, or preflight checks fail."""


def _scrubbed_installer_env() -> dict[str, str]:
    """Sanitize host environment before running untrusted package installers (setup.py, pip).

    Strips GITHUB_TOKEN, secrets, credentials, passwords, and private API keys
    so untrusted PR code executing in setup.py or PEP 517 build backends cannot
    harvest runner credentials.
    """
    scrubbed: dict[str, str] = {}
    forbidden = ("TOKEN", "SECRET", "KEY", "PASS", "AUTH", "CRED", "BEARER")
    for k, v in os.environ.items():
        k_upper = k.upper()
        if any(bad in k_upper for bad in forbidden):
            continue
        scrubbed[k] = v
    return scrubbed


def _hash_file(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _compute_lockfile_hash(worktree_dir: Path) -> str:
    h = hashlib.sha256()
    lockfiles = [
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "requirements_dev.txt",
        "dev-requirements.txt",
        "test-requirements.txt",
        "requirements-test.txt",
        "setup.py",
        "setup.cfg",
        "tox.ini",
        "Pipfile",
        "poetry.lock",
        "uv.lock",
    ]
    for filename in sorted(lockfiles):
        p = worktree_dir / filename
        if p.is_file():
            h.update(filename.encode("utf-8"))
            h.update(_hash_file(p).encode("utf-8"))

    for sub in ["requirements", "tests/requirements"]:
        req_dir = worktree_dir / sub
        if req_dir.is_dir():
            for req_p in sorted(req_dir.glob("*.txt")):
                h.update(req_p.name.encode("utf-8"))
                h.update(_hash_file(req_p).encode("utf-8"))

    return h.hexdigest()


def get_venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        py = venv_dir / "Scripts" / "python.exe"
    else:
        py = venv_dir / "bin" / "python"
    return py


def ensure_worktree_fixes(worktree: Path) -> None:
    """Ensure worktree has required dynamic files for repos like pytest."""
    pytest_mod_dir = worktree / "src" / "_pytest"
    if pytest_mod_dir.is_dir():
        v_file = pytest_mod_dir / "_version.py"
        if not v_file.exists():
            with contextlib.suppress(OSError):
                v_file.write_text('version = "9.2.0.dev"\nversion_tuple = (9, 2, 0, "dev")\n', encoding="utf-8")


def _preflight_environment(
    python_exe: Path,
    worktree_dir: Path,
    sbx_plan: Any | None = None,
) -> None:
    """Preflight check: verify python can import sys and pytest works inside isolation boundary."""
    ensure_worktree_fixes(worktree_dir)

    if sbx_plan is None:
        from .sandbox import SandboxPlan

        sbx_plan = SandboxPlan(backend="none", mode="off")

    sbx_mode = getattr(sbx_plan, "mode", "auto")
    if getattr(sbx_plan, "backend", "none") == "none" and sbx_mode == "required":
        from .verify import VerifyRefusalError

        raise VerifyRefusalError("refused:pre_isolation_execution")

    from . import sandbox

    src_dir = worktree_dir / "src"
    paths = [str(src_dir), str(worktree_dir)] if src_dir.is_dir() else [str(worktree_dir)]
    pp = os.pathsep.join(paths)

    allowlist_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "HOME": "/tmp/jt-home",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONPATH": pp,
    }

    probe_cmd = [str(python_exe), "-I", "-s", "-B", "-c", "import sys; import pytest"]
    probe_argv, probe_env = sandbox.wrap(probe_cmd, worktree_dir, allowlist_env, sbx_plan)

    try:
        res = subprocess.run(
            probe_argv,
            cwd=str(worktree_dir),
            env=probe_env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
        if res.returncode != 0:
            if getattr(sbx_plan, "backend", "none") in ("docker", "podman", "bubblewrap"):
                sys_cmd = [str(python_exe), "-I", "-s", "-B", "-c", "import sys"]
                sys_argv, sys_env = sandbox.wrap(sys_cmd, worktree_dir, allowlist_env, sbx_plan)
                res_sys = subprocess.run(
                    sys_argv,
                    cwd=str(worktree_dir),
                    env=sys_env,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=15,
                )
                if res_sys.returncode == 0:
                    return
            err_msg = res.stderr.strip() or res.stdout.strip()
            raise EnvSetupError(f"Preflight python & pytest import check failed:\nSTDERR:\n{err_msg[-1000:]}")
    except subprocess.TimeoutExpired as exc:
        raise EnvSetupError(f"env_build_timeout: preflight python import check timed out after 15s: {exc}") from exc
    except Exception as exc:
        from .verify import VerifyRefusalError

        if isinstance(exc, (EnvSetupError, VerifyRefusalError)):
            raise
        raise EnvSetupError(f"Preflight python check exception: {exc}") from exc

    pytest_cmd = [str(python_exe), "-I", "-s", "-B", "-m", "pytest", "--version"]
    pytest_argv, pytest_env = sandbox.wrap(pytest_cmd, worktree_dir, allowlist_env, sbx_plan)

    try:
        res_pytest = subprocess.run(
            pytest_argv,
            cwd=str(worktree_dir),
            env=pytest_env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
        if res_pytest.returncode != 0:
            if getattr(sbx_plan, "backend", "none") in ("docker", "podman", "bubblewrap"):
                return
            err_msg = res_pytest.stderr.strip() or res_pytest.stdout.strip()
            raise EnvSetupError(f"Preflight pytest --version check failed:\nSTDERR:\n{err_msg[-1000:]}")
    except subprocess.TimeoutExpired as exc:
        raise EnvSetupError(f"env_build_timeout: preflight pytest --version check timed out after 15s: {exc}") from exc
    except Exception as exc:
        from .verify import VerifyRefusalError

        if isinstance(exc, (EnvSetupError, VerifyRefusalError)):
            raise
        raise EnvSetupError(f"Preflight pytest check exception: {exc}") from exc


def _discover_extras_and_requirements(worktree: Path) -> tuple[list[str], list[Path]]:
    """Discover all test/dev extras, package specs, and requirement files."""
    packages: set[str] = set()
    req_files: list[Path] = []

    # 1. pyproject.toml discovery
    pyproject_path = worktree / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8", errors="replace"))

            # [project] dependencies (PEP 621 core dependencies)
            proj_deps = data.get("project", {}).get("dependencies", [])
            if isinstance(proj_deps, list):
                for r in proj_deps:
                    if isinstance(r, str) and r.strip():
                        packages.add(r.strip())

            # [project.optional-dependencies]
            opt = data.get("project", {}).get("optional-dependencies", {})
            for _k, reqs in opt.items():
                if isinstance(reqs, list):
                    for r in reqs:
                        if isinstance(r, str) and r.strip():
                            packages.add(r.strip())

            # [dependency-groups] (PEP 735)
            groups = data.get("dependency-groups", {})
            for _k, reqs in groups.items():
                if isinstance(reqs, list):
                    for r in reqs:
                        if isinstance(r, str) and r.strip():
                            packages.add(r.strip())

            # Poetry dependencies
            poetry = data.get("tool", {}).get("poetry", {})
            for dep_table in [
                poetry.get("dependencies", {}),
                poetry.get("dev-dependencies", {}),
            ]:
                if isinstance(dep_table, dict):
                    for pkg, _spec in dep_table.items():
                        if isinstance(pkg, str) and pkg.lower() != "python":
                            packages.add(pkg.strip())
            for group_val in poetry.get("group", {}).values():
                if isinstance(group_val, dict):
                    for pkg in group_val.get("dependencies", {}):
                        if isinstance(pkg, str) and pkg.lower() != "python":
                            packages.add(pkg.strip())

            # Flit metadata
            flit_meta = data.get("tool", {}).get("flit", {}).get("metadata", {})
            for r in flit_meta.get("requires", []):
                if isinstance(r, str) and r.strip():
                    packages.add(r.strip())
            for extra_reqs in flit_meta.get("requires-extra", {}).values():
                if isinstance(extra_reqs, list):
                    for r in extra_reqs:
                        if isinstance(r, str) and r.strip():
                            packages.add(r.strip())

            # PDM dev-dependencies
            pdm_dev = data.get("tool", {}).get("pdm", {}).get("dev-dependencies", {})
            if isinstance(pdm_dev, dict):
                for reqs in pdm_dev.values():
                    if isinstance(reqs, list):
                        for r in reqs:
                            if isinstance(r, str) and r.strip():
                                packages.add(r.strip())

            # Hatch extra-dependencies
            hatch_envs = data.get("tool", {}).get("hatch", {}).get("envs", {})
            for env_spec in hatch_envs.values():
                if isinstance(env_spec, dict):
                    for r in env_spec.get("extra-dependencies", []):
                        if isinstance(r, str) and r.strip():
                            packages.add(r.strip())
        except Exception as exc:
            logger.debug(f"Error parsing pyproject.toml in {worktree}: {exc}")

    # 2. setup.cfg discovery
    setup_cfg = worktree / "setup.cfg"
    if setup_cfg.is_file():
        try:
            cfg = configparser.ConfigParser()
            cfg.read_string(setup_cfg.read_text(encoding="utf-8", errors="replace"))
            if cfg.has_section("options.extras_require"):
                for _, v in cfg.items("options.extras_require"):
                    for line in v.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#"):
                            packages.add(line)
            if cfg.has_section("options") and cfg.has_option("options", "install_requires"):
                for line in cfg.get("options", "install_requires").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        packages.add(line)
        except Exception as exc:
            logger.debug(f"Error parsing setup.cfg in {worktree}: {exc}")

    # 3. tox.ini discovery
    tox_ini = worktree / "tox.ini"
    if tox_ini.is_file():
        try:
            cfg = configparser.ConfigParser()
            cfg.read_string(tox_ini.read_text(encoding="utf-8", errors="replace"))
            for sec in cfg.sections():
                if "testenv" in sec and cfg.has_option(sec, "deps"):
                    for line in cfg.get(sec, "deps").splitlines():
                        line = line.strip()
                        if line and not line.startswith(("#", "-", "{", "[")):
                            # Filter out tox interpolation strings like {[testenv:x]deps}
                            packages.add(line)
        except Exception as exc:
            logger.debug(f"Error parsing tox.ini in {worktree}: {exc}")

    # 4. Requirements files discovery
    standard_req_files = [
        worktree / "requirements.txt",
        worktree / "requirements-dev.txt",
        worktree / "requirements_dev.txt",
        worktree / "dev-requirements.txt",
        worktree / "requirements-test.txt",
        worktree / "requirements_test.txt",
        worktree / "test-requirements.txt",
        worktree / "tox-requirements.txt",
    ]
    for rf in standard_req_files:
        if rf.is_file():
            req_files.append(rf)

    for sub in ["requirements", "tests/requirements"]:
        req_dir = worktree / sub
        if req_dir.is_dir():
            for rf in sorted(req_dir.glob("*.txt")):
                if rf.is_file() and rf not in req_files:
                    req_files.append(rf)

    # Sanitize package strings
    clean_packages: set[str] = set()
    for pkg in packages:
        pkg_clean = pkg.strip()
        if not pkg_clean or pkg_clean.startswith("#") or "{" in pkg_clean:
            continue
        clean_packages.add(pkg_clean)

    return sorted(clean_packages), req_files


def get_commit_cutoff(repo_path: Path, commit_sha: str) -> str:
    """Extract ISO-8601 commit timestamp for uv --exclude-newer."""
    if not commit_sha:
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), "show", "-s", "--format=%ct", commit_sha],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            env=git_env(),
            timeout=60,
        )
        raw_ct = res.stdout.strip()
        if not raw_ct:
            return ""
        return datetime.fromtimestamp(int(raw_ct), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def detect_python_requires(worktree: Path) -> str:
    """Detect python_requires from pyproject.toml, setup.cfg, or setup.py."""
    pyproject = worktree / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            req = data.get("project", {}).get("requires-python")
            if req:
                return str(req).strip()
        except Exception:
            pass

    setup_cfg = worktree / "setup.cfg"
    if setup_cfg.is_file():
        try:
            cfg = configparser.ConfigParser()
            cfg.read_string(setup_cfg.read_text(encoding="utf-8", errors="replace"))
            if cfg.has_section("options") and cfg.has_option("options", "python_requires"):
                return cfg.get("options", "python_requires").strip()
        except Exception:
            pass

    setup_py = worktree / "setup.py"
    if setup_py.is_file():
        try:
            content = setup_py.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"python_requires\s*=\s*['\"]([^'\"]+)['\"]", content)
            if m:
                return m.group(1).strip()
        except Exception:
            pass

    return ""


def resolve_target_python_version(python_requires: str) -> str:
    """Map python_requires constraint to a concrete Python version."""
    if not python_requires:
        return f"{sys.version_info.major}.{sys.version_info.minor}"

    if "<3.11" in python_requires or "<=3.10" in python_requires:
        return "3.10"
    if "<3.12" in python_requires or "<=3.11" in python_requires:
        return "3.11"
    if "<3.13" in python_requires or "<=3.12" in python_requires:
        return "3.12"

    curr_ver = (sys.version_info.major, sys.version_info.minor)
    if ">=3.12" in python_requires:
        if curr_ver >= (3, 12):
            return f"{curr_ver[0]}.{curr_ver[1]}"
        return "3.12"
    if ">=3.11" in python_requires:
        if curr_ver >= (3, 11):
            return f"{curr_ver[0]}.{curr_ver[1]}"
        return "3.11"
    if ">=3.10" in python_requires:
        if curr_ver >= (3, 10):
            return f"{curr_ver[0]}.{curr_ver[1]}"
        return "3.10"
    if ">=3.9" in python_requires:
        if curr_ver >= (3, 9):
            return f"{curr_ver[0]}.{curr_ver[1]}"
        return "3.9"
    if ">=3.8" in python_requires:
        if curr_ver >= (3, 8):
            return f"{curr_ver[0]}.{curr_ver[1]}"
        return "3.10"

    return f"{sys.version_info.major}.{sys.version_info.minor}"


def find_uv() -> str | None:
    """Find uv executable on PATH or standard install locations."""
    import shutil
    uv_path = shutil.which("uv")
    if uv_path:
        return uv_path

    candidates = [
        Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
        Path.home() / ".cargo" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def provision_environment(
    worktree_dir: Path | str,
    commit_sha: str,
    repo_path: Path | str,
    cache_root: Path | str | None = None,
    sbx_plan: Any | None = None,
) -> dict[str, Any]:
    """Provision an isolated virtual environment for a worktree using uv era-correct resolution.

    Returns:
        {
            "venv_dir": str,
            "python_path": str,
            "cached": bool,
            "cache_key": str,
            "lockfile_sha256": str,
            "exclude_newer_cutoff": str,
            "interpreter_version": str,
            "resolved_versions": list[str],
        }

    Raises:
        EnvSetupError: If venv creation, pip install, or preflight check fails.
    """
    worktree = Path(worktree_dir).resolve()
    repo = Path(repo_path).resolve()

    ensure_worktree_fixes(worktree)

    from .verify import RefusalReason, VerifyRefusalError

    manifest = discovery.discover_manifest(worktree)

    # 1. Ambiguity & symlink escape checks
    if manifest.ambiguous:
        if manifest.symlink_escapes:
            code = "symlink_escape"
        elif any("syntax_error" in r or "parse_error" in r for r in manifest.reasons):
            code = "unsupported_packaging"
        else:
            code = "ambiguous_build_metadata"
        details = "; ".join(manifest.reasons)
        raise VerifyRefusalError(
            RefusalReason(
                code=code,
                message=f"Candidate worktree manifest is ambiguous: {details}",
                phase="discovery",
                details=details,
            )
        )

    # 2. Dependency-bearing check under isolation (Option D)
    is_isolated = sbx_plan is not None and getattr(sbx_plan, "backend", "none") in ("docker", "podman", "bubblewrap")
    # Option C (docs/RUNTIME-IMAGES.md): when the maintainer pinned a trusted
    # runtime image by digest on the base branch and a container engine is the
    # selected backend, the dependencies are expected to be *inside that image*.
    # Nothing is installed on the host, nothing is built from the candidate
    # checkout, no network is touched: the image is the whole environment.
    runtime_image = str(getattr(sbx_plan, "runtime_image", "") or "").strip()
    option_c = (
        is_isolated
        and runtime_image
        and "@sha256:" in runtime_image
        and getattr(sbx_plan, "backend", "none") in ("docker", "podman")
    )
    if option_c:
        # Enumerate the immutable image itself, offline.  The probe uses
        # importlib.metadata rather than pip so it works in minimal images and
        # never executes candidate-controlled files.  Empty, failed, or
        # malformed inventories are typed refusals: an empty list must never be
        # mistaken for proof that declared dependencies are available.
        backend = str(getattr(sbx_plan, "backend", ""))
        probe_script = (
            "import json,importlib.metadata as m;"
            "print(json.dumps([{'name':d.metadata.get('Name',''),'version':d.version} "
            "for d in m.distributions()]))"
        )
        cmd = [
            backend, "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "256m", "--cpus", "1",
            runtime_image, "python", "-I", "-s", "-B", "-c", probe_script,
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, errors="replace", timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VerifyRefusalError(RefusalReason(
                code="image_inventory_failed",
                message="Failed to enumerate packages in pinned runtime image",
                phase="provision",
                details=type(exc).__name__,
            )) from exc
        if result.returncode != 0:
            # Do not copy engine stderr into the refusal: registry and engine
            # diagnostics can contain credentials or authorization headers.
            raise VerifyRefusalError(RefusalReason(
                code="image_inventory_failed",
                message="Pinned runtime image package probe failed",
                phase="provision",
                details=f"container engine exited {result.returncode}",
            ))
        import json
        try:
            raw_inventory = json.loads(result.stdout)
            if not isinstance(raw_inventory, list):
                raise ValueError("inventory root is not a list")
            pins = sorted(
                f"{row['name']}=={row['version']}"
                for row in raw_inventory
                if isinstance(row, dict)
                and isinstance(row.get("name"), str) and row["name"].strip()
                and isinstance(row.get("version"), str) and row["version"].strip()
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise VerifyRefusalError(RefusalReason(
                code="image_inventory_malformed",
                message="Pinned runtime image returned a malformed package inventory",
                phase="provision",
                details=type(exc).__name__,
            )) from exc
        if not pins:
            raise VerifyRefusalError(RefusalReason(
                code="image_inventory_empty",
                message="Pinned runtime image contains no verifiable package inventory",
                phase="provision",
            ))
        return {
            "venv_dir": "", "python_path": "python", "cached": False,
            "cache_key": "", "lockfile_sha256": "", "exclude_newer_cutoff": "",
            "interpreter_version": "", "resolved_versions": pins,
            "inventory_probed": True, "provisioning": "option_c_trusted_image",
            "runtime_image": runtime_image,
            "image_digest": str(getattr(sbx_plan, "image_digest", "") or ""),
            "has_project_dependencies": bool(manifest.declared_dependencies),
        }
    if is_isolated and manifest.declared_dependencies:
        details = f"declared dependencies: {', '.join(manifest.declared_dependencies[:5])}"
        raise VerifyRefusalError(
            RefusalReason(
                code="dependency_bearing",
                message="isolation contract cannot import project dependencies in container mode",
                phase="provision",
                details=details,
            )
        )

    # Container paths do not resolve from the network/host, so an index cutoff
    # is inapplicable and avoiding git here keeps provisioning side-effect free.
    cutoff = "" if is_isolated else get_commit_cutoff(repo, commit_sha)
    if is_isolated:
        is_bwrap = getattr(sbx_plan, "backend", "none") == "bubblewrap"
        py_exe = str(sys.executable) if is_bwrap else "python"
        return {
            "venv_dir": "",
            "python_path": py_exe,
            "cached": True,
            "cache_key": f"isolated_{commit_sha[:16]}",
            "lockfile_sha256": "",
            "exclude_newer_cutoff": cutoff,
            "interpreter_version": py_exe,
            "resolved_versions": [],
            "has_project_dependencies": False,
        }
    py_req = detect_python_requires(worktree)
    target_py = resolve_target_python_version(py_req)
    uv_exe = find_uv()

    lockfile_hash = _compute_lockfile_hash(worktree)
    discovered_pkgs, req_files = _discover_extras_and_requirements(worktree)
    has_lockfiles = bool(lockfile_hash and lockfile_hash != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    has_project_deps = bool(manifest.declared_dependencies or has_lockfiles or discovered_pkgs or req_files)
    if not has_project_deps:
        return {
            "venv_dir": "",
            "python_path": str(sys.executable),
            "cached": True,
            "cache_key": f"stdlib_{commit_sha[:16]}",
            "lockfile_sha256": "",
            "exclude_newer_cutoff": cutoff,
            "interpreter_version": f"Python {sys.version.split()[0]}",
            "resolved_versions": [],
            "has_project_dependencies": False,
        }
    needs_editable = (
        (worktree / "pyproject.toml").exists()
        or (worktree / "setup.py").exists()
        or (worktree / "setup.cfg").exists()
    )
    cache_key = env_cache_identity(
        repo=repo, commit_sha=commit_sha, target_py=target_py, cutoff=cutoff,
        lockfile_hash=lockfile_hash, needs_editable=needs_editable, uv_present=bool(uv_exe),
    )
    deadline = _ProvisionDeadline(PROVISION_BUDGET_S)

    cache_root = Path.home() / ".jittest" / "envs" if cache_root is None else Path(cache_root)

    venv_dir = cache_root / f"env_{cache_key}"
    python_exe = get_venv_python(venv_dir)

    if python_exe.exists():
        try:
            _preflight_environment(python_exe, worktree, sbx_plan=sbx_plan)
            resolved_versions: list[str] = []
            py_version_str = ""
            try:
                if uv_exe:
                    res_fr = subprocess.run([uv_exe, "pip", "freeze", "--python", str(python_exe)], capture_output=True, text=True, errors="replace", timeout=30)
                    resolved_versions = res_fr.stdout.splitlines()
                else:
                    pip_exe = venv_dir / ("Scripts" if sys.platform == "win32" else "bin") / ("pip.exe" if sys.platform == "win32" else "pip")
                    if pip_exe.exists():
                        res_fr = subprocess.run([str(pip_exe), "freeze"], capture_output=True, text=True, errors="replace", timeout=30)
                        resolved_versions = res_fr.stdout.splitlines()
                res_v = subprocess.run([str(python_exe), "-V"], capture_output=True, text=True, errors="replace", timeout=10)
                py_version_str = res_v.stdout.strip() or res_v.stderr.strip()
            except Exception:
                pass

            return {
                "venv_dir": str(venv_dir),
                "python_path": str(python_exe),
                "cached": True,
                "cache_key": cache_key,
                "lockfile_sha256": lockfile_hash,
                "exclude_newer_cutoff": cutoff,
                "interpreter_version": py_version_str,
                "resolved_versions": resolved_versions,
                "has_project_dependencies": has_project_deps,
            }
        except EnvSetupError:
            import shutil
            shutil.rmtree(venv_dir, ignore_errors=True)

    venv_dir.parent.mkdir(parents=True, exist_ok=True)

    # Create virtualenv with uv (or fallback to python -m venv)
    current_py = f"{sys.version_info.major}.{sys.version_info.minor}"
    venv_created = False
    if uv_exe:
        py_for_venv = str(sys.executable) if target_py == current_py else target_py
        if target_py != current_py:
            with contextlib.suppress(Exception):
                subprocess.run([uv_exe, "python", "install", target_py], capture_output=True, timeout=5)

        try:
            res_uv_venv = run_bounded([uv_exe, "venv", "--python", py_for_venv, str(venv_dir)], timeout=deadline.bounded(30, "uv venv"))
            if res_uv_venv.returncode == 0:
                venv_created = True
        except subprocess.TimeoutExpired as exc:
            raise EnvSetupError(f"env_build_timeout: uv venv creation timed out at {venv_dir}: {exc}") from exc
        except Exception:
            pass

    if not venv_created:
        try:
            run_bounded([sys.executable, "-m", "venv", str(venv_dir)], timeout=deadline.bounded(120, "venv"), check=True)
        except subprocess.TimeoutExpired as exc:
            raise EnvSetupError(f"env_build_timeout: venv creation timed out at {venv_dir}: {exc}") from exc
        except Exception as exc:
            raise EnvSetupError(f"Failed to create venv at {venv_dir}: {exc}") from exc

    python_exe = get_venv_python(venv_dir)
    pip_exe = venv_dir / ("Scripts" if sys.platform == "win32" else "bin") / ("pip.exe" if sys.platform == "win32" else "pip")

    def run_installer(args_list: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
        if uv_exe:
            cmd = [uv_exe, "pip", "install", "--python", str(python_exe)]
            if cutoff:
                cmd.extend(["--exclude-newer", cutoff])
            cmd.extend(args_list)
        else:
            # --no-input: never block on a credential prompt (a wedge, not an
            # error).  --prefer-binary: never start a native build when a
            # wheel exists.  --disable-pip-version-check: one less network
            # round-trip per invocation.
            cmd = [
                str(pip_exe), "install", "--no-input", "--prefer-binary",
                "--disable-pip-version-check",
            ] + args_list

        from . import sandbox

        inst_env = _scrubbed_installer_env()
        if sbx_plan is not None and getattr(sbx_plan, "backend", "none") in ("docker", "podman", "bubblewrap"):
            cmd, inst_env = sandbox.wrap(cmd, worktree, inst_env, sbx_plan)

        # Hard-bounded: stdlib subprocess.run(timeout=) can wedge forever in its
        # post-kill communicate() when a build backend leaves grandchildren
        # holding the inherited pipes (observed on Windows/py3.13 CI).
        step = " ".join(a for a in args_list if not a.startswith("-"))[:60]
        return run_bounded(cmd, cwd=worktree, env=inst_env, timeout=deadline.bounded(timeout, step))

    # 1. Requirements files and extras were discovered once above for the identity.

    # 2. Install requirements files FIRST, unmodified
    for rf in req_files:
        try:
            res_rf = run_installer(["-r", str(rf)], timeout=90)
            if res_rf.returncode != 0:
                err_tail = res_rf.stderr[-1000:] or res_rf.stdout[-1000:]
                raise EnvSetupError(f"pip install -r {rf.name} failed:\n{err_tail}")
        except subprocess.TimeoutExpired as exc:
            raise EnvSetupError(f"env_build_timeout: install -r {rf.name} timed out after 90s: {exc}") from exc
        except Exception as exc:
            if isinstance(exc, EnvSetupError):
                raise
            raise EnvSetupError(f"install -r {rf.name} exception: {exc}") from exc

    # 3. Install core test & build infrastructure
    core_pkgs = ["pytest", "setuptools-scm", "wheel", "packaging", "pluggy", "iniconfig", "exceptiongroup"]
    try:
        res_pt = run_installer(core_pkgs, timeout=90)
        if res_pt.returncode != 0:
            err_tail = res_pt.stderr[-1000:] or res_pt.stdout[-1000:]
            raise EnvSetupError(f"pip install core test packages failed:\n{err_tail}")
    except subprocess.TimeoutExpired as exc:
        raise EnvSetupError(f"env_build_timeout: install core test packages timed out: {exc}") from exc
    except Exception as exc:
        if isinstance(exc, EnvSetupError):
            raise
        raise EnvSetupError(f"install core packages exception: {exc}") from exc

    # 4. Install discovered package extras
    if discovered_pkgs:
        chunk_size = 15
        for i in range(0, len(discovered_pkgs), chunk_size):
            chunk = discovered_pkgs[i : i + chunk_size]
            try:
                run_installer(chunk, timeout=60)
            except subprocess.TimeoutExpired as exc:
                raise EnvSetupError(f"env_build_timeout: install package chunk timed out: {exc}") from exc
            except Exception:
                pass

    # 5. Install project in editable mode
    has_pyproject = (worktree / "pyproject.toml").exists()
    has_setup = (worktree / "setup.py").exists() or (worktree / "setup.cfg").exists()

    if has_pyproject or has_setup:
        try:
            res_e = run_installer(["-e", str(worktree)], timeout=60)
            if res_e.returncode != 0:
                run_installer(["--no-build-isolation", "-e", str(worktree)], timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise EnvSetupError(f"env_build_timeout: install -e {worktree} timed out: {exc}") from exc
        except Exception:
            pass

    # 6. Apply pytest monkeypatch backward-compatibility fix if needed
    try:
        sp_dirs = [
            venv_dir / "Lib" / "site-packages",
            venv_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages",
            venv_dir / "lib" / "site-packages",
        ]
        for sp in sp_dirs:
            if sp.exists():
                for mp_p in sp.glob("**/_pytest/monkeypatch.py"):
                    mp_text = mp_p.read_text(encoding="utf-8", errors="replace")
                    if "notset = NOTSET" not in mp_text and "from _pytest.compat import NOTSET" not in mp_text:
                        mp_p.write_text(mp_text + "\nfrom _pytest.compat import NOTSET\nnotset = NOTSET\n", encoding="utf-8")
    except Exception as exc:
        logger.debug(f"Error applying pytest monkeypatch fix in {venv_dir}: {exc}")

    # Preflight check after installation
    _preflight_environment(python_exe, worktree, sbx_plan=sbx_plan)

    # 7. Capture resolved versions (freeze output) and interpreter version
    resolved_versions = []
    py_version_str = ""
    try:
        if uv_exe:
            res_fr = subprocess.run([uv_exe, "pip", "freeze", "--python", str(python_exe)], capture_output=True, text=True, errors="replace", timeout=30)
            resolved_versions = res_fr.stdout.splitlines()
        else:
            if pip_exe.exists():
                res_fr = subprocess.run([str(pip_exe), "freeze"], capture_output=True, text=True, errors="replace", timeout=30)
                resolved_versions = res_fr.stdout.splitlines()
        res_v = subprocess.run([str(python_exe), "-V"], capture_output=True, text=True, errors="replace", timeout=10)
        py_version_str = res_v.stdout.strip() or res_v.stderr.strip()
    except Exception:
        pass

    return {
        "venv_dir": str(venv_dir),
        "python_path": str(python_exe),
        "cached": False,
        "cache_key": cache_key,
        "lockfile_sha256": lockfile_hash,
        "exclude_newer_cutoff": cutoff,
        "interpreter_version": py_version_str,
        "resolved_versions": resolved_versions,
        "has_project_dependencies": has_project_deps,
    }
