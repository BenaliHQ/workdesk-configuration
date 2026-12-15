"""Operational commands: `wd track`, `wd fix`, `wd find`, and `wd pack`.

All four are deterministic, standard-library only, and never write under `writing/`.
"""

import datetime
import re
from pathlib import Path

from wd import check, declarations, linker, notes, places, writer

PACK_MAX_WORDS = 800


# ---- wd track ----

def track_term(root, phrase, summary="", apply=False):
    """Create a term object and link all mentions across the vault."""
    root = Path(root).resolve()
    phrase = phrase.strip()
    if not phrase:
        raise ValueError("Term phrase cannot be empty.")

    vault = notes.Vault(root, leave_out=(places.WRITING,))
    known, _, _ = linker.build_index(vault)
    if phrase in known:
        existing_path, existing_kind = known[phrase]
        if existing_kind != "term":
            raise ValueError(
                "\"%s\" is already the name of %s (%s)." % (phrase, existing_path, existing_kind)
            )
        link_res = linker.link_vault(root, apply=apply)
        return {"path": existing_path, "created": False, "links_added": link_res["links_added"]}

    slug = writer.slugify(phrase)
    rel = "%s/%s.md" % (places.home_of("term"), slug)
    target = root / rel
    if target.exists():
        raise ValueError("%s already exists." % rel)

    short_summary = writer.trim_summary(
        summary or ("A tracked term for \"%s\"." % phrase), max_words=60
    )
    fm = writer.format_frontmatter(
        {"type": "term", "name": phrase, "aliases": [], "private": False},
        writer.object_key_order("term"),
    )
    content = "%s\n# %s\n\n%s\n" % (fm, phrase, short_summary)
    if apply:
        writer.write_atomic(root, target, content, before=None)
        link_res = linker.link_vault(root, apply=True)
        links_added = link_res["links_added"]
    else:
        links_added = 0
    return {"path": rel, "created": True, "links_added": links_added}


def run_track(arguments, out, err):
    """`wd track <vault> "<phrase>" [--summary "<text>"] (--dry-run | --apply)`."""
    usage = "usage: wd track <vault> \"<phrase>\" [--summary \"<text>\"] (--dry-run | --apply)"
    apply = False
    dry_run = False
    summary = ""
    positional = []
    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--summary":
            if i + 1 >= len(arguments):
                print(usage, file=err)
                return 2
            summary = arguments[i + 1]
            i += 1
        elif arg.startswith("-"):
            print(usage, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1
    if len(positional) != 2 or (apply == dry_run):
        print(usage, file=err)
        return 2
    root = Path(positional[0]).expanduser()
    if not root.is_dir():
        print("wd track: there is no vault at %s." % root, file=err)
        return 1
    try:
        res = track_term(root, positional[1], summary=summary, apply=apply)
    except (ValueError, OSError, writer.WriteError) as problem:
        print("wd track: %s" % problem, file=err)
        return 1
    if res["created"]:
        verb = "Created" if apply else "Would create"
        print("%s %s and linked %d mentions." % (verb, res["path"], res["links_added"]), file=out)
    else:
        print("Term already tracked at %s (linked %d mentions)." % (res["path"], res["links_added"]), file=out)
    return 0


# ---- wd fix ----

def apply_fix(root, text, object_name=None, source_ref="operator-fix",
              supersedes=None, date=None, apply=False):
    """Apply an operator correction (`basis: correction`) to a matching object."""
    root = Path(root).resolve()
    cleaned = re.sub(r"^fix:\s*", "", text.strip(), flags=re.IGNORECASE).strip()
    if not cleaned:
        raise ValueError("Correction text cannot be empty.")

    vault = notes.Vault(root, leave_out=(places.WRITING,))
    known, _, _ = linker.build_index(vault)

    target_rel = None
    target_kind = None
    if object_name:
        hit = known.get(object_name.strip())
        if not hit:
            for name, info in known.items():
                if name.lower() == object_name.strip().lower():
                    hit = info
                    break
        if not hit:
            raise ValueError("No object named \"%s\" was found." % object_name)
        target_rel, target_kind = hit
    else:
        # Find the longest exact linkable object name mentioned in the correction text.
        for name in sorted(known, key=lambda n: (-len(n), n)):
            if re.search(r"(?<![^\W_])%s(?![^\W_])" % re.escape(name), cleaned):
                target_rel, target_kind = known[name]
                break
        if not target_rel:
            raise ValueError(
                "Could not identify which object to fix. Pass --object \"<exact name>\"."
            )

    chosen_date = date or datetime.date.today().isoformat()
    run_id = writer.run_stamp()
    original = vault.text(target_rel)
    updated = original

    if target_kind in ("person", "company", "project"):
        updated = writer.update_currently(
            updated, cleaned, chosen_date, source_ref, supersedes=supersedes
        )
    hist_line = writer.format_history_line(
        chosen_date, cleaned, "correction", source_ref, run_id
    )
    updated = writer.insert_history_line(updated, hist_line)

    if apply:
        writer.write_atomic(root, root / target_rel, updated, before=original.encode("utf-8"))
        linker.link_vault(root, apply=True)

    return {"path": target_rel, "kind": target_kind, "history_line": hist_line}


def run_fix(arguments, out, err):
    """`wd fix <vault> "<text>"` or `wd fix --merge <vault> <keep> <dup>`."""
    if arguments and arguments[0] == "--merge":
        from wd import merge as merger
        usage = "usage: wd fix --merge <vault> <keep-rel> <dup-rel> (--dry-run | --apply)"
        rest = arguments[1:]
        modes = [a for a in rest if a in ("--dry-run", "--apply")]
        pos = [a for a in rest if a not in ("--dry-run", "--apply")]
        if len(modes) != 1 or len(pos) != 3:
            print(usage, file=err)
            return 2
        apply = modes[0] == "--apply"
        try:
            res = merger.merge_objects(pos[0], pos[1], pos[2], apply=apply)
        except (ValueError, OSError, writer.WriteError) as problem:
            print("wd fix --merge: %s" % problem, file=err)
            return 1
        verb = "Merged" if apply else "Would merge"
        print("%s %s into %s (rewrote %d notes)." % (
            verb, res["removed"], res["kept"], len(res["rewritten_notes"])
        ), file=out)
        return 0

    usage = (
        "usage: wd fix <vault> \"<text>\" [--object \"<name>\"] "
        "[--supersedes \"<text>\"] [--source \"<ref>\"] (--dry-run | --apply)"
    )
    apply = False
    dry_run = False
    obj_name = None
    supersedes = None
    source_ref = "operator-fix"
    positional = []
    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg in ("--object", "--supersedes", "--source"):
            if i + 1 >= len(arguments):
                print(usage, file=err)
                return 2
            val = arguments[i + 1]
            i += 1
            if arg == "--object":
                obj_name = val
            elif arg == "--supersedes":
                supersedes = val
            elif arg == "--source":
                source_ref = val
        elif arg.startswith("-"):
            print(usage, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1
    if len(positional) != 2 or (apply == dry_run):
        print(usage, file=err)
        return 2
    root = Path(positional[0]).expanduser()
    if not root.is_dir():
        print("wd fix: there is no vault at %s." % root, file=err)
        return 1
    try:
        res = apply_fix(
            root, positional[1], object_name=obj_name,
            source_ref=source_ref, supersedes=supersedes, apply=apply,
        )
    except (ValueError, OSError, writer.WriteError) as problem:
        print("wd fix: %s" % problem, file=err)
        return 1
    verb = "Recorded correction on" if apply else "Would record correction on"
    print("%s %s:\n  %s" % (verb, res["path"], res["history_line"]), file=out)
    return 0


# ---- wd find & wd pack ----

def find_objects(root, query):
    """Search objects by exact name, alias, email, url, or substring."""
    root = Path(root).resolve()
    vault = notes.Vault(root, leave_out=(places.WRITING,))
    q = query.strip().lower()
    exact = []
    partial = []
    for kind, home in places.OBJECT_HOMES:
        for rel in vault.notes:
            if not places.in_home(rel, home):
                continue
            text = vault.text(rel)
            keys, body = notes.front(text)
            name = (keys.get("name") or notes.first_heading(body) or Path(rel).stem).strip()
            aliases = check.parse_list(keys.get("aliases", ""))
            email = keys.get("email", "").strip()
            url = keys.get("url", "").strip()
            linear = keys.get("linear", "").strip()
            summary_text = " ".join(check.summary(body))
            record = {
                "path": rel,
                "kind": kind,
                "name": name,
                "aliases": aliases,
                "private": keys.get("private", "").strip().lower() == "true",
                "summary": summary_text,
                "linear": linear,
            }
            exact_fields = [name.lower(), email.lower(), url.lower()] + [a.lower() for a in aliases]
            if q in exact_fields:
                exact.append(record)
            elif any(q in f for f in exact_fields if f) or q in rel.lower():
                partial.append(record)
    return exact + partial


def run_find(arguments, out, err):
    """`wd find <vault> <query>`."""
    if len(arguments) != 2 or any(a.startswith("-") for a in arguments):
        print("usage: wd find <vault> <query>", file=err)
        return 2
    root = Path(arguments[0]).expanduser()
    if not root.is_dir():
        print("wd find: there is no vault at %s." % root, file=err)
        return 1
    hits = find_objects(root, arguments[1])
    if not hits:
        print("No object matching \"%s\"." % arguments[1], file=out)
        return 1
    for hit in hits:
        extra = " [linear: %s]" % hit["linear"] if hit["linear"] else ""
        priv = " [private]" if hit["private"] else ""
        print("%s (%s)%s%s" % (hit["name"], hit["kind"], priv, extra), file=out)
        print("  %s" % hit["path"], file=out)
        if hit["summary"] and not hit["private"]:
            print("  %s" % hit["summary"], file=out)
    return 0


def build_pack(root, query, max_words=PACK_MAX_WORDS):
    """Build an <=800-word context bundle for one object, respecting `private: true`."""
    root = Path(root).resolve()
    hits = find_objects(root, query)
    if not hits:
        raise ValueError("No object matching \"%s\"." % query)
    hit = hits[0]
    rel = hit["path"]
    vault = notes.Vault(root, leave_out=(places.WRITING,))
    text = vault.text(rel)
    keys, body = notes.front(text)

    if hit["private"]:
        return (
            "# %s (%s)\n\nPath: `%s`\n\n"
            "Marked `private: true`. Content withheld from context packs.\n"
            % (hit["name"], hit["kind"], rel)
        )

    lines = ["# %s (%s)" % (hit["name"], hit["kind"]), "", "Path: `%s`" % rel]
    if hit["linear"]:
        lines.append("Linear: %s" % hit["linear"])
    if hit["aliases"]:
        lines.append("Aliases: %s" % ", ".join(hit["aliases"]))
    if hit["summary"]:
        lines += ["", hit["summary"]]

    # Extract Currently and History sections
    body_lines = body.split("\n")
    for heading in ("## Currently", "## History"):
        idx = next((i for i, row in enumerate(body_lines) if row.strip() == heading), None)
        if idx is None:
            continue
        sec = []
        for row in body_lines[idx + 1:]:
            if row.startswith("## "):
                break
            if row.strip():
                sec.append(row)
        if sec:
            lines += ["", heading, ""] + sec[:10]

    # Backlinks from meetings, decisions, quotes, and other objects
    stem = rel[:-3] if rel.endswith(".md") else rel
    backlinks = []
    for kind, home in places.OBJECT_HOMES:
        for other in vault.notes:
            if other == rel or not places.in_home(other, home):
                continue
            otext = vault.text(other)
            okeys, obody = notes.front(otext)
            if okeys.get("private", "").strip().lower() == "true":
                continue
            targets = notes.link_targets(otext)
            if any(vault.resolve(t, other) == rel or t.lower() == stem.lower() for t in targets):
                title = okeys.get("name") or notes.first_heading(obody) or Path(other).stem
                date = okeys.get("date", "")
                backlinks.append((date, kind, other, title))
    if backlinks:
        backlinks.sort(reverse=True)
        lines += ["", "## Linked notes (%d)" % len(backlinks), ""]
        for date, kind, other, title in backlinks[:12]:
            prefix = "%s " % date if date else ""
            lines.append("- %s[%s] %s (`%s`)" % (prefix, kind, title, other))

    # Enforce word budget cleanly
    out = []
    word_count = 0
    for row in lines:
        row_words = len(notes.words(row))
        if word_count + row_words > max_words:
            out.append("... (trimmed to %d-word budget)" % max_words)
            break
        out.append(row)
        word_count += row_words
    return "\n".join(out) + "\n"


def run_pack(arguments, out, err):
    """`wd pack <vault> <name>`."""
    if len(arguments) != 2 or any(a.startswith("-") for a in arguments):
        print("usage: wd pack <vault> <name>", file=err)
        return 2
    root = Path(arguments[0]).expanduser()
    if not root.is_dir():
        print("wd pack: there is no vault at %s." % root, file=err)
        return 1
    try:
        bundle = build_pack(root, arguments[1])
    except ValueError as problem:
        print("wd pack: %s" % problem, file=err)
        return 1
    out.write(bundle)
    return 0
