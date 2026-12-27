"""Code shared by the scrubbers for each file format."""

import re

IDENTITY_PATTERNS = (
    ("a file path", re.compile(r"[A-Za-z]:[\\/]|\\\\\w|/(?:home|Users|mnt|media|Volumes)/")),
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+\.\w")),
    ("a URL", re.compile(r"\w://|\bwww\.", re.I)),
)


class ScrubError(Exception):
    """The file cannot be shown to be clean, so it must not be committed."""


class Result:
    def __init__(self, data, names, removed):
        self.data = data        # scrubbed bytes
        self.names = names      # names of parts or layers that were kept
        self.removed = removed  # descriptions of what was dropped


def find_identity(text, terms, patterns=IDENTITY_PATTERNS):
    """Return a description of the first identifying thing in text, or None."""
    for label, pattern in patterns:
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
