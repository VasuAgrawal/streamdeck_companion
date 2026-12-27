# Stream Deck companion

A mount for the 32-key Stream Deck Module, with related software.

- `cad/`: the assembly as STEP, the printed plates as STL, and G-code for a Prusa MK3S
- `icons/`: button icons as PNG, with their Photoshop sources
- `companion-module-samsung-smarttv/`: Companion module for Samsung TVs, as a Git submodule

## Setup

Clone with `--recurse-submodules`, or run this in an existing clone:

```sh
git submodule update --init
```

Turn on the pre-commit hook once in every clone. Git does not do this for you:

```sh
git config core.hooksPath .githooks
```

The hook needs Python 3.8 or later and has no other dependencies.

## STEP metadata scrubbing

CAD programs record more than geometry in STEP files: author, organization, file
paths, software versions, export time, time zone and custom properties. The
pre-commit hook removes these from every STEP file in a commit.

It works from an allowlist. Text is removed unless it is known to be needed, so
fields nobody thought of are removed too.

| Part of the file | What happens |
|---|---|
| Header | Rebuilt from scratch. Only the schema and conformance level are kept. |
| Dates, times and UTC offsets | Reset to fixed values |
| Comments | Removed |
| Part and instance names | Kept, but the commit is blocked if one looks identifying. Creo stores instance names as descriptions, so those are blanked. |
| Standard STEP constants, such as units and basic colors | Kept |
| All other text, such as people, descriptions, custom properties, and feature, body and layer names | Blanked |
| Geometry, structure, colors | Unchanged |

The scrubbed version is what gets committed. Your working copy is updated to match,
unless it has unstaged changes.

### When a commit is blocked

The hook blocks the commit, and changes nothing, if:

- **A part name or file path looks identifying.** It looks for file paths, email
  addresses, URLs, your login name, your computer's name, and your Git name and email.
  Rename the part in CAD and export again.
- **It cannot fully check the file.** Examples are compressed STEP (`.stpz`), STEP XML,
  Git LFS pointers, digital signatures and embedded binary data. Export as plain STEP.

To look for other words too, such as an employer or nickname, add them to your local Git
configuration, which is never committed:

```sh
git config --add stepscrub.term "Initech"
```

### Checking files by hand

```sh
python .githooks/step_scrub.py --check cad/*.STEP   # report only
python .githooks/step_scrub.py path/to/file.step    # scrub in place
```

### What it does not cover

- **Commit metadata.** Git records your name, email and time zone in every commit.
- **Other file types.** Native CAD files (`.SLDPRT`, `.SLDASM`) contain usernames and
  full paths. G-code contains the slicer version and time. Photoshop files contain network
  printer paths and time zones, and Photoshop adds them back on every save. The hook
  ignores all of these.
- **Part names that identify you in ways it cannot know.** It prints the names it keeps
  (up to 12), so read them.
- **The kind of CAD program.** Record order and number formatting still hint at which
  program wrote the file, though not its version.
- **PMI.** Text in dimensions, tolerances and annotations is blanked.
- **Skipped hooks.** `git commit --no-verify` bypasses the hook, and Git does not run it
  for merges, rebases or cherry-picks. Use `--check` before you push.
- **Your local `.git` folder.** `git add` stores the original file there until Git cleans
  it up. It is not pushed, but do not share the folder itself.

After `git commit <path>`, run `git add <path>`. Git leaves the original staged in that
case, although the commit itself is clean.

### Tests

```sh
python -m unittest discover -s tests
```

The tests make real commits in temporary repositories. They also check that scrubbing any
STEP file in `cad/` changes nothing except text and dates.
