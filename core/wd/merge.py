"""Safe atomic entity merging: fold a duplicate person or company into the canonical note.

Invoked via `wd fix --merge <vault> <keep> <duplicate> (--dry-run | --apply)`.
- Folds duplicate's name & aliases into `aliases:` on the kept note (so future
  recordings with the misspelled/alternate name resolve automatically).
- Preserves `email`, `phone`, `website`, `location`, `## Currently`, and `## History`.
- Rewrites all `[[duplicate]]` links across `objects/` and `signals/` to point to `<keep>`.
- Never touches `sources/` or `writing/`.
"""

import datetime
import re
from pathlib import Path

from wd import check, notes, places, writer


def _extract_section(body, heading):
    lines = body.split("\n")
    idx = next((i for i, row in enumerate(lines) if row.strip() == heading), None)
    if idx is None:
        return []
    out = []
    for row in lines[idx + 1:]:
        if row.startswith("## "):
            break
        if row.strip().startswith("- "):
            out.append(row.strip())
    return out


def merge_objects(root, keep_rel, dup_rel, apply=False):
    """Merge `dup_rel` into `keep_rel`. Both must be in the same object home."""
    root = Path(root).resolve()
    keep_rel = keep_rel.strip("/")
    dup_rel = dup_rel.strip("/")
    if keep_rel == dup_rel:
        raise ValueError("Keep and duplicate paths are the same note.")
    keep_path = root / keep_rel
    dup_path = root / dup_rel
    if not keep_path.is_file():
        raise ValueError("Kept note does not exist: %s" % keep_rel)
    if not dup_path.is_file():
        raise ValueError("Duplicate note does not exist: %s" % dup_rel)
    if keep_rel.rsplit("/", 1)[0] != dup_rel.rsplit("/", 1)[0]:
        raise ValueError("Cannot merge notes from different object homes.")

    keep_text = keep_path.read_text(encoding="utf-8", errors="replace")
    dup_text = dup_path.read_text(encoding="utf-8", errors="replace")
    keep_keys, keep_body = notes.front(keep_text)
    dup_keys, dup_body = notes.front(dup_text)

    keep_name = (keep_keys.get("name") or notes.first_heading(keep_body) or keep_path.stem).strip()
    dup_name = (dup_keys.get("name") or notes.first_heading(dup_body) or dup_path.stem).strip()
    kind = keep_keys.get("type", "").strip()

    # Merge aliases (adding dup_name unless it's a 1-word person alias)
    aliases = check.parse_list(keep_keys.get("aliases", ""))
    candidates = [dup_name] + check.parse_list(dup_keys.get("aliases", ""))
    for cand in candidates:
        cand = cand.strip()
        if not cand or cand.lower() == keep_name.lower():
            continue
        if kind == "person" and len(notes.words(cand)) < 2:
            continue
        if not any(a.lower() == cand.lower() for a in aliases):
            aliases.append(cand)

    # Rebuild frontmatter keeping any missing email/phone/website/location/relationship from dup
    fm_data = dict(keep_keys)
    fm_data["aliases"] = aliases
    fm_data["private"] = str(keep_keys.get("private", "false")).strip().lower() == "true"
    for opt in ("email", "phone", "website", "location", "relationship", "company", "linear"):
        if not fm_data.get(opt) and dup_keys.get(opt):
            fm_data[opt] = dup_keys[opt]

    new_keep = writer.format_frontmatter(fm_data, writer.object_key_order(kind)) + "\n" + keep_body.lstrip("\n")

    # Fold ## Currently and ## History lines from dup into keep
    for line in _extract_section(dup_body, "## Currently"):
        if line not in new_keep:
            # Append under ## Currently cleanly
            m = re.match(r"^- (.+?) \((\d{4}-\d{2}-\d{2}),\s*(.+)\)$", line)
            if m:
                new_keep = writer.update_currently(new_keep, m.group(1), m.group(2), m.group(3))
    for line in reversed(_extract_section(dup_body, "## History")):
        new_keep = writer.insert_history_line(new_keep, line)

    today = datetime.date.today().isoformat()
    merge_line = writer.format_history_line(
        today, "Merged duplicate %s (%s)" % (dup_name, dup_rel), "correction", "operator-merge", writer.run_stamp()
    )
    new_keep = writer.insert_history_line(new_keep, merge_line)

    # Rewrite all wikilinks to dup_rel across objects/ and signals/
    dup_stem = dup_rel[:-3] if dup_rel.endswith(".md") else dup_rel
    keep_stem = keep_rel[:-3] if keep_rel.endswith(".md") else keep_rel
    link_re = re.compile(
        r"\[\[" + re.escape(dup_stem) + r"(?:\.md)?(#[^\]|]+)?(?:\|([^\]]+))?\]\]",
        re.IGNORECASE,
    )

    vault = notes.Vault(root, leave_out=(places.WRITING,))
    rewritten = []
    targets = []
    for _, home in places.OBJECT_HOMES:
        targets += [rel for rel in vault.notes if places.in_home(rel, home)]
    targets += [rel for rel in vault.notes if places.in_home(rel, places.SYNTHESES)]

    planned = {keep_rel: (new_keep, keep_text.encode("utf-8"))}
    for rel in targets:
        if rel in (keep_rel, dup_rel):
            continue
        orig = vault.text(rel)
        updated = link_re.sub(
            lambda m: "[[%s%s|%s]]" % (keep_stem, m.group(1) or "", keep_name),
            orig,
        )
        if updated != orig:
            planned[rel] = (updated, orig.encode("utf-8"))
            rewritten.append(rel)

    if apply:
        for rel, (content, before) in planned.items():
            writer.write_atomic(root, root / rel, content, before=before)
        dup_path.unlink()

    return {
        "kept": keep_rel,
        "removed": dup_rel,
        "aliases": aliases,
        "rewritten_notes": rewritten,
    }
