"""`wd add <vault> <file>`: bring a source into its permanent home with passage markers.

A source is kept whole, gets its original SHA-256 hash (`sha256-original`),
and receives block passage markers (`^p0001`, `^p0002`, ...) on every
speaker turn or paragraph. If an identical source (same `sha256-original`)
already exists in that home, `wd add` reports it and makes no duplicate.
"""

import datetime
import hashlib
import json
import re
from pathlib import Path

from wd import declarations, notes, places, writer

MARKER_AT_END = re.compile(r"(?:^|[ \t])\^p\d+[ \t]*$")
DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})[-_ ]+(.*)$")
SPEAKER_LINE = re.compile(r"^([A-Z][A-Za-z0-9 .'-]{1,40}):\s+\S")

USAGE = (
    "usage: wd add <vault> <file> [--kind <kind>] [--title <title>] "
    "[--date <YYYY-MM-DD>] [--author <author>] [--sent-by <who>] "
    "[--private] [--dry-run | --apply]"
)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def mark_passages(body):
    """Split body into blocks and append ` ^p0001`, ` ^p0002`, ... to each block."""
    raw_lines = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    if not any(line.strip() for line in raw_lines):
        return "", 0

    blocks = []
    current = []
    in_fence = False
    for line in raw_lines:
        if notes.FENCE.match(line):
            in_fence = not in_fence
            current.append(line)
            continue
        if in_fence:
            current.append(line)
            continue
        if not line.strip():
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        # Start a new block on each speaker turn if adjacent turns had no blank line.
        if current and SPEAKER_LINE.match(line):
            blocks.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append("\n".join(current))

    marked = []
    number = 0
    for block in blocks:
        stripped = block.rstrip()
        if not stripped:
            continue
        if MARKER_AT_END.search(stripped):
            marked.append(stripped)
            number += 1
        else:
            number += 1
            marked.append("%s ^p%04d" % (stripped, number))
    return "\n\n".join(marked) + "\n", number


def infer_kind(source_path, keys, body):
    """Guess a source kind when `--kind` is not passed."""
    raw_kind = (keys.get("kind") or keys.get("type") or "").strip().lower()
    valid = set(declarations.SOURCE_KINDS) - {"calendar"}
    if raw_kind in valid:
        return raw_kind
    if raw_kind in ("transcript", "meeting-transcript", "recording", "granola", "call"):
        return "meeting-recording"
    if raw_kind in ("bookmark", "web", "link"):
        return "article"
    if raw_kind in ("session", "session-log"):
        return "agent-session"
    stem = source_path.stem.lower()
    if any(word in stem for word in ("meeting", "call", "sync", "review", "session", "audit", "transcript")):
        if sum(1 for line in body.splitlines() if SPEAKER_LINE.match(line)) >= 2:
            return "meeting-recording"
    if sum(1 for line in body.splitlines() if SPEAKER_LINE.match(line)) >= 3:
        return "meeting-recording"
    return "capture"


def infer_date(source_path, keys):
    """Extract YYYY-MM-DD from frontmatter, filename, or file mtime."""
    for key in ("date", "created", "recorded"):
        val = (keys.get(key) or "").strip()
        match = re.match(r"(\d{4}-\d{2}-\d{2})", val)
        if match:
            return match.group(1)
    match = DATE_PREFIX.match(source_path.stem)
    if match:
        return match.group(1)
    mtime = datetime.date.fromtimestamp(source_path.stat().st_mtime)
    return mtime.isoformat()


def infer_title(source_path, keys, body):
    """Extract a clean title from frontmatter, first heading, or filename."""
    for key in ("title", "name"):
        val = (keys.get(key) or "").strip()
        if val:
            return val
    heading = notes.first_heading(body)
    if heading:
        return heading
    stem = source_path.stem
    match = DATE_PREFIX.match(stem)
    if match:
        stem = match.group(2)
    return stem.replace("-", " ").replace("_", " ").strip().title() or "Untitled"


def find_existing_by_hash(root, home_folder, digest):
    """Return relative path if a source with `sha256-original == digest` already exists."""
    folder = Path(root) / home_folder
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.md")):
        try:
            keys, _ = notes.front(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if keys.get("sha256-original", "").strip() == digest:
            return path.relative_to(Path(root)).as_posix()
    return None


def add_source(root, source_path, kind=None, title=None, date=None, author="",
               sent_by="", private=False, meta=None, apply=False):
    """Prepare (and if `apply=True`, write) one source into `root`.

    Returns a dict: `path`, `kind`, `sha256`, `passages`, `duplicate`, `text`.
    """
    root = Path(root).resolve()
    source_path = Path(source_path).expanduser().resolve()
    raw_bytes = source_path.read_bytes()
    digest = sha256_bytes(raw_bytes)
    raw_text = raw_bytes.decode("utf-8", errors="replace")

    old_keys, body = notes.front(raw_text)
    meta = meta or {}

    chosen_kind = (kind or meta.get("kind") or infer_kind(source_path, old_keys, body)).strip()
    source_decls = declarations.sources()
    if chosen_kind not in source_decls or not source_decls[chosen_kind]["home"]:
        raise ValueError("Unsupported source kind: %s" % chosen_kind)

    home_folder = source_decls[chosen_kind]["home"]
    existing = find_existing_by_hash(root, home_folder, digest)
    if existing:
        return {
            "path": existing,
            "kind": chosen_kind,
            "sha256": digest,
            "passages": 0,
            "duplicate": True,
            "text": "",
        }

    chosen_date = (date or meta.get("date") or infer_date(source_path, old_keys)).strip()
    chosen_title = (title or meta.get("title") or infer_title(source_path, old_keys, body)).strip()
    chosen_author = author or meta.get("author") or old_keys.get("author", "")
    chosen_sent_by = sent_by or meta.get("sent-by") or old_keys.get("sent-by", "")
    is_private = bool(
        private
        or meta.get("private")
        or str(old_keys.get("private", "")).strip().lower() == "true"
        or str(old_keys.get("sensitivity", "")).strip().lower() in ("sensitive", "private", "confidential")
    )

    marked_body, passage_count = mark_passages(body)

    slug = writer.slugify(chosen_title)
    filename = "%s-%s.md" % (chosen_date, slug) if not slug.startswith(chosen_date) else "%s.md" % slug
    target = root / home_folder / filename
    counter = 2
    while target.exists():
        target = root / home_folder / ("%s-%d.md" % (filename[:-3], counter))
        counter += 1
    rel_path = target.relative_to(root).as_posix()

    fm = {
        "type": "source",
        "kind": chosen_kind,
        "title": chosen_title,
        "date": chosen_date,
        "author": chosen_author,
        "sent-by": chosen_sent_by,
        "status": "saved",
        "starred": False,
        "private": is_private,
        "take": "",
        "produced": [],
        "sha256-original": digest,
    }
    if meta.get("attendees"):
        fm["attendees"] = [
            ("%s <%s>" % (a["name"], a["email"]) if isinstance(a, dict) and a.get("email")
             else (a["name"] if isinstance(a, dict) else str(a)))
            for a in meta["attendees"]
        ]
    elif old_keys.get("attendees"):
        fm["attendees"] = old_keys["attendees"]
    if old_keys.get("url") or meta.get("url"):
        fm["url"] = meta.get("url") or old_keys.get("url")

    key_order = source_decls[chosen_kind]["required-keys"]
    rendered = writer.format_frontmatter(fm, key_order) + "\n\n" + marked_body
    if apply:
        writer.write_atomic(root, target, rendered, before=None)

    return {
        "path": rel_path,
        "kind": chosen_kind,
        "sha256": digest,
        "passages": passage_count,
        "duplicate": False,
        "text": rendered,
    }


def run(arguments, out, err):
    """`wd add <vault> <file> [options] (--dry-run | --apply)`."""
    apply = False
    dry_run = False
    kind = None
    title = None
    date = None
    author = ""
    sent_by = ""
    private = False
    meta_path = None
    positional = []

    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--private":
            private = True
        elif arg in ("--kind", "--title", "--date", "--author", "--sent-by", "--meta"):
            if i + 1 >= len(arguments):
                print(USAGE, file=err)
                return 2
            val = arguments[i + 1]
            i += 1
            if arg == "--kind":
                kind = val
            elif arg == "--title":
                title = val
            elif arg == "--date":
                date = val
            elif arg == "--author":
                author = val
            elif arg == "--sent-by":
                sent_by = val
            elif arg == "--meta":
                meta_path = val
        elif arg.startswith("-"):
            print(USAGE, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1

    if len(positional) != 2 or (apply and dry_run) or (not apply and not dry_run):
        print(USAGE, file=err)
        return 2

    root = Path(positional[0]).expanduser()
    source_file = Path(positional[1]).expanduser()
    if not root.is_dir():
        print("wd add: there is no vault at %s." % root, file=err)
        return 1
    if not source_file.is_file():
        print("wd add: there is no file at %s." % source_file, file=err)
        return 1

    meta = None
    if meta_path:
        try:
            meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as problem:
            print("wd add: could not read meta file: %s" % problem, file=err)
            return 1

    try:
        result = add_source(
            root, source_file, kind=kind, title=title, date=date,
            author=author, sent_by=sent_by, private=private, meta=meta, apply=apply,
        )
    except (ValueError, OSError, writer.WriteError) as problem:
        print("wd add: %s" % problem, file=err)
        return 1

    if result["duplicate"]:
        print("Already in vault (same sha256-original): %s" % result["path"], file=out)
        return 0
    verb = "Added" if apply else "Would add"
    print("%s %s (%s, %d passages)" % (verb, result["path"], result["kind"], result["passages"]), file=out)
    return 0
