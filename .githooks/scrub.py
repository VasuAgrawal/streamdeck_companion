#!/usr/bin/env python3
"""Strip identifying metadata from STEP, PNG and Photoshop files.

    scrub.py --staged         scrub staged files (used by pre-commit)
    scrub.py --check FILE...  exit 1 if any file still needs scrubbing
    scrub.py FILE...          scrub files in place

Files that cannot be fully checked are errors, so they block the commit.
See the README for what this does not cover. Standard library only.
"""

import argparse
import os
import socket
import subprocess
import sys

from scrub_common import ScrubError, find_identity
from scrub_image import scrub_png, scrub_psd
from scrub_step import scrub_step

# Some formats are listed only so that they are refused instead of ignored:
# compressed and XML variants of STEP, and Photoshop's large-document PSB.
# Keep this in step with the pattern in pre-commit.
SCRUBBERS = {
    (".step", ".stp", ".p21", ".stpnc", ".stpz", ".stpx", ".stpxz", ".stpa"): scrub_step,
    (".png", ".apng"): scrub_png,
    (".psd", ".psb"): scrub_psd,
}


def scrubber_for(path):
    for suffixes, scrubber in SCRUBBERS.items():
        if path.lower().endswith(suffixes):
            return scrubber
    return None


def git(*args, stdin=None):
    return subprocess.run(
        ("git",) + args, input=stdin, stdout=subprocess.PIPE, check=True).stdout


def local_identity_terms():
    """Collect names for this user and machine, to look for in text that is kept."""
    def config(*args):
        r = subprocess.run(("git", "config") + args, stdout=subprocess.PIPE)
        return r.stdout.decode("utf-8", "replace").split("\n")

    full_name = config("user.name")[0]
    email = config("user.email")[0]
    terms = [full_name, *full_name.split(), email, email.split("@")[0]]
    terms += [os.environ.get(v, "") for v in ("USER", "LOGNAME", "USERNAME", "COMPUTERNAME")]
    terms += [os.path.basename(os.path.expanduser("~")), socket.gethostname()]
    terms += config("--get-all", "scrub.term")
    return sorted({t.strip().lower() for t in terms if len(t.strip()) >= 3})


def log(message):
    print(f"scrub: {message}", file=sys.stderr)


def summarize(path, result):
    def listing(items, limit=12):
        items = [ascii(i)[1:-1] for i in items]
        more = f" (+{len(items) - limit} more)" if len(items) > limit else ""
        return ", ".join(items[:limit]) + more

    log(f"{path}: scrubbed")
    if result.removed:
        log(f"  removed: {listing(result.removed)}")
    if result.names:
        log(f"  kept names: {listing(result.names)}")


def scrub_staged():
    """Scrub the staged copy of each file, which is what gets committed."""
    os.environ["GIT_LITERAL_PATHSPECS"] = "1"
    fields = git("diff", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames",
                 "--diff-filter=ACMT").split(b"\0")
    terms = None
    changes, failed = [], False
    for info, raw_path in zip(fields[0::2], fields[1::2]):
        path = os.fsdecode(raw_path)
        mode, sha = info.split()[1], info.split()[3]
        scrubber = scrubber_for(path)
        if not scrubber or mode == b"160000":  # 160000 is a submodule
            continue
        if terms is None:
            terms = local_identity_terms()
        try:
            found = find_identity(path, terms)
            if found:
                raise ScrubError(f"the file's path contains {found}")
            old = git("cat-file", "blob", sha.decode())
            result = scrubber(old, terms)
        except ScrubError as e:
            log(f"{path}: BLOCKED: {e}")
            failed = True
            continue
        if result.data != old:
            changes.append((mode, raw_path, path, result))
    if failed:
        log("commit blocked; nothing was changed")
        return 1

    for mode, raw_path, path, result in changes:
        # Leave the working copy alone if it has edits that are not staged.
        in_sync = subprocess.run(("git", "diff", "--quiet", "--", path)).returncode == 0
        sha = git("hash-object", "-w", "--stdin", stdin=result.data).strip()
        git("update-index", "-z", "--index-info",
            stdin=mode + b" " + sha + b"\t" + raw_path + b"\0")
        summarize(path, result)
        if in_sync:
            git("checkout-index", "-f", "-u", "--", path)
        else:
            log("  working copy has unstaged changes, so only the staged copy was scrubbed")
    return 0


def scrub_files(paths, check):
    terms = local_identity_terms()
    status = 0
    for path in paths:
        try:
            scrubber = scrubber_for(path)
            if not scrubber:
                raise ScrubError("unsupported file type")
            with open(path, "rb") as f:
                old = f.read()
            result = scrubber(old, terms)
        except ScrubError as e:
            log(f"{path}: ERROR: {e}")
            status = 1
            continue
        if result.data == old:
            log(f"{path}: clean")
        elif check:
            log(f"{path}: NOT CLEAN")
            status = 1
        else:
            with open(path, "wb") as f:
                f.write(result.data)
            summarize(path, result)
    return status


def main():
    parser = argparse.ArgumentParser(description="Strip identifying metadata from files.")
    parser.add_argument("--staged", action="store_true", help="scrub files in the git index")
    parser.add_argument("--check", action="store_true", help="report only; change nothing")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    if args.staged == bool(args.files) or (args.staged and args.check):
        parser.error("give either --staged or one or more files")
    return scrub_staged() if args.staged else scrub_files(args.files, args.check)


if __name__ == "__main__":
    sys.exit(main())
