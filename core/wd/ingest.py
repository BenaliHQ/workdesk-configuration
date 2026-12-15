"""`wd add <vault> <file>`: bring a source into its permanent home.

A source is kept whole and never moved.
- Dedup hashes (`sha256-original`) live in machine state (`ingested.json`),
  keeping note frontmatter clean for Obsidian.
- Block passage markers (`^p0001`, `^p0002`, ...) are added on
  `meeting-recording` sources only (not on links, captures, or sessions).
- Each source kind gets only the properties that belong to it.
"""

import datetime
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from wd import check, declarations, notes, places, writer

MARKER_AT_END = re.compile(r"(?:^|[ \t])\^p\d+[ \t]*$")
DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})[-_ ]+(.*)$")
SPEAKER_LINE = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s+|[A-Z][A-Za-z0-9 .'-]{1,40}:\s+\S)")
OLD_BOILERPLATE = re.compile(
    r"^Verbatim transcript from Granola public API\..*?step 2\.\s*$",
    re.MULTILINE,
)

LINK_KINDS = ("article", "post", "video", "podcast", "book")
INGEST_INDEX = "ingested.json"

USAGE = (
    "usage: wd add <vault> <file> [--kind <kind>] [--title <title>] "
    "[--date <YYYY-MM-DD>] [--author <author>] [--sent-by <who>] "
    "[--recorder <name>] [--origin <name>] [--private] [--dry-run | --apply]"
)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _load_ingest_index(state_dir=None):
    path = (Path(state_dir) if state_dir else places.state_dir()) / INGEST_INDEX
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ingest_index(index, state_dir=None):
    base = Path(state_dir) if state_dir else places.state_dir()
    base.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(index, indent=2, sort_keys=True) + "\n").encode("utf-8")
    made = None
    try:
        handle, made = tempfile.mkstemp(prefix=".%s." % INGEST_INDEX, suffix=".tmp", dir=str(base))
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(made, str(base / INGEST_INDEX))
        made = None
    finally:
        if made is not None:
            try:
                os.unlink(made)
            except OSError:
                pass


def parse_raw_yaml_list(raw_text, key_names):
    """Extract a clean list of strings for any of `key_names` from raw YAML frontmatter."""
    lines = raw_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return []
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return []
    for i in range(1, end):
        for key in key_names:
            prefix = key + ":"
            if not lines[i].startswith(prefix):
                continue
            rest = lines[i][len(prefix):].strip()
            if rest.startswith("[") and rest.endswith("]"):
                return check.parse_list(rest)
            items = []
            j = i + 1
            while j < end and re.match(r"^\s+-\s+", lines[j]):
                val = re.sub(r"^\s+-\s+", "", lines[j]).strip()
                items.append(notes.plain(val))
                j += 1
            if items:
                return [x for x in items if x]
            if rest:
                return [notes.plain(rest)]
    return []


def mark_passages(body):
    """Split body into blocks and append ` ^p0001`, ` ^p0002`, ... to each block."""
    cleaned_body = OLD_BOILERPLATE.sub("", body)
    raw_lines = cleaned_body.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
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


def infer_recorder(source_path, old_keys, raw_text):
    """Infer recorder (`granola`, `google-meet`, `phone`, `manual`) from source metadata."""
    head = raw_text[:1500].lower()
    if "phone-call-with" in source_path.name.lower():
        return "phone"
    fmt = (old_keys.get("source-format") or old_keys.get("recorder") or "").lower()
    if "granola" in fmt or "granola-url" in head or "granola-note-id" in head:
        return "granola"
    if "google-meet" in fmt or "meet" in fmt or "docs.google.com" in head:
        return "google-meet"
    return "manual"


def infer_kind(source_path, keys, body):
    """Guess a source kind when `--kind` is not passed."""
    raw_kind = (keys.get("kind") or keys.get("source-kind") or keys.get("type") or "").strip().lower()
    valid = set(declarations.SOURCE_KINDS) - {"calendar"}
    if raw_kind in valid:
        return raw_kind
    if raw_kind in ("transcript", "meeting-transcript", "recording", "granola", "call"):
        return "meeting-recording"
    if raw_kind in ("bookmark", "web", "link"):
        url = (keys.get("source-url") or keys.get("url") or "").lower()
        return "post" if ("x.com/" in url and "/status/" in url) else "article"
    if raw_kind in ("session", "session-log"):
        return "agent-session"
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
    return datetime.date.fromtimestamp(source_path.stat().st_mtime).isoformat()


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


def find_existing_by_hash(root, home_folder, digest, state_dir=None):
    """Return relative path if `digest` is already recorded in machine state or frontmatter."""
    index = _load_ingest_index(state_dir)
    entry = index.get(digest)
    if isinstance(entry, dict) and entry.get("vault") == str(Path(root).resolve()):
        rel = entry.get("path", "")
        if rel and (Path(root) / rel).is_file():
            return rel
    folder = Path(root) / home_folder
    if folder.is_dir():
        for path in sorted(folder.glob("*.md")):
            try:
                keys, _ = notes.front(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if keys.get("sha256-original", "").strip() == digest:
                return path.relative_to(Path(root)).as_posix()
    return None


def add_source(root, source_path, kind=None, title=None, date=None, author="",
               sent_by="", recorder="", origin="", private=False, meta=None,
               apply=False, state_dir=None):
    """Prepare (and if `apply=True`, write) one source into `root`."""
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
    existing = find_existing_by_hash(root, home_folder, digest, state_dir=state_dir)
    if existing:
        return {
            "path": existing,
            "kind": chosen_kind,
            "sha256": digest,
            "passages": 0,
            "duplicate": True,
            "text": "",
        }

    chosen_date = (date or meta.get("date") or infer_date(source_path, old_keys)).strip()[:10]
    chosen_title = (title or meta.get("title") or infer_title(source_path, old_keys, body)).strip()
    is_private = bool(
        private
        or meta.get("private")
        or str(old_keys.get("private", "")).strip().lower() == "true"
        or str(old_keys.get("sensitivity", "")).strip().lower() in ("sensitive", "private", "confidential")
    )

    # Passage markers on meeting-recording ONLY; clean body on links, captures, sessions.
    if chosen_kind == "meeting-recording":
        final_body, passage_count = mark_passages(body)
    else:
        final_body = body.replace("\r\n", "\n").strip("\n") + "\n"
        passage_count = 0

    slug = writer.slugify(chosen_title)
    filename = "%s-%s.md" % (chosen_date, slug) if not slug.startswith(chosen_date) else "%s.md" % slug
    target = root / home_folder / filename
    counter = 2
    while target.exists():
        target = root / home_folder / ("%s-%d.md" % (filename[:-3], counter))
        counter += 1
    rel_path = target.relative_to(root).as_posix()

    # Clean, per-kind frontmatter (no sha256-original clutter; stored in machine state).
    fm = {
        "type": "source",
        "kind": chosen_kind,
        "title": chosen_title,
        "date": chosen_date,
        "private": is_private,
        "starred": False,
        "produced": [],
    }
    key_order = ["type", "kind", "title", "date", "private", "starred", "produced"]

    if chosen_kind == "meeting-recording":
        rec_name = recorder or meta.get("recorder") or infer_recorder(source_path, old_keys, raw_text)
        fm["recorder"] = rec_name
        key_order.append("recorder")
        src_url = meta.get("source-url") or old_keys.get("granola-url") or old_keys.get("source-url") or old_keys.get("url")
        if src_url:
            fm["source-url"] = src_url
            key_order.append("source-url")
        if meta.get("attendees"):
            invitees = [
                ("%s <%s>" % (a["name"], a["email"]) if isinstance(a, dict) and a.get("email")
                 else (a["name"] if isinstance(a, dict) else str(a)))
                for a in meta["attendees"]
            ]
        else:
            invitees = parse_raw_yaml_list(raw_text, ("invitees", "attendees-from-source", "attendees"))
        if invitees:
            fm["invitees"] = invitees
            key_order.append("invitees")

    elif chosen_kind in LINK_KINDS:
        url = meta.get("url") or old_keys.get("source-url") or old_keys.get("url") or ""
        platform = meta.get("platform") or old_keys.get("platform") or ""
        chosen_author = author or meta.get("author") or old_keys.get("author") or ""
        handle = meta.get("author-handle") or old_keys.get("author-handle") or ""
        published = (meta.get("published") or old_keys.get("published") or "")[:10]
        chosen_sent = sent_by or meta.get("sent-by") or old_keys.get("sent-by") or ""
        fm.update({
            "url": url,
            "platform": platform,
            "author": chosen_author,
            "author-handle": handle,
            "published": published,
            "sent-by": chosen_sent,
            "status": "saved",
            "take": "",
        })
        key_order += ["url", "platform", "author", "author-handle", "published", "sent-by", "status", "take"]

    elif chosen_kind == "agent-session":
        fm["agent"] = meta.get("agent") or old_keys.get("agent") or ""
        fm["model"] = meta.get("model") or old_keys.get("model") or ""
        fm["session-id"] = meta.get("session-id") or old_keys.get("session-id") or ""
        key_order += ["agent", "model", "session-id"]

    elif chosen_kind == "capture":
        fm["origin"] = origin or meta.get("origin") or old_keys.get("origin") or "typed"
        key_order.append("origin")

    rendered = writer.format_frontmatter(fm, key_order) + "\n\n" + final_body
    if apply:
        writer.write_atomic(root, target, rendered, before=None)
        index = _load_ingest_index(state_dir)
        index[digest] = {
            "vault": str(root),
            "path": rel_path,
            "kind": chosen_kind,
            "added_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        _save_ingest_index(index, state_dir)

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
    recorder = ""
    origin = ""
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
        elif arg in ("--kind", "--title", "--date", "--author", "--sent-by", "--recorder", "--origin", "--meta"):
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
            elif arg == "--recorder":
                recorder = val
            elif arg == "--origin":
                origin = val
            elif arg == "--meta":
                meta_path = val
        elif arg.startswith("-"):
            print(USAGE, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1

    if len(positional) != 2 or (apply == dry_run):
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
            author=author, sent_by=sent_by, recorder=recorder, origin=origin,
            private=private, meta=meta, apply=apply,
        )
    except (ValueError, OSError, writer.WriteError) as problem:
        print("wd add: %s" % problem, file=err)
        return 1

    if result["duplicate"]:
        print("Already in vault (same sha256): %s" % result["path"], file=out)
        return 0
    verb = "Added" if apply else "Would add"
    suffix = ", %d passages" % result["passages"] if result["passages"] else ""
    print("%s %s (%s%s)" % (verb, result["path"], result["kind"], suffix), file=out)
    return 0
