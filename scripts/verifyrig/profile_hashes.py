"""sha256 of every shipped ``profiles/<harness>.yaml`` (line endings normalised to LF).

``vr verdict check`` refuses an installed kit default whose hash differs (design v0.7 §6): the
installed copy lives in the repository, and an edit to it would otherwise raise verifier strength.
``scripts/validate_kit.py`` checks that this table matches the files; when a profile changes on
purpose, copy the line it prints. Generated, not hand-edited.
"""

PROFILE_SHA256 = {
    "antigravity": "5c9e6d3b80a83ed860ef2f7aeea36b8bf33e4113d90984e8d96b322fe4d186d2",
    "claude-code": "9594b395609aeac5487a61e1200c7493866d9fa7589e1b2f78232ee4f37f4274",
    "codex": "903b5e7b3fee14900ebd67f66a9b8828c1dfea6ff2c2b91dc1d7fe85e9e90591",
    "generic": "b6540ca24f32062fc5dfa007e038d60bc591f5d572ef7d708fcb605a66e04cc2",
    "grok-build": "fe0f00dfd291e2c86a4c3e7005ec858a3586ccb8c06da2ae3c8589dc64b31fbb",
}
