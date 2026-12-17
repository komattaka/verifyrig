"""sha256 of every shipped ``profiles/<harness>.yaml`` (line endings normalised to LF).

``vr verdict check`` refuses an installed kit default whose hash differs (design v0.7 §6): the
installed copy lives in the repository, and an edit to it would otherwise raise verifier strength.
``scripts/validate_kit.py`` checks that this table matches the files; when a profile changes on
purpose, copy the line it prints. Generated, not hand-edited.
"""

PROFILE_SHA256 = {
    "antigravity": "9c0e54ff12f7951dbbd2a41c0e72051ec0595577a4568162ca9334524d050824",
    "claude-code": "2c88db9f95e5476c5a6f3ba047a56d17fda69b36f8f2162fa2fa39fdcbda2331",
    "codex": "77add17cb9080afec1e1b3f3b20db4d26ebfc4267a7aff649dc0bea4a1d188b7",
    "generic": "ac49b5a1e749a92ddfc49dbe4396b49267d175a65c123e7b0f6bfd994e9bd1a0",
    "grok-build": "2559e6c3b2b71a936c90e073de3b85b32c690d892a5734a1c02f31deff24643a",
}
