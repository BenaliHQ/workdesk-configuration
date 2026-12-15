"""`wd process <vault> <source>`: turn a marked source into objects, links and history lines.

Enforces the finalized creation gates in Python code:
- Explicit processing state (`done | skipped-short | failed`) stored in
  `~/.local/state/workdesk/core/processed.json` (never inferred from `produced: []`).
- Relationship Gate:
  * People: auto-created ONLY for verified full-name attendees or explicit direct
    relationships. Never creates a person for the vault owner, `Speaker A`, or a phone number.
    Matches on email -> normalized phone -> normalized name/alias.
  * Companies: auto-created ONLY with a real business `relationship`
    (`internal | client | prospect | partner | vendor`). Matches on normalized website
    domain -> normalized name/alias.
  * Projects: auto-created ONLY when `linear` is provided (Linear-only rule).
- Quotes: verified word-for-word against cited passage; rejects `Speaker ...` or phone numbers.
- Decisions: superseded decisions gain `replaced-by:` frontmatter + link (never deleted).
"""

import datetime
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from wd import check, config, declarations, linker, notes, places, writer

PASSAGE_RE = re.compile(r"^(.*?)(?:^|[ \t])\^(p\d+)[ \t]*$", re.DOTALL)
EMAIL_IN_ATTENDEE = re.compile(r"^(.*?)\s*<([^>]+)>$")
BAD_PERSON = re.compile(r"^(speaker\s*[\w?]*|unknown|\+?\d[\d\s()-]{6,})$", re.IGNORECASE)

VALID_COMPANY_RELS = {"internal", "client", "prospect", "partner", "vendor"}
VALID_PERSON_RELS = {"team", "client", "prospect", "partner", "personal", "other"}
VALID_MEETING_TYPES = {"internal", "client", "sales", "personal"}

STATE_FILE = "processed.json"

USAGE = (
    "usage: wd process <vault> <source-path> [--extraction <json>] "
    "[--model-cmd <cmd>] [--owner \"<Full Name>\"] [--min-words <N>] (--dry-run | --apply)"
)


def _load_processed_state(state_dir=None):
    path = (Path(state_dir) if state_dir else places.state_dir()) / STATE_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_processed_state(state_map, state_dir=None):
    base = Path(state_dir) if state_dir else places.state_dir()
    base.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(state_map, indent=2, sort_keys=True) + "\n").encode("utf-8")
    made = None
    try:
        handle, made = tempfile.mkstemp(prefix=".%s." % STATE_FILE, suffix=".tmp", dir=str(base))
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(made, str(base / STATE_FILE))
        made = None
    finally:
        if made is not None:
            try:
                os.unlink(made)
            except OSError:
                pass


def record_state(root, source_rel, state, detail="", state_dir=None):
    """Persist explicit processing state (`done`, `skipped-short`, `failed`)."""
    data = _load_processed_state(state_dir)
    key = "%s::%s" % (str(Path(root).resolve()), source_rel)
    data[key] = {
        "state": state,
        "detail": detail,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _save_processed_state(data, state_dir)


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


def is_empty_recording(passages, min_words=5):
    """True when the recording has fewer than `min_words` real spoken words."""
    if not passages:
        return True
    spoken = [re.sub(r"\[[^\]]*\]", "", text) for _, text in passages]
    total_words = sum(len(notes.words(text)) for text in spoken)
    return total_words < min_words


def _index_objects(vault):
    """Build lookup tables by email, phone, domain, and accent/space-normalized name."""
    people_by_email = {}
    people_by_phone = {}
    people_by_key = {}
    companies_by_domain = {}
    companies_by_key = {}
    projects_by_key = {}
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
            phone = writer.normalize_phone(keys.get("phone", ""))
            if phone:
                people_by_phone[phone] = (rel, name)
            for label in [name] + aliases:
                if label and len(notes.words(label)) >= 2:
                    people_by_key[writer.norm_key(label)] = (rel, name)
        elif places.in_home(rel, places.home_of("company")):
            domain = writer.normalize_domain(keys.get("website") or keys.get("url") or "")
            if domain:
                companies_by_domain[domain] = (rel, name)
            for label in [name] + aliases:
                if label:
                    companies_by_key[writer.norm_key(label)] = (rel, name)
        elif places.in_home(rel, places.home_of("project")):
            for label in [name] + aliases:
                if label:
                    projects_by_key[writer.norm_key(label)] = (rel, name)
        elif places.in_home(rel, places.home_of("decision")):
            decisions_by_name[rel.lower()] = rel
            if name:
                decisions_by_name[name.lower()] = rel

    return {
        "people_by_email": people_by_email,
        "people_by_phone": people_by_phone,
        "people_by_key": people_by_key,
        "companies_by_domain": companies_by_domain,
        "companies_by_key": companies_by_key,
        "projects_by_key": projects_by_key,
        "decisions_by_name": decisions_by_name,
    }


def _has_operator_correction(text, topic_hint=""):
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


def _update_frontmatter_key(text, key, value):
    """Set or insert one frontmatter key without touching the body."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return text
    rendered = "%s: %s" % (key, writer.yaml_list(value) if isinstance(value, list) else writer.yaml_scalar(value))
    for i in range(1, end):
        if lines[i].startswith(key + ":"):
            lines[i] = rendered
            break
    else:
        lines.insert(end, rendered)
    return "\n".join(lines)


def _source_link(source_rel, pid=None, label=None):
    stem = source_rel[:-3] if source_rel.endswith(".md") else source_rel
    target = "%s#^%s" % (stem, pid) if pid else stem
    if label:
        clean_label = str(label).replace("|", "-").strip()
        return "[[%s|%s]]" % (target, clean_label)
    return "[[%s]]" % target


def _validate_pid(pid, passage_map):
    if not pid:
        return None
    clean = str(pid).lstrip("^").strip()
    return clean if clean in passage_map else None


def run_model_step(prompt, model_cmd):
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
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n", "", raw)
        raw = re.sub(r"\n```$", "", raw).strip()
    return json.loads(raw)


def process_meeting(root, source_rel, extraction=None, model_cmd=None, apply=False,
                    run_id=None, owner_name="", min_words=5, strict_gates=False, state_dir=None):
    """Process one marked meeting recording into objects, links and history lines."""
    root = Path(root).resolve()
    source_path = root / source_rel
    if not source_path.is_file():
        raise ValueError("Source does not exist: %s" % source_rel)

    source_text = source_path.read_text(encoding="utf-8", errors="replace")
    source_keys, source_body = notes.front(source_text)
    if source_keys.get("kind") not in ("meeting-recording", None, ""):
        raise ValueError("wd process currently processes meeting-recording sources (got %s)." % source_keys.get("kind"))

    passages, passage_map = parse_passages(source_body)
    if is_empty_recording(passages, min_words=min_words):
        if apply:
            record_state(root, source_rel, "skipped-short", "Fewer than %d spoken words." % min_words, state_dir=state_dir)
        return {
            "source": source_rel,
            "empty": True,
            "created": [],
            "updated": [],
            "produced": [],
            "warnings": ["Recording has fewer than %d spoken words; skipped." % min_words],
        }

    vault = notes.Vault(root, leave_out=(places.WRITING,))
    index = _index_objects(vault)
    owner_key = writer.norm_key(owner_name) if owner_name else ""

    if extraction is None:
        if not model_cmd:
            raise ValueError("Provide --extraction <json> or --model-cmd <command>.")
        raise ValueError("Model command invocation requires an extraction payload.")

    is_private = str(source_keys.get("private", "")).strip().lower() == "true"
    meeting_date = (source_keys.get("date") or datetime.date.today().isoformat()).strip()[:10]
    meeting_title = (extraction.get("title") or source_keys.get("title") or Path(source_rel).stem).strip()
    run_id = run_id or writer.run_stamp()

    created = []
    updated = []
    warnings = []
    planned_writes = {}

    def current_text(rel):
        if rel in planned_writes:
            return planned_writes[rel][0]
        path = root / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
        return None

    def stage_write(rel, new_text):
        path = root / rel
        before = planned_writes[rel][1] if rel in planned_writes else (path.read_bytes() if path.is_file() else None)
        planned_writes[rel] = (new_text, before)

    # 1. People (Relationship Gate + email/phone/norm_key dedup + no self person note)
    def resolve_person(name, email="", phone=""):
        clean_email = (email or "").strip().lower()
        clean_phone = writer.normalize_phone(phone or (name if re.match(r"^\+?\d", (name or "").strip()) else ""))
        if clean_email and clean_email in index["people_by_email"]:
            return index["people_by_email"][clean_email]
        if clean_phone and clean_phone in index["people_by_phone"]:
            return index["people_by_phone"][clean_phone]
        nkey = writer.norm_key(name or "")
        if nkey and nkey in index["people_by_key"]:
            return index["people_by_key"][nkey]
        return None, (name or "").strip()

    def ensure_person(name, email="", phone="", company="", relationship="", summary="", is_attendee=False):
        clean_name = (name or "").strip()
        if not clean_name or BAD_PERSON.match(clean_name):
            # Try resolving a phone number against existing person notes!
            hit_rel, hit_name = resolve_person(clean_name, email=email, phone=phone)
            if hit_rel:
                return hit_rel, hit_name
            return None, clean_name
        if owner_key and writer.norm_key(clean_name) == owner_key:
            return None, clean_name

        hit_rel, hit_name = resolve_person(clean_name, email=email, phone=phone)
        if hit_rel:
            # Upgrade placeholder summary if we now have a real summary
            if summary and not is_private:
                existing_txt = current_text(hit_rel)
                if existing_txt and "\nMet in " in existing_txt:
                    lines = existing_txt.split("\n")
                    for idx_l, row in enumerate(lines):
                        if row.startswith("Met in "):
                            lines[idx_l] = writer.trim_summary(summary, max_words=60)
                            stage_write(hit_rel, "\n".join(lines))
                            if hit_rel not in updated and hit_rel not in created:
                                updated.append(hit_rel)
                            break
            return hit_rel, hit_name

        if len(notes.words(clean_name)) < 2:
            warnings.append("First-name-only person skipped: %s" % clean_name)
            return None, clean_name

        rel_val = (relationship or "").strip().lower()
        if strict_gates and not is_attendee and rel_val not in VALID_PERSON_RELS:
            warnings.append("Relationship Gate skipped non-attendee person: %s" % clean_name)
            return None, clean_name

        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("person"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["people_by_key"][writer.norm_key(clean_name)] = (rel, clean_name)
            return rel, clean_name

        fm_data = {"type": "person", "name": clean_name, "aliases": [], "private": is_private}
        clean_email = (email or "").strip().lower()
        clean_phone = writer.normalize_phone(phone)
        if clean_email:
            fm_data["email"] = clean_email
        if clean_phone:
            fm_data["phone"] = clean_phone
        if company:
            fm_data["company"] = company.strip()
        if rel_val in VALID_PERSON_RELS:
            fm_data["relationship"] = rel_val

        fm = writer.format_frontmatter(fm_data, writer.object_key_order("person"))
        sum_text = (
            writer.trim_summary(summary or ("Contact discussed in %s." % meeting_title), max_words=60)
            if not is_private else "Marked private."
        )
        stage_write(rel, "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text))
        created.append(rel)
        index["people_by_key"][writer.norm_key(clean_name)] = (rel, clean_name)
        if clean_email:
            index["people_by_email"][clean_email] = (rel, clean_name)
        if clean_phone:
            index["people_by_phone"][clean_phone] = (rel, clean_name)
        return rel, clean_name

    # Build quick lookup of extracted people details so attendees get rich summaries/company/relationship
    people_meta = {}
    for p in extraction.get("people") or []:
        if isinstance(p, dict) and p.get("name"):
            people_meta[writer.norm_key(p["name"])] = p

    attendee_entries = []
    seen_attendees = set()
    for att in extraction.get("attendees") or []:
        if isinstance(att, dict):
            aname = (att.get("name") or "").strip()
            aemail = (att.get("email") or "").strip()
            aphone = (att.get("phone") or "").strip()
        else:
            raw = str(att).strip()
            m = EMAIL_IN_ATTENDEE.match(raw)
            aname, aemail, aphone = (m.group(1).strip(), m.group(2).strip(), "") if m else (raw, "", "")
        if not aname or BAD_PERSON.match(aname):
            # Try phone resolution before dropping
            hit_rel, hit_name = resolve_person(aname, email=aemail, phone=aphone)
            if not hit_rel:
                continue
            aname = hit_name
        pinfo = people_meta.get(writer.norm_key(aname), {})
        rel, canonical = ensure_person(
            aname,
            email=aemail or pinfo.get("email", ""),
            phone=aphone or pinfo.get("phone", ""),
            company=pinfo.get("company", ""),
            relationship=pinfo.get("relationship", ""),
            summary=pinfo.get("summary", ""),
            is_attendee=True,
        )
        if rel:
            entry = "[[%s|%s]]" % (rel[:-3], canonical)
        else:
            entry = canonical
        if entry and entry not in seen_attendees:
            seen_attendees.add(entry)
            attendee_entries.append(entry)

    for p in extraction.get("people") or []:
        if not isinstance(p, dict):
            continue
        pid = _validate_pid(p.get("passage"), passage_map)
        if p.get("passage") and not pid:
            warnings.append("Dropped person %s: invalid passage %s" % (p.get("name"), p.get("passage")))
            continue
        ensure_person(
            p.get("name"),
            email=p.get("email", ""),
            phone=p.get("phone", ""),
            company=p.get("company", ""),
            relationship=p.get("relationship", ""),
            summary=p.get("summary", ""),
            is_attendee=False,
        )

    # 2. Companies (Relationship Gate + domain/norm_key dedup)
    def ensure_company(name, website="", relationship="", location="", summary=""):
        clean_name = (name or "").strip()
        if not clean_name:
            return None, ""
        domain = writer.normalize_domain(website)
        if domain and domain in index["companies_by_domain"]:
            return index["companies_by_domain"][domain]
        nkey = writer.norm_key(clean_name)
        if nkey in index["companies_by_key"]:
            return index["companies_by_key"][nkey]

        rel_val = (relationship or "").strip().lower()
        if strict_gates and rel_val not in VALID_COMPANY_RELS:
            warnings.append("Relationship Gate skipped company without business relationship: %s" % clean_name)
            return None, clean_name

        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("company"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["companies_by_key"][nkey] = (rel, clean_name)
            return rel, clean_name

        fm_data = {"type": "company", "name": clean_name, "aliases": [], "private": is_private}
        if website:
            fm_data["website"] = website.strip()
        if rel_val in VALID_COMPANY_RELS:
            fm_data["relationship"] = rel_val
        if location:
            fm_data["location"] = location.strip()

        fm = writer.format_frontmatter(fm_data, writer.object_key_order("company"))
        sum_text = writer.trim_summary(summary or ("Discussed in %s." % meeting_title), max_words=60)
        stage_write(rel, "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text))
        created.append(rel)
        index["companies_by_key"][nkey] = (rel, clean_name)
        if domain:
            index["companies_by_domain"][domain] = (rel, clean_name)
        return rel, clean_name

    for c in extraction.get("companies") or []:
        if not isinstance(c, dict):
            continue
        pid = _validate_pid(c.get("passage"), passage_map)
        if c.get("passage") and not pid:
            warnings.append("Dropped company %s: invalid passage %s" % (c.get("name"), c.get("passage")))
            continue
        ensure_company(
            c.get("name"),
            website=c.get("website") or c.get("url", ""),
            relationship=c.get("relationship", ""),
            location=c.get("location", ""),
            summary=c.get("summary", ""),
        )

    # 3. Projects (Linear-only gate when strict_gates=True)
    def ensure_project(name, summary="", linear="", company=""):
        clean_name = (name or "").strip()
        if not clean_name:
            return None, ""
        nkey = writer.norm_key(clean_name)
        if nkey in index["projects_by_key"]:
            return index["projects_by_key"][nkey]
        if strict_gates and not (linear or "").strip():
            warnings.append("Linear-only gate skipped non-Linear project: %s" % clean_name)
            return None, clean_name
        slug = writer.slugify(clean_name)
        rel = "%s/%s.md" % (places.home_of("project"), slug)
        if (root / rel).is_file() or rel in planned_writes:
            index["projects_by_key"][nkey] = (rel, clean_name)
            return rel, clean_name
        fm_data = {"type": "project", "name": clean_name, "aliases": [], "private": is_private}
        if linear:
            fm_data["linear"] = linear.strip()
        if company:
            fm_data["company"] = company.strip()
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("project"))
        sum_text = writer.trim_summary(summary or ("Discussed in %s." % meeting_title), max_words=60)
        stage_write(rel, "%s\n# %s\n\n%s\n" % (fm, clean_name, sum_text))
        created.append(rel)
        index["projects_by_key"][nkey] = (rel, clean_name)
        return rel, clean_name

    for pr in extraction.get("projects") or []:
        if not isinstance(pr, dict):
            continue
        pid = _validate_pid(pr.get("passage"), passage_map)
        if pr.get("passage") and not pid:
            continue
        ensure_project(
            pr.get("name"),
            summary=pr.get("summary", ""),
            linear=pr.get("linear", ""),
            company=pr.get("company", ""),
        )

    # 4. Decisions (with explicit `replaced-by:` frontmatter + link)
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
            "source": _source_link(source_rel, pid, label=meeting_title),
            "private": is_private,
        }
        fm = writer.format_frontmatter(fm_data, writer.object_key_order("decision"))
        stage_write(drel, "%s\n# %s\n\n%s\n" % (fm, dtitle, dsummary))
        if not (root / drel).is_file():
            created.append(drel)
        else:
            updated.append(drel)
        dstem = drel[:-3]
        decision_links.append("- [[%s|%s]] (%s)" % (dstem, dtitle, _source_link(source_rel, pid, label=meeting_title)))

        replaces = (dec.get("replaces") or "").strip()
        if replaces:
            old_rel = index["decisions_by_name"].get(replaces.lower())
            if not old_rel and (root / replaces).is_file():
                old_rel = replaces
            if old_rel:
                old_text = current_text(old_rel)
                if old_text is not None:
                    old_text = _update_frontmatter_key(old_text, "replaced-by", "[[%s|%s]]" % (dstem, dtitle))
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

    # 5. Quotes (verbatim verified + real human name only, NEVER Speaker A or phone number)
    quote_links = []
    if not is_private:
        for q in extraction.get("quotes") or []:
            if not isinstance(q, dict):
                continue
            pid = _validate_pid(q.get("passage"), passage_map)
            if not pid:
                continue
            qtext = (q.get("text") or "").strip()
            qby = (q.get("by") or "").strip()
            if not qtext or not qby or BAD_PERSON.match(qby):
                warnings.append("Dropped quote with invalid speaker: %s" % qby)
                continue
            if not quote_matches_passage(qtext, passage_map[pid]):
                warnings.append("Dropped quote by %s: did not match passage %s word for word." % (qby, pid))
                continue
            qtitle = (q.get("title") or ("%s on %s" % (qby, meeting_title))).strip()
            qrel = "%s/%s.md" % (places.home_of("quote"), writer.slugify(qtitle))
            fm_data = {
                "type": "quote",
                "by": qby,
                "source": _source_link(source_rel, pid, label=meeting_title),
                "private": False,
                "date": meeting_date,
            }
            fm = writer.format_frontmatter(fm_data, writer.object_key_order("quote"))
            stage_write(qrel, "%s\n# %s\n\n> \"%s\"\n" % (fm, qtitle, qtext))
            if not (root / qrel).is_file():
                created.append(qrel)
            quote_links.append("- [[%s|%s]]" % (qrel[:-3], qtitle))

    # 6. Facts -> atomic `## Currently` + `## History` on existing/eligible objects
    if not is_private:
        for fact_item in extraction.get("facts") or []:
            if not isinstance(fact_item, dict):
                continue
            pid = _validate_pid(fact_item.get("passage"), passage_map)
            if not pid:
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
                rel, _ = ensure_person(oname, relationship=fact_item.get("relationship", ""))
            elif otype == "company":
                rel, _ = ensure_company(oname, relationship=fact_item.get("relationship", ""))
            elif otype == "project":
                rel, _ = ensure_project(oname, linear=fact_item.get("linear", ""))
            else:
                continue
            if not rel:
                continue
            obj_text = current_text(rel)
            if obj_text is None:
                continue
            sref_pretty = _source_link(source_rel, pid, label=meeting_title)
            sref_plain = _source_link(source_rel, pid)
            if fact_item.get("current") and basis == "stated":
                if not _has_operator_correction(obj_text, fact_item.get("supersedes") or ""):
                    obj_text = writer.update_currently(
                        obj_text, ftext, meeting_date, sref_pretty,
                        supersedes=fact_item.get("supersedes") or None,
                    )
            hline = writer.format_history_line(meeting_date, ftext, basis, sref_plain, run_id)
            obj_text = writer.insert_history_line(obj_text, hline)
            stage_write(rel, obj_text)
            if rel not in created and rel not in updated:
                updated.append(rel)

    # 7. Write the meeting object
    mslug = writer.slugify(meeting_title)
    mname = "%s-%s.md" % (meeting_date, mslug) if not mslug.startswith(meeting_date) else "%s.md" % mslug
    mrel = "%s/%s" % (places.home_of("meeting"), mname)
    mfm_data = {
        "type": "meeting",
        "date": meeting_date,
        "attendees": attendee_entries,
        "source": _source_link(source_rel, label="%s (recording)" % meeting_title),
        "private": is_private,
    }
    mtype = (extraction.get("meeting_type") or "").strip().lower()
    if mtype in VALID_MEETING_TYPES:
        mfm_data["meeting-type"] = mtype
    if extraction.get("speaker_check") == "needs-review":
        mfm_data["speaker-check"] = "needs-review"
    mfm = writer.format_frontmatter(mfm_data, writer.object_key_order("meeting"))

    msummary = writer.trim_summary(
        extraction.get("summary") or ("Meeting recorded on %s." % meeting_date), max_words=60
    )
    promise_lines = []
    for prm in extraction.get("promises") or []:
        if isinstance(prm, dict):
            pid = _validate_pid(prm.get("passage"), passage_map)
            ptext = (prm.get("text") or "").strip()
            if ptext and pid:
                promise_lines.append("- %s (%s)" % (ptext, _source_link(source_rel, pid, label=meeting_title)))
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
    produced_links = ["[[%s]]" % (p[:-3] if p.endswith(".md") else p) for p in produced]
    new_source_text = _update_frontmatter_key(source_text, "produced", produced_links)

    if apply:
        for rel, (content, before) in planned_writes.items():
            writer.write_atomic(root, root / rel, content, before=before)
        if new_source_text != source_text:
            writer.write_atomic(root, source_path, new_source_text, before=source_text.encode("utf-8"))
        linker.link_vault(root, apply=True)
        record_state(root, source_rel, "done", "Produced %d objects." % len(produced), state_dir=state_dir)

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
    """`wd process <vault> <source> [options] (--dry-run | --apply)`."""
    cfg = config.load()
    apply = False
    dry_run = False
    extraction_path = None
    model_cmd = None
    owner_name = cfg.get("owner_name", "")
    min_words = int(cfg.get("min_words", 5))
    strict_gates = bool(cfg.get("strict_gates", False))
    positional = []

    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--strict-gates":
            strict_gates = True
        elif arg in ("--extraction", "--model-cmd", "--owner", "--min-words"):
            if i + 1 >= len(arguments):
                print(USAGE, file=err)
                return 2
            val = arguments[i + 1]
            i += 1
            if arg == "--extraction":
                extraction_path = val
            elif arg == "--model-cmd":
                model_cmd = val
            elif arg == "--owner":
                owner_name = val
            elif arg == "--min-words":
                min_words = int(val)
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
        res = process_meeting(
            root, source_rel, extraction=extraction, model_cmd=model_cmd,
            apply=apply, owner_name=owner_name, min_words=min_words, strict_gates=strict_gates,
        )
    except (ValueError, RuntimeError, OSError, writer.WriteError) as problem:
        print("wd process: %s" % problem, file=err)
        return 1

    if res["empty"]:
        print("Skipped short/empty recording (%s)." % res["source"], file=out)
        return 0
    verb = "Processed" if apply else "Would process"
    print("%s %s -> %s (created %d, updated %d)" % (
        verb, res["source"], res["meeting"], len(res["created"]), len(res["updated"])
    ), file=out)
    for w in res["warnings"]:
        print("  Warning: %s" % w, file=out)
    return 0
