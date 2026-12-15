# Workdesk

This vault turns what the owner saves, records and writes into one linked body of context. The owner and their agents work from it. This page is the whole rulebook.

## The folders

| Folder | Holds |
|---|---|
| `sources/` | Raw inputs, kept whole and never moved |
| `sources/recordings/` | Meeting and call transcripts (with `^pXXXX` passage markers) |
| `sources/links/` | Articles, posts, videos, podcasts, books |
| `sources/sessions/` | Short summaries of meaningful AI sessions (raw logs live in SQLite) |
| `sources/captures/` | Quick mobile voice or typed drops |
| `objects/` | The knowledge graph, one note per real thing |
| `objects/people/` | People with a direct relationship or verified meeting attendance |
| `objects/companies/` | Companies with a real business relationship |
| `objects/projects/` | Real Linear projects only (`linear:` required) |
| `objects/terms/` | Words and phrases the owner tracks |
| `objects/concepts/` | Named ideas and who they come from |
| `objects/meetings/` | Meetings and substantive calls |
| `objects/decisions/` | Durable decisions (30-day durability test) |
| `objects/quotes/` | Verbatim memorable quotes by a named human |
| `writing/` | Owner's private writing (daily notes, journal, memos, books, church) |
| `signals/` | What Workdesk writes unasked |
| `signals/briefs/` | Reserved for optional daily briefs |
| `signals/syntheses/` | Cross-source insights on one subject |
| `AGENTS.md` | This rulebook |
| `CLAUDE.md` | One line that loads this rulebook for Claude |
| `GEMINI.md` | One line that loads this rulebook for Gemini |
| `status.md` | Auto-generated vault health and counts |

An object's type is its folder. Create no unapproved folder. Leave `.obsidian/`, `.claude/skills/` and `.agents/skills/` alone. Program code, dedup hashes, processing state and raw session SQLite logs live outside the vault in `~/.local/state/workdesk/core/`.

## An object

1. The title (exact name).
2. A short summary (at most 3 lines and 60 words).
3. `## Currently`, on people, companies and projects: dated present facts (`YYYY-MM-DD`, source).
4. Other sections for its type (`## Decisions`, `## Promises`, `## Detail` on meetings).
5. `## History`, newest first, program-owned: `- YYYY-MM-DD | fact | basis | source | run-id`.

## The rules

**Sources**
1. Never edit, move, rename or delete a source body. Every statement points to its source (and `^pXXXX` passage on recordings). Quotes match word for word.
2. Never infer processing state from `produced: []` alone; programs track explicit state (`done`, `skipped`, `failed`) in machine state.

**Relationship and durability gates**
3. Write full names always. Never link or create a person from a first name alone, a speaker label (`Speaker A`) or a phone number. Never create a person note for the vault owner.
4. Only create a `person` note for verified attendees or direct relationships (never celebrities or passing mentions). Match on `email`, then `phone`, then exact name or alias.
5. Only create a `company` note for real business relationships (`internal`, `client`, `prospect`, `partner`, `vendor`). Never create company notes for SaaS tools or Big Tech mentioned in passing. Match on `website` domain first.
6. Only create a `project` note for a real Linear project (`linear:` required). Active initiatives, projects, milestones, statuses and tasks live in Linear, never duplicated here.
7. Only create a `decision` note for durable choices that still matter 30 days later (never scheduling or tasks). Never delete replaced decisions; link `replaced-by`.
8. `by`, `from`, `company` and `attendees` stay plain text when no object note exists; `wd link` upgrades them when an exact note exists.
9. Never merge two people or companies without the owner's yes. Renames go through Obsidian so links follow.

**Objects and safety**
10. `## History`, frontmatter, `status.md` and `signals/` are program-owned. Use `wd` commands (`wd fix`, `wd track`, `wd check`, `wd status`) so changes stay atomic.
11. `writing/` is the owner's. Agents read it and never edit, move or add to it.
12. Operator `fix:` corrections outrank every source, now and later.
13. `private: true` content never reaches a summary, context pack or signal.
14. Nothing leaves the vault for another tool unless the owner sends it.

## Commands

Run from the vault root (write commands take `--dry-run` or `--apply`):
`wd find` · `wd pack` · `wd fix` · `wd track` · `wd check .` · `wd status . --apply` · `wd add` · `wd process` · `wd link`

## Agents and devices

- **Across agents:** `AGENTS.md` is the one rulebook. Claude loads `CLAUDE.md` and `.claude/skills/`. Gemini loads `GEMINI.md` or `AGENTS.md` and `.agents/skills/`. Codex and GrokBot read `AGENTS.md`.
- **Across devices:** Obsidian Sync keeps the vault identical across MacBook Air, Mac Mini and phone. Only the Mac Mini runs scheduled background programs (single-writer rule). Use relative vault paths only.

## Style

Plain words, short sentences, exact dates (`YYYY-MM-DD`), full names, no em dashes.
