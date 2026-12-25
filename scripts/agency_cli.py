#!/usr/bin/env python3
"""Run the Agency toolkit that sits next to this file, from any directory.

    python3 -I /path/to/plugin/scripts/agency_cli.py COMMAND [ARGUMENTS...]

Nothing is installed and no bytecode is written. PYTHONPATH and the current
directory are not used to find the Agency package. Commands are refused inside
the plugin folder, so that relative paths cannot write user data there.
"""
# This file must still parse on old interpreters, so that they reach the version
# message: no f-strings, annotations or other newer syntax. Keep it ASCII.
import sys

if sys.version_info < (3, 10):
    sys.stderr.write("Agency needs Python 3.10 or newer; this is Python %d.%d (%s).\n"
                     % (sys.version_info[0], sys.version_info[1], sys.executable))
    sys.exit(2)

sys.dont_write_bytecode = True  # before the first import from the plugin folder

import os  # already loaded at interpreter start, so it cannot be shadowed

# Commands that run agency.<name> as "python3 -m" would.
MODULES = (
    "acceptance", "adapt", "assemble", "bundle", "capacity", "change", "chat",
    "develop", "dispatch", "doctor", "inbox", "isolation", "landing", "memory",
    "notify", "pull", "readiness", "remote", "steering", "supervise", "team",
    "tutorial", "watch",
)
TOP_LEVEL = ("demo", "run", "showcase", "--version")  # handled by "python3 -m agency"

USAGE = """usage: python3 -I "%s" COMMAND [ARGUMENTS...]

Commands:
  demo, run, showcase, --version   same as: python3 -m agency COMMAND
  MODULE [ARGUMENTS...]            same as: python3 -m agency.MODULE
Modules: %s

Add --help after a command for its options. Relative file paths are resolved
from the current directory.
"""


def _folder_problem():
    """Say why no command may run in the current folder, or return None."""
    try:
        here = os.path.normcase(os.path.realpath(os.getcwd()))
    except OSError:
        return "the current folder no longer exists. Go to your own project folder."
    root = os.path.normcase(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    if (here + os.sep).startswith(root + os.sep):
        return ("this folder is inside the plugin, where an update loses new files. Go to\n"
                "your own project folder. In an Agency checkout, use python3 -m agency...")
    return None


def _restrict_import_path():
    """Drop this folder, the current directory and PYTHONPATH from sys.path."""
    def key(path):
        return os.path.normcase(os.path.realpath(path or os.curdir))

    unwanted = {key(os.path.dirname(os.path.realpath(__file__)))}
    if os.environ.get("PYTHONPATH"):
        unwanted.update(key(p) for p in os.environ["PYTHONPATH"].split(os.pathsep))
    sys.path[:] = [p for p in sys.path if p and key(p) not in unwanted]
    sys.path_importer_cache.clear()


def _load_bundled_package():
    """Import "agency" from this plugin by file location, not by searching."""
    import importlib.util

    package = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "agency")
    init = os.path.join(package, "__init__.py")
    if not os.path.isfile(init):
        sys.stderr.write("Agency is incomplete: %s is missing.\n" % init)
        sys.exit(2)
    spec = importlib.util.spec_from_file_location(
        "agency", init, submodule_search_locations=[package])
    module = importlib.util.module_from_spec(spec)
    sys.modules["agency"] = module
    spec.loader.exec_module(module)


def main():
    arguments = sys.argv[1:]
    command = arguments[0] if arguments else None
    usage = USAGE % (os.path.realpath(__file__), ", ".join(MODULES))
    if command in ("-h", "--help"):
        sys.stdout.write(usage)
        return 0
    if command in MODULES:
        module, rest = "agency." + command, arguments[1:]
    elif command in TOP_LEVEL:
        module, rest = "agency.__main__", arguments
    else:
        if command is not None:
            sys.stderr.write("Unknown Agency command: %r\n\n" % command)
        sys.stderr.write(usage)
        return 2

    problem = _folder_problem()
    if problem:
        sys.stderr.write("Agency: %s\n" % problem)
        return 2
    if "-h" in rest or "--help" in rest:
        sys.stderr.write('Note: where this help says "python3 -m agency" or "agency.NAME", '
                         'type '
                         'python3 -I "%s" (then NAME for a module).\n' % os.path.realpath(__file__))
    _restrict_import_path()
    _load_bundled_package()
    import runpy

    sys.argv = [sys.argv[0]] + rest
    runpy.run_module(module, run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
