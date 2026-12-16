"""`wd tick <vault> --watch [--linear]`: dead-man's switch + 4-item durable-review watcher.

Zero AI, stdlib-only. Checks:
1. Pipeline freshness: has a successful run happened within `max_hours_without_run` (default 26h)?
2. Vault health: `wd check` problems count (must be 0).
3. Ambiguous speakers: any meeting carrying `speaker-check: needs-review`.
4. Durable-review candidates (since last review):
   - Brand-new companies created
   - Brand-new people created with no `email` (speech-only names prone to Granola typos)

When `--linear` is passed (and `LINEAR_API_KEY` + `linear_team_id` are set), files at most
ONE Linear issue per day rolling up any alerts/review items. Never blocks the vault.
"""

import datetime
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from wd import check, config, notes, places, process

WATCH_STATE = "watch.json"
LINEAR_API = "https://api.linear.app/graphql"


def _load_watch_state(state_dir=None):
    path = (Path(state_dir) if state_dir else places.state_dir()) / WATCH_STATE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_watch_state(data, state_dir=None):
    base = Path(state_dir) if state_dir else places.state_dir()
    base.mkdir(parents=True, exist_ok=True)
    (base / WATCH_STATE).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def inspect_vault(root, state_dir=None, cfg=None, now=None):
    """Collect health alerts and the 4 durable-review items."""
    root = Path(root).resolve()
    cfg = cfg or config.load()
    now = now or datetime.datetime.now(datetime.timezone.utc)
    max_hours = int(cfg.get("max_hours_without_run", 26))

    # 1. Dead-man's switch against processed.json
    pstate = process._load_processed_state(state_dir)
    last_run = None
    for entry in pstate.values():
        ts = entry.get("updated_at") if isinstance(entry, dict) else None
        if ts:
            try:
                dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if last_run is None or dt > last_run:
                    last_run = dt
            except ValueError:
                pass

    stale_pipeline = False
    hours_since = None
    if last_run is not None:
        hours_since = round((now - last_run).total_seconds() / 3600.0, 1)
        stale_pipeline = hours_since > max_hours

    # 2. Vault check problems
    chk = check.check(root)
    problem_count = len(chk["problems"])

    # 3. Speaker-check flags + new companies + new speech-only people
    vault = notes.Vault(root, leave_out=(places.WRITING,))
    wstate = _load_watch_state(state_dir)
    seen_reviewed = set(wstate.get("reviewed_paths", []))

    speaker_flags = []
    new_companies = []
    new_speech_people = []

    for rel in vault.notes:
        text = vault.text(rel)
        keys, body = notes.front(text)
        title = (keys.get("name") or notes.first_heading(body) or Path(rel).stem).strip()
        if places.in_home(rel, places.home_of("meeting")):
            if keys.get("speaker-check", "").strip().lower() == "needs-review":
                speaker_flags.append((rel, title))
        elif places.in_home(rel, places.home_of("company")) and rel not in seen_reviewed:
            new_companies.append((rel, title, keys.get("relationship", "")))
        elif places.in_home(rel, places.home_of("person")) and rel not in seen_reviewed:
            if not keys.get("email", "").strip():
                new_speech_people.append((rel, title, keys.get("company", "")))

    return {
        "vault": str(root),
        "checked_at": now.isoformat(),
        "stale_pipeline": stale_pipeline,
        "hours_since_last_run": hours_since,
        "max_hours": max_hours,
        "check_problems": problem_count,
        "speaker_flags": speaker_flags,
        "new_companies": new_companies,
        "new_speech_people": new_speech_people,
    }


def format_review_markdown(report):
    """Format a clean checklist body for Linear or stdout."""
    lines = []
    if report["stale_pipeline"]:
        lines.append(
            "- [ ] **Pipeline stale:** No successful run in %.1f hours (limit: %dh)."
            % (report["hours_since_last_run"], report["max_hours"])
        )
    if report["check_problems"]:
        lines.append(
            "- [ ] **Vault health:** `wd check` found %d problem(s). Run `wd check` to inspect."
            % report["check_problems"]
        )
    if report["speaker_flags"]:
        lines += ["", "### Speaker verification needed"]
        for rel, title in report["speaker_flags"]:
            lines.append("- [ ] `%s` (%s)" % (rel, title))
    if report["new_companies"]:
        lines += ["", "### New companies to verify spelling & relationship"]
        for rel, title, rel_type in report["new_companies"]:
            tag = " (%s)" % rel_type if rel_type else ""
            lines.append("- [ ] **%s**%s — `%s`" % (title, tag, rel))
    if report["new_speech_people"]:
        lines += ["", "### New people heard in speech (no email — verify spelling)"]
        for rel, title, comp in report["new_speech_people"]:
            tag = " at %s" % comp if comp else ""
            lines.append("- [ ] **%s**%s — `%s`" % (title, tag, rel))
    return "\n".join(lines).strip()


def post_linear_issue(title, description, team_id, api_key):
    """Create one Linear issue via GraphQL API using stdlib urllib."""
    query = (
        "mutation IssueCreate($input: IssueCreateInput!) { "
        "issueCreate(input: $input) { success issue { identifier url } } }"
    )
    payload = json.dumps({
        "query": query,
        "variables": {
            "input": {"teamId": team_id, "title": title, "description": description}
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        LINEAR_API,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    created = body.get("data", {}).get("issueCreate", {})
    if not created.get("success"):
        raise RuntimeError("Linear issueCreate returned failure: %s" % body)
    return created.get("issue", {})


def run(arguments, out, err):
    """`wd tick <vault> [--watch] [--linear] [--serve] [--scan] (--dry-run | --apply)`."""
    usage = (
        "usage: wd tick <vault> [--watch] [--linear] (--dry-run | --apply)\n"
        "       wd tick <vault> --scan [--sample N]\n"
        "       wd tick <vault> --serve [--host 127.0.0.1] [--port 8765] [--dry-run | --live] [--sample N]\n"
        "       wd tick <vault> --reset-dry-run | --replay-dry-run | --validator-status"
    )
    apply = False
    dry_run = False
    live = False
    use_linear = False
    serve_mode = False
    scan_mode = False
    reset_dry = False
    replay_dry = False
    val_status = False
    host = "127.0.0.1"
    port = 8765
    sample_limit = None
    positional = []
    i = 0
    while i < len(arguments):
        arg = arguments[i]
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--live":
            live = True
        elif arg == "--linear":
            use_linear = True
        elif arg == "--watch":
            pass
        elif arg == "--serve":
            serve_mode = True
        elif arg == "--scan":
            scan_mode = True
        elif arg == "--reset-dry-run":
            reset_dry = True
        elif arg == "--replay-dry-run":
            replay_dry = True
        elif arg == "--validator-status":
            val_status = True
        elif arg == "--host" and i + 1 < len(arguments):
            i += 1
            host = arguments[i]
        elif arg == "--port" and i + 1 < len(arguments):
            i += 1
            port = int(arguments[i])
        elif arg == "--sample" and i + 1 < len(arguments):
            i += 1
            sample_limit = int(arguments[i])
        elif arg.startswith("-"):
            print(usage, file=err)
            return 2
        else:
            positional.append(arg)
        i += 1

    if len(positional) != 1:
        print(usage, file=err)
        return 2
    root = Path(positional[0]).expanduser()
    if not root.is_dir():
        print("wd tick: there is no vault at %s." % root, file=err)
        return 1

    if scan_mode or serve_mode or reset_dry or replay_dry or val_status:
        from wd import validator_db, validator_scan, validator_server
        db = validator_db.ValidatorDB()
        if reset_dry:
            n = db.reset_dry_run()
            print("Reset %d dry-run card(s) back to pending." % n, file=out)
            return 0
        if replay_dry:
            n = db.replay_dry_run()
            print("Promoted %d dry-run card(s) for live execution." % n, file=out)
            return 0
        if val_status:
            print(json.dumps(db.stats(), indent=2), file=out)
            return 0
        if scan_mode:
            counts = validator_scan.scan_vault_to_db(root, db, limit_sample=sample_limit)
            print("Validator scan complete: %s" % json.dumps(counts), file=out)
            return 0
        if serve_mode:
            is_dry = not live
            return validator_server.serve(
                root, host=host, port=port, db=db, dry_run=is_dry, sample_limit=sample_limit, out=out
            )

    if apply == dry_run:
        print(usage, file=err)
        return 2

    cfg = config.load()
    report = inspect_vault(root, cfg=cfg)
    body = format_review_markdown(report)
    if not body:
        print("All healthy. Nothing to review.", file=out)
        return 0

    print(body, file=out)
    if apply and use_linear:
        wstate = _load_watch_state()
        today = datetime.date.today().isoformat()
        if wstate.get("last_linear_date") == today:
            print("\nLinear alert already sent today (1/day cap). Skipped.", file=out)
            return 0
        api_key = os.environ.get("LINEAR_API_KEY", "").strip()
        team_id = (cfg.get("linear_team_id") or os.environ.get("LINEAR_TEAM_ID", "")).strip()
        if not api_key or not team_id:
            print("wd tick: LINEAR_API_KEY and linear_team_id are required for --linear.", file=err)
            return 1
        try:
            issue = post_linear_issue("Workdesk review (%s)" % today, body, team_id, api_key)
        except (urllib.error.URLError, RuntimeError, OSError) as problem:
            print("wd tick: Linear alert failed: %s" % problem, file=err)
            return 1
        reviewed = set(wstate.get("reviewed_paths", []))
        reviewed |= {r for r, _, _ in report["new_companies"]}
        reviewed |= {r for r, _, _ in report["new_speech_people"]}
        wstate["last_linear_date"] = today
        wstate["reviewed_paths"] = sorted(reviewed)
        _save_watch_state(wstate)
        print("\nCreated Linear issue: %s (%s)" % (issue.get("identifier", ""), issue.get("url", "")), file=out)
    return 0
