#!/usr/bin/env python3
"""Supply-chain gate: package sources, lockfile integrity, licenses, image digests and secret check (R0-012, ADR-0033).

Standard library only (Python 3.12+), so it runs inside both CI and the Docker-less gate sandbox.
Exit code 0 = pass, 1 = policy violation or unreadable input (fails closed).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import importlib.metadata
import json
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REVIEWS = Path("infra/devsandbox/license-reviews.json")
_TEXT_ERRORS = (OSError, UnicodeDecodeError)

ALLOWED_PYPI_REGISTRIES = frozenset({"https://pypi.org/simple", "https://pypi.org/simple/"})
ALLOWED_PYPI_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
ALLOWED_NPM_HOSTS = frozenset({"registry.npmjs.org"})
ALLOWED_NODE_RUNTIME_HOSTS = frozenset({"nodejs.org", "unofficial-builds.nodejs.org"})

# ADR-0033 section 3: permissive licenses allowed for code linked into the product.
ALLOWED_LICENSES = frozenset(
    {
        "MIT",
        "MIT-0",
        "0BSD",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSD-3-Clause-Clear",
        "Apache-2.0",
        "ISC",
        "PSF-2.0",
        "MPL-2.0",
        "Python-2.0",
    }
)

# ADR-0033 section 3: refused outright for linked code; never waivable via license-reviews.json.
REFUSED_PREFIXES = ("GPL", "AGPL", "SSPL", "ELASTIC", "BUSL")

LEGACY_LICENSE_MAP: Mapping[str, str] = {
    "mit": "MIT",
    "mit license": "MIT",
    "mit-0": "MIT-0",
    "0bsd": "0BSD",
    "isc": "ISC",
    "isc license": "ISC",
    "isc license (iscl)": "ISC",
    "apache 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0",
    "apache software license": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "bsd": "BSD-3-Clause",
    "bsd license": "BSD-3-Clause",
    "bsd-2-clause": "BSD-2-Clause",
    "2-clause bsd license": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "3-clause bsd license": "BSD-3-Clause",
    "new bsd license": "BSD-3-Clause",
    "psf": "PSF-2.0",
    "psf-2.0": "PSF-2.0",
    "python software foundation license": "PSF-2.0",
    "mpl-2.0": "MPL-2.0",
    "mozilla public license 2.0 (mpl 2.0)": "MPL-2.0",
    "gnu general public license v3 (gplv3)": "GPL-3.0-only",
    "gnu general public license v2 (gplv2)": "GPL-2.0-only",
    "gnu affero general public license v3": "AGPL-3.0-only",
    "gnu lesser general public license v3 (lgplv3)": "LGPL-3.0-only",
}

_SHA256_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}\b")
_SPDX_TOKEN = re.compile(r"\(|\)|\bAND\b|\bOR\b|\bWITH\b|[A-Za-z0-9.+_-]+")
_INSTALL_SCRIPT_KEYS = ("preinstall", "install", "postinstall")
_DOCKER_IMAGE_YAML = re.compile(r"^\s*image:\s*['\"]?([^\s'\"#]+)")
_DOCKERFILE_FROM = re.compile(r"^\s*FROM\s+(?:--[^\s]+\s+)*([^\s]+)(?:\s+AS\s+([A-Za-z0-9_.-]+))?", re.IGNORECASE)
_DOCKERFILE_COPY_FROM = re.compile(r"^\s*COPY\s+.*--from=([^\s]+)", re.IGNORECASE)
_DOCKERFILE_SYNTAX = re.compile(r"^\s*#\s*syntax\s*=\s*([^\s#]+)", re.IGNORECASE)
_MAKEFILE_IMAGE = re.compile(r"^\s*[A-Z0-9_]*IMAGE\s*:?=\s*([^\s#]+)")
_NPMRC_REGISTRY = re.compile(r"^\s*(?:@[A-Za-z0-9._-]+:)?registry\s*=\s*(.+?)\s*$", re.IGNORECASE)
_SHELL_DEFAULT = re.compile(r"\$\{[^:}]+:-([^}]+)\}")
_HIGH_CONFIDENCE_SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bsk-ant-[A-Za-z0-9_-]{20,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{16,}"
    r"|-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
)
_SECRET_SCAN_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", ".next", "__pycache__", "reports", "var"})
_SECRET_SCAN_SKIP_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".pdf", ".zip"})
_IO_JSON_ERRORS = (OSError, ValueError)
_TOML_ERRORS = (OSError, tomllib.TOMLDecodeError)
_LOCK_READ_ERRORS = (OSError, UnicodeDecodeError)


@dataclass(frozen=True)
class Violation:
    category: str
    detail: str

    def format(self) -> str:
        return f"FAIL [{self.category}]: {self.detail}"


@dataclass(frozen=True)
class LicenseReview:
    ecosystem: str
    package: str
    license: str
    reviewed_on: str
    reason: str
    version: str | None = None


def load_reviews(path: Path) -> tuple[dict[tuple[str, str], LicenseReview], list[Violation]]:
    if not path.exists():
        return {}, [Violation("reviews", f"missing review file: {path}")]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except _IO_JSON_ERRORS as exc:
        return {}, [Violation("reviews", f"unreadable review file {path}: {exc}")]
    if not isinstance(raw, dict) or not isinstance(raw.get("reviews"), list):
        return {}, [Violation("reviews", f"invalid review file structure: {path}")]
    reviews: dict[tuple[str, str], LicenseReview] = {}
    violations: list[Violation] = []
    for entry in raw["reviews"]:
        if not isinstance(entry, dict):
            violations.append(Violation("reviews", "non-object entry in license reviews"))
            continue
        eco = str(entry.get("ecosystem", "")).strip().lower()
        pkg = str(entry.get("package", "")).strip().lower()
        lic = str(entry.get("license", "")).strip()
        date = str(entry.get("reviewed_on", "")).strip()
        reason = str(entry.get("reason", "")).strip()
        ver_raw = entry.get("version")
        version = str(ver_raw).strip() if ver_raw is not None and str(ver_raw).strip() else None
        if not (eco and pkg and lic and date and reason):
            violations.append(Violation("reviews", f"incomplete review entry: {entry}"))
            continue
        if is_refused_token(lic):
            violations.append(Violation("reviews", f"refused license cannot be reviewed/waived: {eco}:{pkg} ({lic})"))
            continue
        reviews[(eco, pkg)] = LicenseReview(eco, pkg, lic, date, reason, version)
    return reviews, violations


def is_refused_token(token: str) -> bool:
    upper = token.strip().upper()
    if re.match(r"^(?:A?GPL|SSPL|BUSL)", upper):
        return True
    if upper.startswith("LGPL"):
        return False
    return any(upper == p or upper.startswith(f"{p}-") or upper.startswith(f"{p} ") for p in REFUSED_PREFIXES)


def normalize_license_string(raw: str) -> str:
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return "UNKNOWN"
    mapped = LEGACY_LICENSE_MAP.get(cleaned.lower())
    if mapped:
        return mapped
    return cleaned


class _SpdxSyntaxError(Exception):
    pass


class _SpdxParser:
    """Order-independent SPDX expression evaluator: returns 'allowed', 'refused', or 'review'."""

    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def parse(self) -> str:
        if not self.tokens:
            raise _SpdxSyntaxError("empty expression")
        result = self._parse_or()
        if self.pos != len(self.tokens):
            raise _SpdxSyntaxError(f"unexpected token {self.tokens[self.pos]!r}")
        return result

    def _peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _parse_or(self) -> str:
        left = self._parse_and()
        while self._peek() == "OR":
            self.pos += 1
            right = self._parse_and()
            if left == "allowed" or right == "allowed":
                left = "allowed"
            elif left == "review" or right == "review":
                left = "review"
            else:
                left = "refused"
        return left

    def _parse_and(self) -> str:
        left = self._parse_atom()
        while self._peek() == "AND":
            self.pos += 1
            right = self._parse_atom()
            if left == "refused" or right == "refused":
                left = "refused"
            elif left == "review" or right == "review":
                left = "review"
            else:
                left = "allowed"
        return left

    def _parse_atom(self) -> str:
        tok = self._peek()
        if tok is None:
            raise _SpdxSyntaxError("unexpected end of expression")
        if tok == "(":
            self.pos += 1
            inner = self._parse_or()
            if self._peek() != ")":
                raise _SpdxSyntaxError("missing closing parenthesis")
            self.pos += 1
            return inner
        if tok in (")", "AND", "OR", "WITH"):
            raise _SpdxSyntaxError(f"unexpected operator {tok!r}")
        self.pos += 1
        has_exception = False
        if self._peek() == "WITH":
            self.pos += 1
            exc_tok = self._peek()
            if exc_tok is None or exc_tok in ("(", ")", "AND", "OR", "WITH"):
                raise _SpdxSyntaxError("missing WITH exception")
            self.pos += 1
            has_exception = True
        canonical = normalize_license_string(tok)
        if is_refused_token(canonical):
            return "refused"
        if not has_exception and canonical in ALLOWED_LICENSES:
            return "allowed"
        return "review"


def classify_license(raw: str) -> tuple[str, str]:
    """Return (decision: 'allowed'|'review'|'refused'|'invalid', normalized_license)."""
    normalized = normalize_license_string(raw)
    if normalized == "UNKNOWN":
        return "review", "UNKNOWN"
    if normalized in ALLOWED_LICENSES:
        return "allowed", normalized
    tokens = _SPDX_TOKEN.findall(normalized)
    if not tokens:
        return "invalid", normalized
    # Parse complete SPDX expression first so `MIT OR GPL-3.0-only` and `GPL-3.0-only OR MIT` agree (review M9).
    if "".join(tokens) == re.sub(r"\s+", "", normalized):
        try:
            return _SpdxParser(tokens).parse(), normalized
        except _SpdxSyntaxError:
            return "invalid", normalized
    # Free-form prose license string (e.g. legacy Trove text not in LEGACY_LICENSE_MAP): refuse strong copyleft.
    upper = normalized.upper()
    if any(re.search(rf"\b{prefix}\b", upper) for prefix in REFUSED_PREFIXES) and "LGPL" not in upper:
        return "refused", normalized
    return "review", normalized


def check_package_license(
    ecosystem: str,
    package: str,
    raw_licenses: Iterable[str],
    reviews: Mapping[tuple[str, str], LicenseReview],
    matched_reviews: set[tuple[str, str]],
    *,
    version: str | None = None,
) -> Violation | None:
    """Evaluate all declared license metadata for one package (refusing any conflicting refused classifier)."""
    candidates = list(raw_licenses) or ["UNKNOWN"]
    decisions = [classify_license(raw) for raw in candidates]
    for decision, normalized in decisions:
        if decision == "refused":
            return Violation("license", f"{ecosystem}:{package} has refused license '{normalized}'")
        if decision == "invalid":
            return Violation("license", f"{ecosystem}:{package} has malformed license expression '{normalized}'")
    if all(decision == "allowed" for decision, _ in decisions):
        return None
    unallowed = [normalized for decision, normalized in decisions if decision != "allowed"]
    key = (ecosystem.lower(), package.lower())
    review = reviews.get(key)
    if review is not None and all(u == review.license for u in unallowed):
        if review.version is not None and version != review.version:
            return Violation(
                "license",
                f"{ecosystem}:{package} version '{version}' does not match reviewed version '{review.version}'",
            )
        matched_reviews.add(key)
        return None
    if review is not None:
        return Violation(
            "license",
            f"{ecosystem}:{package} license '{unallowed[0]}' does not match reviewed license '{review.license}'",
        )
    return Violation("license", f"{ecosystem}:{package} license '{unallowed[0]}' requires a review note")


def _extract_python_licenses(metadata: Any) -> list[str]:
    """Collect License-Expression (if present) or BOTH short License and all License :: classifiers (review M4)."""
    expr = metadata.get("License-Expression")
    if expr and str(expr).strip():
        return [str(expr).strip()]
    found: list[str] = []
    lic = metadata.get("License")
    if lic and str(lic).strip() and "\n" not in str(lic).strip() and len(str(lic).strip()) <= 120:
        cand = str(lic).strip()
        if cand.upper() != "UNKNOWN":
            found.append(cand)
    classifiers = [c for c in metadata.get_all("Classifier", []) if c.startswith("License ::")]
    for clf in classifiers:
        leaf = clf.split("::")[-1].strip()
        if leaf.lower() not in ("osi approved", "other/proprietary license"):
            found.append(leaf)
    if not found and lic and str(lic).strip():
        found.append(str(lic).strip().splitlines()[0][:120])
    return found or ["UNKNOWN"]


def check_uv_lock(lock_path: Path) -> tuple[dict[str, str], list[Violation]]:
    if not lock_path.exists():
        return {}, [Violation("python-source", f"missing lockfile: {lock_path}")]
    try:
        data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except _TOML_ERRORS as exc:
        return {}, [Violation("python-source", f"unreadable uv.lock: {exc}")]
    packages = data.get("package", [])
    if not isinstance(packages, list) or not packages:
        return {}, [Violation("python-source", "uv.lock contains no packages")]
    violations: list[Violation] = []
    locked: dict[str, str] = {}
    for pkg in packages:
        if not isinstance(pkg, dict):
            violations.append(Violation("python-source", "malformed package entry in uv.lock"))
            continue
        name = str(pkg.get("name", "<unknown>"))
        version = str(pkg.get("version", ""))
        source = pkg.get("source")
        if not isinstance(source, dict):
            violations.append(Violation("python-source", f"{name}: missing source"))
            continue
        if source == {"virtual": "."}:
            continue
        locked[name.lower().replace("_", "-")] = version
        registry = source.get("registry")
        if set(source.keys()) != {"registry"} or registry not in ALLOWED_PYPI_REGISTRIES:
            violations.append(Violation("python-source", f"{name}: disallowed source {source!r}"))
            continue
        artifacts: list[dict[str, Any]] = []
        if isinstance(pkg.get("sdist"), dict):
            artifacts.append(pkg["sdist"])
        wheels = pkg.get("wheels", [])
        if isinstance(wheels, list):
            artifacts.extend(w for w in wheels if isinstance(w, dict))
        if not artifacts:
            violations.append(Violation("python-source", f"{name}: no sdist or wheel artifacts recorded"))
            continue
        for art in artifacts:
            url = str(art.get("url", ""))
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname not in ALLOWED_PYPI_HOSTS:
                violations.append(Violation("python-source", f"{name}: disallowed artifact URL {url!r}"))
            digest = str(art.get("hash", ""))
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                violations.append(Violation("python-source", f"{name}: missing/invalid sha256 hash on {url!r}"))
    return locked, violations


def _python_dir_version(path: Path) -> tuple[int, ...]:
    match = re.match(r"^python(\d+)\.(\d+)$", path.parent.name)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def find_python_site_packages(root: Path, override: Path | None) -> tuple[Path | None, list[Violation]]:
    if override is not None:
        return (override if override.is_dir() else None), []
    candidates = sorted((root / ".venv" / "lib").glob("python*/site-packages"), key=_python_dir_version)
    if len(candidates) > 1:
        return None, [Violation("python-license", f"multiple site-packages directories in .venv: {candidates}")]
    return (candidates[0] if candidates else None), []


def check_python_licenses(
    site_packages: Path | None,
    locked: Mapping[str, str],
    reviews: Mapping[tuple[str, str], LicenseReview],
    matched_reviews: set[tuple[str, str]],
    *,
    reconcile: bool = True,
) -> tuple[int, list[Violation]]:
    if site_packages is None or not site_packages.is_dir():
        return 0, [Violation("python-license", "Python site-packages directory not found (run `make bootstrap`)")]
    dists = sorted(
        importlib.metadata.distributions(path=[str(site_packages)]),
        key=lambda d: str(d.metadata.get("Name", "")).lower(),
    )
    if not dists:
        return 0, [Violation("python-license", f"no installed Python packages found in {site_packages}")]
    violations: list[Violation] = []
    installed: dict[str, str] = {}
    for dist in dists:
        name = str(dist.metadata.get("Name") or dist.name or "").strip()
        if not name:
            continue
        norm = name.lower().replace("_", "-")
        if norm in installed:
            continue
        version = str(dist.metadata.get("Version") or dist.version or "").strip()
        installed[norm] = version
        raw_list = _extract_python_licenses(dist.metadata)
        if violation := check_package_license("python", name, raw_list, reviews, matched_reviews, version=version):
            violations.append(violation)
    if reconcile and locked:
        # Every installed package must match uv.lock (no unpinned/injected packages in .venv).
        for pkg, ver in sorted(installed.items()):
            if pkg not in locked:
                violations.append(Violation("python-reconcile", f"installed package {pkg}=={ver} is not in uv.lock"))
            elif locked[pkg] and locked[pkg] != ver:
                violations.append(Violation("python-reconcile", f"{pkg}: installed {ver} != locked {locked[pkg]}"))
    return len(installed), violations


_SRI_LENGTHS = {"sha256": 32, "sha384": 48, "sha512": 64}
_SRI_HASH = re.compile(r"""['"]?integrity['"]?\s*:\s*['"]?(sha(?:256|384|512))-([A-Za-z0-9+/=]+)""")


def _has_valid_sri(body: str) -> bool:
    for match in _SRI_HASH.finditer(body):
        algo, b64 = match.group(1), match.group(2)
        try:
            raw = base64.b64decode(b64, validate=True)
        except binascii.Error:
            continue
        if len(raw) == _SRI_LENGTHS[algo]:
            return True
    return False


def _check_npm_configs(web_dir: Path, root: Path) -> list[Violation]:
    violations: list[Violation] = []
    for path in (root / ".npmrc", web_dir / ".npmrc"):
        if not path.exists():
            continue
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            m = _NPMRC_REGISTRY.match(line)
            if m:
                val = m.group(1).strip().strip("'\"")
                parsed = urlparse(val)
                if parsed.scheme != "https" or parsed.hostname not in ALLOWED_NPM_HOSTS:
                    violations.append(Violation("npm-source", f"{path}:{lineno}: disallowed registry {val!r}"))
    for ws in (root / "pnpm-workspace.yaml", web_dir / "pnpm-workspace.yaml"):
        if ws.exists():
            text = ws.read_text(encoding="utf-8")
            allowed_keys = {
                "packages",
                "catalog",
                "catalogs",
                "neverBuiltDependencies",
                "peerDependencyRules",
                "supportedArchitectures",
                "ignoredBuiltDependencies",
            }
            forbidden = (
                r"(?i)\b(?:pnpmfile|overrides|registry|registries|onlyBuiltDependencies|patchedDependencies|"
                r"allowBuilds|dangerouslyAllowAllBuilds)\b"
            )
            content_lines = [re.split(r"\s+#", raw, maxsplit=1)[0] for raw in text.splitlines()]
            if any(re.search(forbidden, line) for line in content_lines):
                violations.append(Violation("npm-source", f"{ws}: forbidden build/registry key mention"))
            root_key_seen = False
            for lineno, raw in enumerate(text.splitlines(), 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                uncommented = re.split(r"\s+#", raw, maxsplit=1)[0]
                if re.search(r"\\[xXuU]", uncommented):
                    violations.append(Violation("npm-source", f"{ws}:{lineno}: YAML escapes are disallowed"))
                if re.search(r"(?:^|[,{]\s*)['\"][^'\"]+['\"]\s*:", uncommented):
                    violations.append(Violation("npm-source", f"{ws}:{lineno}: quoted workspace keys are disallowed"))
                if "{" in uncommented or "}" in uncommented:
                    violations.append(Violation("npm-source", f"{ws}:{lineno}: inline flow mappings are disallowed"))
                # This file has only a small, auditable subset of YAML. Reject flow maps,
                # quoted keys, inline comments, and other non-allowlisted top-level forms.
                if raw.startswith((" ", "\t")):
                    if not root_key_seen:
                        violations.append(
                            Violation("npm-source", f"{ws}:{lineno}: indented content before first root key")
                        )
                    continue
                match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*):(?:\s*|\s+#.*)?", uncommented)
                if not match or match.group(1) not in allowed_keys:
                    violations.append(
                        Violation("npm-source", f"{ws}:{lineno}: unknown or unsafe workspace key/form {line!r}")
                    )
                if re.search(
                    r"(?:^|[{,]\s*)['\"]?(?:onlyBuiltDependencies|patchedDependencies|allowBuilds|"
                    r"dangerouslyAllowAllBuilds|registry)['\"]?\s*:",
                    raw,
                ):
                    violations.append(Violation("npm-source", f"{ws}:{lineno}: forbidden workspace policy key"))
                if match and match.group(1) in allowed_keys:
                    root_key_seen = True
    return violations


def check_pnpm_lock(lock_path: Path, web_dir: Path, root: Path) -> tuple[int, list[Violation]]:
    violations = _check_npm_configs(web_dir, root)
    if not lock_path.exists():
        violations.append(Violation("npm-source", f"missing lockfile: {lock_path}"))
        return 0, violations
    try:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
    except _LOCK_READ_ERRORS as exc:
        violations.append(Violation("npm-source", f"unreadable pnpm-lock.yaml: {exc}"))
        return 0, violations

    in_packages = False
    current_pkg: str | None = None
    pkg_lines: list[str] = []
    checked = 0
    top_keys = {
        "lockfileVersion",
        "settings",
        "overrides",
        "packageExtensions",
        "patchedDependencies",
        "importers",
        "packages",
        "snapshots",
        "catalogs",
    }
    document_seen = False
    document_count = 0
    document_has_lock_version = False

    def _check_res_fields(pkg_name: str, fields: dict[str, str], *, is_node_runtime: bool) -> None:
        allowed_keys = (
            {"integrity", "tarball", "url", "type", "archive", "bin", "prefix"}
            if is_node_runtime
            else {"integrity", "tarball", "url"}
        )
        for key in fields:
            if key not in allowed_keys:
                violations.append(Violation("npm-source", f"{pkg_name}: disallowed resolution key {key!r}"))
        integrity = fields.get("integrity", "").strip("'\"")
        if not re.fullmatch(r"sha(?:256|384|512)-[A-Za-z0-9+/=]+", integrity) or not _has_valid_sri(
            f"integrity: {integrity}"
        ):
            violations.append(Violation("npm-source", f"{pkg_name}: missing or invalid integrity hash"))
        for url_key in ("tarball", "url"):
            if url_key in fields:
                url = fields[url_key].strip("'\"")
                parsed = urlparse(url)
                allowed = ALLOWED_NODE_RUNTIME_HOSTS if is_node_runtime else ALLOWED_NPM_HOSTS
                if parsed.scheme != "https" or parsed.hostname not in allowed:
                    violations.append(Violation("npm-source", f"{pkg_name}: disallowed resolution URL {url!r}"))

    def finalize(pkg_name: str, block: list[str]) -> None:
        nonlocal checked
        checked += 1
        body = "\n".join(re.split(r"\s+#", line, maxsplit=1)[0] for line in block)
        for bad_marker in ("git+", "github:", "gitlab:", "bitbucket:", "file:", "link:"):
            if bad_marker in body:
                violations.append(Violation("npm-source", f"{pkg_name}: disallowed non-registry source ({bad_marker})"))
        is_node_runtime = pkg_name.startswith("node@runtime:")
        res_start: int | None = None
        for idx, raw in enumerate(block):
            if re.search(r"\\[xXuU]", raw) or re.search(r"(?:^|[\s,{])[&*][A-Za-z0-9_-]+|(?:^|[\s,{])<<\s*:", raw):
                violations.append(
                    Violation("npm-source", f"{pkg_name}: disallowed YAML escape/anchor/merge in package")
                )
            indent = len(raw) - len(raw.lstrip())
            content = raw.strip()
            if indent == 4 and re.match(r"^resolution\s*:", content):
                if res_start is not None:
                    violations.append(Violation("npm-source", f"{pkg_name}: duplicate resolution key"))
                res_start = idx
        if res_start is None:
            violations.append(Violation("npm-source", f"{pkg_name}: missing resolution block"))
            return
        res_header = block[res_start].strip()
        after_colon = res_header.split(":", 1)[1].strip()
        if after_colon:
            # Strict single-line flow mapping: `{key: value, ...}` with no comments, escapes, or unclosed braces.
            if not (after_colon.startswith("{") and after_colon.endswith("}")) or "#" in after_colon:
                violations.append(Violation("npm-source", f"{pkg_name}: malformed flow resolution {after_colon!r}"))
                return
            inner = after_colon[1:-1].strip()
            if "{" in inner or "}" in inner:
                violations.append(Violation("npm-source", f"{pkg_name}: nested braces in flow resolution disallowed"))
                return
            fields: dict[str, str] = {}
            for item in inner.split(","):
                item = item.strip()
                if not item:
                    continue
                pair = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.+)", item)
                if not pair:
                    violations.append(Violation("npm-source", f"{pkg_name}: invalid flow resolution entry {item!r}"))
                    return
                key, val = pair.group(1), pair.group(2).strip()
                if key in fields:
                    violations.append(Violation("npm-source", f"{pkg_name}: duplicate resolution key {key!r}"))
                    return
                fields[key] = val
            _check_res_fields(pkg_name, fields, is_node_runtime=is_node_runtime)
            return

        # Block form (`resolution:` followed by indented sub-lines, e.g. node@runtime variants).
        sub_lines: list[tuple[int, str]] = []
        for raw in block[res_start + 1 :]:
            indent = len(raw) - len(raw.lstrip())
            if indent <= 4:
                break
            if "#" in raw or "{" in raw or "}" in raw:
                violations.append(
                    Violation("npm-source", f"{pkg_name}: disallowed comment/flow inside block resolution")
                )
                return
            sub_lines.append((indent, raw.strip()))
        if not sub_lines:
            violations.append(Violation("npm-source", f"{pkg_name}: empty resolution block"))
            return
        if is_node_runtime and any(c == "type: variations" for _, c in sub_lines):
            variant_fields: list[dict[str, str]] = []
            cur_variant: dict[str, str] | None = None
            variant_indent = 0
            for indent, content in sub_lines:
                if content == "- resolution:":
                    if cur_variant is not None:
                        variant_fields.append(cur_variant)
                    cur_variant = {}
                    variant_indent = indent
                    continue
                if cur_variant is not None:
                    if indent <= variant_indent + 2:
                        variant_fields.append(cur_variant)
                        cur_variant = None
                        continue
                    if indent == variant_indent + 4:
                        pair = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)", content)
                        if not pair:
                            violations.append(
                                Violation("npm-source", f"{pkg_name}: invalid variant resolution line {content!r}")
                            )
                            return
                        cur_variant[pair.group(1)] = pair.group(2).strip()
            if cur_variant is not None:
                variant_fields.append(cur_variant)
            if not variant_fields:
                violations.append(Violation("npm-source", f"{pkg_name}: node runtime has no variant resolutions"))
                return
            for vf in variant_fields:
                _check_res_fields(pkg_name, vf, is_node_runtime=True)
        else:
            block_fields: dict[str, str] = {}
            for _, content in sub_lines:
                pair = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.+)", content)
                if not pair:
                    violations.append(Violation("npm-source", f"{pkg_name}: invalid block resolution line {content!r}"))
                    return
                block_fields[pair.group(1)] = pair.group(2).strip()
            _check_res_fields(pkg_name, block_fields, is_node_runtime=is_node_runtime)

    for lineno, raw_line in enumerate(lines, 1):
        if raw_line.lstrip().startswith("#"):
            continue
        if re.search(r"(?:^|[\s,{])[&*][A-Za-z0-9_-]+|(?:^|[\s,{])<<\s*:", raw_line):
            violations.append(Violation("npm-source", f"YAML anchor/alias/merge key disallowed at line {lineno}"))
        if not raw_line.startswith(" ") and raw_line.strip():
            stripped_top = raw_line.strip()
            if stripped_top == "---":
                if document_seen:
                    if not document_has_lock_version:
                        violations.append(
                            Violation("npm-source", f"incomplete pnpm-lock.yaml document before line {lineno}")
                        )
                    document_count += 1
                    if document_count > 2:
                        violations.append(
                            Violation("npm-source", "more than two pnpm-lock.yaml documents are disallowed")
                        )
                else:
                    document_seen = True
                document_has_lock_version = False
                in_packages = False
                continue
            top_match = re.match(r"^([A-Za-z][A-Za-z0-9_-]*):(?:\s|$)", stripped_top)
            if not top_match or top_match.group(1) not in top_keys:
                violations.append(Violation("npm-source", f"unknown or quoted top-level key: {stripped_top!r}"))
            elif top_match.group(1) == "lockfileVersion":
                if not re.fullmatch(r"lockfileVersion:\s*['\"]?9\.0['\"]?", stripped_top):
                    violations.append(Violation("npm-source", f"unsupported lockfile version at line {lineno}"))
                document_has_lock_version = True
            if current_pkg is not None:
                finalize(current_pkg, pkg_lines)
                current_pkg, pkg_lines = None, []
            in_packages = raw_line == "packages:"
            if stripped_top.startswith("packages") and not in_packages:
                violations.append(Violation("npm-source", f"unsafe packages header at line {lineno}: {stripped_top!r}"))
            continue
        if not in_packages or not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if raw_line.startswith("  ") and not raw_line.startswith("   "):
            if current_pkg is not None:
                finalize(current_pkg, pkg_lines)
            stripped = raw_line.strip()
            # Inline package entries (`pkg: {...}`) are rejected so resolution parsing cannot be spoofed.
            if stripped.endswith(":"):
                current_pkg = stripped[:-1].strip("'\"")
                pkg_lines = []
            else:
                violations.append(
                    Violation("npm-source", f"inline or malformed package line in pnpm-lock.yaml: {stripped!r}")
                )
                current_pkg, pkg_lines = None, []
        elif current_pkg is not None and raw_line.startswith("    "):
            # Package metadata is nested four spaces. A second package selector at this
            # level is malformed and must not be silently treated as metadata.
            candidate = raw_line.strip().strip("'\"").removeprefix("/")
            if re.match(r"(?:@[^/\s]+/)?[^@\s]+@[^:]+:", candidate):
                violations.append(
                    Violation("npm-source", f"unexpected package key indentation at line {lineno}: {candidate!r}")
                )
                current_pkg = None
                pkg_lines = []
            else:
                pkg_lines.append(raw_line)
        else:
            violations.append(
                Violation("npm-source", f"unexpected indentation/format under packages at line {lineno}: {raw_line!r}")
            )
    if current_pkg is not None:
        finalize(current_pkg, pkg_lines)
    if document_seen and not document_has_lock_version:
        violations.append(Violation("npm-source", "final pnpm-lock.yaml document lacks lockfileVersion"))
    if document_count == 0:
        violations.append(Violation("npm-source", "pnpm-lock.yaml document marker is missing"))

    if checked == 0:
        violations.append(Violation("npm-source", "pnpm-lock.yaml contains no packages"))
    return checked, violations


def _iter_npm_package_jsons(node_modules: Path) -> Iterable[Path]:
    pnpm_store = node_modules / ".pnpm"
    if pnpm_store.is_dir():
        for pkg_dir in sorted(pnpm_store.iterdir()):
            nm2 = pkg_dir / "node_modules"
            if not nm2.is_dir():
                continue
            for entry in sorted(nm2.iterdir()):
                if entry.is_symlink():
                    continue
                if entry.name.startswith("@") and entry.is_dir():
                    for scoped in sorted(entry.iterdir()):
                        if not scoped.is_symlink() and (scoped / "package.json").is_file():
                            yield scoped / "package.json"
                elif (entry / "package.json").is_file():
                    yield entry / "package.json"
        return
    for entry in sorted(node_modules.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.name.startswith("@") and entry.is_dir():
            for scoped in sorted(entry.iterdir()):
                if not scoped.is_symlink() and (scoped / "package.json").is_file():
                    yield scoped / "package.json"
        elif (entry / "package.json").is_file():
            yield entry / "package.json"


def _extract_npm_license(pkg_data: Mapping[str, Any]) -> str:
    lic = pkg_data.get("license")
    if isinstance(lic, str) and lic.strip():
        return lic.strip()
    if isinstance(lic, dict) and isinstance(lic.get("type"), str) and lic["type"].strip():
        return str(lic["type"]).strip()
    licenses = pkg_data.get("licenses")
    if isinstance(licenses, list):
        types = [str(item.get("type", "")).strip() for item in licenses if isinstance(item, dict) and item.get("type")]
        if types:
            return " OR ".join(types)
    return "UNKNOWN"


def check_npm_packages(
    node_modules: Path,
    reviews: Mapping[tuple[str, str], LicenseReview],
    matched_reviews: set[tuple[str, str]],
    locked_packages: set[tuple[str, str]] | None = None,
) -> tuple[int, list[Violation]]:
    if not node_modules.is_dir():
        return 0, [Violation("npm-license", f"node_modules not found: {node_modules} (run `make bootstrap`)")]
    violations: list[Violation] = []
    seen: set[str] = set()
    for pkg_json in _iter_npm_package_jsons(node_modules):
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
        except _IO_JSON_ERRORS as exc:
            violations.append(Violation("npm-license", f"unreadable {pkg_json}: {exc}"))
            continue
        name = str(data.get("name", "")).strip()
        version = str(data.get("version", "")).strip()
        if not name:
            violations.append(Violation("npm-license", f"missing package name in {pkg_json}"))
            continue
        key = pkg_json.resolve().relative_to(node_modules.resolve()).as_posix()
        if key in seen:
            continue
        seen.add(key)
        if locked_packages is not None and (name.lower(), version) not in locked_packages:
            violations.append(
                Violation("npm-license", f"installed package {name}@{version} is absent from pnpm-lock.yaml")
            )
        raw = _extract_npm_license(data)
        if violation := check_package_license("npm", name, [raw], reviews, matched_reviews, version=version):
            violations.append(violation)
        scripts = data.get("scripts")
        if isinstance(scripts, dict):
            found = [s for s in _INSTALL_SCRIPT_KEYS if s in scripts]
            if found:
                violations.append(
                    Violation("npm-script", f"{name}@{version}: unreviewed install script(s): {', '.join(found)}")
                )
    if not seen:
        violations.append(Violation("npm-license", f"no installed npm packages found in {node_modules}"))
    return len(seen), violations


def locked_npm_packages(lock_text: str) -> set[tuple[str, str]]:
    """Return package/version pairs from the top-level verified packages section only."""
    locked: set[tuple[str, str]] = set()
    in_packages = False
    for line in lock_text.splitlines():
        if line and not line[0].isspace() and not line.lstrip().startswith("#"):
            if line.strip() == "packages:":
                in_packages = True
                continue
            in_packages = False
        if not in_packages:
            continue
        match = re.match(r"^  ['\"]?/?(.+?)['\"]?:(?:\s*\{\})?\s*$", line)
        if not match:
            continue
        selector = match.group(1)
        if selector.startswith("node@runtime:"):
            locked.add(("node", selector.removeprefix("node@runtime:")))
            continue
        selector = selector.split("(", 1)[0]
        name, sep, version = selector.rpartition("@")
        if sep and name and version:
            locked.add((name.lower(), version))
    return locked


def _container_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in ("compose.yaml", "Makefile"):
        p = root / rel
        if p.is_file():
            files.append(p)
    for p in sorted(root.rglob("*")):
        if any(part in _SECRET_SCAN_SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if not p.is_file():
            continue
        lower_name = p.name.lower()
        if lower_name.startswith(("dockerfile", "containerfile")) or lower_name.endswith(
            (".dockerfile", ".containerfile")
        ):
            files.append(p)
        elif p.name.startswith(("compose", "docker-compose")) and p.suffix in (".yml", ".yaml"):
            files.append(p)
        elif p.parent == root / ".github" / "workflows" and p.suffix in (".yml", ".yaml"):
            files.append(p)
        elif (root / "infra") in p.parents and p.suffix in (".yml", ".yaml"):
            files.append(p)
    return sorted(set(files))


def _check_image_ref(img: str, rel: str, lineno: int, violations: list[Violation]) -> int:
    # Unwrap `${VAR:-default}` shell defaults so unpinned fallbacks are checked too (review M4).
    m_def = _SHELL_DEFAULT.search(img)
    if m_def:
        img = m_def.group(1)
    elif "${" in img or "$(" in img:
        violations.append(Violation("container-digest", f"{rel}:{lineno}: unresolved dynamic image reference {img!r}"))
        return 1
    if not _SHA256_DIGEST.search(img):
        violations.append(Violation("container-digest", f"{rel}:{lineno}: unpinned image {img!r}"))
    return 1


def check_container_digests(root: Path) -> tuple[int, list[Violation]]:
    violations: list[Violation] = []
    checked = 0
    for path in _container_files(root):
        rel = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        stages: set[str] = set()
        lower_name = path.name.lower()
        is_dockerfile = lower_name.startswith(("dockerfile", "containerfile")) or lower_name.endswith(
            (".dockerfile", ".containerfile")
        )
        if is_dockerfile:
            logical_lines: list[tuple[int, str]] = []
            pending, start_line = "", 0
            for lineno, line in enumerate(lines, 1):
                stripped_line = line.lstrip()
                if stripped_line.startswith("#"):
                    if not pending and _DOCKERFILE_SYNTAX.match(line):
                        logical_lines.append((lineno, line))
                    continue
                if not pending:
                    start_line = lineno
                pending += (" " if pending else "") + line.rstrip().removesuffix("\\").strip()
                if line.rstrip().endswith("\\"):
                    continue
                logical_lines.append((start_line, pending))
                pending = ""
            if pending:
                logical_lines.append((start_line, pending))
        else:
            logical_lines = list(enumerate(lines, 1))
        for lineno, raw_line in logical_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if is_dockerfile:
                if ms := _DOCKERFILE_SYNTAX.match(raw_line):
                    checked += _check_image_ref(ms.group(1), rel, lineno, violations)
                    continue
                if stripped.startswith("#"):
                    continue
                instruction = re.sub(r"^(?:ONBUILD\s+)+", "", raw_line.strip(), flags=re.IGNORECASE)
                if mf := _DOCKERFILE_FROM.match(instruction):
                    img, alias = mf.group(1), mf.group(2)
                    if img.lower() != "scratch" and img.lower() not in stages:
                        checked += _check_image_ref(img, rel, lineno, violations)
                    if alias:
                        stages.add(alias.lower())
                else:
                    for mount in re.findall(r"--mount=([^\s]+)", instruction, flags=re.IGNORECASE):
                        for option in mount.split(","):
                            cleaned = option.strip().strip("'\"")
                            if cleaned.lower().startswith("from="):
                                src = cleaned.split("=", 1)[1].strip("'\"")
                                if src.lower() not in stages:
                                    checked += _check_image_ref(src, rel, lineno, violations)
                    if mc := _DOCKERFILE_COPY_FROM.match(instruction):
                        src = mc.group(1).strip("'\"")
                        if src.lower() not in stages and not src.isdigit():
                            checked += _check_image_ref(src, rel, lineno, violations)
                continue
            if stripped.startswith("#"):
                continue
            if path.name == "Makefile":
                if mm := _MAKEFILE_IMAGE.match(raw_line):
                    checked += _check_image_ref(mm.group(1), rel, lineno, violations)
            else:
                refs = re.findall(r"(?:['\"]?image['\"]?)\s*:\s*['\"]?([^,\s\"']+)", raw_line)
                refs.extend(re.findall(r"['\"]?container['\"]?\s*:\s*['\"]?([^,\s\"']+)", raw_line, re.IGNORECASE))
                empty_key = re.search(r"['\"]?(?:image|container)['\"]?\s*:\s*(?:#.*)?$", raw_line, re.IGNORECASE)
                if empty_key:
                    for following in lines[lineno:]:
                        if not following.strip() or following.lstrip().startswith("#"):
                            continue
                        if len(following) - len(following.lstrip()) <= len(raw_line) - len(raw_line.lstrip()):
                            break
                        candidate = following.strip().split("#", 1)[0].strip()
                        if candidate:
                            refs.append(candidate.strip("'\""))
                        break
                if not refs and (my := _DOCKER_IMAGE_YAML.match(raw_line)):
                    refs.append(my.group(1))
                for ref in refs:
                    checked += _check_image_ref(ref, rel, lineno, violations)
                for ref in re.findall(r"docker://([^\s'\"#]+)", raw_line, re.IGNORECASE):
                    checked += _check_image_ref(ref, rel, lineno, violations)
    return checked, violations


def check_workspace_secrets(root: Path) -> tuple[int, list[Violation]]:
    """Docker-free secret scan of workspace text files for gate policy r0-default@2 (review M5/M7)."""
    violations: list[Violation] = []
    scanned = 0
    for path in sorted(root.rglob("*")):
        if any(part in _SECRET_SCAN_SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if not path.is_file() or path.is_symlink() or path.suffix.lower() in _SECRET_SCAN_SKIP_SUFFIXES:
            continue
        rel = path.relative_to(root).as_posix()
        # Skip .env (ignored local dev file) and test suites that assert redaction on synthetic tokens.
        if rel == ".env" or (rel.startswith(".env.") and rel != ".env.example"):
            continue
        if rel in {
            "apps/core/presence_core/observability.py",
            "apps/core/presence_core/devctl/tests.py",
            "tools/tests/test_supply_chain.py",
            "infra/tests/test_devsandbox.py",
            "apps/core/presence_core/test_secret_broker.py",
        }:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            if _HIGH_CONFIDENCE_SECRET.search(line):
                violations.append(Violation("secret", f"{rel}:{lineno}: potential secret pattern detected"))
                break
    if scanned == 0:
        violations.append(Violation("secret", "secret scan examined zero files"))
    return scanned, violations


def run_checks(
    root: Path,
    *,
    python_site: Path | None = None,
    node_modules: Path | None = None,
    reviews_path: Path | None = None,
    scan_secrets: bool = True,
) -> dict[str, Any]:
    reviews_file = reviews_path or (root / DEFAULT_REVIEWS)
    reviews, review_violations = load_reviews(reviews_file)
    matched_reviews: set[tuple[str, str]] = set()

    py_locked, py_lock_v = check_uv_lock(root / "uv.lock")
    site_dir, site_v = find_python_site_packages(root, python_site)
    py_lic_count, py_lic_v = check_python_licenses(
        site_dir, py_locked, reviews, matched_reviews, reconcile=python_site is None
    )

    web_dir = root / "apps" / "web"
    pnpm_lock_count, pnpm_lock_v = check_pnpm_lock(web_dir / "pnpm-lock.yaml", web_dir, root)
    locked_packages = None
    if node_modules is None:
        locked_packages = set()
        lock_path = web_dir / "pnpm-lock.yaml"
        try:
            lock_text = lock_path.read_text(encoding="utf-8")
        except _LOCK_READ_ERRORS:
            lock_text = ""
        locked_packages = locked_npm_packages(lock_text)
    nm_dir = node_modules or (web_dir / "node_modules")
    npm_pkg_count, npm_pkg_v = check_npm_packages(nm_dir, reviews, matched_reviews, locked_packages)

    img_count, img_v = check_container_digests(root)
    secret_files, secret_v = check_workspace_secrets(root) if scan_secrets else (0, [])

    violations = [*review_violations, *py_lock_v, *site_v, *py_lic_v, *pnpm_lock_v, *npm_pkg_v, *img_v, *secret_v]
    return {
        "ok": not violations,
        "counts": {
            "python_lock_packages": len(py_locked),
            "python_installed_packages": py_lic_count,
            "npm_lock_packages": pnpm_lock_count,
            "npm_installed_packages": npm_pkg_count,
            "container_images": img_count,
            "secret_scanned_files": secret_files,
            "matched_reviews": len(matched_reviews),
        },
        "violations": [{"category": v.category, "detail": v.detail} for v in violations],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check dependency sources, integrity, licenses, digests and secrets.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--python-site", type=Path, default=None)
    parser.add_argument("--node-modules", type=Path, default=None)
    parser.add_argument("--reviews", type=Path, default=None)
    parser.add_argument("--no-secret-scan", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    result = run_checks(
        args.root.resolve(),
        python_site=args.python_site.resolve() if args.python_site else None,
        node_modules=args.node_modules.resolve() if args.node_modules else None,
        reviews_path=args.reviews.resolve() if args.reviews else None,
        scan_secrets=not args.no_secret_scan,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        for item in result["violations"]:
            print(Violation(item["category"], item["detail"]).format())
        c = result["counts"]
        status = "ok" if result["ok"] else "FAILED"
        print(
            f"supply-chain check {status}: "
            f"python={c['python_installed_packages']} (lock={c['python_lock_packages']}), "
            f"npm={c['npm_installed_packages']} (lock={c['npm_lock_packages']}), "
            f"images={c['container_images']}, secrets_scanned={c['secret_scanned_files']}, "
            f"reviews_used={c['matched_reviews']}, violations={len(result['violations'])}"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
