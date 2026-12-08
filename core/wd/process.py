"""`wd process <vault> <source>`: turn a marked source into objects, links and history lines.

Architecture (build spec, S2.4):
1. Read the marked source (`sources/recordings/*.md`). Parse every passage
   (`^p0001`, `^p0002`, ...) from its body. Never edit the source body.
2. Obtain structured extraction JSON: either from `--extraction <file>`
   (deterministic / pre-extracted) or from an isolated model step (passages
   in, JSON out, zero tools, zero vault access).
3. Validate every single item in code before writing anything:
   - Every cited passage ID MUST exist in the source.
   - Every quote MUST match its cited passage word-for-word.
   - People match on email first, then exact name/alias. No person is ever
     created from a single-word first name.
   - Companies match on web address (`url`) first, then exact name/alias.
   - Private sources (`private: true`) produce private meetings and never
     leak content into non-private summaries or history lines.
   - Operator corrections (`| correction |`) in `## History` are never
     overruled by later sources.
   - Superseded decisions are never deleted; they gain a link to the
     decision that replaced them.
4. Write all objects atomically, update `produced:` in the source's
   frontmatter, and run `wd link --apply`.
"""

import datetime
import json
import os
import re
import subprocess
from pathlib import Path

from wd import check, declarations, linker, notes, places, writer

PASSAGE_RE = re.compile(r"^(.*?)(?:^|[ \t])\^(p\d+)[ \t]*$", re.DOTALL)
EMAIL_IN_ATTENDEE = re.compile(r"^(.*?)\s*<([^>]+)>$")

USAGE = (
    "usage: wd process <vault> <source-path> [--extraction <json>] "
    "[--model-cmd <cmd>] (--dry-run | --apply)"
)


def parse_passages(body):
    """Return ordered list of `(pid, text)` and dict `{pid: text}` from marked body."""
    blocks = re.split(r"\n\s*\n", body.strip())
    ordered = []
    by_id = {}
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        match = PASSAGE_RE.match(block)
        if match:
            text = match.group(1).strip()
            pid = match.group(2)
            ordered.append((pid, text))
            by_id[pid] = text
    return ordered, by_id


def normalize_quote(text):
    """Collapse whitespace and punctuation variations for exact word-for-word check."""
    return " ".join(re.findall(r"[a-z0-9']+", (text or "").lower()))


def quote_matches_passage(quote_text, passage_text):
    """Return True iff `quote_text` appears word-for-word inside `passage_text`."""
    q = normalize_quote(quote_text)
    p = normalize_quote(passage_text)
    return bool(q) and q in p


def is_empty_recording(passages):
    """True when the recording has no meaningful spoken content (case 03)."""
    if not passages:
        return True
    spoken = [re.sub(r"\[[^\]]*\]", "", text) for _, text in passages]
    total_words = sum(len(notes.words(text)) for text in spoken)
    return total_words < 5


def _index_people_and_companies(vault):
    """Build lookup tables by email, url/domain, and exact name/alias."""
    people_by_email = {}
    people_by_name = {}
    companies_by_url = {}
    companies_by_name = {}
    projects_by_name = {}
    decisions_by_name = {}

    for rel in vault.notes:
        text = vault.text(rel)
        keys, body = notes.front(text)
        name = (keys.get("name") or notes.first_heading(body) or "").strip()
        aliases = check.parse_list(keys.get("aliases", ""))

        if places.in_home(rel, places.home_of("person")):
            email = keys.get("email", "").strip().lower()
            if email:
                people_by_email[email] = (rel, name)
            for label in [name] + aliases:
                if label and len(notes.words(label)) >= 2:
                    people_by_name[label.lower()] = (rel, name)
        elif places.in_home(rel, places.home_of("company")):
            url = keys.get("url", "").strip().lower().rstrip("/")
            if url:
                companies_by_url[url] = (rel, name)
            for label in [name] + aliases:
                if label:
                    companies_by_name[label.lower()] = (rel, name)
        elif places.in_home(rel, places.home_of("project")):
            for label in [name] + aliases:
                if label:
                    projects_by_name[label.lower()] = (rel, name)
        elif places.in_home(rel, places.home_of("decision")):
            decisions_by_name[rel.lower()] = rel
            if name:
                decisions_by_name[name.lower()] = rel

    return {
        "people_by_email": people_by_email,
        "people_by_name": people_by_name,
        "companies_by_url": companies_by_url,
        "companies_by_name": companies_by_name,
        "projects_by_name": projects_by_name,
        "decisions_by_name": decisions_by_name,
    }


def _has_operator_correction(text, topic_hint=""):
    """True if the note's `## History` contains an operator correction matching `topic_hint`."""
    lines = text.split("\n")
    in_hist = False
    hint = (topic_hint or "").strip().lower()
    for line in lines:
        if line.strip() == "## History":
            in_hist = True
            continue
        if in_hist and line.startswith("## "):
            break
        if in_hist and "| correction |" in line:
            if not hint or hint in line.lower():
                return True
    return False


def _update_source_produced(source_text, produced_paths):
    """Update ONLY `produced:` in a source's frontmatter, keeping body byte-identical."""
    lines = source_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return source_text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return source_text
    links = ["[[%s]]" % (p[:-3] if p.endswith(".md") else p) for p in produced_paths]
    rendered = "produced: %s" % writer.yaml_list(links)
    for i in range(1, end):
        if lines[i].startswith("produced:"):
            lines[i] = rendered
            break
    else:
        lines.insert(end, rendered)
    return "\n".join(lines)


def _source_link(source_rel, pid=None):
    stem = source_rel[:-3] if source_rel.endswith(".md") else source_rel
    return "[[%s#^%s]]" % (stem, pid) if pid else "[[%s]]" % stem


def _validate_pid(pid, passage_map):
    if not pid:
        return None
    clean = str(pid).lstrip("^").strip()
    return clean if clean in passage_map else None


def build_extraction_prompt(source_rel, source_keys, passages, known_names):
    """Build a compact prompt for an isolated model step (passages in -> JSON out)."""
    passage_lines = ["[%s] %s" % (pid, text) for pid, text in passages]
    schema = {
        "title": "Meeting title",
        "summary": "1-3 short sentences, <= 55 words, strictly grounded in passages",
        "attendees": [{"name": "Full Name", "email": ""}],
        "people": [{"name": "Full Name", "email": "", "summary": "<= 30 words", "passage": "p0001"}],
        "companies": [{"name": "Company Name", "url": "", "summary": "<= 30 words", "passage": "p0001"}],
        "projects": [{"name": "Project Name", "summary": "<= 30 words", "passage": "p0001"}],
        "decisions": [
            {"title": "Short decision title", "summary": "<= 45 words", "passage": "p0001", "replaces": ""}
        ],
        "promises": [{"text": "Who promised what", "passage": "p0001"}],
        "quotes": [{"by": "Full Name", "title": "Short quote title", "text": "exact verbatim quote", "passage": "p0001"}],
        "facts": [
            {
                "object_type": "person|company|project",
                "object_name": "Full Name or Exact Name",
                "fact": "Short dated fact with no pipe character",
                "basis": "stated|reported|inferred",
                "passage": "p0001",
                "current": True,
                "supersedes": ""
            }
        ],
        "detail": ["Bullet grounded in passages with passage id"],
        "notes_for_operator": []
    }
    return (
        "Extract structured meeting data strictly from the marked passages below.\n"
        "Rules:\n"
        "- Return ONLY valid JSON matching the schema. No markdown fences or commentary.\n"
        "- Every item MUST cite an exact passage id (e.g. p0001) from the input.\n"
        "- Never invent names, roles, or facts. Never create a person from a first name alone.\n"
        "- Only include attendees who actually spoke or attended (not absent invitees).\n"
        "- Tentative or floated numbers/ideas are NOT decisions and NOT stated facts.\n"
        "- If speaker labels are swapped or contradictory, record nothing under the contradicted label.\n"
        "- Quotes MUST be exact word-for-word substrings of the cited passage.\n"
        "- Use exact existing names when they match: %s\n"
        "- Source metadata: title=%s, date=%s, attendees=%s\n\n"
        "Schema:\n%s\n\nPassages:\n%s\n"
        % (
            ", ".join(sorted(known_names)[:80]),
            source_keys.get("title", ""),
            source_keys.get("date", ""),
            source_keys.get("attendees", ""),
            json.dumps(schema, indent=2),
            "\n".join(passage_lines),
        )
    )


def run_model_step(prompt, model_cmd):
    """Run an external model CLI with stdin=prompt and parse JSON from stdout."""
    proc = subprocess.run(
        model_cmd,
        input=prompt,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        shell=isinstance(model_cmd, str),
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError("Model step failed (exit %d): %s" % (proc.returncode, proc.stderr.strip()))
    raw = proc.stdout.strip()
    # Strip optional code fences if the model wrapped its JSON.
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n", "", raw)
        raw = re.sub(r"\n```$", "", raw).strip()
    return json.loads(raw)


def process_meeting(root, source_rel, extraction=None, model_cmd=None, apply=False, run_id=None):
    """Process one marked meeting recording into objects, links and history lines.

    Returns a summary dict with `created`, `updated`, `skipped`, `warnings`, `produced`.
    """
    root = Path(root).resolve()
    source_path = root / source_rel
    if not source_path.is_file():
        raise ValueError("Source does not exist: %s" % source_rel)

    source_text = source_path.read_text(encoding="utf-8", errors="replace")
    source_keys, source_body = notes.front(source_text)
    if source_keys.get("kind") not in ("meeting-recording", None, ""):
        raise ValueError("wd process currently processes meeting-recording sources (got %s)." % source_keys.get("kind"))

    passages, passage_map = parse_passages(source_body)
    if is_empty_recording(passages):
        return {
            "source": source_rel,
            "empty": True,
            "created": [],
            "updated": [],
            "produced": [],
            "warnings": ["Recording has no spoken content; nothing created."],
        }

    vault = notes.Vault(root, leave_out=(places.WRITING,))
    index = _index_people_and_companies(vault)
    known_map, _, _ = linker.build_index(vault)

    if extraction is None:
        if not model_cmd:
            raise ValueError("Provide --extraction <json> or --model-cmd <command>.")
        prompt = build_extraction_prompt(source_rel, source_keys, passages, known_map.keys())
        extraction = run_model_step(prompt, model_cmd)

    is_private = str(source_keys.get("private", "")).strip().lower() == "true"
    meeting_date = (source_keys.get("date") or datetime.date.today().isoformat()).strip()[:10]
    meeting_title = (extraction.get("title") or source_keys.get("title") or Path(source_rel).stem).strip()
    run_id = run_id or writer.run_stamp()

    created = []
    updated = []
    warnings = []
    planned_writes = {}  # rel -> (new_text, before_bytes_or_None)

    def current_text(rel):
        if rel in planned_writes:
            return planned_writes[rel][0]
        path = root / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
        return None

    def stage_write(rel, new_text):
        path = root / rel
        if rel in planned_writes:
            before = planned_writes[rel][1]
        else:
            before = path.read_bytes() if path.is_file() else None
        planned_writes[rel] = (new_text, before)

    # 1. Resolve or create people (full names only; match on email first)
    def ensure_person(name, email="", summary="", pid=None):
        clean_name = (name or "").strip()
        clean_email = (email or "").strip().lower()
        if clean_email and clean_email in index["people_by_email"]:
            return index["people_by_email"][clean_email]
        if clean_name.lower() in index["people_by_name"]:
            return index["people_by_name"][clean_name.lower()]
        if len(notes.words(clean_name)) < 2:
            warnings.append("First-name-only person skipped: %s" % clean_name)
            return None, clean_name
        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("person"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["people_by_name"][clean_name.lower()] = (rel, clean_name)
            return rel, clean_name
        fm_data = {
            "type": "person",
            "name": clean_name,
            "aliases": [],
            "private": is_private,
        }
        if clean_email:
            fm_data["email"] = clean_email
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("person"))
        sum_text = writer.trim_summary(
            summary or ("Met in %s." % meeting_title), max_words=60
        ) if not is_private else "Marked private."
        body_text = "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text)
        stage_write(rel, body_text)
        created.append(rel)
        index["people_by_name"][clean_name.lower()] = (rel, clean_name)
        if clean_email:
            index["people_by_email"][clean_email] = (rel, clean_name)
        return rel, clean_name

    # Resolve attendees
    attendee_entries = []
    seen_attendees = set()
    for att in extraction.get("attendees") or []:
        if isinstance(att, dict):
            aname = (att.get("name") or "").strip()
            aemail = (att.get("email") or "").strip()
        else:
            raw = str(att).strip()
            m = EMAIL_IN_ATTENDEE.match(raw)
            aname, aemail = (m.group(1).strip(), m.group(2).strip()) if m else (raw, "")
        if not aname:
            continue
        rel, canonical = ensure_person(aname, email=aemail)
        if rel:
            stem = rel[:-3] if rel.endswith(".md") else rel
            entry = "[[%s|%s]]" % (stem, canonical)
        else:
            entry = aname
        if entry not in seen_attendees:
            seen_attendees.add(entry)
            attendee_entries.append(entry)

    # Additional explicitly extracted people
    for p in extraction.get("people") or []:
        if not isinstance(p, dict):
            continue
        pid = _validate_pid(p.get("passage"), passage_map)
        if p.get("passage") and not pid:
            warnings.append("Dropped person %s: invalid passage %s" % (p.get("name"), p.get("passage")))
            continue
        ensure_person(p.get("name"), email=p.get("email", ""), summary=p.get("summary", ""), pid=pid)

    # 2. Resolve or create companies (match on url first)
    def ensure_company(name, url="", summary="", pid=None):
        clean_name = (name or "").strip()
        clean_url = (url or "").strip().lower().rstrip("/")
        if clean_url and clean_url in index["companies_by_url"]:
            return index["companies_by_url"][clean_url]
        if clean_name.lower() in index["companies_by_name"]:
            return index["companies_by_name"][clean_name.lower()]
        if not clean_name:
            return None, ""
        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("company"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["companies_by_name"][clean_name.lower()] = (rel, clean_name)
            return rel, clean_name
        fm_data = {"type": "company", "name": clean_name, "aliases": [], "private": is_private}
        if clean_url:
            fm_data["url"] = clean_url
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("company"))
        sum_text = writer.trim_summary(summary or ("Discussed in %s." % meeting_title), max_words=60)
        stage_write(rel, "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text))
        created.append(rel)
        index["companies_by_name"][clean_name.lower()] = (rel, clean_name)
        if clean_url:
            index["companies_by_url"][clean_url] = (rel, clean_name)
        return rel, clean_name

    for c in extraction.get("companies") or []:
        if not isinstance(c, dict):
            continue
        pid = _validate_pid(c.get("passage"), passage_map)
        if c.get("passage") and not pid:
            warnings.append("Dropped company %s: invalid passage %s" % (c.get("name"), c.get("passage")))
            continue
        ensure_company(c.get("name"), url=c.get("url", ""), summary=c.get("summary", ""), pid=pid)

    # 3. Resolve or create projects
    def ensure_project(name, summary="", linear="", pid=None):
        clean_name = (name or "").strip()
        if not clean_name:
            return None, ""
        if clean_name.lower() in index["projects_by_name"]:
            return index["projects_by_name"][clean_name.lower()]
        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("project"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["projects_by_name"][clean_name.lower()] = (rel, clean_name)
            return rel, clean_name
        fm_data = {"type": "project", "name": clean_name, "aliases": [], "private": is_private}
        if linear:
            fm_data["linear"] = linear
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("project"))
        sum_text = writer.trim_summary(summary or ("Discussed in %s." % meeting_title), max_words=60)
        stage_write(rel, "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text))
        created.append(rel)
        index["projects_by_name"][clean_name.lower()] = (rel, clean_name)
        return rel, clean_name

    for pr in extraction.get("projects") or []:
        if not isinstance(pr, dict):
            continue
        pid = _validate_pid(pr.get("passage"), passage_map)
        if pr.get("passage") and not pid:
            warnings.append("Dropped project %s: invalid passage %s" % (pr.get("name"), pr.get("passage")))
            continue
        ensure_project(pr.get("name"), summary=pr.get("summary", ""), linear=pr.get("linear", ""), pid=pid)

    # 4. Create decisions (and link superseded decisions without deleting)
    decision_links = []
    for dec in extraction.get("decisions") or []:
        if not isinstance(dec, dict):
            continue
        pid = _validate_pid(dec.get("passage"), passage_map)
        if not pid:
            warnings.append("Dropped decision %s: missing or invalid passage." % dec.get("title"))
            continue
        dtitle = (dec.get("title") or "").strip()
        dsummary = writer.trim_summary(dec.get("summary") or "", max_words=60)
        if not dtitle or not dsummary:
            continue
        dslug = writer.slugify(dtitle)
        drel = "%s/%s-%s.md" % (places.home_of("decision"), meeting_date, dslug)
        fm_data = {
            "type": "decision",
            "date": meeting_date,
            "source": _source_link(source_rel, pid),
            "private": is_private,
        }
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("decision"))
        dtext = "%s\n# %s\n\n%s\n" % (fm, dtitle, dsummary)
        stage_write(drel, dtext)
        if not (root / drel).is_file():
            created.append(drel)
        else:
            updated.append(drel)
        dstem = drel[:-3]
        decision_links.append("- [[%s|%s]] (%s)" % (dstem, dtitle, _source_link(source_rel, pid)))

        replaces = (dec.get("replaces") or "").strip()
        if replaces:
            old_rel = index["decisions_by_name"].get(replaces.lower())
            if not old_rel and (root / replaces).is_file():
                old_rel = replaces
            if old_rel:
                old_text = current_text(old_rel)
                if old_text is not None:
                    pointer = "\nReplaced by [[%s|%s]].\n" % (dstem, dtitle)
                    if dstem not in old_text:
                        old_text = old_text.rstrip("\n") + "\n" + pointer
                    hline = writer.format_history_line(
                        meeting_date, "Replaced by %s" % dtitle, "stated",
                        _source_link(source_rel, pid), run_id
                    )
                    old_text = writer.insert_history_line(old_text, hline)
                    stage_write(old_rel, old_text)
                    if old_rel not in updated:
                        updated.append(old_rel)

    # 5. Create verbatim quotes (word-for-word verified!)
    quote_links = []
    if not is_private:
        for q in extraction.get("quotes") or []:
            if not isinstance(q, dict):
                continue
            pid = _validate_pid(q.get("passage"), passage_map)
            if not pid:
                warnings.append("Dropped quote: missing or invalid passage.")
                continue
            qtext = (q.get("text") or "").strip()
            qby = (q.get("by") or "").strip()
            if not qtext or not qby:
                continue
            if not quote_matches_passage(qtext, passage_map[pid]):
                warnings.append("Dropped quote by %s: did not match passage %s word for word." % (qby, pid))
                continue
            qtitle = (q.get("title") or ("%s on %s" % (qby, meeting_title))).strip()
            qrel = "%s/%s.md" % (places.home_of("quote"), writer.slugify(qtitle))
            fm_data = {
                "type": "quote",
                "by": qby,
                "source": _source_link(source_rel, pid),
                "private": False,
                "date": meeting_date,
            }
            fm = writer.format_frontmatter(fm_data, writer.object_key_order("quote"))
            qbody = "%s\n# %s\n\n> \"%s\"\n" % (fm, qtitle, qtext)
            stage_write(qrel, qbody)
            if not (root / qrel).is_file():
                created.append(qrel)
            quote_links.append("- [[%s|%s]]" % (qrel[:-3], qtitle))

    # 6. Apply facts -> atomic `## Currently` + `## History` lines on target objects
    if not is_private:
        for fact_item in extraction.get("facts") or []:
            if not isinstance(fact_item, dict):
                continue
            pid = _validate_pid(fact_item.get("passage"), passage_map)
            if not pid:
                warnings.append("Dropped fact %s: invalid passage." % fact_item.get("fact"))
                continue
            otype = (fact_item.get("object_type") or "").strip().lower()
            oname = (fact_item.get("object_name") or "").strip()
            ftext = (fact_item.get("fact") or "").strip()
            basis = (fact_item.get("basis") or "stated").strip().lower()
            if basis not in ("stated", "reported", "inferred"):
                basis = "stated"
            if not oname or not ftext:
                continue
            if otype == "person":
                rel, _ = ensure_person(oname, pid=pid)
            elif otype == "company":
                rel, _ = ensure_company(oname, pid=pid)
            elif otype == "project":
                rel, _ = ensure_project(oname, pid=pid)
            else:
                continue
            if not rel:
                continue
            obj_text = current_text(rel)
            if obj_text is None:
                continue
            sref = _source_link(source_rel, pid)
            if fact_item.get("current") and basis == "stated":
                if not _has_operator_correction(obj_text, fact_item.get("supersedes") or ""):
                    obj_text = writer.update_currently(
                        obj_text, ftext, meeting_date, sref,
                        supersedes=fact_item.get("supersedes") or None,
                    )
            hline = writer.format_history_line(meeting_date, ftext, basis, sref, run_id)
            obj_text = writer.insert_history_line(obj_text, hline)
            stage_write(rel, obj_text)
            if rel not in created and rel not in updated:
                updated.append(rel)

    # 7. Write the meeting object
    mslug = writer.slugify(meeting_title)
    mname = "%s-%s.md" % (meeting_date, mslug) if not mslug.startswith(meeting_date) else "%s.md" % mslug
    mrel = "%s/%s" % (places.home_of("meeting"), mname)
    mfm = writer.format_frontmatter(
        {
            "type": "meeting",
            "date": meeting_date,
            "attendees": attendee_entries,
            "source": _source_link(source_rel),
            "private": is_private,
        },
        writer.object_key_order("meeting"),
    )
    msummary = writer.trim_summary(
        extraction.get("summary") or ("Meeting recorded on %s." % meeting_date), max_words=60
    )
    promise_lines = []
    for prm in extraction.get("promises") or []:
        if isinstance(prm, dict):
            pid = _validate_pid(prm.get("passage"), passage_map)
            ptext = (prm.get("text") or "").strip()
            if ptext and pid:
                promise_lines.append("- %s (%s)" % (ptext, _source_link(source_rel, pid)))
        elif isinstance(prm, str) and prm.strip():
            promise_lines.append("- %s" % prm.strip())

    detail_lines = []
    for dline in extraction.get("detail") or []:
        if isinstance(dline, str) and dline.strip():
            detail_lines.append("- %s" % dline.strip() if not dline.strip().startswith("- ") else dline.strip())
    if quote_links:
        detail_lines += quote_links

    meeting_sections = [
        mfm,
        "# %s" % meeting_title,
        "",
        msummary,
        "",
        "## Decisions",
        "",
        "\n".join(decision_links) if decision_links else "None.",
        "",
        "## Promises",
        "",
        "\n".join(promise_lines) if promise_lines else "None.",
        "",
        "## Detail",
        "",
        "\n".join(detail_lines) if detail_lines else "No additional detail recorded.",
        "",
    ]
    stage_write(mrel, "\n".join(meeting_sections))
    if not (root / mrel).is_file():
        created.append(mrel)
    else:
        updated.append(mrel)

    produced = [mrel] + [p for p in created if p != mrel]
    new_source_text = _update_source_produced(source_text, produced)

    if apply:
        for rel, (content, before) in planned_writes.items():
            writer.write_atomic(root, root / rel, content, before=before)
        if new_source_text != source_text:
            writer.write_atomic(root, source_path, new_source_text, before=source_text.encode("utf-8"))
        linker.link_vault(root, apply=True)

    return {
        "source": source_rel,
        "empty": False,
        "meeting": mrel,
        "created": sorted(set(created)),
        "updated": sorted(set(updated)),
        "produced": produced,
        "warnings": warnings,
    }


def run(arguments, out, err):
    """`wd process <vault> <source> [--extraction <json>] [--model-cmd <cmd>] (--dry-run | --apply)`."""
    apply = False
    dry_run = False
    extraction_path = None
    model_cmd = None
    positional = []

    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg in ("--extraction", "--model-cmd"):
            if i + 1 >= len(arguments):
                print(USAGE, file=err)
                return 2
            val = arguments[i + 1]
            i += 1
            if arg == "--extraction":
                extraction_path = val
            elif arg == "--model-cmd":
                model_cmd = val
        elif arg.startswith("-"):
            print(USAGE, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1

    if len(positional) != 2 or (apply == dry_run):
        print(USAGE, file=err)
        return 2

    root = Path(positional[0]).expanduser().resolve()
    if not root.is_dir():
        print("wd process: there is no vault at %s." % root, file=err)
        return 1

    source_arg = Path(positional[1])
    if source_arg.is_absolute():
        try:
            source_rel = source_arg.resolve().relative_to(root).as_posix()
        except ValueError:
            print("wd process: source must be inside the vault.", file=err)
            return 1
    else:
        source_rel = source_arg.as_posix()

    extraction = None
    if extraction_path:
        try:
            extraction = json.loads(Path(extraction_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as problem:
            print("wd process: could not read extraction JSON: %s" % problem, file=err)
            return 1

    try:
        res = process_meeting(root, source_rel, extraction=extraction, model_cmd=model_cmd, apply=apply)
    except (ValueError, RuntimeError, OSError, writer.WriteError) as problem:
        print("wd process: %s" % problem, file=err)
        return 1

    if res["empty"]:
        print("Empty recording (%s): nothing created." % res["source"], file=out)
        return 0
    verb = "Processed" if apply else "Would process"
    print("%s %s -> %s (created %d, updated %d)" % (
        verb, res["source"], res["meeting"], len(res["created"]), len(res["updated"])
    ), file=out)
    for w in res["warnings"]:
        print("  Warning: %s" % w, file=out)
    return 0
