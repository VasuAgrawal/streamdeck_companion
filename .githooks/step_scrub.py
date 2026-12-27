#!/usr/bin/env python3
"""Strip identifying metadata from STEP (ISO 10303-21) files.

    step_scrub.py --staged         scrub staged STEP files (used by pre-commit)
    step_scrub.py --check FILE...  exit 1 if any file still needs scrubbing
    step_scrub.py FILE...          scrub files in place

This works from an allowlist, not a list of known-bad fields. The header is
rebuilt from scratch, and text in the body survives only if it is a constant
defined by the STEP standards or the name of a part. Geometry is never touched.
Anything that cannot be fully parsed is an error, so it blocks the commit.

See the README for what this does not cover. Standard library only.
"""

import argparse
import os
import re
import socket
import subprocess
import sys

# Compressed and XML variants are listed so that they are refused, not ignored.
STEP_SUFFIXES = (
    ".step", ".stp", ".p21", ".stpnc", ".stpz", ".stpx", ".stpxz", ".stpa",
)

# Entity -> argument positions holding a part or instance name. These are kept,
# because without them an assembly is a tree of anonymous solids, but they are
# checked by find_identity().
NAME_ARGS = {
    "PRODUCT": (0, 1),
    "NEXT_ASSEMBLY_USAGE_OCCURRENCE": (0, 1),
}

# Constants that give a file its meaning to a STEP reader. Compared ignoring case.
VOCABULARY = frozenset("""
automotive_design
config_control_design
ap203_configuration_controlled_3d_design_of_mechanical_parts_and_assemblies_mim_lf
ap242_managed_model_based_3d_engineering_mim_lf
core data for automotive mechanical design processes
configuration controlled 3d design of mechanical parts and assemblies
configuration controlled 3d designs of mechanical parts and assemblies
managed model based 3d engineering
international standard
draft international standard
committee draft
mechanical
design
detailed design
part definition
part
detail
assembly
distance_accuracy_value
confusion accuracy
degree
inch
foot
yard
mile
pound
ounce
black
white
red
green
blue
yellow
magenta
cyan
continuous
chain
chain double dash
dashed
dotted
geometric validation property
volume
volume measure
surface area
surface area measure
centroid
centre point
""".strip().splitlines())

# Entities that store dates, times and time zones as numbers instead of text.
DATE_ENTITIES = (
    "CALENDAR_DATE", "ORDINAL_DATE", "WEEK_OF_YEAR_AND_DAY_DATE", "YEAR_MONTH", "DATE",
)
TIME_ENTITIES = ("LOCAL_TIME", "COORDINATED_UNIVERSAL_TIME_OFFSET")

STRING = r"'[^']*(?:''[^']*)*'"
COMMENT_OR_STRING = re.compile(rf"{STRING}|/\*.*?\*/", re.S)
STATEMENT = re.compile(rf"\s*((?:[^';]|{STRING})*);")
TRAILER = re.compile(r"ENDSEC\s*;\s*END-ISO-10303-21\s*;\s*\Z")
SCHEMA = re.compile(
    rf"FILE_SCHEMA\s*\(\s*\(\s*({STRING}(?:\s*,\s*{STRING})*)\s*\)\s*\)", re.I)
SCHEMA_NAME = re.compile(r"[A-Z0-9_]+(?:\s*\{[\s0-9]+\})?", re.I)
DESCRIPTION = re.compile(rf"FILE_DESCRIPTION\s*\(.*,\s*'(\d;\d)'\s*\)", re.I | re.S)
TOKEN = re.compile(
    rf"""
      (?P<string>{STRING})
    | (?P<date>(?P<date_entity>{"|".join(DATE_ENTITIES + TIME_ENTITIES)})
        \s*\((?P<date_args>[^()'"]*)\))
    | (?P<entity>!?[A-Za-z_][A-Za-z0-9_]*)\s*\(
    | (?P<punct>[(),])
    | (?P<bad>['"]|/\*|ENDSEC)
    """,
    re.X | re.I)

IDENTITY_PATTERNS = (
    ("a file path", re.compile(r"[A-Za-z]:[\\/]|\\\\\w|/(?:home|Users|mnt|media|Volumes)/")),
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+\.\w")),
    ("a URL", re.compile(r"\w://|\bwww\.", re.I)),
)

EPOCH = "1970-01-01T00:00:00"


class ScrubError(Exception):
    """The file cannot be shown to be clean, so it must not be committed."""


class Result:
    def __init__(self, data, names, removed):
        self.data = data        # scrubbed bytes
        self.names = names      # part names that were kept
        self.removed = removed  # distinct text values that were dropped


def decode_string(token):
    """Return the text of a quoted STEP string, undoing its escape sequences."""
    text = token[1:-1].replace("''", "'")

    def unescape(m):
        if m["wide"] is not None:
            codec = "utf-16-be" if m["width"] == "2" else "utf-32-be"
            return bytes.fromhex(m["wide"]).decode(codec, "replace")
        if m["byte"] is not None:
            return chr(int(m["byte"], 16))
        if m["shift"] is not None:
            return chr(ord(m["shift"]) + 128)
        return "\\" if m[0] == "\\\\" else ""

    return re.sub(
        r"\\X(?P<width>[24])\\(?P<wide>(?:[0-9A-Fa-f]{4})*)\\X0\\"
        r"|\\X\\(?P<byte>[0-9A-Fa-f]{2})"
        r"|\\S\\(?P<shift>[\x20-\x7e])"
        r"|\\P[A-I]\\"
        r"|\\\\",
        unescape, text)


def neutral_date_args(entity, args):
    """Replace the numbers in a date or time record, keeping its references."""
    is_time = entity.upper() in TIME_ENTITIES
    out = []
    for arg in (a.strip() for a in args.split(",")):
        if re.fullmatch(r"#\d+|[$*]", arg):
            out.append(arg)
        elif re.fullmatch(r"\.\w+\.", arg):
            out.append(".EXACT.")
        elif re.fullmatch(r"[+-]?\d+", arg):
            out.append("0" if is_time else "1970" if abs(int(arg)) > 999 else "1")
        elif re.fullmatch(r"[+-]?\d+\.\d*(?:E[+-]?\d+)?", arg, re.I):
            out.append("0.")
        else:
            raise ScrubError(f"cannot parse {entity} record")
    return ",".join(out)


def find_identity(text, terms):
    """Return a description of the first identifying thing in text, or None."""
    for label, pattern in IDENTITY_PATTERNS:
        if pattern.search(text):
            return label
    for term in terms:
        # Three-letter terms must stand alone, or "Sam" would reject "sample".
        pattern = re.escape(term)
        if len(term) < 4:
            pattern = rf"(?<![^\W\d_]){pattern}(?![^\W\d_])"
        if re.search(pattern, text, re.I):
            return f"the local identity term {term!r}"
    return None


def scrub(data, terms=()):
    """Scrub the bytes of one STEP file. Raises ScrubError if that is unsafe."""
    # latin-1 maps every byte to one character, so untouched text round-trips.
    text = data.decode("latin-1")
    if text.startswith("\xef\xbb\xbf"):
        text = text[3:]
    if not re.match(r"\s*(?:/\*.*?\*/\s*)*ISO-10303-21\s*;", text, re.S):
        raise ScrubError("not a plain-text STEP file (compressed, XML, or a Git LFS pointer?)")
    newline = "\r\n" if "\r\n" in text[:4096] else "\n"
    if "/*" in text:
        text = COMMENT_OR_STRING.sub(lambda m: m[0] if m[0][0] == "'" else " ", text)

    # Header: keep only the schema and conformance level.
    header, pos = [], 0
    while not header or header[-1].upper() != "DATA":
        m = STATEMENT.match(text, pos)
        if not m or len(header) > 50:
            raise ScrubError("cannot find the DATA section")
        header.append(m[1].strip())
        pos = m.end()
    if [s.upper() for s in header[:2]] != ["ISO-10303-21", "HEADER"] \
            or [s.upper() for s in header[2:]].index("ENDSEC") != len(header) - 4:
        raise ScrubError("unsupported section before DATA (ANCHOR or REFERENCE?)")
    records = header[2:-2]
    schema = next(filter(None, map(SCHEMA.fullmatch, records)), None)
    schemas = re.findall(STRING, schema[1]) if schema else []
    if not schemas or not all(SCHEMA_NAME.fullmatch(s[1:-1]) for s in schemas):
        raise ScrubError("missing or unrecognized FILE_SCHEMA")
    level = next(filter(None, map(DESCRIPTION.fullmatch, records)), None)

    end = TRAILER.search(text, max(pos, len(text) - 4096))
    if not end:
        raise ScrubError("unexpected data after the DATA section (a SIGNATURE?)")

    # Body: walk every token, tracking which argument of which entity we are in.
    names, removed = {}, {}
    kept = schemas + ([f"'{level[1]}'"] if level else [])
    for record in records:
        for s in re.findall(STRING, record):
            if s not in kept:
                removed[decode_string(s)] = None
    out, copied, stack = [], pos, []
    for m in TOKEN.finditer(text, pos, end.start()):
        kind = m.lastgroup
        if kind == "entity":
            stack.append([m["entity"].upper(), 0])
        elif kind == "punct":
            if m[0] == "(":
                stack.append(["", 0])
            elif not stack:
                raise ScrubError("unbalanced parentheses")
            elif m[0] == ")":
                stack.pop()
            else:
                stack[-1][1] += 1
        elif kind == "bad":
            raise ScrubError({
                '"': "contains embedded binary data",
                "'": "contains an unterminated string",
                "/*": "contains an unterminated comment",
            }.get(m[0], "contains more than one DATA section"))
        else:
            if kind == "date":
                new = f"{m['date_entity']}({neutral_date_args(m['date_entity'], m['date_args'])})"
            else:
                if not stack:
                    raise ScrubError("text outside of any record")
                value = decode_string(m[0])
                entity, arg = stack[-1]
                if arg in NAME_ARGS.get(entity, ()):
                    names[value] = None
                    new = m[0]
                elif value.strip().lower() in VOCABULARY:
                    new = m[0]
                else:
                    removed[value] = None
                    new = "''"
            if new != m[0]:
                out += text[copied:m.start()], new
                copied = m.end()
    if stack:
        raise ScrubError("unbalanced parentheses")
    out.append(text[copied:end.start()])

    names = [n for n in names if n.strip()]
    for name in names:
        # Names may be raw UTF-8, which latin-1 decoding would have garbled.
        try:
            readable = name.encode("latin-1").decode("utf-8")
        except UnicodeError:
            readable = name
        found = find_identity(readable, terms)
        if found:
            raise ScrubError(
                f"part name {readable!r} contains {found}; rename it in CAD and export again")

    head = newline.join((
        "ISO-10303-21;",
        "HEADER;",
        f"FILE_DESCRIPTION((''),'{level[1] if level else '2;1'}');",
        f"FILE_NAME('','{EPOCH}',(''),(''),'','','');",
        f"FILE_SCHEMA(({','.join(schemas)}));",
        "ENDSEC;",
        "DATA;",
    ))
    tail = newline.join(("ENDSEC;", "END-ISO-10303-21;", ""))
    body = "".join(out).strip()
    result = newline.join((head, body, tail)).encode("latin-1")
    boring = ("", "NONE", EPOCH)
    return Result(result, names, [r for r in removed if r.strip() not in boring])


def git(*args, stdin=None):
    return subprocess.run(
        ("git",) + args, input=stdin, stdout=subprocess.PIPE, check=True).stdout


def local_identity_terms():
    """Collect names for this user and machine, to look for in part names."""
    def config(*args):
        r = subprocess.run(("git", "config") + args, stdout=subprocess.PIPE)
        return r.stdout.decode("utf-8", "replace").split("\n")

    full_name = config("user.name")[0]
    email = config("user.email")[0]
    terms = [full_name, *full_name.split(), email, email.split("@")[0]]
    terms += [os.environ.get(v, "") for v in ("USER", "LOGNAME", "USERNAME", "COMPUTERNAME")]
    terms += [os.path.basename(os.path.expanduser("~")), socket.gethostname()]
    terms += config("--get-all", "stepscrub.term")
    return sorted({t.strip().lower() for t in terms if len(t.strip()) >= 3})


def is_step(path):
    return path.lower().endswith(STEP_SUFFIXES)


def log(message):
    print(f"step-scrub: {message}", file=sys.stderr)


def summarize(path, result):
    def listing(items, limit=12):
        items = [ascii(i)[1:-1] for i in items]
        more = f" (+{len(items) - limit} more)" if len(items) > limit else ""
        return ", ".join(items[:limit]) + more

    log(f"{path}: scrubbed")
    if result.removed:
        log(f"  removed text: {listing(result.removed)}")
    if result.names:
        log(f"  kept part names: {listing(result.names)}")


def scrub_staged():
    """Scrub the staged copy of each STEP file, which is what gets committed."""
    os.environ["GIT_LITERAL_PATHSPECS"] = "1"
    fields = git("diff", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames",
                 "--diff-filter=ACMT").split(b"\0")
    terms = None
    changes, failed = [], False
    for info, raw_path in zip(fields[0::2], fields[1::2]):
        path = os.fsdecode(raw_path)
        mode, sha = info.split()[1], info.split()[3]
        if not is_step(path) or mode == b"160000":  # 160000 is a submodule
            continue
        if terms is None:
            terms = local_identity_terms()
        try:
            found = find_identity(path, terms)
            if found:
                raise ScrubError(f"the file's path contains {found}")
            old = git("cat-file", "blob", sha.decode())
            result = scrub(old, terms)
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
        with open(path, "rb") as f:
            old = f.read()
        try:
            result = scrub(old, terms)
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
    parser = argparse.ArgumentParser(description="Strip identifying metadata from STEP files.")
    parser.add_argument("--staged", action="store_true", help="scrub STEP files in the git index")
    parser.add_argument("--check", action="store_true", help="report only; change nothing")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    if args.staged == bool(args.files) or (args.staged and args.check):
        parser.error("give either --staged or one or more files")
    return scrub_staged() if args.staged else scrub_files(args.files, args.check)


if __name__ == "__main__":
    sys.exit(main())
