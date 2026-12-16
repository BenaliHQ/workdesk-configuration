"""Card producer for Context Validator.

Scans a Workdesk vault and builds rich, self-contained cards (no clicking out):
- duplicate: stacked side-by-side comparison of two likely-duplicate notes
- speaker: whole meeting in 1 card with verbatim quotes + best-guess speakers
- company: new company with missing-context prompts + full note + transcript snippet
- person: new speech-only person with missing-context prompts + full note + transcript snippet
- health: `wd check` problems or stale pipeline (reopens automatically if recurring)

Python 3.9+ stdlib only.
"""

import difflib
import hashlib
import re
import urllib.parse
from pathlib import Path

from wd import check, config, notes, places, watch

# Generic speaker labels from Granola (`[18:00:36] Speaker ?:`) / Google Meet transcripts
UNKNOWN_SPEAKER_RE = re.compile(
    r"^(?:\*\*)?(Speaker\s+(?:[A-Z0-9]+|\?)|Unknown(?:\s+Speaker)?|Them|\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4})(?:\*\*)?\s*[:\-]\s*(.+)$",
    re.IGNORECASE,
)
TIMESTAMP_SPEAKER_RE = re.compile(
    r"^\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s+(?:\*\*)?(Speaker\s+(?:[A-Z0-9]+|\?)|Unknown(?:\s+Speaker)?|Them|\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4})(?:\*\*)?\s*[:\-]\s*(.+)$",
    re.IGNORECASE,
)
PASSAGE_RE = re.compile(r"\s*\^p\d+\s*$")
FILLER_RE = re.compile(
    r"^(?:yeah|yep|yes|no|nah|okay|ok|uh|um|mm|hmm|thanks|thank you|hey|hi|hello|right|sure|cool|nice|sounds good|bye|alright)[\s.,!?]*$",
    re.IGNORECASE,
)


def sha256_file(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def clean_wikilinks(text):
    if not text:
        return ""
    text = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", text)
    text = re.sub(
        r"\[\[([^\]]+)\]\]",
        lambda m: Path(m.group(1).split("#")[0]).stem.replace("-", " ").title(),
        text,
    )
    return text


def obsidian_url(vault_name, rel):
    no_ext = rel[:-3] if rel.endswith(".md") else rel
    return "obsidian://open?vault=%s&file=%s" % (
        urllib.parse.quote(vault_name, safe=""),
        urllib.parse.quote(no_ext, safe="/"),
    )


def _norm(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _phonetic(name):
    """Lightweight consonant-skeleton helper to catch Bird/Byrd, Nika/Nikki, Christy/Kristy."""
    s = re.sub(r"[^a-z]+", "", (name or "").lower())
    s = s.replace("ph", "f").replace("ck", "k").replace("ch", "k").replace("c", "k").replace("y", "i")
    s = re.sub(r"(.)\1+", r"\1", s)
    return s


def _strip_h1(body):
    lines = (body or "").strip().splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    return clean_wikilinks("\n".join(lines).strip())


def _find_transcript_snippet(root, term, max_chars=260):
    """Find a 1-2 sentence verbatim snippet from sources/recordings/ mentioning `term`."""
    rec_dir = root / "sources" / "recordings"
    if not rec_dir.is_dir() or not term or len(term) < 3:
        return None
    pattern = re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)
    for rec in sorted(rec_dir.glob("*.md"), reverse=True):
        try:
            text = rec.read_text(encoding="utf-8")
        except OSError:
            continue
        keys, body = notes.front(text)
        m = pattern.search(body)
        if not m:
            continue
        # Extract the containing line/paragraph
        start = body.rfind("\n", 0, m.start())
        end = body.find("\n", m.end())
        line = body[start + 1 : end if end != -1 else len(body)].strip()
        line = PASSAGE_RE.sub("", line).strip()
        if len(line) > max_chars:
            offset = max(0, m.start() - (start + 1) - 80)
            line = ("..." if offset > 0 else "") + line[offset : offset + max_chars].strip() + "..."
        rec_title = (keys.get("title") or keys.get("name") or rec.stem).strip()
        rec_date = (keys.get("date") or "").strip()
        return {"source_title": rec_title, "date": rec_date, "quote": line}
    return None


def _extract_unknown_speakers(root, meeting_keys, meeting_body):
    """Pull substantive verbatim quotes per unknown speaker below `## Transcript` only."""
    src_raw = meeting_keys.get("source", "")
    m = re.search(r"\[\[([^\]#|]+)", src_raw)
    rec_path = None
    if m:
        candidate = m.group(1).strip()
        if not candidate.endswith(".md"):
            candidate += ".md"
        p = root / candidate
        if p.is_file():
            rec_path = p

    attendees_raw = clean_wikilinks(meeting_keys.get("attendees", ""))
    attendees = [a.strip(" -[]'\"") for a in re.split(r"[,;\n]+", attendees_raw) if a.strip(" -[]'\"")]

    # Parse ONLY below `## Transcript` so recording boilerplate is never shown as a quote
    turns = []  # list of (ts, speaker, text)
    if rec_path:
        _, rec_body = notes.front(rec_path.read_text(encoding="utf-8"))
        if "## Transcript" in rec_body:
            rec_body = rec_body.split("## Transcript", 1)[1]
        for raw_line in rec_body.splitlines():
            line = PASSAGE_RE.sub("", raw_line.strip()).strip()
            if not line or line.startswith("#"):
                continue
            ts, speaker, utterance = "", "", ""
            tm = TIMESTAMP_SPEAKER_RE.match(line)
            if tm:
                ts, speaker, utterance = tm.group(1), tm.group(2).strip(), tm.group(3).strip()
            else:
                sm = UNKNOWN_SPEAKER_RE.match(line)
                if sm:
                    speaker, utterance = sm.group(1).strip(), sm.group(2).strip()
            if not speaker or not utterance:
                continue
            # Merge consecutive short fragments from the same speaker label
            if turns and turns[-1][1] == speaker and len(turns[-1][2]) < 220:
                turns[-1] = (turns[-1][0] or ts, speaker, turns[-1][2] + " " + utterance)
            else:
                turns.append((ts, speaker, utterance))

    # Group substantive quotes per unknown speaker (skip pure filler greetings)
    quotes_by_speaker = {}
    for ts, speaker, utterance in turns:
        if FILLER_RE.match(utterance) or len(utterance) < 42:
            continue
        quotes_by_speaker.setdefault(speaker, []).append((ts, utterance))

    speakers_out = []
    used_guesses = set()
    for label, entries in quotes_by_speaker.items():
        # Pick up to 3 most substantive turns (prefer mid-length informative statements)
        ranked = sorted(entries, key=lambda x: min(len(x[1]), 220), reverse=True)[:3]
        quotes = []
        for ts, utt in ranked:
            prefix = "%s — " % ts if ts else ""
            snippet = utt[:220] + ("..." if len(utt) > 220 else "")
            quotes.append(prefix + snippet)

        guess = ""
        reason = ""
        confidence = 0.0
        combined = " ".join(quotes).lower()
        for att in attendees:
            if att.lower() in ("khalil", "khalil benali", "khalil benalioulhaj"):
                continue
            if att in used_guesses:
                continue
            first = att.split()[0].lower() if att.split() else ""
            if first and re.search(r"\b(hey|thanks|yeah),?\s+" + re.escape(first) + r"\b", combined):
                continue
            guess = att
            reason = "Listed attendee on this call"
            confidence = 0.74
            used_guesses.add(att)
            break
        speakers_out.append({
            "label": label,
            "quotes": quotes,
            "guess": guess,
            "guess_reason": reason,
            "confidence": confidence,
        })

    # Include a clean 12-turn excerpt for 'Read full transcript'
    excerpt = []
    for ts, sp, utt in turns[:14]:
        if len(utt) < 12:
            continue
        excerpt.append("%s%s: %s" % (("[%s] " % ts) if ts else "", sp, utt[:240]))
    return attendees, speakers_out, "\n".join(excerpt)


def find_duplicate_pairs(vault, home_kind):
    """Detect likely duplicate notes within companies or people."""
    items = []
    for rel in vault.notes:
        if not places.in_home(rel, places.home_of(home_kind)):
            continue
        text = vault.text(rel)
        keys, body = notes.front(text)
        title = (keys.get("name") or notes.first_heading(body) or Path(rel).stem).strip()
        items.append((rel, title, keys, body))

    pairs = []
    seen = set()
    for i in range(len(items)):
        rel_a, title_a, keys_a, body_a = items[i]
        na, pa = _norm(title_a), _phonetic(title_a)
        for j in range(i + 1, len(items)):
            rel_b, title_b, keys_b, body_b = items[j]
            nb, pb = _norm(title_b), _phonetic(title_b)
            if not na or not nb:
                continue
            # Check: (1) acronym in parens e.g. AAPL vs ... (AAPL), (2) high phonetic/sequence similarity, (3) shared last name + similar first
            is_dup = False
            reason = ""
            if "(" + title_a.lower() + ")" in title_b.lower() or "(" + title_b.lower() + ")" in title_a.lower():
                is_dup = True
                reason = "Acronym match"
            elif pa == pb and na != nb:
                is_dup = True
                reason = "Phonetic spelling match"
            elif difflib.SequenceMatcher(None, pa, pb).ratio() >= 0.84:
                is_dup = True
                reason = "Very similar spelling"
            else:
                wa = [w for w in re.findall(r"[a-z]+", title_a.lower()) if len(w) >= 3]
                wb = [w for w in re.findall(r"[a-z]+", title_b.lower()) if len(w) >= 3]
                if len(wa) >= 2 and len(wb) >= 2 and wa[-1] == wb[-1]:
                    if difflib.SequenceMatcher(None, _phonetic(wa[0]), _phonetic(wb[0])).ratio() >= 0.72:
                        is_dup = True
                        reason = "Same last name, similar first name"
                elif (len(wa) == 1 and len(wb) >= 2 and _phonetic(wa[0]) == _phonetic(wb[0])) or (
                    len(wb) == 1 and len(wa) >= 2 and _phonetic(wb[0]) == _phonetic(wa[0])
                ):
                    is_dup = True
                    reason = "Short name matches full name"

            if not is_dup:
                continue
            if rel_a in seen or rel_b in seen:
                continue
            # Pick richer/longer note as primary (keep), thinner as duplicate (merge into primary)
            score_a = len(body_a) + (200 if keys_a.get("email") else 0) + len(title_a) * 5
            score_b = len(body_b) + (200 if keys_b.get("email") else 0) + len(title_b) * 5
            if score_a >= score_b:
                primary, dup = items[i], items[j]
            else:
                primary, dup = items[j], items[i]
            pairs.append((home_kind, primary, dup, reason))
            seen.add(rel_a)
            seen.add(rel_b)
    return pairs


def _note_snapshot(vault_name, rel, title, keys, body):
    fields = {}
    for k in ("relationship", "company", "role", "email", "phone", "website", "aliases"):
        v = clean_wikilinks(keys.get(k, "")).strip()
        if v:
            fields[k] = v
    return {
        "path": rel,
        "title": title,
        "fields": fields,
        "body": _strip_h1(body),
        "obsidian_url": obsidian_url(vault_name, rel),
    }


def build_card_for_note(root, rel, kind, extra_hint=None):
    """Build a single card dict (ready for db.upsert_card) from a vault note."""
    root = Path(root).resolve()
    vault_name = root.name
    path = root / rel
    text = path.read_text(encoding="utf-8")
    keys, body = notes.front(text)
    title = (keys.get("name") or notes.first_heading(body) or Path(rel).stem).strip()
    body_clean = _strip_h1(body)
    sha = sha256_file(path)

    if kind == "company":
        missing = []
        if not keys.get("relationship", "").strip():
            missing.append("Relationship (client / prospect / partner / vendor)")
        if not keys.get("website", "").strip():
            missing.append("Website")
        if len(body_clean) < 120:
            missing.append("What they do & how you work together")
        if not missing:
            missing.append("Any extra background or spelling tweaks")
        snippet = _find_transcript_snippet(root, title)
        payload = {
            "kind_label": "Company",
            "hint": extra_hint or "",
            "missing_prompts": missing,
            "note": _note_snapshot(vault_name, rel, title, keys, body),
            "snippet": snippet,
            "swipe_right": {"action": "approve", "label": "Keep as-is", "color": "green"},
            "swipe_left": {"action": "delete", "label": "Delete", "color": "red"},
        }
        return {
            "dedupe_key": "company:%s" % rel,
            "kind": "company",
            "priority": 30,
            "title": title,
            "ask": "Keep %s — right spelling, relationship, and context?" % title,
            "source_path": rel,
            "source_sha256": sha,
            "payload": payload,
        }

    if kind == "person":
        missing = []
        if not keys.get("company", "").strip():
            missing.append("Company / Organization")
        if not keys.get("role", "").strip():
            missing.append("Role / Title")
        if not keys.get("email", "").strip() and not keys.get("phone", "").strip():
            missing.append("Email or Phone")
        if len(body_clean) < 120:
            missing.append("Quick background / how you know them")
        snippet = _find_transcript_snippet(root, title)
        payload = {
            "kind_label": "Person",
            "hint": extra_hint or "Heard in speech only (no email on file yet).",
            "missing_prompts": missing,
            "note": _note_snapshot(vault_name, rel, title, keys, body),
            "snippet": snippet,
            "swipe_right": {"action": "approve", "label": "Keep as-is", "color": "green"},
            "swipe_left": {"action": "delete", "label": "Delete", "color": "red"},
        }
        return {
            "dedupe_key": "person:%s" % rel,
            "kind": "person",
            "priority": 40,
            "title": title,
            "ask": "Keep %s — and fill what's missing?" % title,
            "source_path": rel,
            "source_sha256": sha,
            "payload": payload,
        }

    if kind == "speaker":
        attendees, speakers, excerpt = _extract_unknown_speakers(root, keys, body)
        dt = (keys.get("date") or "").strip()
        summary_lines = [ln for ln in body_clean.splitlines() if ln.strip()][:8]
        has_guesses = any(s.get("guess") for s in speakers)
        payload = {
            "kind_label": "Speaker Check",
            "date": dt,
            "confidence": 0.74 if has_guesses else 0.45,
            "attendees": attendees,
            "meeting_summary": "\n".join(summary_lines),
            "transcript_excerpt": excerpt,
            "unknown_speakers": speakers,
            "obsidian_url": obsidian_url(vault_name, rel),
            "missing_prompts": ["Confirm who each speaker is (or dictate: 'Speaker ? is ...')"],
            "swipe_right": {
                "action": "accept_guesses" if has_guesses else "approve",
                "label": "Accept Guesses" if has_guesses else "Mark Verified",
                "color": "green",
            },
            "swipe_left": {"action": "skip", "label": "Skip for Now", "color": "amber"},
        }
        ask_date = " (%s)" % dt if dt else ""
        return {
            "dedupe_key": "speaker:%s" % rel,
            "kind": "speaker",
            "priority": 20,
            "title": title,
            "ask": "Who spoke in %s%s?" % (title, ask_date),
            "source_path": rel,
            "source_sha256": sha,
            "payload": payload,
        }

    raise ValueError("Unsupported card kind: %s" % kind)


def build_duplicate_card(root, entity_kind, primary, dup, reason):
    root = Path(root).resolve()
    vault_name = root.name
    rel_p, title_p, keys_p, body_p = primary
    rel_d, title_d, keys_d, body_d = dup
    payload = {
        "kind_label": "Duplicate %s" % entity_kind.title(),
        "reason": reason,
        "missing_prompts": ["Any extra details to add when merging?"],
        "primary_note": _note_snapshot(vault_name, rel_p, title_p, keys_p, body_p),
        "duplicate_note": _note_snapshot(vault_name, rel_d, title_d, keys_d, body_d),
        "swipe_right": {
            "action": "merge",
            "label": "Merge into %s" % title_p,
            "color": "green",
        },
        "swipe_left": {
            "action": "keep_both",
            "label": "Keep Both",
            "color": "amber",
        },
    }
    return {
        "dedupe_key": "dup:%s:%s" % (rel_p, rel_d),
        "kind": "duplicate",
        "priority": 15,
        "title": "%s → %s" % (title_d, title_p),
        "ask": "Merge %s into %s?" % (title_d, title_p),
        "source_path": rel_d,
        "source_sha256": sha256_file(root / rel_d),
        "payload": payload,
    }


def scan_vault_to_db(root, db, state_dir=None, limit_sample=None):
    """Scan vault, upsert cards into SQLite, and reconcile obsolete pending cards.

    If `limit_sample` is set (e.g., 10 for the initial dry-run test), loads a balanced
    mix of duplicates, speaker checks, companies, and people.
    """
    root = Path(root).resolve()
    cfg = config.load()
    report = watch.inspect_vault(root, state_dir=state_dir, cfg=cfg)
    vault = notes.Vault(root, leave_out=(places.WRITING,))

    candidates = []

    # 1. Health alerts (priority 5, reopen if recurring)
    if report["check_problems"]:
        chk = check.check(root)
        err_lines = [p.get("message", str(p)) if isinstance(p, dict) else str(p) for p in chk["problems"][:12]]
        candidates.append((
            {
                "dedupe_key": "health:wd-check",
                "kind": "health",
                "priority": 5,
                "title": "Vault Health (%d issues)" % report["check_problems"],
                "ask": "wd check found %d problem(s) — auto-fix?" % report["check_problems"],
                "source_path": None,
                "source_sha256": None,
                "payload": {
                    "kind_label": "Vault Health",
                    "errors": err_lines,
                    "missing_prompts": [],
                    "swipe_right": {"action": "auto_fix", "label": "Auto-Fix", "color": "green"},
                    "swipe_left": {"action": "skip", "label": "Snooze 24h", "color": "amber"},
                },
            },
            True,
        ))

    # 2. Duplicates (companies + people)
    dup_paths = set()
    dup_cards = []
    for entity_kind in ("company", "person"):
        for ek, primary, dup, reason in find_duplicate_pairs(vault, entity_kind):
            dup_paths.add(dup[0])
            dup_cards.append((build_duplicate_card(root, ek, primary, dup, reason), False))

    # 3. Speaker verification meetings (only when transcript actually has unknown speakers!)
    speaker_cards = []
    for rel, _ in report["speaker_flags"]:
        card = build_card_for_note(root, rel, "speaker")
        if card["payload"].get("unknown_speakers"):
            speaker_cards.append((card, False))

    # 4. Companies (excluding notes already surfaced as duplicate candidates)
    company_cards = []
    for rel, _, _ in report["new_companies"]:
        if rel not in dup_paths:
            company_cards.append((build_card_for_note(root, rel, "company"), False))

    # 5. Speech-only people (excluding notes already surfaced as duplicate candidates)
    person_cards = []
    for rel, _, _ in report["new_speech_people"]:
        if rel not in dup_paths:
            person_cards.append((build_card_for_note(root, rel, "person"), False))

    if limit_sample:
        # Balanced variety for testing: up to 4 duplicates, 2 speaker checks, 2 companies, 2 people
        picked = list(candidates)
        picked += dup_cards[:4]
        picked += speaker_cards[:2]
        picked += company_cards[:2]
        picked += person_cards[:2]
        # Top up if any category had fewer
        pool = dup_cards[4:] + speaker_cards[2:] + company_cards[2:] + person_cards[2:]
        for item in pool:
            if len(picked) >= int(limit_sample):
                break
            picked.append(item)
        candidates = picked[: int(limit_sample)]
    else:
        candidates = candidates + dup_cards + speaker_cards + company_cards + person_cards

    active_keys = set()
    counts = {"created": 0, "refreshed": 0, "reopened": 0, "unchanged": 0}
    for card, reopen in candidates:
        active_keys.add(card["dedupe_key"])
        act, _ = db.upsert_card(
            dedupe_key=card["dedupe_key"],
            kind=card["kind"],
            title=card["title"],
            ask=card["ask"],
            payload=card["payload"],
            source_path=card["source_path"],
            source_sha256=card["source_sha256"],
            priority=card["priority"],
            reopen_if_applied=reopen,
        )
        counts[act] = counts.get(act, 0) + 1

    obsolete = []
    if not limit_sample:
        obsolete = db.reconcile_obsolete(active_keys)
    counts["obsolete"] = len(obsolete)
    return counts


def build_preview_diff(card, action, text=""):
    """Generate a crystal-clear dry-run preview of what will happen to the vault."""
    kind = card.get("kind", "")
    payload = card.get("payload", {})
    clean_text = (text or "").strip()
    lines = []

    if action == "merge" and kind == "duplicate":
        p = payload.get("primary_note", {}).get("path", "")
        d = payload.get("duplicate_note", {}).get("path", "")
        d_title = payload.get("duplicate_note", {}).get("title", "")
        lines.append("DRY RUN: wd fix --merge %s %s" % (p, d))
        lines.append("  • Adds '%s' as an alias on %s" % (d_title, p))
        lines.append("  • Rewrites all vault wikilinks from %s -> %s" % (d, p))
        lines.append("  • Archives/removes duplicate %s" % d)
    elif action == "keep_both":
        lines.append("DRY RUN: Mark pair as distinct (never flag again).")
    elif action == "approve":
        lines.append("DRY RUN: Lock %s as verified in watch state." % (card.get("source_path") or card.get("title")))
    elif action == "delete":
        lines.append("DRY RUN: Snapshot & remove %s and clean dangling links." % (card.get("source_path") or card.get("title")))
    elif action == "accept_guesses":
        speakers = payload.get("unknown_speakers", [])
        lines.append("DRY RUN: Update speaker labels in %s:" % (card.get("source_path") or ""))
        for sp in speakers:
            if sp.get("guess"):
                lines.append("  • %s -> %s" % (sp["label"], sp["guess"]))
        lines.append("  • Set speaker-check: verified")
    elif action == "skip":
        lines.append("DRY RUN: Snooze card for 24 hours.")
    elif action == "enrich":
        lines.append("DRY RUN: Queue for agent enrichment on %s." % (card.get("source_path") or card.get("title")))
    else:
        lines.append("DRY RUN: Action '%s' on %s." % (action, card.get("title")))

    if clean_text:
        lines.append("  • Voice/text note queued for agent: \"%s\"" % clean_text)
    return "\n".join(lines)
