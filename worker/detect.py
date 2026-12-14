"""Describe a repository for contract writing and prompt hints. Read-only, stdlib only.

Reads build manifests (pom.xml, build.gradle(.kts), settings.gradle(.kts), composer.json/.lock,
phpunit.xml, compose files) and lists file names; never runs project code and never opens
restricted files (.env, secrets). Best effort: a manifest it can't parse is reported, not fatal.
"""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from worker.policy import COMMANDS, detect_commands, executable_for, is_restricted, runnable_in_docker

COMPOSE_GLOBS = ["docker-compose*.yml", "docker-compose*.yaml", "compose*.yml", "compose*.yaml"]
MAX_DEPTH = 3


def _read(p: Path) -> str:
    if not p.is_file() or is_restricted(p.name, []):
        return ""
    return p.read_text(encoding="utf-8", errors="replace")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    return next((c for c in el if _local(c.tag) == name), None) if el is not None else None


def _text(el, *path):
    for name in path:
        el = _child(el, name)
    return el.text.strip() if el is not None and el.text else None


def _maven(root: Path, rel: str = "", depth: int = 0, out=None) -> dict:
    """Walk pom.xml and its <modules>; modules are directory paths, as `-pl` takes them."""
    out = out if out is not None else {"build": "maven", "modules": [], "test_libs": set(), "errors": []}
    pom = root / rel / "pom.xml"
    try:
        x = ET.fromstring(_read(pom))
    except ET.ParseError as e:
        out["errors"].append(f"{(Path(rel) / 'pom.xml').as_posix()}: {e}")
        return out
    props = _child(x, "properties")
    if depth == 0:
        parent = _child(x, "parent")
        if _text(parent, "artifactId") == "spring-boot-starter-parent":
            out["spring_boot"] = _text(parent, "version")
        out["spring_boot"] = out.get("spring_boot") or _text(props, "spring-boot.version")
        out["java_version"] = _text(props, "java.version") or _text(props, "maven.compiler.release")
    for dep in x.iter():  # test-scoped dependencies: what the tests can use
        if _local(dep.tag) == "dependency" and _text(dep, "scope") == "test" and _text(dep, "artifactId"):
            out["test_libs"].add(_text(dep, "artifactId"))
    mods = _child(x, "modules")
    for m in (mods if mods is not None else []):
        if m.text and depth < MAX_DEPTH:
            sub = (Path(rel) / m.text.strip()).as_posix()
            out["modules"].append(sub)
            _maven(root, sub, depth + 1, out)
    return out


def _gradle(root: Path) -> dict:
    """Regex, not a Gradle model: versions, toolchain and include(...) project paths."""
    build = "".join(_read(root / f) for f in ("build.gradle", "build.gradle.kts"))
    settings = "".join(_read(root / f) for f in ("settings.gradle", "settings.gradle.kts"))
    modules = []
    for args in re.findall(r"^\s*include\s*\(?(.*)$", settings, re.M):
        modules += [m.lstrip(":") for m in re.findall(r"""["']([^"']+)["']""", args)]
    every = build + "".join(_read(root / m.replace(":", "/") / f) for m in modules
                            for f in ("build.gradle", "build.gradle.kts"))
    boot = re.search(r"""org\.springframework\.boot["']\)?\s+version\s+["']([^"']+)""", build)
    java = (re.search(r"JavaLanguageVersion\.of\((\d+)\)", build)
            or re.search(r"""sourceCompatibility\s*=\s*(?:JavaVersion\.VERSION_)?["']?([\d_.]+)""", build))
    return {"build": "gradle", "spring_boot": boot and boot.group(1),
            "java_version": java and java.group(1).replace("_", "."), "modules": modules,
            "test_libs": set(re.findall(r"""\btest\w+\s*\(?\s*["'][^:"']+:([^:"']+)""", every)), "errors": []}


def _java(root: Path) -> dict | None:
    if (root / "pom.xml").is_file():
        j = _maven(root)
    elif any((root / f).is_file() for f in ("build.gradle", "build.gradle.kts")):
        j = _gradle(root)
    else:
        return None
    j["test_libs"] = sorted(j["test_libs"])
    j["wrapper"] = [w for w in ("mvnw", "mvnw.cmd", "gradlew", "gradlew.bat") if (root / w).is_file()]
    dirs = [root] + [root / m.replace(":", "/") for m in j["modules"]]
    j["test_profiles"] = sorted({p.name for d in dirs for p in (d / "src/test/resources").glob("application-*")
                                 if p.suffix in (".yml", ".yaml", ".properties") and not is_restricted(p.name, [])})
    return j


def _laravel(root: Path) -> dict | None:
    if not (root / "artisan").is_file() and not (root / "composer.json").is_file():
        return None
    try:
        c = json.loads(_read(root / "composer.json") or "{}")
    except ValueError as e:
        return {"errors": [f"composer.json: {e}"]}
    req, dev = c.get("require", {}), c.get("require-dev", {})
    out = {"php": req.get("php"), "laravel": req.get("laravel/framework"),
           "tests": "pest" if "pestphp/pest" in dev or "pestphp/pest" in req else "phpunit",
           "sail": "laravel/sail" in dev or (root / "vendor/bin/sail").is_file(), "errors": []}
    try:
        lock = json.loads(_read(root / "composer.lock") or "{}")
        out["laravel"] = next((p["version"] for p in lock.get("packages", [])
                               if p.get("name") == "laravel/framework"), out["laravel"])
    except (ValueError, KeyError, TypeError) as e:
        out["errors"].append(f"composer.lock: {e}")
    for f in ("phpunit.xml", "phpunit.xml.dist"):
        try:  # only which DB the tests force; never passwords
            x = ET.fromstring(_read(root / f)) if (root / f).is_file() else None
        except ET.ParseError as e:
            out["errors"].append(f"{f}: {e}")
            continue
        if x is not None:
            out["phpunit_db"] = {e.get("name"): e.get("value") for e in x.iter()
                                 if _local(e.tag) == "env" and e.get("name") in ("DB_CONNECTION", "DB_DATABASE")}
            break
    return out


def _compose_services(text: str) -> dict:
    """{service: image or None} from a compose file's top-level `services:` block (indentation, no YAML lib)."""
    out, inside, indent, cur = {}, False, None, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        lead = len(line) - len(line.lstrip())
        if lead == 0:
            inside = line.rstrip() == "services:"
            continue
        if not inside:
            continue
        indent = indent or lead
        m = re.match(r"\s*([A-Za-z0-9_.-]+):\s*$", line)
        if lead == indent and m:
            cur = m.group(1)
            out[cur] = None
        elif cur and (img := re.match(r"\s*image:\s*['\"]?([^'\"\s#]+)", line)):
            out[cur] = out[cur] or img.group(1)
    return out


def inspect(root) -> dict:
    root = Path(root).resolve()
    names = sorted({p.name for g in COMPOSE_GLOBS for p in root.glob(g)})
    detected = detect_commands(root)
    out = {"repository_root": str(root),
           "commands": {"detected": detected,
                        "runnable_on_host": [n for n in detected if executable_for(n, root)],
                        "runnable_in_docker": [n for n in detected if runnable_in_docker(n, root)],
                        "supported": sorted(COMMANDS)},
           "java": _java(root), "laravel": _laravel(root) if (root / "artisan").is_file() else None,
           "compose_files": [{"file": n, "services": _compose_services(_read(root / n))} for n in names]}
    out["stacks"] = [s for s, on in [("java", out["java"]), ("laravel", out["laravel"]),
                                     ("spring", out["java"] and out["java"].get("spring_boot")),
                                     ("python", "pytest" in detected), ("rust", "cargo test" in detected),
                                     ("node", (root / "package.json").is_file())] if on]
    return out


def modules(root) -> list[str]:
    j = _java(Path(root).resolve())
    return j["modules"] if j else []
