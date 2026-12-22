#!/usr/bin/env python3
"""Intake gate for the proposals spine.

Proposers judge their own work badly, so a separate headless `claude` with
read-only tools scores each batch and returns grep-cited verdicts as strict
JSON. This script, stdlib only because install.sh copies it alone, does every
write and only annotates: a `gate:` block in the frontmatter and a gate-log
line. It never rejects, deletes or changes `status:`.

Config: <spine>/gate-config.json, or PROPOSAL_GATE_CONFIG / --config; see DEFAULTS.

Exit codes:
  0  gated everything eligible (or nothing was eligible)
  2  nothing gated: config error (invalid values, or an explicit config path
     that is missing or unreadable), or every scorer dispatch failed
  3  scorer output unparseable or invalid and nothing gated
  4  ungated content remains (a failed or partly answered chunk, or push-blocking
     files the gate cannot cover: bad-named .md, stray non-.md, nonconforming
     subdir); push must not proceed
"""
import argparse
import datetime
import fcntl
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_CONFIG_PATH = "~/.claude/proposals/gate-config.json"
# Wall cap for pr-context collection, so a hung `gh` cannot starve the gating run.
PR_CONTEXT_WALL_CAP = 120
# Not in the spine: push-proposals.sh commits proposals/ wholesale, so a lock
# file there would be pushed.
GATE_LOCK_PATH = "~/.claude/logs/gate.lock"
# Only --run-callback waits; a gating run that finds the lock held exits 0.
CALLBACK_LOCK_TIMEOUT_SECONDS = 10.0
SCORER_STDOUT_CAP = 5 * 1024 * 1024

DEFAULTS = {
    "spine_root": "~/.claude/proposals",
    # Empty: auto-discover every subdir under spine_root (symlinks followed).
    "subdirs": [],
    "excluded_subdirs": [".*", "archived"],
    # Must match references/gate-config.default.json (tested).
    "excluded_files": ["README*", ".*", "on-decision", "on-decision.*"],
    "scorer": {
        "model": "claude-fable-5",
        "fallback_model": "opus",
        "allowed_tools": "Read Grep Glob",
        "timeout_seconds": 600,
        # A large backlog is never one prompt with all-or-nothing parsing.
        "batch_size": 10,
    },
    # Where the scorer greps for prior art, besides repos the proposals reference.
    "search_paths": ["~/.claude"],
    "pr_context": {
        # A proposal that mentions ~/Repos/<name> pulls that repo's recently
        # merged PR titles into the scorer's context file.
        "repo_roots": ["~/Repos"],
        # name -> path, for repos living elsewhere.
        "extra_repos": {},
        "merged_limit": 30,
        "timeout_seconds": 30,
    },
    # subdir -> callback. --run-callback vets it, then runs
    # `<callback> <path> <decision>` after a decision on a proposal in <subdir>.
    "on_decision": {},
    "gate_log": "~/.claude/proposals/gate-log.jsonl",
}

VALID_VERDICTS = ("sharp", "duplicate", "rot")
VALID_DECISIONS = ("implemented", "rejected", "deferred")
# Whatever wrote the config, the scorer's tools stay a non-empty subset of
# these: a Write/Edit/Bash-capable scorer would be a second unattended writer.
SCORER_TOOL_ALLOWLIST = frozenset(("Read", "Grep", "Glob"))
# Model names go into `claude --model` argv and into gate blocks, so the shape is
# allowlisted; validate_model_name also rejects a leading dash.
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")
EVIDENCE_MAX = 200
REPO_REF_RE = re.compile(r"(?:~|/home/[A-Za-z0-9._-]+)/Repos/([A-Za-z0-9._-]+)")
# Candidate ids are embedded verbatim in the scorer's instructions, so both path
# components are allowlisted.
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}\.md$")
SUBDIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
# Credential-shaped runs never belong in evidence, frontmatter or logs.
TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
# Non-whitespace control characters (whitespace is collapsed separately).
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Words that tend to prefix or carry credentials in tool stderr.
SECRETY_WORD_RE = re.compile(r"(?i)(?<!\S)(?:key|token|secret|bearer)\S*")


def sanitize_evidence(text):
    """Scorer evidence is untrusted model output."""
    text = re.sub(r"\s+", " ", text)
    text = CONTROL_RE.sub("", text)
    text = TOKEN_RUN_RE.sub("[redacted]", text)
    return text.strip()[:EVIDENCE_MAX]


def redact_stderr(text):
    """Scorer stderr can echo environment or auth details: drop secret-ish
    words and token runs before it reaches the log."""
    text = TOKEN_RUN_RE.sub("[redacted]", text)
    text = SECRETY_WORD_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def log(msg):
    print(msg, flush=True)


def read_text_strict(path):
    """Decode raw bytes as strict UTF-8 with no newline translation, so CRLF
    survives. Raises UnicodeDecodeError; callers treat such files as
    nonconforming and never rewrite them."""
    with open(path, "rb") as fh:
        data = fh.read()
    return data.decode("utf-8")


def split_lines_keepends(text):
    """Split on \\n only, keeping each terminator. str.splitlines also breaks
    at a lone \\r, \\x0b, \\u2028 and others."""
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def contained(path, root):
    rp = os.path.realpath(path)
    rr = os.path.realpath(root)
    return rp == rr or rp.startswith(rr + os.sep)


def acquire_gate_lock(timeout=0.0):
    """Take an exclusive flock on GATE_LOCK_PATH, retrying for up to `timeout`
    seconds. Returns the open file (keep it referenced until exit), or None if
    the lock stayed contended. OSError from open/makedirs propagates."""
    lock_path = os.path.expanduser(GATE_LOCK_PATH)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    # Not open(path, "w"), which would truncate a lock another process holds.
    lock_fh = os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "r+")
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock_fh
        except OSError:
            if time.monotonic() >= deadline:
                lock_fh.close()
                return None
            time.sleep(0.2)


def require_under_home(path, label):
    home = os.path.expanduser("~")
    if not contained(path, home):
        raise ValueError("%s %r resolves outside %s — refusing config"
                         % (label, path, home))


def validate_model_name(value, label):
    if not isinstance(value, str) or not MODEL_RE.match(value) \
            or value.startswith("-"):
        raise ValueError("%s must match %s and not start with '-', got %r"
                         % (label, MODEL_RE.pattern, value))


def load_config(path, explicit=False):
    """Merge the user's config over DEFAULTS: dict values merge one level deep,
    lists replace wholesale.

    A missing file at the built-in default path means defaults; at an explicit
    path (`explicit=True`) it is an error, as is a broken file anywhere. Paths
    that are written or grepped must resolve under $HOME: this runs unattended,
    and the config is only as trusted as whatever last wrote it.
    """
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update({k: v for k, v in value.items() if v is not None})
            elif value is not None:
                cfg[key] = value
    elif explicit:
        raise ValueError("explicitly configured path is missing or not a file")
    else:
        log("config absent at %s; using built-in defaults" % path)
    cfg["spine_root"] = os.path.expanduser(cfg["spine_root"])
    cfg["gate_log"] = os.path.expanduser(cfg["gate_log"])
    cfg["search_paths"] = [os.path.expanduser(p) for p in cfg["search_paths"]]
    pr = cfg["pr_context"]
    pr["repo_roots"] = [os.path.expanduser(p) for p in pr["repo_roots"]]
    pr["extra_repos"] = {k: os.path.expanduser(v) for k, v in pr["extra_repos"].items()}
    require_under_home(cfg["spine_root"], "spine_root")
    require_under_home(cfg["gate_log"], "gate_log")
    for p in cfg["search_paths"]:
        require_under_home(p, "search_paths entry")
    for p in pr["repo_roots"]:
        require_under_home(p, "pr_context.repo_roots entry")
    for name, p in pr["extra_repos"].items():
        require_under_home(p, "pr_context.extra_repos[%r]" % name)
    scorer = cfg["scorer"]
    tools = scorer.get("allowed_tools")
    tokens = tools.split() if isinstance(tools, str) else []
    if not tokens or not set(tokens) <= SCORER_TOOL_ALLOWLIST:
        raise ValueError(
            "scorer.allowed_tools must be a non-empty subset of %r, got %r"
            % (" ".join(sorted(SCORER_TOOL_ALLOWLIST)), tools))
    validate_model_name(scorer.get("model"), "scorer.model")
    # Empty fallback means none; a set one must be as argv-safe as the primary.
    if scorer.get("fallback_model"):
        validate_model_name(scorer["fallback_model"], "scorer.fallback_model")
    ts = scorer.get("timeout_seconds")
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 1:
        raise ValueError("scorer.timeout_seconds must be a positive integer, "
                         "got %r" % (ts,))
    bs = scorer.get("batch_size")
    if isinstance(bs, bool) or not isinstance(bs, int) or bs < 1:
        raise ValueError("scorer.batch_size must be a positive integer, got %r"
                         % (bs,))
    return cfg


def split_frontmatter(text):
    """Return (lines, closing_index) if `text` opens with a --- frontmatter
    block, else None. `lines` keeps line endings; lines[closing_index] is the
    closing --- line."""
    if not text.startswith("---"):
        return None
    lines = split_lines_keepends(text)
    if lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines, i
    return None


# The only statuses that settle a file. `open` is settled because existing
# spines carry it on files the gate never scored; review-improvements writes
# `skipped`. Anything else, quoted "pending" and unknown words included, is
# gated (fail closed).
SETTLED_STATUSES = frozenset((
    "rejected", "implemented", "deferred", "info", "open", "archived",
    "skipped"))


def normalize_status_value(value):
    """Strip a trailing ` #` comment, surrounding whitespace and one layer of
    matching quotes. Anything else stays as-is and fails the settled match."""
    value = re.sub(r"\s#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value


def has_settled_status(fm):
    m = re.search(r"(?m)^status:(.*)$", fm)
    if not m:
        return False
    return normalize_status_value(m.group(1)) in SETTLED_STATUSES


def candidate_state(text):
    """Gate eligibility of a proposal's text:
      "no-frontmatter"  eligible; annotate() prepends a frontmatter for the block
      "pending"         status not settled, or no status field: eligible
      "settled"         status in SETTLED_STATUSES: excluded
      "gated"           frontmatter already carries a gate: block
    """
    parsed = split_frontmatter(text)
    if parsed is None:
        return "no-frontmatter"
    lines, closing = parsed
    fm = "".join(lines[1:closing])
    if re.search(r"(?m)^gate:", fm):
        return "gated"
    if has_settled_status(fm):
        return "settled"
    return "pending"


def find_gate_block(lines, closing):
    """(start, end) line indices of a gate: block inside the frontmatter
    (end exclusive: the block is `gate:` plus its indented children), or
    None when the frontmatter has no gate key."""
    for i in range(1, closing):
        if re.match(r"^gate:", lines[i]):
            end = i + 1
            while end < closing and re.match(r"^[ \t]+\S", lines[end]):
                end += 1
            return i, end
    return None


def unquote_json_scalar(value):
    """Strip the JSON quoting annotate() puts on model and date scalars, so a
    block's date compares with the unquoted gate-log value. Unquoted values
    pass through."""
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        if isinstance(parsed, str):
            return parsed
    return value


def parse_gate_block(lines, start, end):
    """(verdict, date) as written in the block — either may be None."""
    verdict = date = None
    for line in lines[start + 1:end]:
        m = re.match(r"^[ \t]+verdict:\s*(\S+)\s*$", line)
        if m:
            verdict = m.group(1)
        m = re.match(r"^[ \t]+date:\s*(\S+)\s*$", line)
        if m:
            date = unquote_json_scalar(m.group(1))
    return verdict, date


def load_gate_log_index(cfg):
    """{(file_id, date, verdict)} for every gate-log line. A gate: block counts
    only if it reconciles against one: producers write frontmatter wholesale,
    so an unreconciled block is spurious and gets re-scored. Ids are
    subdir-qualified; a bare basename never reconciles."""
    index = set()
    try:
        with open(cfg["gate_log"], encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                date = entry.get("date") or str(entry.get("ts", ""))[:10]
                index.add((entry.get("file"), date, entry.get("verdict")))
    except OSError:
        pass
    return index


def atomic_write(path, text):
    """Atomic same-directory replace, keeping the file's mode. Written with
    newline='' because `text` was read without newline translation."""
    mode = os.stat(path).st_mode
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".gate-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def discover_subdirs(cfg):
    root = cfg["spine_root"]
    if cfg["subdirs"]:
        names = list(cfg["subdirs"])
    else:
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return []
    out = []
    for name in names:
        if any(fnmatch.fnmatch(name, pat) for pat in cfg["excluded_subdirs"]):
            continue
        if not SUBDIR_RE.match(name):
            # Subdir names are half of every candidate id in the scorer's instructions.
            log("warning: skipping subdir with nonconforming name under %s" % root)
            continue
        full = os.path.join(root, name)
        if not os.path.isdir(full):  # follows symlinks
            continue
        # Symlinked subdirs are allowed but must not resolve outside $HOME.
        if not contained(full, os.path.expanduser("~")):
            log("warning: skipping subdir %s — resolves outside $HOME" % name)
            continue
        out.append((name, full))
    return out


def collect_candidates(cfg, repair=True):
    """([{id, path, subdir, basename, content}], [exclusion notes]) for every
    ungated proposal. Ids are `<subdir>/<basename>` everywhere, gate log included.

    Coverage matches what push-proposals.sh ships: every allowlisted .md in a
    discovered subdir is a candidate unless its status is settled or its gate
    block reconciles against the gate log. An unreconciled block is stripped
    (when `repair` is true) and the proposal re-scored.
    """
    log_index = load_gate_log_index(cfg)
    candidates, excluded = [], []
    for subdir, dirpath in discover_subdirs(cfg):
        try:
            entries = sorted(os.listdir(dirpath))
        except OSError:
            continue
        for fname in entries:
            if not fname.endswith(".md"):
                continue
            if any(fnmatch.fnmatch(fname, pat) for pat in cfg["excluded_files"]):
                continue
            if not FILENAME_RE.match(fname):
                excluded.append({
                    "event": "excluded-nonconforming-filename",
                    "subdir": subdir,
                    "file": fname[:200],
                })
                continue
            fpath = os.path.join(dirpath, fname)
            if not os.path.isfile(fpath):
                continue
            if not contained(fpath, dirpath):
                # annotate() and the repair rewrite the realpath, so a per-file
                # symlink escaping the subdir (rsi/x.md -> ~/.zshrc) would let the
                # gate rewrite any file. collect_push_blockers reports it instead.
                # The subdir's own symlink is followed for this check.
                continue
            try:
                content = read_text_strict(fpath)
            except UnicodeDecodeError:
                # Never rewritten; collect_push_blockers reports it.
                continue
            except OSError:
                continue
            qid = subdir + "/" + fname
            parsed = split_frontmatter(content)
            if parsed is not None:
                lines, closing = parsed
                fm = "".join(lines[1:closing])
                if has_settled_status(fm):
                    continue
                block = find_gate_block(lines, closing)
                if block is not None:
                    verdict, bdate = parse_gate_block(lines, block[0], block[1])
                    if (qid, bdate, verdict) in log_index:
                        continue
                    log("warning: %s carries a gate block with no matching "
                        "gate-log line — stripping it and re-scoring" % qid)
                    content = "".join(lines[:block[0]] + lines[block[1]:])
                    if repair:
                        # Realpath like annotate(): a symlinked proposal stays a symlink.
                        atomic_write(os.path.realpath(fpath), content)
            # No frontmatter is still a candidate: annotate() creates one, and
            # push-proposals.sh would ship the file.
            candidates.append({
                "id": qid,
                "path": os.path.abspath(fpath),
                "subdir": subdir,
                "basename": fname,
                "content": content,
            })
    return candidates, excluded


def blocker_display(root, path):
    """Spine-relative path for a push-blocker line, with control characters
    replaced (a filename may embed newlines) and the length capped."""
    rel = os.path.relpath(path, root)
    return CONTROL_RE.sub("?", rel)[:200]


def collect_push_blockers(cfg):
    """[{path, display, reason}] for every file push-proposals.sh would stage
    from the spine that the gate cannot cover. Each would ship ungated, so any
    of them blocks the push (exit 4). Non-UTF8 .md files count, since the gate
    never rewrites them."""
    root = cfg["spine_root"]
    home = os.path.expanduser("~")
    covered = {path for _, path in discover_subdirs(cfg)}
    root_special = ("gate-config.json", "gate-log.jsonl")
    blockers = []

    def note(path, reason):
        blockers.append({"path": path,
                         "display": blocker_display(root, path),
                         "reason": reason})

    def note_tree(top, reason):
        for base, _dirs, files in os.walk(top):
            for f in sorted(files):
                note(os.path.join(base, f), reason)

    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return blockers
    for name in entries:
        full = os.path.join(root, name)
        if os.path.isdir(full):  # follows symlinks, like discover_subdirs
            if any(fnmatch.fnmatch(name, pat) for pat in cfg["excluded_subdirs"]):
                continue
            if not SUBDIR_RE.match(name):
                note_tree(full, "inside a subdir with a nonconforming name")
                continue
            if not contained(full, home):
                continue  # skipped by discovery; git stages only the symlink
            if full not in covered:
                # e.g. an explicit `subdirs` config narrower than the spine.
                note_tree(full, "subdir not covered by the gate scan")
                continue
            for fname in sorted(os.listdir(full)):
                fpath = os.path.join(full, fname)
                if any(fnmatch.fnmatch(fname, pat) for pat in cfg["excluded_files"]):
                    continue
                if not contained(fpath, full):
                    # Candidacy skips a symlink escaping its subdir, so it blocks the push.
                    note(fpath, "symlink escapes its subdir — the gate "
                                "never follows it")
                elif os.path.isdir(fpath):
                    note_tree(fpath, "nested directory — the gate never scans it")
                elif not fname.endswith(".md"):
                    note(fpath, "non-.md file — push would ship it ungated")
                elif not FILENAME_RE.match(fname):
                    note(fpath, "nonconforming .md filename")
                else:
                    try:
                        read_text_strict(fpath)
                    except UnicodeDecodeError:
                        note(fpath, "not valid UTF-8 — the gate cannot "
                                    "annotate it")
                    except OSError:
                        pass
        else:
            if name in root_special:
                continue
            if any(fnmatch.fnmatch(name, pat) for pat in cfg["excluded_files"]):
                continue
            note(full, "file at the spine root — the gate never scans it")
    return blockers


def report_push_blockers(blockers):
    log("error: %d file(s) would be staged by push-proposals.sh but cannot "
        "be gated:" % len(blockers))
    for b in blockers:
        log("  - %s: %s" % (b["display"], b["reason"]))
    log("rename them to conform (or move them under archived/) and rerun the gate")


def is_git_checkout(path):
    """gh runs with cwd inside these dirs, so only real checkouts count (.git
    may be a file in worktrees)."""
    return os.path.isdir(path) and os.path.exists(os.path.join(path, ".git"))


def infer_repos(candidates, cfg):
    """name -> checkout path for every ~/Repos/<name> reference that resolves
    to a real git checkout, plus configured extra_repos (same requirement)."""
    pr = cfg["pr_context"]
    names = set()
    for c in candidates:
        names.update(REPO_REF_RE.findall(c["content"]))
    repos = {}
    for name in sorted(names):
        for root in pr["repo_roots"]:
            path = os.path.join(root, name)
            if is_git_checkout(path):
                repos[name] = path
                break
    for name, path in pr["extra_repos"].items():
        if is_git_checkout(path):
            repos[name] = path
        else:
            log("warning: extra_repos[%r] is not a git checkout — skipped" % name)
    return repos


def collect_pr_context(repos, cfg):
    """Write recently merged PR titles for each referenced repo to a temp file
    the scorer can Read. A failing gh becomes a 'pr-context unavailable' note
    and never blocks gating."""
    pr = cfg["pr_context"]
    start = time.monotonic()
    fd, path = tempfile.mkstemp(prefix="proposal-gate-pr-context-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("# Recently merged PRs for repos referenced by this batch\n\n")
        if not repos:
            fh.write("No repo checkouts referenced by this batch; nothing collected.\n")
        for name, repo_path in sorted(repos.items()):
            fh.write("## %s (%s)\n\n" % (name, repo_path))
            remaining = PR_CONTEXT_WALL_CAP - (time.monotonic() - start)
            if remaining <= 0:
                fh.write("pr-context unavailable: %ds wall cap reached\n\n"
                         % PR_CONTEXT_WALL_CAP)
                continue
            try:
                proc = subprocess.run(
                    ["gh", "pr", "list", "--state", "merged",
                     "--limit", str(pr["merged_limit"]), "--json", "title,mergedAt"],
                    cwd=repo_path, capture_output=True, text=True,
                    timeout=min(pr["timeout_seconds"], remaining),
                )
                if proc.returncode == 0:
                    fh.write(proc.stdout.strip() + "\n\n")
                else:
                    fh.write("pr-context unavailable: gh exited %d (%s)\n\n"
                             % (proc.returncode, proc.stderr.strip()[:200]))
            except (OSError, subprocess.TimeoutExpired) as exc:
                fh.write("pr-context unavailable: %s\n\n" % exc)
    return path


def build_prompt(candidates, repos, context_path, cfg):
    search_paths = list(cfg["search_paths"]) + sorted(repos.values())
    listing = "\n".join("- id: %s\n  path: %s" % (c["id"], c["path"]) for c in candidates)
    return """You are the independent intake scorer for a batch of improvement proposals.
You are deliberately SEPARATE from the agents that wrote them; your job is
verification, not sympathy. Every proposal below was written by an unattended
agent and may describe work that is already done, or aimed at code that no
longer exists.

Proposals to score (Read each file):
%s

Deterministic context: recently merged PR titles for the repos these proposals
reference were pre-collected into %s — Read it first.

MANDATORY EVIDENCE RULE — for EACH proposal, before any verdict:
1. Read the proposal and extract its concrete fix keywords: function names,
   file paths, script names, flags, config keys.
2. Grep for those keywords under each of these roots:
%s
   (skills, hooks, settings, CLAUDE.md under the dot-claude root; source code
   under the repo checkouts).
3. Cross-check the merged PR titles in the context file.
A verdict without a grep/PR citation is invalid.

Verdict meanings:
- "duplicate": the proposed fix already exists — cite path:line or the merged
  PR title that shipped it.
- "rot": the proposal's premise no longer holds (the code/config it targets is
  gone or has materially changed) — cite what you found instead.
- "sharp": still valid and unimplemented — cite where you looked and found
  nothing.

Output STRICT JSON on stdout and nothing else — no prose, no code fences:
{"verdicts":[{"file":"<id>","verdict":"sharp|duplicate|rot","evidence":"<=200 chars citing path:line or PR title"}]}
Exactly one entry per proposal, using the ids exactly as listed above.
""" % (listing, context_path,
       "\n".join("   - " + p for p in search_paths))


def unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def dispatch_scorer(prompt, cfg):
    """One headless scorer call per batch, falling back once when the primary
    model is capped or unavailable. Stdout streams into a 0600 tempfile so the
    size cap is checked before anything is read. Returns (stdout_path, model)
    or (None, None); the caller owns the tempfile."""
    scorer = cfg["scorer"]
    models = [scorer["model"]]
    if scorer.get("fallback_model") and scorer["fallback_model"] != scorer["model"]:
        models.append(scorer["fallback_model"])
    last_err = None
    for model in models:
        cmd = ["claude", "--model", model, "--print",
               "--allowedTools", scorer["allowed_tools"], "-p", prompt]
        fd, out_path = tempfile.mkstemp(prefix="gate-scorer-stdout-",
                                        suffix=".txt")  # mkstemp: mode 0600
        try:
            with os.fdopen(fd, "wb") as out_fh:
                proc = subprocess.run(cmd, stdout=out_fh,
                                      stderr=subprocess.PIPE, text=True,
                                      timeout=scorer["timeout_seconds"])
        except (OSError, subprocess.TimeoutExpired) as exc:
            unlink_quiet(out_path)
            last_err = "dispatch failed for %s: %s" % (model, exc)
            log(last_err)
            continue
        if proc.returncode == 0:
            return out_path, model
        snippet = (proc.stderr or "").strip()
        if not snippet:
            with open(out_path, encoding="utf-8", errors="replace") as fh:
                snippet = fh.read(300).strip()
        unlink_quiet(out_path)
        last_err = "scorer exited %d for %s: %s" % (
            proc.returncode, model, redact_stderr(snippet[:300]))
        log(last_err)
    log("error: all scorer dispatches failed (%s)" % last_err)
    return None, None


def preserve_raw_scorer_output(src_path):
    """Move unusable scorer stdout into the logs dir, 0600, for diagnosis.
    Never echoed to stdout (cron logs) and never read into memory, since it may
    be the oversized case."""
    logs_dir = os.path.expanduser("~/.claude/logs")
    os.makedirs(logs_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(logs_dir, "gate-scorer-raw-%s.txt" % ts)
    if os.path.exists(path):  # two failures within one second
        path = os.path.join(logs_dir, "gate-scorer-raw-%s-%d.txt" % (ts, os.getpid()))
    os.chmod(src_path, 0o600)
    try:
        os.replace(src_path, path)
    except OSError:
        # Across filesystems: shutil.move copies in chunks (copy2 keeps 0600).
        shutil.move(src_path, path)
    os.chmod(path, 0o600)
    return path


def parse_verdicts(stdout, candidates):
    """Strict parse: the contract is JSON on stdout and nothing else, so JSON
    inside prose is not salvaged. Returns id -> (verdict, evidence), or None
    when the output is unusable."""
    if len(stdout) > 5 * 1024 * 1024:
        log("error: scorer output exceeds 5MB — refusing to parse")
        return None
    try:
        payload = json.loads(stdout.strip())
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("verdicts"), list):
        log("error: scorer output is not the required JSON shape")
        return None
    known_ids = {c["id"] for c in candidates}
    verdicts = {}
    for entry in payload["verdicts"]:
        if not isinstance(entry, dict):
            log("error: verdict entry is not an object: %r" % (entry,))
            return None
        fid = entry.get("file")
        verdict = entry.get("verdict")
        evidence = entry.get("evidence", "")
        if fid not in known_ids:
            log("error: verdict for unknown file id %r" % (fid,))
            return None
        if verdict not in VALID_VERDICTS:
            log("error: invalid verdict %r for %s (want sharp|duplicate|rot)"
                % (verdict, fid))
            return None
        if not isinstance(evidence, str):
            log("error: evidence for %s is not a string" % fid)
            return None
        if fid in verdicts:
            # No last-write-wins: a duplicate means the scorer broke the contract.
            log("error: duplicate verdict for file id %r — batch rejected" % fid)
            return None
        verdicts[fid] = (verdict, sanitize_evidence(evidence))
    return verdicts


def annotate(candidate, verdict, evidence, model, today):
    """Write the gate: block before the frontmatter's closing ---, or prepend a
    new frontmatter when there is none. Atomic, keeps the mode, and works on
    the realpath so a symlinked proposal stays a symlink.

    Every byte outside the block round-trips (strict UTF-8, newline=''), so
    CRLF files stay CRLF; the block itself always uses \\n."""
    path = os.path.realpath(candidate["path"])
    try:
        text = read_text_strict(path)
    except UnicodeDecodeError:
        return False  # turned non-UTF8 underneath us — never rewrite it
    state = candidate_state(text)
    if state not in ("pending", "no-frontmatter"):
        # Changed underneath us since collection — leave it alone.
        return False
    # Model and date are JSON-quoted so they cannot splice raw YAML into the
    # frontmatter (verdict is allowlisted). parse_gate_block unquotes them.
    block = (
        "gate:\n"
        "  verdict: %s\n"
        "  evidence: %s\n"
        "  model: %s\n"
        "  date: %s\n" % (verdict, json.dumps(evidence),
                          json.dumps(model), json.dumps(today))
    )
    if state == "no-frontmatter":
        new_text = "---\n" + block + "---\n" + text
    else:
        lines, closing = split_frontmatter(text)
        new_text = "".join(lines[:closing]) + block + "".join(lines[closing:])
    atomic_write(path, new_text)
    return True


def append_gate_log(cfg, entry):
    path = cfg["gate_log"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def run_callback(cfg, subdir, proposal_path, decision):
    """Validate and run the on_decision callback configured for `subdir`.

    Never runs an arbitrary configured string: the callback file and the
    proposal path are vetted first, and the callback runs as argv, no shell.
    """
    if decision not in VALID_DECISIONS:
        log("error: invalid decision %r (want %s)"
            % (decision, "|".join(VALID_DECISIONS)))
        return 1
    if not SUBDIR_RE.match(subdir):
        log("error: nonconforming subdir name %r — refusing callback" % subdir)
        return 1
    callback = cfg.get("on_decision", {}).get(subdir)
    if not callback:
        log("no on_decision callback configured for subdir %r — nothing to run"
            % subdir)
        return 0
    # Same lock as gating, since callbacks may rewrite or move proposals. Waits
    # briefly, unlike gating, because callbacks are human-invoked.
    try:
        lock_fh = acquire_gate_lock(timeout=CALLBACK_LOCK_TIMEOUT_SECONDS)
    except OSError as exc:
        log("error: cannot open lock file %s: %s"
            % (os.path.expanduser(GATE_LOCK_PATH), exc))
        return 1
    if lock_fh is None:  # else: held until process exit
        log("error: could not acquire the gate lock at %s within %ds — "
            "another gate run is active; retry shortly"
            % (os.path.expanduser(GATE_LOCK_PATH), CALLBACK_LOCK_TIMEOUT_SECONDS))
        return 1
    callback = os.path.expanduser(str(callback))
    claude_root = os.path.expanduser("~/.claude")
    problems = []
    if os.path.islink(callback):
        problems.append("is a symlink")
    if not os.path.isfile(callback):
        problems.append("is not a regular file")
    if not contained(callback, claude_root):
        problems.append("resolves outside %s" % claude_root)
    if not problems:
        st = os.stat(callback)
        if st.st_uid != os.getuid():
            problems.append("not owned by the current user")
        if st.st_mode & 0o022:
            problems.append("group/other writable")
        if not os.access(callback, os.X_OK):
            problems.append("not executable")
    if not problems:
        # A group/other-writable ancestor lets a non-owner swap the callback, so
        # check every realpath parent up to ~/.claude (containment above
        # guarantees the loop ends).
        d = os.path.dirname(os.path.realpath(callback))
        stop = os.path.realpath(claude_root)
        while True:
            try:
                dst = os.stat(d)
            except OSError as exc:
                problems.append("cannot stat parent dir %s: %s" % (d, exc))
                break
            if dst.st_mode & 0o022:
                problems.append("parent dir %s is group/other writable" % d)
                break
            if d == stop:
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    if problems:
        log("error: refusing on_decision callback %s for subdir %r: %s"
            % (callback, subdir, "; ".join(problems)))
        return 1
    proposal_path = os.path.realpath(proposal_path)
    # Containment is against the subdir with its symlink followed, not against
    # spine_root's realpath, so the rsi symlink works. The $HOME check matches
    # discover_subdirs.
    subdir_root = os.path.join(cfg["spine_root"], subdir)
    if not (contained(proposal_path, subdir_root)
            and contained(proposal_path, os.path.expanduser("~"))):
        log("error: proposal path %s does not resolve inside %s — refusing "
            "callback" % (proposal_path, subdir_root))
        return 1
    # No shell, no capture: the callback's stdout/stderr surface verbatim.
    proc = subprocess.run([callback, proposal_path, decision])
    return proc.returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description="Annotate pending proposals with independent scorer verdicts.")
    parser.add_argument("--config", default=None,
                        help="gate config JSON (default: $PROPOSAL_GATE_CONFIG"
                             " or %s)" % DEFAULT_CONFIG_PATH)
    parser.add_argument("--list", action="store_true",
                        help="print what would be gated, dispatch nothing")
    parser.add_argument("--run-callback", nargs=3,
                        metavar=("SUBDIR", "PROPOSAL_PATH", "DECISION"),
                        help="validate and run the on_decision callback "
                             "configured for SUBDIR (decision: %s)"
                             % "|".join(VALID_DECISIONS))
    args = parser.parse_args(argv)

    env_config = os.environ.get("PROPOSAL_GATE_CONFIG")
    explicit = args.config is not None or bool(env_config)
    config_path = args.config if args.config else (env_config or DEFAULT_CONFIG_PATH)
    try:
        cfg = load_config(os.path.expanduser(config_path), explicit=explicit)
    except (OSError, ValueError) as exc:
        log("error: cannot load gate config %s: %s" % (config_path, exc))
        return 2

    if args.run_callback:
        return run_callback(cfg, *args.run_callback)

    if not args.list:
        # One instance at a time: gating rewrites frontmatter and appends to the
        # gate log. --list writes nothing (repair=False) and takes no lock.
        try:
            lock_fh = acquire_gate_lock()  # held until process exit
        except OSError as exc:
            log("error: cannot open lock file %s: %s"
                % (os.path.expanduser(GATE_LOCK_PATH), exc))
            return 1
        if lock_fh is None:
            log("proposal-intake-gate: another instance holds the lock at %s "
                "— exiting without gating" % os.path.expanduser(GATE_LOCK_PATH))
            return 0

    candidates, excluded = collect_candidates(cfg, repair=not args.list)
    blockers = collect_push_blockers(cfg)

    if args.list:
        for note in excluded:
            log("excluded (nonconforming filename) in subdir: %s" % note["subdir"])
        for b in blockers:
            log("would block push: %s (%s)" % (b["display"], b["reason"]))
        for c in candidates:
            log("would gate: %s" % c["path"])
        return 0

    now = datetime.datetime.now().isoformat(timespec="seconds")
    for note in excluded:
        log("warning: excluded nonconforming filename in subdir %s (noted in gate log)"
            % note["subdir"])
        append_gate_log(cfg, dict(note, ts=now))

    if not candidates:
        if blockers:
            report_push_blockers(blockers)
            return 4  # nothing to dispatch, but the push must not proceed
        log("proposal-intake-gate: nothing to gate (no ungated pending proposals under %s)"
            % cfg["spine_root"])
        return 0

    repos = infer_repos(candidates, cfg)
    context_path = collect_pr_context(repos, cfg)
    log("pr-context: %s" % context_path)

    # A failed chunk leaves only itself ungated for the next run; annotated
    # chunks stay annotated.
    batch_size = cfg["scorer"]["batch_size"]
    chunks = [candidates[i:i + batch_size]
              for i in range(0, len(candidates), batch_size)]
    today = datetime.date.today().isoformat()
    gated = 0
    dispatch_failures = parse_failures = 0
    ungated_ids = []
    try:
        for idx, chunk in enumerate(chunks, 1):
            if len(chunks) > 1:
                log("dispatching chunk %d/%d (%d proposal(s))"
                    % (idx, len(chunks), len(chunk)))
            prompt = build_prompt(chunk, repos, context_path, cfg)
            stdout_path, model = dispatch_scorer(prompt, cfg)
            if stdout_path is None:
                dispatch_failures += 1
                ungated_ids.extend(c["id"] for c in chunk)
                continue
            if os.stat(stdout_path).st_size > SCORER_STDOUT_CAP:
                parse_failures += 1
                raw_path = preserve_raw_scorer_output(stdout_path)
                log("error: scorer output exceeds 5MB — refusing to parse; "
                    "raw output preserved at %s (0600)" % raw_path)
                ungated_ids.extend(c["id"] for c in chunk)
                continue
            with open(stdout_path, encoding="utf-8", errors="replace") as fh:
                stdout = fh.read()
            verdicts = parse_verdicts(stdout, chunk)
            if verdicts is None:
                parse_failures += 1
                raw_path = preserve_raw_scorer_output(stdout_path)
                log("scorer output unusable for this chunk — raw output "
                    "preserved at %s (0600)" % raw_path)
                ungated_ids.extend(c["id"] for c in chunk)
                continue
            unlink_quiet(stdout_path)
            for c in chunk:
                if c["id"] not in verdicts:
                    ungated_ids.append(c["id"])
                    continue
                verdict, evidence = verdicts[c["id"]]
                if annotate(c, verdict, evidence, model, today):
                    gated += 1
                    append_gate_log(cfg, {
                        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                        "date": today,
                        "file": c["id"],
                        "path": c["path"],
                        "subdir": c["subdir"],
                        "verdict": verdict,
                        "evidence": evidence,
                        "model": model,
                    })
                    log("gated %s: %s" % (c["id"], verdict))
    finally:
        try:
            os.unlink(context_path)
        except OSError:
            pass

    if blockers:
        report_push_blockers(blockers)
    if not ungated_ids:
        log("proposal-intake-gate: gated %d proposal(s)" % gated)
        return 4 if blockers else 0  # blockers: ungated content would ship
    log("warning: no verdict applied for: %s" % ", ".join(ungated_ids))
    log("their annotations are deferred to the next run")
    if gated or blockers:
        return 4  # partial progress and/or push-blocking ungated content
    if parse_failures:
        return 3
    if dispatch_failures:
        return 2
    return 4  # scorer answered but returned no usable verdicts — still partial


if __name__ == "__main__":
    sys.exit(main())
