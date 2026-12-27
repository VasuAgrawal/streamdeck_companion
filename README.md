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

## Metadata scrubbing

Programs save more than you see in STEP, PNG and Photoshop (PSD) files: names, file
paths, network printers, software versions, dates, time zones and tracking IDs. The
pre-commit hook removes these from every such file in a commit.

The scrubbed version is what gets committed. Your working copy is updated to match,
unless it has unstaged changes.

### STEP

This works from an allowlist, so fields nobody thought of are removed too.

| Part of the file | What happens |
|---|---|
| Header | Rebuilt from scratch. Only the schema and conformance level are kept. |
| Dates, times and UTC offsets | Reset to fixed values |
| Comments | Removed |
| Part and instance names | Kept, but the commit is blocked if one looks identifying. Creo stores instance names as descriptions, so those are blanked. |
| Standard STEP constants, such as units and basic colors | Kept |
| All other text, such as people, descriptions, custom properties, and feature, body and layer names | Blanked |
| Geometry, structure, colors | Unchanged |

### PNG and PSD

| Part of the file | What happens |
|---|---|
| Pixels, layers, effects, guides, saved paths | Unchanged |
| PNG text, EXIF, dates, and any optional chunk that does not affect the picture | Removed |
| PSD edit history, XMP, EXIF, IPTC, IDs, printer settings, thumbnail, web slices, software version and layer edit times | Removed |
| Color profiles | Kept if standard, such as sRGB. Others block the commit. |
| Layer, channel and path names, and text layers | Kept, but the commit is blocked if one looks identifying |

Photoshop adds this metadata back on every save, and the hook removes it on every commit.

### When a commit is blocked

The hook blocks the commit, and changes nothing, if:

- **A name or file path looks identifying.** It looks for file paths, email addresses,
  URLs, your login name, your computer's name, and your Git name and email. Rename the part
  or layer and export or save again.
- **It cannot fully check the file.** Examples are compressed STEP (`.stpz`), STEP XML, Git
  LFS pointers, embedded binary data, Photoshop smart objects (rasterize them), large PSB
  files, monitor color profiles, and Photoshop data it does not recognize.

To look for other words too, such as an employer or nickname, add them to your local Git
configuration, which is never committed:

```sh
git config --add scrub.term "Initech"
```

### Checking files by hand

```sh
python .githooks/scrub.py --check cad/*.STEP icons/*   # report only
python .githooks/scrub.py path/to/file.psd             # scrub in place
```

### What it does not cover

- **What the picture shows.** The hook does not look at pixels, and it does not look for
  data hidden inside them.
- **Commit metadata.** Git records your name, email and time zone in every commit.
- **Other file types.** The hook ignores them. Native CAD files (`.SLDPRT`, `.SLDASM`)
  contain usernames and full paths. G-code contains the slicer version and time. JPEG and
  WebP images can contain camera details and location.
- **Names that identify you in ways it cannot know.** It prints the names it keeps (up to
  12), so read them.
- **The kind of CAD program.** Record order and number formatting still hint at which
  program wrote a STEP file, though not its version.
- **PMI.** Text in STEP dimensions, tolerances and annotations is blanked.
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
STEP file in `cad/` changes nothing except text and dates, and that every file already in
the repository is clean.
