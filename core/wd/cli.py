"""The `wd` command.

Every command prints plain results and returns a failure code when
something is wrong. A command that is not built yet says so and fails.
"""

import sys

OK = 0
FAILED = 1
USAGE = 2
NOT_BUILT = 3

# The commands fixed by the build spec, in its order. Each carries one
# line on what it does and the work package that builds it.
COMMANDS = [
    ("init", "Make a new, empty vault.", "S1.3"),
    ("check", "Check the vault and the notes agents write.",
     "S0.2 (--measure) and S1.4"),
    ("score", "Score the linker against the links already in the vault.",
     "S0.4"),
    ("status", "Write the status page: what is there and what a session loads.",
     "S1.4"),
    ("graph-setting", "Write the graph's colors and what it hides.", "S1.3"),
    ("add", "Bring a source in and give it its permanent home.", "S2.1"),
    ("process", "Turn a source into objects, links and history lines.", "S2.4"),
    ("link", "Link every exact mention of an object.", "S2.2"),
    ("track", "Start tracking a word or phrase as a term.", "S2.5"),
    ("fix", "Apply a correction and record it as yours.", "S2.5"),
    ("find", "Find an object by name.", "S4.5"),
    ("pack", "Gather the context on one object.", "S4.5"),
    ("brief", "Write the daily brief.", "S4.2"),
    ("tick", "The one scheduled entry point.", "S4.6"),
    ("install", "Install a release file.", "S7.2"),
]


def init(arguments, out, err):
    """`wd init <vault>`: make a new, empty vault."""
    from wd import init as maker
    return maker.run(arguments, out, err)


def graph_setting(arguments, out, err):
    """`wd graph-setting <vault>`: the graph's colors and what it hides."""
    from wd import obsidian
    return obsidian.run(arguments, out, err)


def check(arguments, out, err):
    """`wd check <vault>` checks the notes. `wd check --measure <vault>` counts them."""
    if arguments and arguments[0] == "--measure":
        from wd import measure
        return measure.run(arguments[1:], out, err)
    from wd import check as checker
    return checker.run(arguments, out, err)


def status(arguments, out, err):
    """`wd status <vault>`, the status page."""
    from wd import status as page
    return page.run(arguments, out, err)


def score(arguments, out, err):
    """`wd score <vault>`, the stage 0 scorer."""
    import score as scorer
    return scorer.run(arguments, out, err)


def add(arguments, out, err):
    """`wd add <vault> <file>`: bring a source into its permanent home."""
    from wd import ingest
    return ingest.run(arguments, out, err)


def link(arguments, out, err):
    """`wd link <vault>`: link every exact mention of an object."""
    from wd import linker
    return linker.run(arguments, out, err)


def process(arguments, out, err):
    """`wd process <vault> <source>`: turn a source into objects and history lines."""
    from wd import process as processor
    return processor.run(arguments, out, err)


def track(arguments, out, err):
    """`wd track <vault> "<phrase>"`: track a word or phrase as a term."""
    from wd import ops
    return ops.run_track(arguments, out, err)


def fix(arguments, out, err):
    """`wd fix <vault> "<text>"`: apply an operator correction."""
    from wd import ops
    return ops.run_fix(arguments, out, err)


def find(arguments, out, err):
    """`wd find <vault> <query>`: find an object by name."""
    from wd import ops
    return ops.run_find(arguments, out, err)


def pack(arguments, out, err):
    """`wd pack <vault> <name>`: gather <=800-word context bundle for one object."""
    from wd import ops
    return ops.run_pack(arguments, out, err)


def tick(arguments, out, err):
    """`wd tick <vault> [--watch] [--linear]`: dead-man's switch and durable review."""
    from wd import watch
    return watch.run(arguments, out, err)


# Commands that are built. Each maps a name to a function that takes
# the remaining arguments, where to print, and returns a code.
BUILT = {
    "init": init,
    "check": check,
    "score": score,
    "status": status,
    "graph-setting": graph_setting,
    "add": add,
    "process": process,
    "link": link,
    "track": track,
    "fix": fix,
    "find": find,
    "pack": pack,
    "tick": tick,
}


def usage():
    lines = ["usage: wd <command> [arguments]", "", "commands:"]
    width = max(len(name) for name, _, _ in COMMANDS)
    for name, what, _ in COMMANDS:
        lines.append("  %s  %s" % (name.ljust(width), what))
    return "\n".join(lines)


def main(arguments=None, out=None, err=None):
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    out = out or sys.stdout
    err = err or sys.stderr

    if not arguments:
        print(usage(), file=err)
        return USAGE
    name = arguments[0]
    if name in ("-h", "--help", "help"):
        print(usage(), file=out)
        return OK

    packages = {command: package for command, _, package in COMMANDS}
    if name not in packages:
        print("wd: there is no command called '%s'." % name, file=err)
        print(usage(), file=err)
        return USAGE
    if name in BUILT:
        from wd import declarations
        try:
            return BUILT[name](arguments[1:], out, err)
        except declarations.DeclarationError as problem:
            print("wd %s: %s" % (name, problem), file=err)
            return FAILED

    where = packages[name]
    if where:
        print("wd %s: not built yet. It arrives with package %s." % (name, where),
              file=err)
    else:
        print("wd %s: not built yet." % name, file=err)
    return NOT_BUILT
