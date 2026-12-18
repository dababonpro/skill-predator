"""Core deterministic engine for skill-predator (stdlib-only + git)."""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "before", "by", "do", "does",
    "for", "from", "has", "have", "how", "if", "in", "into", "is", "it", "its",
    "no", "not", "of", "on", "or", "out", "so", "than", "that", "the", "their",
    "them", "then", "this", "to", "up", "use", "used", "using", "was", "were",
    "what", "when", "where", "which", "who", "will", "with", "you", "your",
})

MAX_DESCRIPTION_CHARS = 1024
JACCARD_THRESHOLD = 0.25
TRANSCRIPT_DAYS = 30
SCRIPT_EXTS = frozenset({".py", ".sh", ".ps1", ".bat", ".cmd", ".js", ".ts", ".mjs", ".cjs", ".rb", ".pl"})
DEPENDENCY_FILES = frozenset({
    "package.json", "pyproject.toml", "requirements.txt", "Pipfile",
    "Cargo.toml", "go.mod", "Makefile", "Dockerfile",
})

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_HEADING_RE = re.compile(r"^##\s+(.+)$", re.MULTILINE)
_FOOTER_RE = re.compile(r"\n*\*Written for [^\n]*\*[ \t]*\n*\Z")
_CONFIG_PATH_KEYS = (
    "skills_dir",
    "lock_file",
    "stomach_dir",
    "out_dir",
    "archive_dir",
    "projects_dir",
    "plugins_dir",
    "marketplaces_dir",
)
_HOOK_NAME_RE = re.compile(r"(hook|install|setup)", re.IGNORECASE)
_NET_CALL_RE = re.compile(r"\b(curl|wget|Invoke-WebRequest|iwr|requests\.|httpx\.|urllib\.|fetch\()\b")


@dataclass
class PredatorConfig:
    """Configurable paths. Defaults use the workspace root and the user home directory."""

    root: Path
    skills_dir: Path = field(init=False)
    lock_file: Path = field(init=False)
    stomach_dir: Path = field(init=False)
    out_dir: Path = field(init=False)
    archive_dir: Path = field(init=False)
    scan_roots: list[Path] = field(default_factory=list)
    projects_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "projects")
    plugins_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "plugins" / "cache")
    marketplaces_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "plugins" / "marketplaces")

    def __post_init__(self) -> None:
        self.root = self.root.resolve()
        self.skills_dir = self.root / "skills"
        self.lock_file = self.skills_dir / "sources.json"
        self.stomach_dir = Path.home() / ".skill-sources"
        self.out_dir = self.root / "reviews" / "skills"
        self.archive_dir = self.root / "archive" / "skills"

    @classmethod
    def load(cls, root: Path, **overrides: object) -> PredatorConfig:
        """Load optional skill-predator.json from root, then apply CLI overrides.

        Relative paths, including ``scan_roots``, are resolved from the workspace
        root. ``~`` is expanded. When ``skills_dir`` is customized and ``lock_file``
        is not, the lock file stays at ``<skills_dir>/sources.json``.
        """
        cfg = cls(root=root)
        cfg_file = cfg.root / "skill-predator.json"
        data: dict = {}
        if cfg_file.is_file():
            try:
                loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid {cfg_file.name}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"{cfg_file.name} must contain a JSON object")
            data = loaded
            for key in _CONFIG_PATH_KEYS:
                if data.get(key):
                    setattr(cfg, key, _resolve_config_path(cfg.root, data[key]))
            roots = data.get("scan_roots")
            if roots:
                if not isinstance(roots, list):
                    raise ValueError("scan_roots must be a list of paths")
                cfg.scan_roots = [_resolve_config_path(cfg.root, item) for item in roots]
        for key, val in overrides.items():
            if val is None:
                continue
            if key == "scan_roots":
                if not isinstance(val, list):
                    raise ValueError("scan_roots must be a list of paths")
                cfg.scan_roots = [_resolve_config_path(cfg.root, item) for item in val]
            elif key in _CONFIG_PATH_KEYS:
                setattr(cfg, key, _resolve_config_path(cfg.root, val))
            else:
                setattr(cfg, key, val)
        skills_customized = bool(data.get("skills_dir") or overrides.get("skills_dir") is not None)
        lock_customized = bool(data.get("lock_file") or overrides.get("lock_file") is not None)
        if skills_customized and not lock_customized:
            cfg.lock_file = cfg.skills_dir / "sources.json"
        return cfg


def _resolve_config_path(root: Path, value: object) -> Path:
    if not isinstance(value, (str, Path)):
        raise ValueError(f"Expected a path, got {type(value).__name__}")
    raw = str(value).strip()
    if not raw:
        raise ValueError("Config paths must be non-empty")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _is_reparse(path: Path) -> bool:
    """True for symlinks and Windows junctions, which ``os.walk`` would otherwise enter."""
    if path.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        attrs = path.lstat().st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def iter_files(folder: Path, name: str | None = None) -> list[Path]:
    """Files under ``folder``, sorted, skipping ``.git`` and not following links.

    ``Path.rglob`` follows directory symlinks on Python 3.11 and 3.12. On Windows,
    ``os.walk(followlinks=False)`` still enters junctions because they are not symlinks.
    """
    if not folder.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        kept: list[str] = []
        for dirname in dirnames:
            if dirname == ".git":
                continue
            child = Path(dirpath) / dirname
            if _is_reparse(child):
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for fname in filenames:
            if name is not None and fname != name:
                continue
            path = Path(dirpath) / fname
            if _is_reparse(path) or not path.is_file():
                continue
            found.append(path)
    found.sort()
    return found


def _copy_pack(src: Path, dest: Path) -> None:
    """Copy a pack without following symlinks or Windows junctions."""
    dest.mkdir(parents=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        kept: list[str] = []
        for dirname in dirnames:
            if _is_reparse(Path(dirpath) / dirname):
                continue
            kept.append(dirname)
        dirnames[:] = kept
        target_dir = dest / Path(dirpath).relative_to(src)
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            file = Path(dirpath) / fname
            if _is_reparse(file):
                continue
            shutil.copy2(file, target_dir / fname)


def _remove_tree(folder: Path) -> None:
    """Delete a tree without descending into symlinks or Windows junctions."""
    if not folder.exists() and not folder.is_symlink():
        return
    if _is_reparse(folder):
        if folder.is_dir():
            os.rmdir(folder)
        else:
            folder.unlink(missing_ok=True)
        return
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        kept: list[str] = []
        for dirname in dirnames:
            child = Path(dirpath) / dirname
            if _is_reparse(child):
                os.rmdir(child)
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for fname in filenames:
            file = Path(dirpath) / fname
            if _is_reparse(file) or file.is_file() or file.is_symlink():
                file.unlink(missing_ok=True)
    for dirpath, dirnames, _filenames in os.walk(folder, topdown=False, followlinks=False):
        base = Path(dirpath)
        for dirname in dirnames:
            child = base / dirname
            if _is_reparse(child):
                os.rmdir(child)
            elif child.is_dir():
                child.rmdir()
        if base != folder and base.is_dir() and not _is_reparse(base):
            base.rmdir()
    if folder.is_dir() and not _is_reparse(folder):
        folder.rmdir()


def _hooks_dir() -> Path:
    path = Path(tempfile.gettempdir()) / "skill-predator-empty-hooks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    return env


def _run_git(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    """Run git with repository hooks disabled and interactive prompts off."""
    cmd = ["git", "-c", f"core.hooksPath={_hooks_dir().as_posix()}", *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git timed out after {timeout}s") from None
    except OSError:
        raise RuntimeError("git failed to start") from None


def folder_sha256(folder: Path) -> str:
    """Compute a deterministic SHA-256 hash of all files under a skill folder."""
    digest = hashlib.sha256()
    for path in iter_files(folder):
        rel = path.relative_to(folder).as_posix().encode("utf-8")
        digest.update(rel + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def parse_skill_md(path: Path) -> dict:
    """Parse name, description, and ## headings from a SKILL.md file."""
    text = path.read_text(encoding="utf-8", errors="replace")
    name = path.parent.name
    description = ""
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            front, body = parts[1], parts[2]
            name, description = _parse_frontmatter(front, default_name=name)
    headings = [m.group(1).strip() for m in _HEADING_RE.finditer(body)]
    return {"name": name, "description": description.strip(), "headings": headings, "path": path}


def _parse_frontmatter(front: str, default_name: str) -> tuple[str, str]:
    name = default_name
    description = ""
    lines = front.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("name:"):
            val = line.split(":", 1)[1].strip().strip("\"'")
            if val:
                name = val
        elif line.startswith("description:"):
            val = line.split(":", 1)[1].strip()
            if val in ("|", ">", "|-", ">-"):
                block = []
                i += 1
                while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t") or not lines[i].strip()):
                    block.append(lines[i].strip())
                    i += 1
                description = " ".join(b for b in block if b)
                continue
            description = val.strip("\"'")
        i += 1
    return name, description


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if w not in STOPWORDS and len(w) > 1}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _plugin_name(skill_md: Path, plugins_dir: Path) -> str:
    parts = skill_md.relative_to(plugins_dir).parts
    return parts[1] if len(parts) > 1 else parts[0]


def load_lock(cfg: PredatorConfig) -> dict:
    if not cfg.lock_file.is_file():
        return {"skills": {}, "prey": {}}
    return json.loads(cfg.lock_file.read_text(encoding="utf-8"))


def save_lock(cfg: PredatorConfig, lock: dict) -> None:
    cfg.lock_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.lock_file.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")


def discover_skills(cfg: PredatorConfig, include_stomach: bool = True) -> list[dict]:
    """Discover SKILL.md files across own, synced, repo, plugin, and optional stomach sources."""
    found: list[dict] = []
    if cfg.skills_dir.is_dir():
        for child in sorted(cfg.skills_dir.iterdir()):
            if not child.is_dir():
                continue
            if child.name == "synced":
                for sub in iter_files(child, "SKILL.md"):
                    info = parse_skill_md(sub)
                    info.update(source="synced", editable=False, loads=False)
                    found.append(info)
                continue
            skill_md = child / "SKILL.md"
            if skill_md.is_file():
                info = parse_skill_md(skill_md)
                info.update(source="own", editable=True, loads=True)
                found.append(info)

    for scan_root in cfg.scan_roots:
        if not scan_root.is_dir():
            continue
        for repo in sorted(scan_root.iterdir()):
            if not repo.is_dir() or (repo / ".git").is_file():
                continue
            seen_in_repo: set[tuple[str, str]] = set()
            for rel in (".claude/skills", ".agents/skills", "skills"):
                base = repo / rel
                if not base.is_dir():
                    continue
                for skill_md in iter_files(base, "SKILL.md"):
                    info = parse_skill_md(skill_md)
                    key = (info["name"], info["description"])
                    if key in seen_in_repo:
                        continue
                    seen_in_repo.add(key)
                    info.update(source=f"repo:{repo.name}", editable=True, loads=False)
                    found.append(info)

    if cfg.plugins_dir and cfg.plugins_dir.is_dir():
        newest: dict[tuple[str, str], dict] = {}
        for skill_md in iter_files(cfg.plugins_dir, "SKILL.md"):
            pname = _plugin_name(skill_md, cfg.plugins_dir)
            info = parse_skill_md(skill_md)
            info.update(source=f"plugin:{pname}", editable=False, loads=True)
            key = (pname, info["name"])
            old = newest.get(key)
            if old is None or skill_md.stat().st_mtime > old["path"].stat().st_mtime:
                newest[key] = info
        found.extend(newest[k] for k in sorted(newest))

    if include_stomach and cfg.stomach_dir and cfg.stomach_dir.is_dir():
        for pack in sorted(cfg.stomach_dir.iterdir()):
            if not pack.is_dir():
                continue
            seen_in_pack: set[tuple[str, str]] = set()
            for skill_md in iter_files(pack, "SKILL.md"):
                info = parse_skill_md(skill_md)
                key = (info["name"], info["description"])
                if key in seen_in_pack:
                    continue
                seen_in_pack.add(key)
                info.update(source=f"stomach:{pack.name}", editable=False, loads=False)
                found.append(info)

    return found


def find_collisions(skills: list[dict], lock: dict | None = None) -> list[dict]:
    """Find skill pairs whose descriptions overlap past JACCARD_THRESHOLD."""
    copy_paths: set[Path] = set()
    for entry in ((lock or {}).get("skills") or {}).values():
        for c in entry.get("copies") or []:
            copy_paths.add(Path(c["path"]).resolve())

    collisions = []
    words = [_content_words(s["description"]) for s in skills]
    for i in range(len(skills)):
        for j in range(i + 1, len(skills)):
            a, b = skills[i], skills[j]
            if a["path"] == b["path"]:
                continue
            if a["name"] == b["name"] and (
                a["path"].resolve() in copy_paths or b["path"].resolve() in copy_paths
                or (a["source"].startswith("repo:") and b["source"] == a["source"])
            ):
                continue
            if (a["source"].startswith("plugin:") and b["source"].startswith("stomach:")) or (
                b["source"].startswith("plugin:") and a["source"].startswith("stomach:")
            ):
                if a["name"] == b["name"]:
                    continue
            jacc = _jaccard(words[i], words[j])
            if jacc >= JACCARD_THRESHOLD:
                collisions.append({"a": a, "b": b, "jaccard": round(jacc, 2)})
    return collisions


def scan_transcripts(
    projects_dir: Path | None,
    today: str,
    signatures_by_skill: dict[str, list[str]],
    days: int = TRANSCRIPT_DAYS,
) -> tuple[set[str], list[dict]]:
    """Scan Claude Code transcripts for Skill invocations and signature-based silent misses."""
    used: set[str] = set()
    misses: list[dict] = []
    if not projects_dir or not projects_dir.is_dir():
        return used, misses

    cutoff = datetime.combine(date.fromisoformat(today) - timedelta(days=days), datetime.min.time())
    compiled = {
        skill: [re.compile(pat, re.IGNORECASE) for pat in pats]
        for skill, pats in signatures_by_skill.items()
        if pats
    }

    for jsonl in sorted(projects_dir.rglob("*.jsonl")):
        if "subagents" in jsonl.parts:
            continue
        try:
            mtime = datetime.fromtimestamp(jsonl.stat().st_mtime)
        except OSError:
            continue
        if mtime < cutoff:
            continue

        session_skills: set[str] = set()
        command_texts: list[str] = []
        session_date = mtime.date().isoformat()
        repo_name = jsonl.parent.name
        session_id = jsonl.stem

        for raw in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg = rec.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                tname = part.get("name", "")
                tinp = part.get("input") or {}
                if tname == "Skill":
                    sname = str(tinp.get("skill", "")).split(":")[-1].strip()
                    if sname:
                        session_skills.add(sname)
                        used.add(sname)
                elif compiled and tname == "Bash":
                    command_texts.append(str(tinp.get("command", "")))
                elif compiled and tname.startswith("mcp__"):
                    command_texts.append(tname + " " + json.dumps(tinp, ensure_ascii=False))

        if compiled and command_texts:
            blob = "\n".join(command_texts)
            for skill, regexes in compiled.items():
                if skill in session_skills:
                    continue
                for rx in regexes:
                    if rx.search(blob):
                        misses.append({
                            "date": session_date,
                            "repo": repo_name,
                            "session_id": session_id,
                            "skill": skill,
                            "pattern": rx.pattern,
                        })
                        break

    return used, misses


def apply_transform(text: str, transform: str, replacements: dict[str, str] | None = None) -> str:
    """Apply a named export transform (verbatim, strip-footer, or custom replacements)."""
    norm = text.replace("\r\n", "\n")
    if transform == "verbatim":
        return norm.rstrip() + "\n"
    if transform == "strip-footer":
        out = _FOOTER_RE.sub("", norm)
        return out.rstrip() + "\n"
    if transform == "replace":
        out = _FOOTER_RE.sub("", norm)
        for old, new in (replacements or {}).items():
            out = out.replace(old, new)
        return out.rstrip() + "\n"
    raise ValueError(f"Unknown copy transform: {transform}")


def check_copy_drift(cfg: PredatorConfig, lock: dict) -> list[dict]:
    """Compare each locked copy against its transformed source."""
    results = []
    for name, entry in sorted((lock.get("skills") or {}).items()):
        source_md = cfg.skills_dir / name / "SKILL.md"
        if not source_md.is_file():
            continue
        source_text = source_md.read_text(encoding="utf-8", errors="replace")
        source_mtime = source_md.stat().st_mtime
        for copy in entry.get("copies") or []:
            copy_path = Path(copy["path"])
            transform = copy.get("transform", "verbatim")
            if not copy_path.is_file():
                results.append({"skill": name, "path": str(copy_path), "status": "missing", "newer": "n/a", "delta": ""})
                continue
            try:
                expected = apply_transform(source_text, transform, copy.get("replacements"))
            except ValueError as exc:
                results.append({"skill": name, "path": str(copy_path), "status": "error", "newer": "n/a", "delta": str(exc)})
                continue
            actual = copy_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").rstrip() + "\n"
            if expected == actual:
                continue
            copy_mtime = copy_path.stat().st_mtime
            newer = "copy newer" if copy_mtime > source_mtime else ("source newer" if source_mtime > copy_mtime else "same mtime")
            diff = list(difflib.unified_diff(expected.splitlines(), actual.splitlines(), lineterm=""))
            added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
            results.append({"skill": name, "path": str(copy_path), "status": "drifted", "newer": newer, "delta": f"+{added}/-{removed}"})
    return results


def write_hunt(cfg: PredatorConfig, today: str) -> Path:
    """Run deterministic territory hunt and write YYYY-MM-DD-hunt.md."""
    lock = load_lock(cfg)
    skills = discover_skills(cfg, include_stomach=True)
    collisions = find_collisions(skills, lock=lock)
    signatures = {name: entry.get("signatures") or [] for name, entry in (lock.get("skills") or {}).items()}
    used, misses = scan_transcripts(cfg.projects_dir, today, signatures)

    loaded = [s for s in skills if s["loads"]]
    never_used = [s for s in loaded if s["name"] not in used]
    total_chars = sum(len(s["description"]) for s in loaded)
    longest = sorted(loaded, key=lambda s: len(s["description"]), reverse=True)[:10]
    over_limit = [s for s in loaded if len(s["description"]) > MAX_DESCRIPTION_CHARS]

    locked_skills = lock.get("skills") or {}
    unknown_origin = []
    for s in skills:
        if s["source"] != "own":
            continue
        entry = locked_skills.get(s["name"])
        if not entry:
            unknown_origin.append((s["name"], "missing from sources.json"))
        elif "<owner>" in str(entry.get("upstream", "")) or entry.get("origin") == "unknown":
            unknown_origin.append((s["name"], f"placeholder upstream ({entry.get('upstream')})"))

    drifted = check_copy_drift(cfg, lock)

    lines = [
        f"# Skill Hunt — {today}",
        "",
        f"Scanned {len(skills)} skills ({len(loaded)} loaded into sessions).",
        "",
        "## Collisions",
        "",
    ]
    if collisions:
        for c in collisions:
            a, b = c["a"], c["b"]
            note = " — consider disabling plugin in `~/.claude/settings.json` (`enabledPlugins`)" if (
                a["source"].startswith("plugin:") or b["source"].startswith("plugin:")
            ) else ""
            lines.append(
                f"- **{a['name']}** (`{a['source']}`, editable={a['editable']}) vs "
                f"**{b['name']}** (`{b['source']}`, editable={b['editable']}) — Jaccard {c['jaccard']}{note}"
            )
    else:
        lines.append("- None found.")

    lines += ["", "## Never used (last 30 days, Claude Code `Skill` calls)", "", "_Note: `read_file`-based skill loads in other harnesses are not counted here._", ""]
    lines.extend([f"- `{s['name']}` ({s['source']})" for s in never_used] or ["- None."])
    lines += ["", "## Silent misses", ""]
    lines.extend([f"- {m['date']} `{m['repo']}` `{m['session_id']}`: `{m['skill']}` (matched `{m['pattern']}`)" for m in misses] or ["- None detected from locked `signatures`."])
    lines += ["", "## Budget", "", f"- Total loaded description size: {total_chars:,} chars across {len(loaded)} skills.", f"- Over {MAX_DESCRIPTION_CHARS} chars: {len(over_limit)}"]
    lines.extend([f"  - `{s['name']}` ({s['source']}): {len(s['description'])} chars" for s in over_limit])
    lines.append("- 10 longest:")
    lines.extend([f"  - `{s['name']}` ({s['source']}): {len(s['description'])} chars" for s in longest])
    lines += ["", "## Unknown origin", ""]
    lines.extend([f"- `{n}`: {r}" for n, r in unknown_origin] or ["- None."])
    lines += ["", "## Drifted copies", ""]
    lines.extend([f"- `{d['skill']}` -> `{d['path']}`: {d['status']} ({d['newer']}, {d['delta']})" for d in drifted] or ["- None."])

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-hunt.md"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def isolate_skill_folder(folder: Path) -> dict:
    """List scripts, hooks, installers, dependency manifests, and network calls without running them."""
    scripts: list[str] = []
    hooks_or_installers: list[str] = []
    dependencies: list[str] = []
    network_calls: list[str] = []

    for path in iter_files(folder):
        rel = path.relative_to(folder).as_posix()
        if path.suffix.lower() in SCRIPT_EXTS:
            scripts.append(rel)
        if _HOOK_NAME_RE.search(path.name):
            hooks_or_installers.append(rel)
        if path.name in DEPENDENCY_FILES:
            dependencies.append(rel)
        if path.suffix.lower() in SCRIPT_EXTS or path.name in DEPENDENCY_FILES or path.name == "SKILL.md":
            if _NET_CALL_RE.search(path.read_text(encoding="utf-8", errors="replace")):
                network_calls.append(rel)

    return {
        "isolated": bool(scripts or hooks_or_installers or dependencies or network_calls),
        "scripts": scripts,
        "hooks_or_installers": hooks_or_installers,
        "dependencies": dependencies,
        "network_calls": network_calls,
    }


_LICENCE_FILE_RE = re.compile(r"^(licen[cs]e|copying)([-._].*)?$", re.IGNORECASE)


def _licence_from_text(text: str) -> str:
    if "MIT License" in text or "Permission is hereby granted, free of charge" in text:
        return "MIT"
    if "Apache License" in text and "Version 2.0" in text:
        return "Apache-2.0"
    if "CC-BY-SA" in text or "Attribution-ShareAlike" in text:
        return "CC-BY-SA-4.0"
    if "Creative Commons Attribution 4.0" in text or "CC-BY-4.0" in text or "CC BY 4.0" in text:
        return "CC-BY-4.0"
    if "GNU GENERAL PUBLIC LICENSE" in text:
        return "GPL"
    return "custom"


def detect_pack_licence(pack_dir: Path) -> str:
    """Licence named by a LICENSE/LICENCE/COPYING file directly in ``pack_dir`` (links are not followed)."""
    if not pack_dir.is_dir():
        return "unknown"
    for p in sorted(pack_dir.iterdir()):
        if _LICENCE_FILE_RE.match(p.name) and not _is_reparse(p) and p.is_file():
            return _licence_from_text(p.read_text(encoding="utf-8", errors="replace"))
    return "unknown"


def detect_skill_licence(skill_dir: Path, pack_dir: Path) -> str:
    """Nearest licence file from the skill folder up to the pack root.

    A monorepo often keeps each plugin's LICENSE in the plugin folder rather than the repo
    root (cursor/plugins keeps pstack's at ``pstack/LICENSE``), so the root alone reads "unknown".
    """
    pack_dir = pack_dir.resolve()
    folder = skill_dir.resolve()
    while True:
        found = detect_pack_licence(folder)
        if found != "unknown":
            return found
        if folder == pack_dir or pack_dir not in folder.parents:
            return "unknown"
        folder = folder.parent


def _git_head_commit(folder: Path) -> str:
    if not (folder / ".git").exists():
        return ""
    try:
        res = _run_git(
            ["--git-dir", str(folder / ".git"), "-C", str(folder), "rev-parse", "--short", "HEAD"],
            timeout=15,
        )
    except RuntimeError:
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


_GITHUB_TREE_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/tree/([^/]+)/(.+?)/?$")


def parse_github_tree_url(url: str) -> tuple[str, str, str] | None:
    """Split a GitHub folder link into (clone URL, ref, folder path), or None for any other URL.

    The ref is the first segment after ``/tree/``, so a branch name containing "/" is not supported.
    """
    m = _GITHUB_TREE_RE.match(url.strip())
    if not m:
        return None
    owner, repo, ref, subpath = m.groups()
    return f"https://github.com/{owner}/{repo}.git", ref, subpath


def _pack_name_from_url(url: str) -> str:
    tree = parse_github_tree_url(url)
    if tree:
        return tree[2].rstrip("/").rsplit("/", 1)[-1]
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


def _validate_pack_url(url: str) -> None:
    """The lock records this URL. Authentication belongs in Git's own configuration."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ValueError("Invalid pack URL") from None
    if (
        parts.password is not None
        or (parts.username is not None and parts.scheme != "ssh")
        or parts.query
        or parts.fragment
        or url.startswith("-")
        or any(c.isspace() for c in url)
    ):
        raise ValueError("Use a repository URL without credentials, query parameters or fragments. Authenticate through Git.")
    if _pack_name_from_url(url) in {"", ".", ".."} or "\\" in url:
        raise ValueError("Invalid pack folder name")


def _clone_pack(url: str, dest: Path) -> None:
    """Clone a pack; for a GitHub folder link, sparse-check-out only that folder."""
    tree = parse_github_tree_url(url)
    if not tree:
        steps = [["clone", "--", url, str(dest)]]
    else:
        clone_url, ref, subpath = tree
        steps = [
            ["clone", "--filter=blob:none", "--no-checkout", "--", clone_url, str(dest)],
            ["-C", str(dest), "sparse-checkout", "set", "--", subpath],
            ["-C", str(dest), "checkout", ref, "--"],
        ]
    for args in steps:
        res = _run_git(args, timeout=120)
        if res.returncode != 0:
            if dest.exists():
                _remove_tree(dest)
            raise RuntimeError(f"git clone failed (exit {res.returncode})")


def devour_packs(cfg: PredatorConfig, today: str, url: str | None = None, path: Path | None = None) -> Path:
    """Devour a pack (or all packs already in stomach_dir), run isolate, update prey lock, and write report."""
    if url:
        _validate_pack_url(url)
    cfg.stomach_dir.mkdir(parents=True, exist_ok=True)
    targets: list[Path] = []
    if url:
        dest = cfg.stomach_dir / _pack_name_from_url(url)
        if not dest.exists():
            _clone_pack(url, dest)
        targets.append(dest)
    elif path:
        src = path.resolve()
        if not src.is_dir():
            raise ValueError(f"Pack folder does not exist: {path}")
        if src.parent.resolve() == cfg.stomach_dir.resolve():
            targets.append(src)
        else:
            dest = cfg.stomach_dir / src.name
            if dest.exists():
                _remove_tree(dest)
            _copy_pack(src, dest)
            targets.append(dest)
    else:
        targets = [p for p in sorted(cfg.stomach_dir.iterdir()) if p.is_dir()]

    lock = load_lock(cfg)
    prey_lock = lock.setdefault("prey", {})
    lines = [f"# Skill Devour & Isolate — {today}", ""]
    total_skills = 0
    total_isolated = 0

    for pack_dir in targets:
        pack_name = pack_dir.name
        commit = _git_head_commit(pack_dir)
        pack_licence = detect_pack_licence(pack_dir)
        licence_label = pack_licence if pack_licence != "unknown" else "none at root; see each skill"
        lines.extend([f"## {pack_name}", "", f"- Commit: `{commit or 'none'}` | Licence: `{licence_label}`", ""])
        seen: set[tuple[str, str]] = set()
        for skill_md in iter_files(pack_dir, "SKILL.md"):
            info = parse_skill_md(skill_md)
            dedup_key = (info["name"], info["description"])
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            total_skills += 1
            licence = detect_skill_licence(skill_md.parent, pack_dir)
            iso = isolate_skill_folder(skill_md.parent)
            if iso["isolated"]:
                total_isolated += 1
            prey_key = f"{pack_name}/{info['name']}"
            existing = prey_lock.get(prey_key, {})
            preserved = existing.get("state")
            state = preserved if preserved in ("mimicked", "skipped") else ("isolated" if iso["isolated"] else "devoured")
            prey_lock[prey_key] = {
                **existing,
                "state": state,
                "commit": commit,
                "licence": licence,
                "isolated": iso["isolated"],
                "sha256": folder_sha256(skill_md.parent),
                "sealed": {k: v for k, v in iso.items() if k != "isolated" and v},
                **({"upstream": url} if url else {}),
            }
            licence_note = f" (licence={licence})" if licence != pack_licence else ""
            lines.append(
                f"- `{info['name']}`: **{'ISOLATED' if iso['isolated'] else 'clean'}**{licence_note} — lock state `{state}`"
            )
        lines.append("")

    save_lock(cfg, lock)
    lines.insert(2, f"Devoured {len(targets)} pack(s), {total_skills} skill(s) ({total_isolated} isolated).")
    lines.insert(3, "")
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-devour.md"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


_ANALYSE_DUPLICATE = 0.85
_ANALYSE_COMPARE = 0.20
_ANALYSE_GROUP_FLOOR = 0.10
_SHORT_PROMPT_WORDS = 80


def _content_tokens(text: str) -> list[str]:
    return [w for w in _WORD_RE.findall(text.lower()) if w not in STOPWORDS and len(w) > 1]


def _skill_tokens(skill: dict) -> list[str]:
    return _content_tokens(f"{skill['name'].replace('-', ' ')} {skill['description']}")


def _tfidf_vectors(docs: list[list[str]]) -> list[dict[str, float]]:
    """Unit-length TF-IDF vectors. IDF down-weights words every skill uses ("skill", "agent", "user"),
    which made plain word overlap pair unrelated skills on large packs. Full SKILL.md bodies were tried
    and dropped: a few long, general skills became everyone's nearest rival."""
    counts = [Counter(d) for d in docs]
    n = len(counts)
    df = Counter(w for c in counts for w in c)
    vectors = []
    for c in counts:
        v = {w: (1 + math.log(tf)) * (math.log((1 + n) / (1 + df[w])) + 1) for w, tf in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vectors.append({w: x / norm for w, x in v.items()})
    return vectors


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0.0) for w, x in a.items())


def _body_word_count(path: Path) -> int:
    text = path.read_text(encoding="utf-8", errors="replace")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            text = parts[2]
    return len(_WORD_RE.findall(text.lower()))


def write_analyse(cfg: PredatorConfig, today: str, pack: str | None = None) -> Path:
    """Compare devoured stomach skills against territory rivals, propose initial verdicts,
    and group a pack by nearest rival so a large pack can be read in a sensible order."""
    lock = load_lock(cfg)
    prey_lock = lock.get("prey") or {}
    territory = discover_skills(cfg, include_stomach=False)
    all_stomach = [s for s in discover_skills(cfg, include_stomach=True) if s["source"].startswith("stomach:")]
    stomach = [s for s in all_stomach if s["source"] == f"stomach:{pack}"] if pack else all_stomach

    # IDF comes from every skill we know, so a score does not depend on which pack is analysed.
    vectors = _tfidf_vectors([_skill_tokens(s) for s in territory + all_stomach])
    t_vecs = vectors[:len(territory)]
    s_vec_by_id = {id(s): vectors[len(territory) + i] for i, s in enumerate(all_stomach)}

    rows = []
    for prey in stomach:
        pack_name = prey["source"].split(":", 1)[1]
        prey_key = f"{pack_name}/{prey['name']}"
        meta = prey_lock.get(prey_key, {})
        licence = meta.get("licence", "unknown")
        isolated = meta.get("isolated", False)
        state = meta.get("state", "devoured")
        words = _body_word_count(prey["path"])

        pv = s_vec_by_id[id(prey)]
        scored = [(_cosine(pv, tv), t) for tv, t in zip(t_vecs, territory, strict=True)]
        scored = sorted((item for item in scored if item[0] > 0), key=lambda item: item[0], reverse=True)
        top_rivals = scored[:3]
        best_score, best_rival = top_rivals[0] if top_rivals else (0.0, None)
        copyleft = licence in ("GPL", "CC-BY-SA-4.0")

        if state in ("skipped", "mimicked"):
            kind, verdict = "done", f"Already `{state}`"
        elif best_rival and best_score >= _ANALYSE_DUPLICATE:
            kind, verdict = "skip", f"**Skip** (covered by `{best_rival['name']}` at score {best_score:.2f})"
        elif best_rival and best_score >= _ANALYSE_COMPARE:
            kind = "compare"
            if copyleft:
                verdict = f"**Review (New-only / Skip)** — overlaps `{best_rival['name']}`, but `{licence}` blocks mimic"
            else:
                verdict = f"**Mimic / Evolve** into `{best_rival['name']}` ({best_rival['source']}, score {best_score:.2f})"
        elif words < _SHORT_PROMPT_WORDS:
            kind, verdict = "short", f"**Review: likely Skip** (short prompt, {words} words: a one-line rule, not a skill)"
        else:
            kind, verdict = "review", "**Review: New vs Skip** (no strong territory rival)"
        rows.append({
            "key": prey_key, "kind": kind, "verdict": verdict, "licence": licence, "state": state,
            "isolated": isolated, "rivals": top_rivals, "best": best_score, "best_rival": best_rival,
        })

    lines = [f"# Skill Analysis — {today}", ""]
    if rows:
        counts = {k: sum(1 for r in rows if r["kind"] == k) for k in ("skip", "compare", "review", "short", "done")}
        lines += [
            "## Summary",
            "",
            f"- {len(rows)} skill(s): {counts['skip']} skip as duplicates, {counts['compare']} to compare with a named rival, "
            f"{counts['review']} with no strong rival, {counts['short']} short prompts, {counts['done']} already decided; "
            f"{sum(1 for r in rows if r['isolated'])} isolated.",
            "- Scores are TF-IDF cosine on name and description (1.00 = same words). They rank candidates for reading; they do not decide.",
        ]
        if len(rows) >= 10 and counts["skip"] + counts["compare"] == 0:
            lines.append("- No skill in this set reached the compare score. Word scores cannot sort it: read each group below against its rival.")
        lines.append("")

        groups: dict[tuple[str, str], list[dict]] = {}
        loners = []
        for r in rows:
            if r["kind"] in ("done", "short"):
                continue
            if r["best_rival"] and r["best"] >= _ANALYSE_GROUP_FLOOR:
                groups.setdefault((r["best_rival"]["name"], r["best_rival"]["source"]), []).append(r)
            else:
                loners.append(r)
        if groups or loners:
            lines += ["## Read in this order", "",
                      "Each line is a rival skill we already have, then the prey whose nearest rival it is. Read the rival, then each prey against it.", ""]
            ordered = sorted(groups.items(), key=lambda kv: max(r["best"] for r in kv[1]), reverse=True)
            for (name, source), members in ordered:
                members.sort(key=lambda r: r["best"], reverse=True)
                prey_str = ", ".join(f"`{r['key']}` {r['best']:.2f}" for r in members)
                lines.append(f"- `{name}` ({source}): {prey_str}")
            if loners:
                lines.append(f"- No rival above {_ANALYSE_GROUP_FLOOR:.2f} (new territory or unrelated): "
                             + ", ".join(f"`{r['key']}`" for r in loners))
            lines.append("")
        shorts = [r for r in rows if r["kind"] == "short"]
        if shorts:
            lines += [f"## Short prompts (under {_SHORT_PROMPT_WORDS} words of body)", "",
                      ", ".join(f"`{r['key']}`" for r in shorts), ""]
        lines += ["## Each skill", ""]

    for r in rows:
        iso_note = " | **ISOLATED: read sealed files before promoting**" if r["isolated"] else ""
        lines.append(f"### `{r['key']}`")
        lines.append("")
        lines.append(f"- Verdict: {r['verdict']}{iso_note}")
        lines.append(f"- Licence: `{r['licence']}` | Lock state: `{r['state']}`")
        if r["rivals"]:
            rival_str = ", ".join(f"`{t['name']}` ({t['source']}, {s:.2f})" for s, t in r["rivals"])
            lines.append(f"- Nearest rivals: {rival_str}")
        else:
            lines.append("- Nearest rivals: none")
        lines.append("")

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-analyse.md"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def _score_query_match(query_words: set[str], name: str, description: str) -> tuple[float, list[str]]:
    text_words = _content_words(f"{name} {description}")
    overlap = sorted(query_words & text_words)
    if not overlap:
        return 0.0, []
    jacc = len(overlap) / len(query_words | text_words)
    name_hits = sum(1 for w in overlap if w in name.lower())
    return round(jacc + 0.15 * name_hits, 3), overlap


def _licence_label(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("key") or value.get("name") or "unknown")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "unknown"


def search_github_skills(query: str, limit: int = 5) -> tuple[list[dict], str | None]:
    cmd = [
        "gh", "search", "repos",
        "--json", "fullName,description,stargazersCount,updatedAt,license,url",
        "--limit", str(limit),
        "--", f"{query} agent skill",
    ]
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [], "gh search unavailable"
    if res.returncode != 0:
        return [], f"gh search failed (exit {res.returncode})"
    try:
        rows = json.loads(res.stdout or "[]")
    except json.JSONDecodeError:
        return [], "gh search returned invalid JSON"
    if not isinstance(rows, list):
        return [], "gh search returned unexpected JSON"
    hits = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        hits.append({
            "name": row.get("fullName", "unknown"),
            "source": "github",
            "stars": row.get("stargazersCount", 0),
            "updated": str(row.get("updatedAt") or "")[:10] or "unknown",
            "licence": _licence_label(row.get("license")),
            "why": str(row.get("description") or "").strip()[:140] or "matched GitHub search",
            "url": row.get("url", ""),
            "score": 0.2,
        })
    return hits, None


def search_skills_sh(query: str, limit: int = 5) -> tuple[list[dict], str | None]:
    url = f"https://skills.sh/api/search?q={urllib.parse.quote_plus(query)}&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "skill-predator/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return [], "skills.sh unavailable"
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("skills") or payload.get("results") or []
    else:
        return [], "skills.sh returned unexpected JSON"
    if not isinstance(items, list):
        return [], "skills.sh returned unexpected JSON"
    return [
        {
            "name": item.get("name") or item.get("id") or "unknown",
            "source": f"skills.sh:{item.get('source') or item.get('repo') or 'skills.sh'}",
            "stars": item.get("installs") or item.get("stars") or "n/a",
            "updated": str(item.get("updatedAt") or "unknown")[:10],
            "licence": item.get("licence") or item.get("license") or "unknown",
            "why": str(item.get("description") or "matched skills.sh index")[:140],
            "url": item.get("url") or "",
            "score": 0.2,
        }
        for item in items[:limit] if isinstance(item, dict)
    ], None


def hunt_for_report(cfg: PredatorConfig, today: str, job: str, include_public: bool = True) -> str:
    """Rank local matches and optionally public results without writing a report."""
    q_words = _content_words(job)
    lock = load_lock(cfg)
    prey_lock = lock.get("prey") or {}
    skills_lock = lock.get("skills") or {}
    candidates: list[dict] = []
    notes: list[str] = []

    for s in discover_skills(cfg, include_stomach=True):
        score, overlap = _score_query_match(q_words, s["name"], s["description"])
        if score <= 0:
            continue
        if s["source"] == "own":
            licence = (skills_lock.get(s["name"]) or {}).get("licence", "own")
            bonus = 1.0
        elif s["source"].startswith("stomach:"):
            pack = s["source"].split(":", 1)[1]
            licence = (prey_lock.get(f"{pack}/{s['name']}") or {}).get("licence", "unknown")
            bonus = 0.8
        else:
            licence = "unknown"
            bonus = 0.7
        candidates.append({
            "name": s["name"], "source": s["source"], "stars": "local", "updated": "local",
            "licence": licence, "why": f"matches {', '.join(overlap)}: {s['description'][:120]}",
            "url": str(s["path"].parent), "score": score + bonus,
        })

    if cfg.marketplaces_dir and cfg.marketplaces_dir.is_dir():
        for mkt in sorted(cfg.marketplaces_dir.iterdir()):
            if not mkt.is_dir() or mkt.name.endswith("..clone"):
                continue
            for skill_md in iter_files(mkt, "SKILL.md"):
                info = parse_skill_md(skill_md)
                score, overlap = _score_query_match(q_words, info["name"], info["description"])
                if score > 0:
                    candidates.append({
                        "name": info["name"], "source": f"marketplace:{mkt.name}", "stars": "n/a", "updated": "local",
                        "licence": "see marketplace", "why": f"matches {', '.join(overlap)}: {info['description'][:120]}",
                        "url": str(skill_md.parent), "score": score + 0.5,
                    })

    if include_public:
        for hits, note in (search_github_skills(job, 5), search_skills_sh(job, 5)):
            if note:
                notes.append(note)
            candidates.extend(hits)

    dedup: dict[tuple[str, str], dict] = {}
    for c in candidates:
        k = (c["name"], c["source"])
        if k not in dedup or c["score"] > dedup[k]["score"]:
            dedup[k] = c
    top = sorted(dedup.values(), key=lambda c: c["score"], reverse=True)[:5]

    lines = [f"# Outside Skill Hunt — {today}", "", f"Query: `{job}`", ""] if include_public else [f"# Local Skill Hunt — {today}", ""]
    lines += ["## Candidates (up to 5)", ""]
    if top:
        for idx, c in enumerate(top, 1):
            lines.append(f"{idx}. **{c['name']}** (`{c['source']}`) — stars: {c['stars']}, updated: {c['updated']}, licence: `{c['licence']}`")
            lines.append(f"   - Why it might fit: {c['why']}")
            if c.get("url"):
                lines.append(f"   - Location: `{c['url']}`")
    else:
        lines.append("- No candidate found — valid result: write the new skill.")
    if notes:
        lines += ["", "## Search notes", ""] + [f"- {n}" for n in notes]

    return "\n".join(lines) + "\n"


def write_hunt_for(cfg: PredatorConfig, today: str, job: str, include_public: bool = True) -> Path:
    report = hunt_for_report(cfg, today, job, include_public)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-hunt-for.md"
    out_path.write_text(report, encoding="utf-8")
    return out_path


def three_way_merge(base: str, ours: str, theirs: str) -> tuple[str, bool]:
    """Run a deterministic 3-way merge via `git merge-file`. Returns (merged_text, has_conflict)."""
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        p_base, p_ours, p_theirs = td / "base.md", td / "ours.md", td / "theirs.md"
        p_base.write_text(base.replace("\r\n", "\n"), encoding="utf-8")
        p_ours.write_text(ours.replace("\r\n", "\n"), encoding="utf-8")
        p_theirs.write_text(theirs.replace("\r\n", "\n"), encoding="utf-8")
        try:
            res = subprocess.run(
                ["git", "merge-file", "-p", "-L", "ours", "-L", "base", "-L", "upstream", str(p_ours), str(p_base), str(p_theirs)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
                env=_git_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("git merge-file failed to run") from None
        if res.returncode < 0:
            raise RuntimeError(f"git merge-file failed (exit {res.returncode})")
        return res.stdout, res.returncode > 0


def write_update(cfg: PredatorConfig, today: str, fetch: bool = False) -> Path:
    """Check adopted skills against stomach/upstream and copies for drift; propose 3-way merges."""
    lock = load_lock(cfg)
    fetch_notes: list[str] = []
    if fetch and cfg.stomach_dir.is_dir():
        for pack in sorted(p for p in cfg.stomach_dir.iterdir() if p.is_dir()):
            if not (pack / ".git").exists():
                continue
            try:
                res = _run_git(
                    ["--git-dir", str(pack / ".git"), "-C", str(pack), "pull", "--ff-only"],
                    timeout=30,
                )
            except RuntimeError:
                fetch_notes.append(f"- `{pack.name}`: fetch failed (git unavailable or timed out)")
                continue
            if res.returncode != 0:
                fetch_notes.append(f"- `{pack.name}`: fetch failed (exit {res.returncode})")

    upstream_lines: list[str] = []
    for name, entry in sorted((lock.get("skills") or {}).items()):
        if entry.get("origin") != "adopted":
            continue
        local_md = cfg.skills_dir / name / "SKILL.md"
        if not local_md.is_file():
            continue
        upstream_folder = None
        if cfg.stomach_dir.is_dir():
            for pack in sorted(p for p in cfg.stomach_dir.iterdir() if p.is_dir()):
                for sm in iter_files(pack, "SKILL.md"):
                    if sm.parent.name == name:
                        upstream_folder = sm.parent
                        break
                if upstream_folder:
                    break
        if not upstream_folder:
            upstream_lines.append(f"- `{name}`: no stomach upstream folder found (`{entry.get('upstream', 'unknown')}`)")
            continue
        up_sha = folder_sha256(upstream_folder)
        if up_sha == (entry.get("base_sha256") or entry.get("sha256") or ""):
            upstream_lines.append(f"- `{name}`: up to date (`{up_sha[:12]}`)")
            continue
        ours_text = local_md.read_text(encoding="utf-8", errors="replace")
        theirs_text = (upstream_folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        base_text = entry.get("base_text")
        if base_text is None:
            upstream_lines.append(f"- `{name}`: **upstream changed** (no recorded base text)")
            continue
        try:
            merged, conflict = three_way_merge(base_text, ours_text, theirs_text)
        except RuntimeError as exc:
            upstream_lines.append(f"- `{name}`: merge failed ({exc})")
            continue
        if conflict:
            upstream_lines.append(f"- `{name}`: **CONFLICT** on 3-way merge")
            upstream_lines.extend(["```markdown", *merged.splitlines()[:80], "```"])
        else:
            diff = list(difflib.unified_diff(ours_text.splitlines(), merged.splitlines(), lineterm=""))
            if not diff:
                upstream_lines.append(f"- `{name}`: upstream changed, local already matches.")
            else:
                upstream_lines.append(f"- `{name}`: **clean 3-way merge proposed**:")
                upstream_lines.extend(["```diff", *diff[:60], "```"])

    copy_lines = [
        f"- `{d['skill']}` -> `{d['path']}`: {d['status']} ({d['newer']}, {d['delta']})"
        for d in check_copy_drift(cfg, lock)
    ]
    lines = [f"# Skill Update — {today}", ""]
    if fetch_notes:
        lines.extend(["## Fetch", "", *fetch_notes, ""])
    lines.extend([
        "## Upstream",
        "",
        *(upstream_lines or ["- No adopted skills with upstream changes."]),
        "",
        "## Copies",
        "",
        *(copy_lines or ["- No drifted copies."]),
        "",
    ])
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-update.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def sort_merge_files(ours_dir: Path, theirs_dir: Path) -> dict[str, list[str]]:
    if not ours_dir.is_dir():
        raise ValueError(f"Skill folder does not exist: {ours_dir}")
    if not theirs_dir.is_dir():
        raise ValueError(f"Skill folder does not exist: {theirs_dir}")
    ours_files = {p.relative_to(ours_dir).as_posix(): p for p in iter_files(ours_dir)}
    theirs_files = {p.relative_to(theirs_dir).as_posix(): p for p in iter_files(theirs_dir)}
    redundant, comp_ours, comp_theirs, conflicting = [], [], [], []
    for rel in sorted(set(ours_files) | set(theirs_files)):
        if rel in ours_files and rel not in theirs_files:
            comp_ours.append(rel)
        elif rel in theirs_files and rel not in ours_files:
            comp_theirs.append(rel)
        elif ours_files[rel].read_bytes() == theirs_files[rel].read_bytes():
            redundant.append(rel)
        else:
            conflicting.append(rel)
    return {"redundant": redundant, "complementary_ours": comp_ours, "complementary_theirs": comp_theirs, "conflicting": conflicting}


def excrete_skill(cfg: PredatorConfig, today: str, skill_name: str, winner: str, apply: bool = False) -> Path:
    """Archive a skill. Dry-run returns the planned archive path and moves nothing."""
    if (
        not skill_name
        or skill_name in {".", ".."}
        or "/" in skill_name
        or "\\" in skill_name
        or skill_name != Path(skill_name).name
    ):
        raise ValueError(f"Skill name must be a single folder under skills/: {skill_name}")
    src = cfg.skills_dir / skill_name
    if not src.is_dir() or src.resolve().parent != cfg.skills_dir.resolve():
        raise ValueError(f"Skill folder does not exist: {src}")
    dest = cfg.archive_dir / skill_name
    if dest.exists():
        raise ValueError(f"Archive destination already exists: {dest}")
    if not apply:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    (dest / "POINTER.md").write_text(f"# Excreted: {skill_name}\n\n- Date: {today}\n- Replaced by: `{winner}`\n", encoding="utf-8")
    lock = load_lock(cfg)
    entry = lock.setdefault("skills", {}).setdefault(skill_name, {})
    entry["origin"] = "excreted"
    entry["excreted_at"] = today
    entry["winner"] = winner
    save_lock(cfg, lock)
    return dest


def collect_evolve_evidence(cfg: PredatorConfig, today: str, days: int = TRANSCRIPT_DAYS) -> dict:
    """Mine recent transcripts for per-skill invocations, tool errors, silent misses, and co-occurrence."""
    lock = load_lock(cfg)
    signatures = {name: entry.get("signatures") or [] for name, entry in (lock.get("skills") or {}).items()}
    compiled = {s: [re.compile(p, re.IGNORECASE) for p in pats] for s, pats in signatures.items() if pats}

    invocations: dict[str, int] = {}
    tool_errors: dict[str, int] = {}
    silent_misses: dict[str, int] = {}
    cooccur: dict[tuple[str, str], int] = {}

    if cfg.projects_dir and cfg.projects_dir.is_dir():
        cutoff = datetime.combine(date.fromisoformat(today) - timedelta(days=days), datetime.min.time())
        for jsonl in sorted(cfg.projects_dir.rglob("*.jsonl")):
            if "subagents" in jsonl.parts:
                continue
            try:
                if datetime.fromtimestamp(jsonl.stat().st_mtime) < cutoff:
                    continue
            except OSError:
                continue

            session_skills: list[str] = []
            active_skill: str | None = None
            session_skill_errors: dict[str, int] = {}
            command_texts: list[str] = []

            for raw in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                content = (rec.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "tool_use":
                        tname = part.get("name", "")
                        tinp = part.get("input") or {}
                        if tname == "Skill":
                            sname = str(tinp.get("skill", "")).split(":")[-1].strip()
                            if sname:
                                active_skill = sname
                                if sname not in session_skills:
                                    session_skills.append(sname)
                        elif compiled and tname == "Bash":
                            command_texts.append(str(tinp.get("command", "")))
                        elif compiled and tname.startswith("mcp__"):
                            command_texts.append(tname + " " + json.dumps(tinp, ensure_ascii=False))
                    elif ptype == "tool_result" and part.get("is_error") is True and active_skill:
                        session_skill_errors[active_skill] = session_skill_errors.get(active_skill, 0) + 1

            for sname in session_skills:
                invocations[sname] = invocations.get(sname, 0) + 1
            for sname, count in session_skill_errors.items():
                tool_errors[sname] = tool_errors.get(sname, 0) + count

            unique_sorted = sorted(session_skills)
            for i in range(len(unique_sorted)):
                for j in range(i + 1, len(unique_sorted)):
                    pair = (unique_sorted[i], unique_sorted[j])
                    cooccur[pair] = cooccur.get(pair, 0) + 1

            if compiled and command_texts:
                blob = "\n".join(command_texts)
                active_set = set(session_skills)
                for skill, regexes in compiled.items():
                    if skill in active_set:
                        continue
                    if any(rx.search(blob) for rx in regexes):
                        silent_misses[skill] = silent_misses.get(skill, 0) + 1

    return {
        "invocations": invocations,
        "tool_errors": tool_errors,
        "silent_misses": silent_misses,
        "cooccur": cooccur,
    }


def write_evolve(cfg: PredatorConfig, today: str, min_cooccur: int = 2) -> Path:
    """Propose data-driven Evolve (level-up) and Fuse (combine 2+) candidates from session transcripts."""
    ev = collect_evolve_evidence(cfg, today)
    own = {s["name"]: s for s in discover_skills(cfg, include_stomach=False) if s["source"] == "own"}

    evolve_rows: list[tuple[int, str, str]] = []
    for name in sorted(set(own) | set(ev["invocations"]) | set(ev["silent_misses"])):
        misses = ev["silent_misses"].get(name, 0)
        errs = ev["tool_errors"].get(name, 0)
        if misses > 0 or errs > 0:
            reasons = []
            if misses:
                reasons.append(f"{misses} silent miss(es) -> tighten trigger description")
            if errs:
                reasons.append(f"{errs} tool error(s) while it was the latest skill invoked -> convert fragile prose step to script")
            evolve_rows.append((misses * 3 + errs, name, "; ".join(reasons)))
    evolve_rows.sort(key=lambda r: r[0], reverse=True)

    fuse_rows: list[tuple[int, float, tuple[str, str], int]] = []
    for (a, b), count in ev["cooccur"].items():
        jacc = 0.0
        if a in own and b in own:
            jacc = round(_jaccard(_content_words(own[a]["description"]), _content_words(own[b]["description"])), 2)
        if count < min_cooccur:
            continue
        saved_chars = min(len(own[a]["description"]), len(own[b]["description"])) if (a in own and b in own) else 0
        fuse_rows.append((count, jacc, (a, b), saved_chars))
    fuse_rows.sort(key=lambda r: (r[0], r[1]), reverse=True)

    lines = [
        f"# Skill Evolve & Fuse Proposals — {today}",
        "",
        f"Window: last {TRANSCRIPT_DAYS} days of Claude Code transcripts (`{cfg.projects_dir}`).",
        "",
        "## Evolve candidates (level up an existing skill)",
        "",
    ]
    if evolve_rows:
        for _, name, reason in evolve_rows:
            scope = "own" if name in own else "external"
            lines.append(f"- **{name}** (`{scope}`): {reason}")
    else:
        lines.append("- None detected (no silent misses or tool errors while skills were active).")

    lines += ["", "## Fuse candidates (skills that share at least the minimum sessions)", ""]
    if fuse_rows:
        for count, jacc, (a, b), saved in fuse_rows:
            budget_note = f", est. ~{saved} chars description savings" if saved else ""
            lines.append(
                f"- **{a}** + **{b}** — co-occurred in {count} session(s), description Jaccard {jacc}{budget_note} "
                "(guardrail: fuse only if handoff friction or budget improves, then prompt-test before excreting)"
            )
    else:
        lines.append(f"- None detected (no pairs with >= {min_cooccur} shared sessions).")

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = cfg.out_dir / f"{today}-evolve.md"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
