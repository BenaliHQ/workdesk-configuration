"""`wd link <vault>`: link every exact mention of linkable objects.

Build spec rules:
- Matches `name` and `aliases` of the five linkable types (`person`,
  `company`, `project`, `term`, `concept`). Case-sensitive, whole words,
  no match across a line break, longest match first.
- Possessive `'s` stays outside the link.
- Writes `[[<path without .md>|<words as written>]]` (or `\|` in tables).
- Skips frontmatter, headings, code, web addresses, existing links, embeds,
  comments, callout titles, a note's own name/aliases, and `## History`.
  Names under `## Currently` ARE linked.
- A string matching two objects is never linked and is reported.
- Also links exact full-name entries in a meeting's `attendees:` frontmatter;
  leaves first-name-only entries plain and reports them.
- Writes only inside `objects/` and `signals/syntheses/`. Never `sources/`,
  never `writing/`, never root files. Idempotent.
"""

import re
from pathlib import Path

from wd import check, notes, places, writer

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
CALLOUT_TITLE = re.compile(r"^\s*>\s*\[!")
TABLE_ROW = re.compile(r"^\s*\|")
LEFT_ALONE = [
    re.compile(r"`[^`\n]*`"),
    re.compile(r"!?\[\[[^\[\]\n]+\]\]"),
    re.compile(r"!?\[[^\]\n]*\]\([^)\n]*\)"),
    re.compile(r"https?://\S+"),
    re.compile(r"%%.*?%%"),
    re.compile(r"<!--.*?-->"),
]

USAGE = "usage: wd link <vault> (--dry-run | --apply)"


def build_index(vault):
    """Return (known_map, ambiguous_list, own_names_by_note).

    `known_map`: `{exact_name: (relative_path, kind)}`
    `ambiguous_list`: sorted names claimed by 2+ distinct objects.
    `own_names_by_note`: `{relative_path: set_of_own_names}`
    """
    claims = {}
    own = {}
    for kind in places.LINKABLE:
        home = places.home_of(kind)
        for rel in vault.notes:
            if not places.in_home(rel, home):
                continue
            keys, body = notes.front(vault.text(rel))
            primary = (keys.get("name") or notes.first_heading(body) or "").strip()
            candidates = []
            if primary:
                if kind != "person" or len(notes.words(primary)) >= 2:
                    candidates.append(primary)
            for alias in check.parse_list(keys.get("aliases", "")):
                if kind == "person" and len(notes.words(alias)) < 2:
                    continue
                if alias not in candidates:
                    candidates.append(alias)
            own[rel] = set(candidates)
            for name in candidates:
                claims.setdefault(name, []).append((rel, kind))

    known = {}
    ambiguous = []
    for name, owners in sorted(claims.items()):
        unique_notes = {rel for rel, _ in owners}
        if len(unique_notes) == 1:
            known[name] = owners[0]
        else:
            ambiguous.append(name)
    return known, ambiguous, own


def compile_pattern(known):
    if not known:
        return None
    ordered = sorted(known, key=lambda n: (-len(n), n))
    return re.compile(
        r"(?<![^\W_])(?:%s)(?![^\W_])" % "|".join(re.escape(n) for n in ordered)
    )


def _protected_spans(line):
    spans = []
    for pat in LEFT_ALONE:
        for m in pat.finditer(line):
            spans.append((m.start(), m.end()))
    spans.sort()
    return spans


def _inside(start, end, spans):
    for s, e in spans:
        if start < e and end > s:
            return True
    return False


def link_line(line, pattern, known, own_names):
    """Link all eligible exact matches on one prose line. Returns (new_line, count)."""
    if pattern is None:
        return line, 0
    spans = _protected_spans(line)
    in_table = bool(TABLE_ROW.match(line))
    sep = "\\|" if in_table else "|"
    pieces = []
    cursor = 0
    added = 0
    for match in pattern.finditer(line):
        start, end = match.start(), match.end()
        if _inside(start, end, spans):
            continue
        matched = match.group(0)
        if matched in own_names:
            continue
        target_rel, _ = known[matched]
        target = target_rel[:-3] if target_rel.endswith(".md") else target_rel
        pieces.append(line[cursor:start])
        pieces.append("[[%s%s%s]]" % (target, sep, matched))
        cursor = end
        added += 1
    if not added:
        return line, 0
    pieces.append(line[cursor:])
    return "".join(pieces), added


def _link_attendees_frontmatter(text, known):
    """Link full-name attendees in meeting frontmatter; return (new_text, count, first_name_only)."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return text, 0, []
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return text, 0, []

    added = 0
    first_names = []
    for i in range(1, end):
        if not lines[i].startswith("attendees:"):
            continue
        raw_val = lines[i][len("attendees:"):].strip()
        if not raw_val.startswith("[") or not raw_val.endswith("]"):
            break
        items = check.parse_list(raw_val)
        new_items = []
        changed = False
        for item in items:
            if "[[" in item:
                new_items.append(item)
                continue
            if len(notes.words(item)) < 2:
                first_names.append(item)
                new_items.append(item)
                continue
            hit = known.get(item)
            if hit and hit[1] == "person":
                target = hit[0][:-3] if hit[0].endswith(".md") else hit[0]
                new_items.append("[[%s|%s]]" % (target, item))
                added += 1
                changed = True
            else:
                new_items.append(item)
        if changed:
            lines[i] = "attendees: %s" % writer.yaml_list(new_items)
        break
    return "\n".join(lines), added, first_names


def _link_frontmatter_refs(text, known):
    """Upgrade plain-text `by:`, `from:`, and `company:` frontmatter refs when an exact object exists."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return text, 0
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return text, 0
    wanted = {"by": "person", "from": "person", "company": "company"}
    added = 0
    for i in range(1, end):
        for key, expected_kind in wanted.items():
            prefix = key + ":"
            if not lines[i].startswith(prefix):
                continue
            val = notes.plain(lines[i][len(prefix):])
            if not val or "[[" in val:
                continue
            hit = known.get(val)
            if hit and hit[1] == expected_kind:
                target = hit[0][:-3] if hit[0].endswith(".md") else hit[0]
                lines[i] = "%s: %s" % (key, writer.yaml_scalar("[[%s|%s]]" % (target, val)))
                added += 1
    return "\n".join(lines), added


def link_note_text(rel, text, pattern, known, own_names):
    """Return (updated_text, links_added, first_name_attendees)."""
    total_added = 0
    first_names = []
    if places.in_home(rel, places.home_of("meeting")):
        text, att_added, first_names = _link_attendees_frontmatter(text, known)
        total_added += att_added
    text, fm_added = _link_frontmatter_refs(text, known)
    total_added += fm_added

    lines = text.split("\n")
    start = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            start = end + 1

    in_fence = False
    in_history = False
    comment_end = None
    out_lines = list(lines[:start])

    for line in lines[start:]:
        if comment_end:
            out_lines.append(line)
            if comment_end in line:
                comment_end = None
            continue
        if FENCE.match(line):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        if HEADING.match(line):
            in_history = line.strip() == "## History"
            out_lines.append(line)
            continue
        if in_history or CALLOUT_TITLE.match(line):
            out_lines.append(line)
            continue
        if "<!--" in line and "-->" not in line:
            comment_end = "-->"
            out_lines.append(line)
            continue
        if line.count("%%") % 2 == 1:
            comment_end = "%%"
            out_lines.append(line)
            continue
        new_line, added = link_line(line, pattern, known, own_names)
        total_added += added
        out_lines.append(new_line)

    return "\n".join(out_lines), total_added, first_names


def link_vault(root, apply=False):
    """Run the linker across `objects/` and `signals/syntheses/`. Returns summary dict."""
    root = Path(root).resolve()
    vault = notes.Vault(root, leave_out=(places.WRITING,))
    known, ambiguous, own = build_index(vault)
    pattern = compile_pattern(known)

    targets = []
    for _, home in places.OBJECT_HOMES:
        targets += [rel for rel in vault.notes if places.in_home(rel, home)]
    targets += [rel for rel in vault.notes if places.in_home(rel, places.SYNTHESES)]

    changed_files = []
    total_links = 0
    first_name_attendees = []

    for rel in targets:
        original = vault.text(rel)
        updated, added, fnames = link_note_text(rel, original, pattern, known, own.get(rel, set()))
        for fn in fnames:
            first_name_attendees.append((rel, fn))
        if updated != original:
            changed_files.append((rel, added))
            total_links += added
            if apply:
                writer.write_atomic(root, root / rel, updated, before=original.encode("utf-8"))

    return {
        "changed": changed_files,
        "links_added": total_links,
        "ambiguous": ambiguous,
        "first_name_attendees": first_name_attendees,
    }


def run(arguments, out, err):
    """`wd link <vault> (--dry-run | --apply)`."""
    modes = [a for a in arguments if a in ("--dry-run", "--apply")]
    rest = [a for a in arguments if a not in ("--dry-run", "--apply")]
    if len(modes) != 1 or len(rest) != 1 or rest[0].startswith("-"):
        print(USAGE, file=err)
        return 2
    root = Path(rest[0]).expanduser()
    if not root.is_dir():
        print("wd link: there is no vault at %s." % root, file=err)
        return 1
    apply = modes[0] == "--apply"
    try:
        result = link_vault(root, apply=apply)
    except (OSError, writer.WriteError) as problem:
        print("wd link: %s" % problem, file=err)
        return 1

    verb = "Linked" if apply else "Would link"
    print("%s %d mentions across %d notes." % (verb, result["links_added"], len(result["changed"])), file=out)
    for rel, count in result["changed"]:
        print("  %s (+%d)" % (rel, count), file=out)
    if result["ambiguous"]:
        print("Ambiguous names (not linked): %s" % ", ".join(result["ambiguous"]), file=out)
    if result["first_name_attendees"]:
        print("First-name-only attendees (left plain):", file=out)
        for rel, name in result["first_name_attendees"]:
            print("  %s: %s" % (rel, name), file=out)
    return 0
