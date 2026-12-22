#!/usr/bin/env python3
"""Pending-proposal counter shared by the SessionStart banner and the
UserPromptSubmit nudge, so both always show the same number.

Every subdir of the proposals folder is a category, discovered automatically. A
file is pending when its frontmatter `status:` is in `pending_statuses` or it
has no status; any other status drains it until an optional `revisit:` date.

Paths come from config; no symlink is followed to find the folder. The legacy
~/.claude/proposals folder and ~/.claude/recursive-self-improvement/proposals
rsi dir are counted only when the configured ones are missing. Paths are
expanded at call time, so HOME can be redirected.
"""
import fnmatch
import json
import os
import re

CONFIG_FILE_TMPL = "~/.claude/recursive-self-improvement/config/config.json"
LEGACY_RSI_DIR_TMPL = "~/.claude/recursive-self-improvement/proposals"
LEGACY_FOLDER_TMPL = "~/.claude/proposals"
OBSERVATIONS_STATUS_FILE_TMPL = (
    "~/.claude/recursive-self-improvement/observations/status.jsonl"
)

DEFAULTS = {
    "folder": "~/.local/state/claude-proposals",
    "rsi_subdir": "rsi",
    "pending_statuses": ["pending", "open"],
    "excluded_files": ["README*", ".*"],
    "excluded_subdirs": [".*", "archived"],
    # SessionStart user notice: shown when the oldest pending item is older than
    # notice_age_days or more than notice_pending items are pending.
    "notice_age_days": 7,
    "notice_pending": 20,
}


def config_file():
    return os.path.expanduser(CONFIG_FILE_TMPL)


def legacy_rsi_dir():
    return os.path.expanduser(LEGACY_RSI_DIR_TMPL)


def legacy_folder():
    return os.path.expanduser(LEGACY_FOLDER_TMPL)


def observations_status_file():
    return os.path.expanduser(OBSERVATIONS_STATUS_FILE_TMPL)


def is_configured():
    return os.path.isfile(config_file())


def load_proposals_config():
    """Config.json's `proposals` merged over DEFAULTS; missing or null keys keep the default."""
    cfg = dict(DEFAULTS)
    try:
        with open(config_file()) as f:
            user_cfg = json.load(f).get("proposals") or {}
        cfg.update({k: v for k, v in user_cfg.items() if v is not None})
    except (IOError, OSError, json.JSONDecodeError):
        pass
    cfg["folder"] = os.path.expanduser(cfg["folder"])
    return cfg


def resolve_folder(cfg=None):
    """Resolved aggregation root, with the legacy folder as a read-only fallback."""
    cfg = cfg or load_proposals_config()
    folder = cfg["folder"]
    if not os.path.isdir(folder):
        legacy = legacy_folder()
        if os.path.isdir(legacy):
            return legacy
    return folder


def _iter_md_files(dir_path, excluded_files):
    """Yield .md file paths at the top of `dir_path`, minus `excluded_files` globs.

    A missing or unreadable dir yields nothing.
    """
    try:
        entries = os.listdir(dir_path)
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        return
    for fname in entries:
        if not fname.endswith(".md"):
            continue
        if any(fnmatch.fnmatch(fname, pat) for pat in excluded_files):
            continue
        fpath = os.path.join(dir_path, fname)
        if not os.path.isfile(fpath):
            continue
        yield fpath


_FM_CLOSE_RE = re.compile(r"^---[ \t]*$", re.MULTILINE)
_STATUS_LINE_RE = re.compile(r"^status:\s*", re.MULTILINE)


def read_frontmatter(fpath, limit=2048):
    """Frontmatter text, or None when absent or unterminated within `limit`
    chars. Tolerates a UTF-8 BOM and undecodable bytes. Only a whole `---` line
    closes the block, so a `---` inside a value (a quoted diff header) does not.
    Raises OSError.
    """
    with open(fpath, encoding="utf-8", errors="replace") as f:
        content = f.read(limit)
    content = content.lstrip("\ufeff")
    if not content.startswith("---"):
        return None
    nl = content.find("\n")
    if nl == -1:
        return None
    m = _FM_CLOSE_RE.search(content, nl + 1)
    if not m:
        return None
    frontmatter = content[nl + 1:m.start()]
    if not _STATUS_LINE_RE.search(frontmatter):
        # The intake gate prepends its own block to a file that does not start
        # with `---` (e.g. one wrapped in a code fence); the real frontmatter
        # then follows, after blank or fence lines. Read it as one block.
        pos = m.end()
        lines = content[pos:].split("\n")
        i = 1  # lines[0] is the remainder of the closing `---` line
        while i < len(lines) and (not lines[i].strip() or lines[i].startswith("```")):
            i += 1
        if i < len(lines) and lines[i].rstrip() == "---":
            start = pos + sum(len(x) + 1 for x in lines[:i + 1])
            m2 = _FM_CLOSE_RE.search(content, start)
            if m2:
                frontmatter += content[start:m2.start()]
    return frontmatter


_REVISIT_RE = re.compile(r"^revisit:\s*['\"]?(\d{4}-\d{2}-\d{2})", re.MULTILINE)


def _revisit_due(frontmatter, today):
    """True when a `revisit: YYYY-MM-DD` key is present and that date has come."""
    from datetime import date

    m = _REVISIT_RE.search(frontmatter)
    if not m:
        return False
    try:
        return date.fromisoformat(m.group(1)) <= today
    except ValueError:
        return False


def pending_status_aware(dir_path, pending_statuses, excluded_files, today=None):
    """Pending files in one category.

    Pending: `status:` in pending_statuses, or no frontmatter, unterminated
    frontmatter or no `status:` line (over-counting beats silently dropping
    work). Any other status is not pending until its `revisit:` date arrives.
    """
    from datetime import datetime, timezone

    if today is None:
        today = datetime.now(timezone.utc).date()
    if pending_statuses:
        alt = "|".join(re.escape(s) for s in pending_statuses)
        pending_re = re.compile(rf"^status:\s*(?:{alt})\s*$", re.MULTILINE)
    else:
        pending_re = None

    pending = []
    for fpath in _iter_md_files(dir_path, excluded_files):
        try:
            frontmatter = read_frontmatter(fpath)
        except (IOError, OSError):
            continue
        if (
            frontmatter is None
            or pending_re is None
            or pending_re.search(frontmatter)
            or not _STATUS_LINE_RE.search(frontmatter)
            or _revisit_due(frontmatter, today)
        ):
            pending.append(fpath)
    return pending


def count_status_aware(dir_path, pending_statuses, excluded_files):
    return len(pending_status_aware(dir_path, pending_statuses, excluded_files))


def discover_subdirs(folder, excluded_subdirs):
    """Sorted subdir names under `folder`, minus exclude globs.

    `os.path.isdir` follows symlinks, so a symlinked category dir counts too.
    """
    try:
        entries = os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        return []
    subdirs = []
    for name in entries:
        if any(fnmatch.fnmatch(name, pat) for pat in excluded_subdirs):
            continue
        full = os.path.join(folder, name)
        if os.path.isdir(full):
            subdirs.append(name)
    return sorted(subdirs)


def pending_files_all_subdirs():
    """Return list of (label, [pending file paths]), stable order with rsi first."""
    cfg = load_proposals_config()
    folder = resolve_folder(cfg)
    rsi_sub = cfg["rsi_subdir"]
    excluded_files = list(cfg["excluded_files"])
    excluded_subdirs = list(cfg["excluded_subdirs"])
    pending_statuses = list(cfg["pending_statuses"])

    subdirs = discover_subdirs(folder, excluded_subdirs)
    rsi_dir_new = os.path.join(folder, rsi_sub)
    legacy_rsi = legacy_rsi_dir()
    rsi_source = (
        rsi_dir_new if rsi_sub in subdirs
        else (legacy_rsi if os.path.isdir(legacy_rsi) else rsi_dir_new)
    )

    ordered = [rsi_sub] + [s for s in subdirs if s != rsi_sub]
    results = []
    for name in ordered:
        src = rsi_source if name == rsi_sub else os.path.join(folder, name)
        files = pending_status_aware(src, pending_statuses, excluded_files)
        results.append((name, files))
    return results


def count_all_subdirs(pending=None):
    """Return list of (label, count) tuples, stable order with rsi first."""
    if pending is None:
        pending = pending_files_all_subdirs()
    return [(name, len(files)) for name, files in pending]


_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_DATE_FM_RE = re.compile(r"^date:\s*['\"]?(\d{4}-\d{2}-\d{2})", re.MULTILINE)


def item_date(fpath):
    """Creation date of a proposal: filename `YYYY-MM-DD-` prefix, else the
    frontmatter `date:` line, else the file's mtime. None if all three fail."""
    from datetime import date, datetime, timezone

    m = _DATE_PREFIX_RE.match(os.path.basename(fpath))
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            pass
    try:
        fm = read_frontmatter(fpath)
        m = _DATE_FM_RE.search(fm) if fm is not None else None
        if m:
            return date.fromisoformat(m.group(1))
    except (IOError, OSError, ValueError):
        pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(fpath), timezone.utc).date()
    except (OSError, ValueError, OverflowError):
        return None


def oldest_pending_age_days(pending, today):
    """Age in whole days of the oldest pending file across every category, or None."""
    dates = [d for _, files in pending for d in map(item_date, files) if d]
    if not dates:
        return None
    return max(0, (today - min(dates)).days)


def total_pending(counts=None):
    if counts is None:
        counts = count_all_subdirs()
    return sum(n for _, n in counts)


def count_selected_observations():
    try:
        with open(observations_status_file()) as f:
            lines = f.readlines()
    except (FileNotFoundError, IOError, OSError):
        return 0
    last_status = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            obs_id = entry.get("observation_id")
            status = entry.get("status")
            if obs_id and status:
                last_status[obs_id] = status
        except (json.JSONDecodeError, KeyError):
            continue
    return sum(1 for s in last_status.values() if s == "selected")


def format_counts_line(counts):
    """Nonzero counts rendered as `label N` chunks joined by ` · `. None if all zero."""
    nonzero = [(name, n) for name, n in counts if n > 0]
    if not nonzero:
        return None
    parts = [f"{name} {n}" for name, n in nonzero]
    return "proposals pending: " + " · ".join(parts)
