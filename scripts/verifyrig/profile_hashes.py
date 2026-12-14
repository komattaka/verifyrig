"""sha256 of every shipped ``profiles/<harness>.yaml`` (line endings normalised to LF).

``vr verdict check`` refuses an installed kit default whose hash differs (design v0.7 §6): the
installed copy lives in the repository, and an edit to it would otherwise raise verifier strength.
``scripts/validate_kit.py`` checks that this table matches the files; when a profile changes on
purpose, copy the line it prints. Generated, not hand-edited.
"""

PROFILE_SHA256 = {
    "antigravity": "0603f9738c717c865aea85981b2470d8ea7f1aaacfc73f5441d7095428d5be62",
    "claude-code": "011dc4d4f16f4dbf5fda36220aa645436b7a27df0e717b7b797293a42519baf0",
    "codex": "a06f81c34bfc519b3ad990a999b1d7d7078050ee63e790feaa422675c2470fa6",
    "generic": "b0bad3b6be2575b0453da591528bb03743b85e9a44d22e558b12264ffb13c2ad",
    "grok-build": "ee3e67ba3650a9521ad8a56168ab46fb64bf76ef5e33bf0eff3e2576ff10b2b5",
}
