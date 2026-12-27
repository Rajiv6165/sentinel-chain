import json
import os
import re
try:
    import tomllib
except ImportError:  # pragma: no cover - Python <3.11 fallback
    tomllib = None


def _normalize_pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _load_package_lock_versions(search_dirs: list[str]) -> dict[str, str]:
    """Reads exact resolved versions from package-lock.json (v1, v2, v3)."""
    versions: dict[str, str] = {}
    for directory in search_dirs:
        if not directory:
            continue
        lock_path = os.path.join(directory, "package-lock.json")
        if not os.path.isfile(lock_path):
            continue
        try:
            with open(lock_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        # Lockfile v2 / v3 ("packages" map: "node_modules/<pkg>" -> {"version": "..."})
        packages = data.get("packages")
        if isinstance(packages, dict):
            for key, entry in packages.items():
                if not isinstance(entry, dict) or not entry.get("version"):
                    continue
                if key.startswith("node_modules/"):
                    pkg_sub = key[len("node_modules/"):]
                    # Top-level dependency under node_modules (skip nested node_modules unless missing)
                    if "/node_modules/" not in pkg_sub:
                        versions[pkg_sub] = str(entry["version"])
                    else:
                        leaf = pkg_sub.split("/node_modules/")[-1]
                        versions.setdefault(leaf, str(entry["version"]))

        # Lockfile v1 fallback ("dependencies" map)
        deps = data.get("dependencies")
        if isinstance(deps, dict):
            for pkg, entry in deps.items():
                if isinstance(entry, dict) and entry.get("version"):
                    versions.setdefault(pkg, str(entry["version"]))

        if versions:
            break
    return versions


def _load_poetry_lock_versions(search_dirs: list[str]) -> dict[str, str]:
    """Reads exact resolved versions from poetry.lock."""
    versions: dict[str, str] = {}
    for directory in search_dirs:
        if not directory:
            continue
        lock_path = os.path.join(directory, "poetry.lock")
        if not os.path.isfile(lock_path):
            continue
        try:
            with open(lock_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue

        if tomllib is not None:
            try:
                data = tomllib.loads(content)
                for entry in data.get("package", []):
                    if isinstance(entry, dict) and entry.get("name") and entry.get("version"):
                        versions[_normalize_pypi_name(str(entry["name"]))] = str(entry["version"])
            except Exception:
                pass
        else:  # pragma: no cover
            current_name = None
            for line in content.splitlines():
                line = line.strip()
                if line == "[[package]]":
                    current_name = None
                elif line.startswith("name ="):
                    current_name = line.split("=", 1)[1].strip().strip('"\'')
                elif line.startswith("version =") and current_name:
                    ver = line.split("=", 1)[1].strip().strip('"\'')
                    versions[_normalize_pypi_name(current_name)] = ver
                    current_name = None

        if versions:
            break
    return versions


def _parse_npm_spec(raw_spec: str) -> tuple[str | None, str, bool, str | None]:
    """
    Classifies an npm version spec.
    Returns: (usable_version, version_source, version_approximate, note)
    """
    spec = (raw_spec or "").strip()
    if not spec or spec in ("*", "latest", "next") or spec.startswith(("git+", "http://", "https://", "file:", "workspace:")):
        return None, "none", False, "No usable version specified; advisory lookup skipped"

    # Exact semver (optionally prefixed with '=') e.g. 4.17.15 or 1.2.3-beta.1
    exact_cand = spec[1:].strip() if spec.startswith("=") and not spec.startswith(("==", ">=", "<=")) else spec
    if re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", exact_cand):
        return exact_cand, "exact", False, None

    # Range expression: extract first concrete semver or major.minor base version
    m_full = re.search(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", spec)
    if m_full:
        return m_full.group(1), "range", True, "version approximate"

    m_minor = re.search(r"(\d+\.\d+)(?:\.[xX*])?", spec)
    if m_minor:
        return f"{m_minor.group(1)}.0", "range", True, "version approximate"

    return None, "none", False, "No usable version specified; advisory lookup skipped"


def _parse_pypi_spec(spec_str: str) -> tuple[str | None, str, bool, str | None]:
    """
    Classifies a requirements.txt version specifier string (e.g. '==2.25.1' or '>=2.25.0,<3.0').
    Returns: (usable_version, version_source, version_approximate, note)
    """
    spec = (spec_str or "").strip()
    if not spec:
        return None, "none", False, "No version pinned; advisory lookup skipped"

    clauses = [c.strip() for c in spec.split(",") if c.strip()]
    # 1. Exact pinned '==' or '===' without wildcards
    for clause in clauses:
        m_pin = re.fullmatch(r"={2,3}\s*([0-9][A-Za-z0-9._+-]*)", clause)
        if m_pin and "*" not in m_pin.group(1):
            return m_pin.group(1), "pinned", False, None

    # 2. Range specifiers (~=, >=, <=, >, <, ==x.y.*)
    for clause in clauses:
        m_range = re.match(r"^(?:~=|>=|<=|>|<|==)\s*([0-9][A-Za-z0-9._+-]*)", clause)
        if m_range:
            base = m_range.group(1).rstrip(".*")
            if base:
                return base, "range", True, "version approximate"

    return None, "none", False, "No usable version specified; advisory lookup skipped"


def resolve_project_dependencies(project_dir: str, manifest_path: str) -> dict[str, dict]:
    """
    Resolves dependencies from the manifest and nearby lockfiles using precedence:
    lockfile (package-lock.json, poetry.lock) > pinned == in requirements.txt >
    exact version in package.json > range base version ("version approximate") >
    no version (skipped with note).

    Returns a dict keyed by package name:
    {
        pkg_name: {
            "package_name": pkg_name,
            "version": str | None,
            "raw_spec": str,
            "version_source": "lockfile" | "pinned" | "exact" | "range" | "none",
            "version_approximate": bool,
            "note": str | None,
        }
    }
    """
    filename = os.path.basename(manifest_path)
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return {}

    manifest_dir = os.path.dirname(manifest_path)
    search_dirs = [d for d in dict.fromkeys([manifest_dir, project_dir]) if d]
    resolved: dict[str, dict] = {}

    if filename.endswith(".json"):
        lock_versions = _load_package_lock_versions(search_dirs)
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            return {}

        for section in ("dependencies", "devDependencies", "peerDependencies"):
            block = data.get(section)
            if not isinstance(block, dict):
                continue
            for pkg, raw_ver in block.items():
                if pkg in resolved:
                    continue
                raw_spec = str(raw_ver) if raw_ver is not None else ""
                if pkg in lock_versions:
                    resolved[pkg] = {
                        "package_name": pkg,
                        "version": lock_versions[pkg],
                        "raw_spec": raw_spec,
                        "version_source": "lockfile",
                        "version_approximate": False,
                        "note": "Resolved from package-lock.json",
                    }
                else:
                    ver, source, approx, note = _parse_npm_spec(raw_spec)
                    resolved[pkg] = {
                        "package_name": pkg,
                        "version": ver,
                        "raw_spec": raw_spec,
                        "version_source": source,
                        "version_approximate": approx,
                        "note": note,
                    }

    elif filename.endswith(".txt"):
        lock_versions = _load_poetry_lock_versions(search_dirs)
        for line in content.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            # Strip environment markers like '; python_version < "3.10"'
            line = line.split(";", 1)[0].strip()
            if not line:
                continue

            match = re.match(r"^([a-zA-Z0-9_\-\.]+)(?:\[[^\]]*\])?\s*(.*)$", line)
            if not match:
                continue
            pkg_name = match.group(1).lower()
            raw_spec = match.group(2).strip()
            norm_name = _normalize_pypi_name(pkg_name)

            if norm_name in lock_versions:
                resolved[pkg_name] = {
                    "package_name": pkg_name,
                    "version": lock_versions[norm_name],
                    "raw_spec": raw_spec,
                    "version_source": "lockfile",
                    "version_approximate": False,
                    "note": "Resolved from poetry.lock",
                }
            else:
                ver, source, approx, note = _parse_pypi_spec(raw_spec)
                resolved[pkg_name] = {
                    "package_name": pkg_name,
                    "version": ver,
                    "raw_spec": raw_spec,
                    "version_source": source,
                    "version_approximate": approx,
                    "note": note,
                }

    return resolved


def parse_dependencies(filename: str, content: str) -> list[str]:
    """
    Parses a package.json or requirements.txt file and returns a list of dependency names.
    """
    deps = set()
    
    if filename.endswith(".json"):
        try:
            data = json.loads(content)
            if "dependencies" in data:
                deps.update(data["dependencies"].keys())
            if "devDependencies" in data:
                deps.update(data["devDependencies"].keys())
            if "peerDependencies" in data:
                deps.update(data["peerDependencies"].keys())
        except json.JSONDecodeError:
            pass
            
    elif filename.endswith(".txt"):
        # Very basic requirements.txt parsing
        # Matches formats like:
        # requests==2.25.1
        # Flask>=1.1.2
        # pandas
        for line in content.splitlines():
            line = line.strip()
            # Ignore comments and empty lines
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            
            # Extract the package name (everything before ==, >=, <=, ~, >, <)
            match = re.match(r"^([a-zA-Z0-9_\-\.]+)", line)
            if match:
                deps.add(match.group(1).lower())
                
    return list(deps)

def parse_dependencies_with_versions(filename: str, content: str) -> dict[str, str]:
    """
    Parses a package.json or requirements.txt file and returns a dict of dependency names to versions.
    """
    deps = {}
    
    if filename.endswith(".json"):
        try:
            data = json.loads(content)
            for key in ["dependencies", "devDependencies", "peerDependencies"]:
                if key in data:
                    for pkg, ver in data[key].items():
                        # Clean version strings like ^1.0.0 or ~2.0.0
                        clean_ver = re.sub(r'^[~^><=]+', '', ver)
                        deps[pkg] = clean_ver
        except json.JSONDecodeError:
            pass
            
    elif filename.endswith(".txt"):
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
                
            # Extract package name and version
            match = re.match(r"^([a-zA-Z0-9_\-\.]+)(?:[=<>~]+(.*))?", line)
            if match:
                pkg_name = match.group(1).lower()
                version = match.group(2) if match.group(2) else "unknown"
                deps[pkg_name] = version
                
    return deps
