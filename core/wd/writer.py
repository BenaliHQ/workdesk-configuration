"""Shared formatting, history, freshness, and safe atomic write helpers.

Nothing here writes under `writing/` (enforced before any disk write).
"""

import datetime
import os
import re
import tempfile
import unicodedata
from pathlib import Path

from wd import declarations, notes, places

NEEDS_QUOTES = re.compile(r"[:#\[\]{}*&!\"'\n]|^\s|\s$")
RESERVED = {"true", "false", "null", "none", "~", "yes", "no"}

FRESHNESS_DAYS = {
    "person": (90, 180),
    "company": (90, 180),
    "project": (30, 90),
}


class WriteError(ValueError):
    """A vault write could not be completed safely."""


def slugify(text):
    """Lowercase ASCII-folded kebab-case filename stem (e.g. Jimena Núñez -> jimena-nunez)."""
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", folded.strip().lower()).strip("-")
    return cleaned or "untitled"


def norm_key(text):
    """Case/space/accent-insensitive key for duplicate detection (e.g. Agent Base == Agentbase)."""
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", folded.lower())


def normalize_domain(url):
    """Extract lowercase bare domain from a URL or website string."""
    raw = (url or "").strip().lower()
    raw = re.sub(r"^https?://", "", raw)
    raw = re.sub(r"^www\.", "", raw)
    return raw.split("/", 1)[0].strip()


def normalize_phone(phone):
    """Normalize a phone number to digits (preserving leading + if present)."""
    digits = re.sub(r"\D+", "", phone or "")
    if not digits:
        return ""
    if len(digits) == 10:
        return "+1" + digits
    return "+" + digits


def yaml_scalar(value):
    """Format a scalar value per build spec rules."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip()
    if not text:
        return ""
    if NEEDS_QUOTES.search(text) or text.lower() in RESERVED:
        escaped = text.replace("\\", "\\\\").replace("\"", "\\\"")
        return "\"%s\"" % escaped
    return text


def yaml_list(items):
    """Format a YAML list in flow style: `[a, b]`."""
    if not items:
        return "[]"
    return "[%s]" % ", ".join(yaml_scalar(item) for item in items)


def format_frontmatter(data, key_order=None):
    """Render YAML frontmatter in exact declaration order."""
    ordered = []
    seen = set()
    for key in (key_order or []):
        if key in data and key not in seen:
            ordered.append(key)
            seen.add(key)
    for key in data:
        if key not in seen:
            ordered.append(key)
            seen.add(key)
    lines = ["---"]
    for key in ordered:
        value = data[key]
        if isinstance(value, list):
            lines.append("%s: %s" % (key, yaml_list(value)))
        elif value is None or value == "":
            lines.append("%s:" % key)
        else:
            lines.append("%s: %s" % (key, yaml_scalar(value)))
    lines.append("---")
    return "\n".join(lines)


def check_not_writing(root, target):
    """Refuse any write inside `writing/` (build spec rule: never before stage 8)."""
    root_real = Path(root).resolve()
    target_path = Path(target)
    if not target_path.is_absolute():
        target_path = root_real / target_path
    try:
        rel = target_path.resolve().relative_to(root_real).as_posix()
    except ValueError:
        return
    if rel == places.WRITING or rel.startswith(places.WRITING + "/"):
        raise WriteError("Refused to write inside %s/: %s" % (places.WRITING, rel))


def write_atomic(root, target, text, before=None):
    """Write UTF-8 text atomically via mkstemp + fsync + os.replace.

    Refuses symlinks, refuses writes under `writing/`, and if `before`
    is provided (bytes or None), verifies the file has not changed.
    """
    target = Path(target)
    check_not_writing(root, target)
    if target.is_symlink():
        raise WriteError("%s is a symlink, so nothing was written." % target)
    if before is not None:
        try:
            now = target.read_bytes()
        except FileNotFoundError:
            now = None
        if now != before:
            raise WriteError("%s changed while running, so nothing was written." % target)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    made = None
    try:
        handle, made = tempfile.mkstemp(
            prefix=".%s." % target.name, suffix=".tmp", dir=str(target.parent)
        )
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(made, str(target))
        made = None
    except OSError as problem:
        raise WriteError("%s could not be written: %s" % (target, problem))
    finally:
        if made is not None:
            try:
                os.unlink(made)
            except OSError:
                pass
    return target


def run_stamp(when=None):
    """`run-YYYYMMDD-HHMM` in UTC."""
    now = when or datetime.datetime.now(datetime.timezone.utc)
    return "run-" + now.strftime("%Y%m%d-%H%M")


def clean_fact(text):
    """Ensure a history fact holds no `|` or newlines."""
    return " ".join(str(text).replace("|", "-").split())


def format_history_line(date, fact, basis, source_ref, run_id):
    """Build spec history line: `- YYYY-MM-DD | fact | basis | source | run-...`."""
    if basis not in ("stated", "reported", "inferred", "correction"):
        raise ValueError("Invalid history basis: %s" % basis)
    return "- %s | %s | %s | %s | %s" % (
        date, clean_fact(fact), basis, source_ref, run_id
    )


def insert_history_line(text, line):
    """Insert a history line newest-first under `## History`, creating the section if needed."""
    if line in text:
        return text
    lines = text.rstrip("\n").split("\n")
    idx = next((i for i, row in enumerate(lines) if row.strip() == "## History"), None)
    if idx is None:
        lines += ["", "## History", "", line]
        return "\n".join(lines) + "\n"
    insert_at = idx + 1
    while insert_at < len(lines) and not lines[insert_at].strip():
        insert_at += 1
    if insert_at == idx + 1:
        lines.insert(insert_at, "")
        insert_at += 1
    lines.insert(insert_at, line)
    return "\n".join(lines) + "\n"


def update_currently(text, fact, date, source_ref, supersedes=None):
    """Add or replace a dated present fact under `## Currently`."""
    cleaned = clean_fact(fact)
    entry = "- %s (%s, %s)" % (cleaned, date, source_ref)
    lines = text.rstrip("\n").split("\n")
    idx = next((i for i, row in enumerate(lines) if row.strip() == "## Currently"), None)
    if idx is None:
        hist_idx = next((i for i, row in enumerate(lines) if row.strip() == "## History"), None)
        block = ["", "## Currently", "", entry]
        if hist_idx is not None:
            lines = lines[:hist_idx] + block + [""] + lines[hist_idx:]
        else:
            lines += block
        return "\n".join(lines) + "\n"

    end = idx + 1
    while end < len(lines) and not lines[end].startswith("## "):
        end += 1

    section = lines[idx + 1:end]
    new_section = []
    replaced = False
    sup_lower = supersedes.strip().lower() if supersedes else None
    fact_lower = cleaned.lower()
    for row in section:
        stripped = row.strip()
        if stripped.startswith("- "):
            row_lower = stripped[2:].lower()
            if (sup_lower and sup_lower in row_lower) or row_lower.startswith(fact_lower + " ("):
                if not replaced:
                    new_section.append(entry)
                    replaced = True
                continue
        new_section.append(row)
    if not replaced:
        insert_pos = 0
        while insert_pos < len(new_section) and not new_section[insert_pos].strip():
            insert_pos += 1
        if insert_pos == 0:
            new_section.insert(0, "")
            insert_pos = 1
        new_section.insert(insert_pos, entry)
        if new_section and new_section[-1].strip():
            new_section.append("")
    return "\n".join(lines[:idx + 1] + new_section + lines[end:]).rstrip("\n") + "\n"


def freshness(kind, date_str, today=None):
    """Return `current`, `aging`, or `stale` for a dated fact on `kind`."""
    limits = FRESHNESS_DAYS.get(kind)
    if not limits or not date_str:
        return "current"
    try:
        stated = datetime.date.fromisoformat(str(date_str)[:10])
    except ValueError:
        return "current"
    now = today or datetime.date.today()
    age = (now - stated).days
    if age >= limits[1]:
        return "stale"
    if age >= limits[0]:
        return "aging"
    return "current"


def object_key_order(kind):
    """Declaration key order for an object type."""
    declared = declarations.objects()[kind]
    opening = ("type", "name", "aliases", "private")
    required = declared["required-keys"]
    return [k for k in opening if k in required] + [k for k in required if k not in opening]


def trim_summary(text, max_words=60):
    """Keep summary to 1 paragraph, at most 3 lines and `max_words` words."""
    flat = " ".join(str(text or "").split())
    words = flat.split()
    if len(words) <= max_words:
        return flat
    return " ".join(words[:max_words]).rstrip(",;:") + "."
