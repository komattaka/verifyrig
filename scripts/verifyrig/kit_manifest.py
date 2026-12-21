"""Official kit file manifest and verified upgrade integrity checks (design v0.9).

Hashes every managed file installed under ``.verifyrig/`` (LF-normalized SHA-256).
To avoid a circular self-hash, the embedded ``KIT_FILES_SHA256`` table covers every
managed file except ``scripts/verifyrig/kit_manifest.py`` itself; external JSON exports
(``vr kit manifest --json`` -> ``vr kit verify --manifest FILE`` / ``vr ci --kit-manifest FILE``)
include ``scripts/verifyrig/kit_manifest.py`` as well so CI pins verify 100% of installed files.

Per-file exemption for downstream upgrades is strictly fail-closed:
- Activates ONLY when ``verify_installed`` passes with zero problems AND an active D16
  decision in ``.verifyrig/decisions.jsonl`` covers ``.verifyrig/scripts/verifyrig/kit_manifest.py``
  and binds ``core_tree_sha256:<digest>`` or ``kit_tree_sha256:<digest>``.
- NEVER exempts project-owned configuration (``profile.yaml``, ``gates.json``, ``decisions.jsonl``,
  ``quality_gate.py``, ``.gitignore``), root ``AGENTS.md``, or application code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import KIT_VERSION, decisions, patchid

MANIFEST_SCHEMA = "verifyrig/kit-manifest@1"
SELF_RELPATH = "scripts/verifyrig/kit_manifest.py"
MANAGED_SUBDIRS = ("profiles", "principles", "playbooks", "skills", "templates", "schemas", "adapters")
CORE_HELPER_SCRIPTS = ("preflight.py", "vr.py")
BENCH_HELPER_SCRIPTS = ("run_replay.py", "replay_report.py")
SYNC_HELPER_SCRIPTS = ("sync_models.py",)
OPTIONAL_HELPER_SCRIPTS = BENCH_HELPER_SCRIPTS + SYNC_HELPER_SCRIPTS
OPTIONAL_FILES = tuple(f"scripts/{name}" for name in OPTIONAL_HELPER_SCRIPTS)
SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})
SKIP_NAMES = frozenset({".DS_Store"})
NEVER_EXEMPT_PATHS = frozenset(
    {
        ".verifyrig/profile.yaml",
        ".verifyrig/gates.json",
        ".verifyrig/decisions.jsonl",
        ".verifyrig/quality_gate.py",
        ".verifyrig/.gitignore",
        "AGENTS.md",
    }
)
_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
_BEGIN_MARKER = "# BEGIN " + "GENERATED MANIFEST"
_END_MARKER = "# END " + "GENERATED MANIFEST"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = 3


class ManifestError(Exception):
    """Unreadable or invalid external manifest (exit 3)."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


# BEGIN GENERATED MANIFEST
CORE_FILES: Tuple[str, ...] = (
    'AGENTS.md',
    'adapters/README.md',
    'adapters/antigravity/README.md',
    'adapters/antigravity/agents/verifyrig-verifier.md',
    'adapters/antigravity/hooks.json',
    'adapters/antigravity/runner.json',
    'adapters/claude-code/README.md',
    'adapters/claude-code/agents/verifyrig-verifier.md',
    'adapters/claude-code/runner.json',
    'adapters/claude-code/settings.hooks.json',
    'adapters/codex/README.md',
    'adapters/codex/agents/verifyrig-verifier.toml',
    'adapters/codex/hooks.json',
    'adapters/codex/runner.json',
    'adapters/grok-build/README.md',
    'adapters/grok-build/agents/verifyrig-verifier.md',
    'adapters/grok-build/hooks.json',
    'adapters/grok-build/runner.json',
    'adapters/stop_hook.py',
    'index.md',
    'playbooks/bugfix.md',
    'playbooks/experiment.md',
    'playbooks/feature-light.md',
    'playbooks/feature-planned.md',
    'playbooks/investigate.md',
    'playbooks/refactor.md',
    'playbooks/ship.md',
    'principles/decision-trace-citation.md',
    'principles/escalation-ladder.md',
    'principles/explain-the-number.md',
    'principles/independent-verifier.md',
    'principles/ledger-precedence.md',
    'principles/minimal-surgical-diff.md',
    'principles/mutation-backed-tests.md',
    'principles/native-orchestrator-first.md',
    'principles/no-silent-fallback.md',
    'principles/no-test-weakening.md',
    'principles/parallel-scope-lease.md',
    'principles/prove-it-works.md',
    'profiles/antigravity.yaml',
    'profiles/claude-code.yaml',
    'profiles/codex.yaml',
    'profiles/generic.yaml',
    'profiles/grok-build.yaml',
    'schemas/decision.schema.json',
    'schemas/findings.schema.json',
    'schemas/routing-proposal.schema.json',
    'schemas/routing-telemetry.schema.json',
    'schemas/runner-attestation.schema.json',
    'schemas/verdict.schema.json',
    'scripts/preflight.py',
    'scripts/verifyrig/__init__.py',
    'scripts/verifyrig/decisions.py',
    'scripts/verifyrig/findings.py',
    'scripts/verifyrig/gates.py',
    'scripts/verifyrig/hooks.py',
    'scripts/verifyrig/jsonschema_lite.py',
    'scripts/verifyrig/ladder.py',
    'scripts/verifyrig/miniyaml.py',
    'scripts/verifyrig/patchid.py',
    'scripts/verifyrig/profile_hashes.py',
    'scripts/verifyrig/profiles.py',
    'scripts/verifyrig/revertcheck.py',
    'scripts/verifyrig/review.py',
    'scripts/verifyrig/routing.py',
    'scripts/verifyrig/routing_propose.py',
    'scripts/verifyrig/routing_report.py',
    'scripts/verifyrig/runner.py',
    'scripts/verifyrig/status.py',
    'scripts/verifyrig/verdict.py',
    'scripts/vr.py',
    'skills/arena/SKILL.md',
    'skills/blast-radius/SKILL.md',
    'skills/calibrate-routing/SKILL.md',
    'skills/clean-diff/SKILL.md',
    'skills/how-why/SKILL.md',
    'skills/promote-feedback/SKILL.md',
    'skills/trace-eval/SKILL.md',
    'skills/verify/SKILL.md',
    'templates/benchmark-arms.template.json',
    'templates/brief.md',
    'templates/ci/github-actions.verifyrig.yml',
    'templates/decision-ledger.md',
    'templates/eval-benchmark.template.md',
    'templates/onboarding-prompt.md',
    'templates/pre-commit.template.py',
    'templates/promote-feedback.template.md',
    'templates/quality_gate.template.py',
    'templates/verifier-brief.md',
)
KIT_FILES_SHA256: Dict[str, str] = {
    'AGENTS.md': '7e95cb3d44d66ae023fa46f3759b4135ff7fc544466bdb2a66f209c18d3c5e60',
    'adapters/README.md': 'b15e1ce0e25d141129e8da48c35deafcfeb5a3d9bd576e5c37c1a7e545fb0394',
    'adapters/antigravity/README.md': '6486d93be659f53d17e297fd7747ce738e132a61de5b925f0ec658e0d7063422',
    'adapters/antigravity/agents/verifyrig-verifier.md': '010392178110581933e5e8bb0fe586d37f4af1272bc425677f10dce33d0d494d',
    'adapters/antigravity/hooks.json': '7c090e2dd1ca59a2c1b7438cc85cf675a20ec7cf0da8dd78b6e0e8a8869e49ca',
    'adapters/antigravity/runner.json': '72c4d201ab09e8bf5cd685e198caa1ebb1d81ced2743be86a32f50ce5b871585',
    'adapters/claude-code/README.md': 'ebab5b70473c3f431a823b218da00aac4b057b50b7314b68dde78938cb27fd03',
    'adapters/claude-code/agents/verifyrig-verifier.md': '414ae8670748405b79ebeebaebe36440883bb8ad98f55d1f4320c96d364f98c2',
    'adapters/claude-code/runner.json': '513b85d98c4538db46ebce8c16574ca5302aac7b9a60799ab59a361845d89d73',
    'adapters/claude-code/settings.hooks.json': '47812bc944df6e0f19a6ccd3a658c65aee117c6c36f1e3f3b88c0a1273c4376d',
    'adapters/codex/README.md': 'ce3a9aea7748dbac07dd50ec027c117fbbe33dc8b414f292cb4583b8b5be202e',
    'adapters/codex/agents/verifyrig-verifier.toml': '1a4822592ebd52bd950a48fa439960e8f2e79f94cce39772957c50c7a877353b',
    'adapters/codex/hooks.json': 'b23501aa290518f38a010f560d19231605415d943a9f9784e8c4fa8f1f9fae87',
    'adapters/codex/runner.json': 'd61b31ca0076e7a0c20ce59bec38efbae1e930cde0a17507bf51fcdb11299f78',
    'adapters/grok-build/README.md': 'ab478745e86f278f50b38fe5fde8ba17226f8d1320a986b522bf072b1095649f',
    'adapters/grok-build/agents/verifyrig-verifier.md': '78b0120afe2d0df32a3012f9a09c1ca1600ceea633bddda883983be9568995e5',
    'adapters/grok-build/hooks.json': '872506936d8c1550679ea7f7358026cb8901022c43eabf662b5e54e86fd1e370',
    'adapters/grok-build/runner.json': '9eeac9349f97a755080bec554aade85394e6a665cd7bb90d0879a751ef0d44e3',
    'adapters/stop_hook.py': '31a89e061eaeb5382e73d5b6116fda4bdb1b04abfb308136657ddb0d44a69787',
    'index.md': 'a32ce5113ccf8caa6606e586e0ca7eb8ed2ff2c890ae4804ab5f6bb7e85c9715',
    'playbooks/bugfix.md': '66456d6c3a8853c08fb25e7d5ccbc0742c0be3df901fa40b00fdced8fe0f7e66',
    'playbooks/experiment.md': '60904911ff7cab0478b253cfca6610b049d45e0bbc861408218a36670799ed63',
    'playbooks/feature-light.md': '512c863d0a7f68428763de3fd58f39aeb11a8f631a96e36761b0135eb6689db8',
    'playbooks/feature-planned.md': '5ec0b3bb176dfedc848fa85941da93422467024de5927682027a22232ec7e677',
    'playbooks/investigate.md': '972cc14d543ae09891f5e5a7d5cb9f3b1292df683fbb1df498841166455d49ab',
    'playbooks/refactor.md': '91c6039a431892608b48b2f36702ec502b8722b96d168f7e6e87e62ac13ac6ed',
    'playbooks/ship.md': '97fff4768b74045cf0a8be5a34b03b29b1d9b63468f1d9a0f01b2d247ce2966b',
    'principles/decision-trace-citation.md': '948672d6cb7d3e12dd3043aa93dbac7025246989672c7ec532d172ad8d720e8e',
    'principles/escalation-ladder.md': '3b5afc490b2ed0136544e9959a370709b5d96273d69155e042cf1bf2b3454e70',
    'principles/explain-the-number.md': 'b0dee922a77936c822d09abd3ec3477f69e2fd2172963ddf3a2f63babf11a2c8',
    'principles/independent-verifier.md': 'cb18814c7aff5f5bcc929a09b827113ff6841319aab34fd9685751441495e01e',
    'principles/ledger-precedence.md': 'b5d8485ebce0d5a156415e4121aa5f51352aec640976b02a55e0d05c979dccd3',
    'principles/minimal-surgical-diff.md': '2814e123ecf21c6775a87d3de09b2d6c9148ec888b2a23639c455e280a8e9c91',
    'principles/mutation-backed-tests.md': '1965b917372d969e3e64ea84ae1d6f0df186b02a6ad01f0e2b0e0895270e978a',
    'principles/native-orchestrator-first.md': '1c5b08e34cd0e7ec4019f728a758e54a03bef1ecd837119c9c0ae0bfabb5e3c0',
    'principles/no-silent-fallback.md': 'e3871f30cd913758d751fd3e1f6b7d3f15149de00683e936d03a1e5e1223bf00',
    'principles/no-test-weakening.md': '24071ac713ed0d595c927ddcc52da0b81ac6966abc98345f5e3bf13ccbf1fdda',
    'principles/parallel-scope-lease.md': '8877c11ab158c2dea73776a921c5d458e1bb5d65d5b37ac2def6ef8e39570058',
    'principles/prove-it-works.md': '05308d47284e97ada37c33e50f2994eae07b9cc81d6c500f71745e7d879c2807',
    'profiles/antigravity.yaml': '5c9e6d3b80a83ed860ef2f7aeea36b8bf33e4113d90984e8d96b322fe4d186d2',
    'profiles/claude-code.yaml': '9594b395609aeac5487a61e1200c7493866d9fa7589e1b2f78232ee4f37f4274',
    'profiles/codex.yaml': '903b5e7b3fee14900ebd67f66a9b8828c1dfea6ff2c2b91dc1d7fe85e9e90591',
    'profiles/generic.yaml': 'b6540ca24f32062fc5dfa007e038d60bc591f5d572ef7d708fcb605a66e04cc2',
    'profiles/grok-build.yaml': 'fe0f00dfd291e2c86a4c3e7005ec858a3586ccb8c06da2ae3c8589dc64b31fbb',
    'schemas/decision.schema.json': '6198bb2ca493a4229d9bc4e55dacdbccc230d583f56d52813668a087a9d9ec24',
    'schemas/findings.schema.json': 'a29fa7a4cd9473fd1cb5cfa9e81b4e7034b48db41abc123cf87c01b03d3087dd',
    'schemas/routing-proposal.schema.json': 'df9e8ab50cbe27e25839d4691a8148f1a4644b41f531bee4625851511441e2e6',
    'schemas/routing-telemetry.schema.json': 'bb29384e9eb589fc320a022e6283f42978a438bcd2ff2d3cb7fa5911c85adbac',
    'schemas/runner-attestation.schema.json': '18f08678afad21a06c6f7b31516d462f1347a4fde9a9d8c73635b0cca25a443e',
    'schemas/verdict.schema.json': '17af076d3006a48b7c24708bd9b0420f16b352fee8842c3461eef82b8db83b86',
    'scripts/preflight.py': '3504010ba16944918a22e36b21ad1b3f70221636a049bcbfe7dd2327dc4d2389',
    'scripts/replay_report.py': '5692c91eab1485ce70752205d5f97ae9c72e7e6e24f0c7319d2c4d4378262941',
    'scripts/run_replay.py': '9076e6f9b385d0cc6a60e9c8d902b9420551a2acb8f564a159eee13b50ccc0f8',
    'scripts/sync_models.py': '5cb524ab0e9cf209cbdb3d82df3c458f89d3d6fd029ae898c2dc0e4935c353f8',
    'scripts/verifyrig/__init__.py': 'f14f429c3dffcd7b4ea10a5b1f64108ba00f8a9b1ff5050b619f88633a3a24c1',
    'scripts/verifyrig/decisions.py': 'c9fe074636a7d913fb638ca111c5ec9a649b5c7a0f2bb31d70579130b67f6079',
    'scripts/verifyrig/findings.py': '712fd868b8af5e5bb6d2621096920e6626ec93644628280df6bfb21def646888',
    'scripts/verifyrig/gates.py': 'cedfeeb73a4544187a8c7a676f886ae00bc94707311c23dcb5a8b3cc0794f0d5',
    'scripts/verifyrig/hooks.py': '86b128d8f1a6167ebe979bab5122d630b249b69d16ea367222b4f53bdd5dc081',
    'scripts/verifyrig/jsonschema_lite.py': '3d164ede1c56a30b1726717cb43b4a5c4d1aab8b70804141562b4060291a9638',
    'scripts/verifyrig/ladder.py': 'c872535a82effe6085e304d7b0996a16d068c473d0745fc461f631bb74370ab8',
    'scripts/verifyrig/miniyaml.py': 'ca0f84db23d6db4cbf927080697665ec6f4952d653e4ccd5eb4d96e33512e6f7',
    'scripts/verifyrig/patchid.py': 'a9ddc3700f8242a86cf51aa3af2c744c695326d49b589ab140a141226216a886',
    'scripts/verifyrig/profile_hashes.py': 'a1d9ca5208c861fcec04fc4303a823c4e673b4d56344f7601745929a7b10768f',
    'scripts/verifyrig/profiles.py': '7dcecb57fea1602abd295e8c8ce8cb59b864623ee843e0084b39e846faf67698',
    'scripts/verifyrig/revertcheck.py': '38d24da43a203e0a8f22b8629ef3552b804745cb7a3b965308612eaf7325474f',
    'scripts/verifyrig/review.py': '901d204f4eb0452a26e8b2669f959bc6426858711856721f96b9db830468d97d',
    'scripts/verifyrig/routing.py': '52ed504c1a5e86b1c0ac9b0810c3a2462f3697699ad52d3366b881e1aeb8174d',
    'scripts/verifyrig/routing_propose.py': 'dc6d5e7e02971b9a09cb53e50a8be346a0c08bd0f6976c0c3320097946a0db0e',
    'scripts/verifyrig/routing_report.py': '498cc0742215f4e64971244f10e0f8d179ac9c2ddc8a7ba8db12e56962630253',
    'scripts/verifyrig/runner.py': '906472dd99bf9b40d381e202d0d1fb702e6e8dc704c0473693fa70cf64061cd4',
    'scripts/verifyrig/status.py': '57c52ae66b2444d9442dfce306b04031a350855fb1ab45b0780c1a8e10ce4e4e',
    'scripts/verifyrig/verdict.py': 'df40cbfe2bcd0f6f481d2e785bc23ed02dbc124d10dadd8d2a46170750691d07',
    'scripts/vr.py': 'a192e3c11992e37f71d08f5c84b9027d3f902b3e7396384de15c95e586895006',
    'skills/arena/SKILL.md': '7c9bfc82f64ebd64fcd92d6eaea44efed79dcbed96195cd80379e11d1d6cb478',
    'skills/blast-radius/SKILL.md': '3553f84b8de843fa898cdb4906ed3d19ad6aa1e79d1168b6cb413bf1c2858342',
    'skills/calibrate-routing/SKILL.md': '2d0a7c474236a1112c20e111151c85827db8d8258853d71febae87d7a49f2d27',
    'skills/clean-diff/SKILL.md': 'a6bf28a4633e63d795ee3b7f9d1b314329f8d051386e9d2b696d5b225a0337ef',
    'skills/how-why/SKILL.md': 'fa0b40c2f28c3d455f931703156eb40ecc3fbbc856f117546bee1ce41bb3fde0',
    'skills/promote-feedback/SKILL.md': 'cdab17d2e83b95fe4b071033bfbd4f6515b937c0f79399b890152fc0f5a58cf6',
    'skills/trace-eval/SKILL.md': '9aab9043cc93a07d02215d0ecf8f4d52226715e70babac09c50ca61943a9bc8d',
    'skills/verify/SKILL.md': '6c5d5dd9a6aa26123210c44a70bb38855335cd7f4e451b41451f8fe152a3d072',
    'templates/benchmark-arms.template.json': '58ce8d79e7d863b4b78a2334e589fa0ce882202176386e5cfd3524fe0a027480',
    'templates/brief.md': 'e92663b521d62b605bda9147aa13cb7e746bb8eb16c7fb1845411942c7571efa',
    'templates/ci/github-actions.verifyrig.yml': 'bb7bb6a931e0e08dbe873d9c03780edc3e3c569ac7738c8704fe45d76ff47006',
    'templates/decision-ledger.md': 'c1a48760394bc78d45e87b23b180c5b61f9a57a6c4ba5619dfcf58eefceb8d94',
    'templates/eval-benchmark.template.md': '8bc5b0a9a487f4bc78c37e3fd32e6906d02c76fca9c9fde168e26fb1a4307cbb',
    'templates/onboarding-prompt.md': 'df187fc10019b1b1a2d4b6c28218cd3c3cb212645214ecc7ce6f63041293d184',
    'templates/pre-commit.template.py': '849f3949730ee358932db192ce9bde7648d046e5697e232b19c12ff199d7090c',
    'templates/promote-feedback.template.md': '8672d0652b7605ec7a7452540a430b0cbb77a71a21efe38e39f421c46414da9b',
    'templates/quality_gate.template.py': '406e3433355790a6233b2f6664c58a7f3f0f67f4cf11df49da9fb1e676549aef',
    'templates/verifier-brief.md': '5982856d5a941495b45b1fa4bf9c3f42d0667a9eda97e83c086ac467b7556cc8',
}
CORE_TREE_SHA256: str = '9ea5222dcc7c968fc369c67c384bc0ac7b4f98029dbb54747c3cee984db70671'
KIT_TREE_SHA256: str = '62fff69c2c6778392b587489854d664c1b6fd5dd6ba97a95f3e64ae889520088'
# END GENERATED MANIFEST


def file_digest(raw: bytes) -> str:
    """LF-normalized SHA-256 so Windows CRLF checkouts match POSIX LF deterministically."""
    normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(normalized).hexdigest()


def tree_digest(files: Mapping[str, str]) -> str:
    """Deterministic SHA-256 over a canonical ``{rel_path: sha256}`` map."""
    canonical = json.dumps(
        dict(sorted(files.items())),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _should_skip(path: Path) -> bool:
    if "__pycache__" in path.parts:
        return True
    if path.name in SKIP_NAMES:
        return True
    return path.suffix.lower() in SKIP_SUFFIXES


def collect_managed_files(kit_root: Path, *, include_self: bool = False) -> Tuple[Tuple[str, ...], Dict[str, str]]:
    """Return ``(core_files, {rel_path: sha256})`` directly from a kit or installed ``.verifyrig`` tree."""
    root = Path(kit_root).resolve()
    files: Dict[str, str] = {}
    core: List[str] = []

    def add(path: Path, *, is_core: bool) -> None:
        if not path.is_file() or _should_skip(path):
            return
        rel = path.relative_to(root).as_posix()
        if not include_self and rel == SELF_RELPATH:
            return
        files[rel] = file_digest(path.read_bytes())
        if is_core:
            core.append(rel)

    for top in ("AGENTS.md", "index.md"):
        add(root / top, is_core=True)

    for subdir in MANAGED_SUBDIRS:
        base = root / subdir
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not item.is_file() or _should_skip(item):
                continue
            if subdir == "templates" and item.name == "install_into_repo.py":
                continue
            if subdir == "adapters" and item.name == "trial_repo.py":
                continue
            add(item, is_core=True)

    for name in CORE_HELPER_SCRIPTS:
        add(root / "scripts" / name, is_core=True)

    for name in OPTIONAL_HELPER_SCRIPTS:
        add(root / "scripts" / name, is_core=False)

    pkg = root / "scripts" / "verifyrig"
    if pkg.is_dir():
        for item in sorted(pkg.rglob("*.py")):
            if _should_skip(item):
                continue
            add(item, is_core=True)

    return tuple(sorted(set(core))), dict(sorted(files.items()))


def compute_kit_manifest(kit_root: Path) -> Dict[str, Any]:
    """Compute the embedded manifest structure (excluding ``kit_manifest.py`` itself)."""
    core_files, files = collect_managed_files(kit_root, include_self=False)
    core_map = {p: files[p] for p in core_files if p in files}
    return {
        "core_files": core_files,
        "files": files,
        "core_tree_sha256": tree_digest(core_map),
        "kit_tree_sha256": tree_digest(files),
    }


def export_manifest(kit_root: Path) -> Dict[str, Any]:
    """Build an external JSON manifest document (including ``kit_manifest.py`` itself)."""
    embedded = compute_kit_manifest(kit_root)
    _, full_files = collect_managed_files(kit_root, include_self=True)
    return {
        "schema": MANIFEST_SCHEMA,
        "kit_version": KIT_VERSION,
        "core_tree_sha256": embedded["core_tree_sha256"],
        "kit_tree_sha256": embedded["kit_tree_sha256"],
        "core_files": list(embedded["core_files"]),
        "optional_files": list(OPTIONAL_FILES),
        "files": full_files,
    }


def render_manifest_block(kit_root: Path) -> str:
    """Render the generated Python constants block for ``scripts/verifyrig/kit_manifest.py``."""
    data = compute_kit_manifest(kit_root)
    lines = [_BEGIN_MARKER, "CORE_FILES: Tuple[str, ...] = ("]
    for rel in data["core_files"]:
        lines.append(f"    {rel!r},")
    lines.append(")")
    lines.append("KIT_FILES_SHA256: Dict[str, str] = {")
    for rel, digest in sorted(data["files"].items()):
        lines.append(f"    {rel!r}: {digest!r},")
    lines.append("}")
    lines.append(f"CORE_TREE_SHA256: str = {data['core_tree_sha256']!r}")
    lines.append(f"KIT_TREE_SHA256: str = {data['kit_tree_sha256']!r}")
    lines.append(_END_MARKER)
    return "\n".join(lines)


def update_manifest_file(kit_root: Path) -> bool:
    """Regenerate the generated block inside ``scripts/verifyrig/kit_manifest.py``. Returns True if changed."""
    target = Path(kit_root).resolve() / SELF_RELPATH
    original = target.read_text(encoding="utf-8")
    begin_line = "\n" + _BEGIN_MARKER + "\n"
    end_line = "\n" + _END_MARKER + "\n"
    start = original.find(begin_line)
    end = original.find(end_line, start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ManifestError(f"{SELF_RELPATH} is missing generated manifest markers")
    block = render_manifest_block(kit_root)
    updated = original[: start + 1] + block + original[end + len(end_line) - 1 :]
    if updated == original:
        return False
    with open(str(target), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(updated)
    return True


def _load_external_manifest(path: Path) -> Tuple[Tuple[str, ...], Tuple[str, ...], Dict[str, str]]:
    try:
        raw = path.read_bytes().decode("utf-8-sig")
        doc = json.loads(raw, parse_constant=decisions._reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"cannot read external manifest {path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"external manifest {path} must have schema {MANIFEST_SCHEMA!r}")
    files = doc.get("files")
    core_files = doc.get("core_files")
    opt_files = doc.get("optional_files", [])
    if not isinstance(files, dict) or not files:
        raise ManifestError(f"external manifest {path}: 'files' must be a non-empty object")
    if not isinstance(core_files, list) or not all(isinstance(p, str) and p for p in core_files):
        raise ManifestError(f"external manifest {path}: 'core_files' must be a list of non-empty strings")
    if not isinstance(opt_files, list) or not all(isinstance(p, str) and p for p in opt_files):
        raise ManifestError(f"external manifest {path}: 'optional_files' must be a list of strings")
    clean_files: Dict[str, str] = {}
    for k, v in files.items():
        if not isinstance(k, str) or not k or not isinstance(v, str) or not _HEX64.match(v):
            raise ManifestError(f"external manifest {path}: invalid file entry {k!r}")
        clean_files[k] = v
    for rel in core_files:
        if rel not in clean_files:
            raise ManifestError(f"external manifest {path}: core file {rel!r} missing from 'files'")
    required_core = list(core_files)
    if SELF_RELPATH in clean_files and SELF_RELPATH not in required_core:
        required_core.append(SELF_RELPATH)
    return tuple(sorted(set(required_core))), tuple(sorted(set(opt_files))), clean_files


def _is_managed_tree_rel(rel: str) -> bool:
    """True for files under managed subdirs or ``scripts/`` (excluding project-owned root files)."""
    if rel in ("AGENTS.md", "index.md"):
        return True
    top = rel.split("/", 1)[0]
    return top in MANAGED_SUBDIRS or top == "scripts"


def _verify_against_tree(
    repo_root: Path,
    head_tree: str,
    core_files: Sequence[str],
    expected_files: Mapping[str, str],
    allowed_set: set[str],
) -> List[str]:
    """Verify the exact git ``head_tree`` under ``.verifyrig/`` (eliminates index/worktree TOCTOU)."""
    proc = patchid._run(
        ["git", "ls-tree", "-r", "-z", head_tree, "--", ".verifyrig"],
        Path(repo_root),
        patchid._real_env(),
    )
    if proc.returncode != 0:
        return [f"cannot inspect .verifyrig/ in tree {head_tree[:12]}"]
    entries: Dict[str, Tuple[str, str]] = {}  # rel_under_vr -> (mode, oid)
    for rec in proc.stdout.split(b"\0"):
        if not rec:
            continue
        meta, _, raw_path = rec.partition(b"\t")
        if not raw_path:
            continue
        parts = meta.decode("ascii", "replace").split()
        if len(parts) < 3:
            continue
        mode, obj_type, oid = parts[0], parts[1], parts[2]
        full_rel = raw_path.decode("utf-8", "replace")
        if not full_rel.startswith(".verifyrig/"):
            continue
        rel = full_rel[len(".verifyrig/") :]
        if obj_type != "blob" and mode != "120000":
            continue
        entries[rel] = (mode, oid)

    problems: List[str] = []
    for rel in core_files:
        if rel not in entries:
            problems.append(f"missing core kit file in bound tree: .verifyrig/{rel}")
    for rel, (mode, oid) in sorted(entries.items()):
        if not _is_managed_tree_rel(rel):
            continue
        if _should_skip(Path(rel)):
            continue
        if mode == "120000":
            problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
            continue
        if rel not in allowed_set:
            problems.append(f"unexpected file in managed kit tree: .verifyrig/{rel}")
            continue
        if rel in expected_files:
            blob = patchid._run(["git", "cat-file", "blob", oid], Path(repo_root), patchid._real_env())
            if blob.returncode != 0:
                problems.append(f"cannot read .verifyrig/{rel} from git object database")
                continue
            actual = file_digest(blob.stdout)
            if actual != expected_files[rel]:
                problems.append(
                    f"hash mismatch for .verifyrig/{rel} (expected {expected_files[rel][:12]}, got {actual[:12]})"
                )
    return problems


def verify_installed(
    repo_root: Path,
    manifest_path: Optional[Path] = None,
    *,
    head_tree: Optional[str] = None,
) -> List[str]:
    """Verify installed ``.verifyrig/`` files against the embedded or external manifest.

    Returns a list of problem strings (empty list == verified clean). Raises ``ManifestError``
    when an external ``manifest_path`` is unreadable or malformed.
    """
    root = Path(repo_root).resolve()
    if manifest_path is not None:
        core_files, _opt_files, expected_files = _load_external_manifest(Path(manifest_path))
        allowed_set = set(expected_files)
    else:
        if not KIT_FILES_SHA256 or not CORE_FILES:
            return ["embedded kit manifest is empty; run `python scripts/validate_kit.py --update-manifest`"]
        core_files = CORE_FILES
        expected_files = KIT_FILES_SHA256
        allowed_set = set(expected_files) | {SELF_RELPATH}

    if head_tree is not None:
        return _verify_against_tree(root, head_tree, core_files, expected_files, allowed_set)

    vr_dir = root / ".verifyrig"
    if not vr_dir.is_dir():
        return [".verifyrig/ directory is missing"]

    problems: List[str] = []
    for rel in core_files:
        dst = vr_dir / rel
        if dst.is_symlink():
            problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
        elif not dst.is_file():
            problems.append(f"missing core kit file: .verifyrig/{rel}")

    seen_on_disk: set[str] = set()
    for top in ("AGENTS.md", "index.md"):
        p = vr_dir / top
        if p.exists() or p.is_symlink():
            seen_on_disk.add(top)
    for subdir in (*MANAGED_SUBDIRS, "scripts"):
        base = vr_dir / subdir
        if not base.exists() and not base.is_symlink():
            continue
        if base.is_symlink():
            problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{subdir}")
            continue
        for item in sorted(base.rglob("*")):
            if _should_skip(item):
                continue
            if item.is_symlink():
                rel = item.relative_to(vr_dir).as_posix()
                problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
                continue
            if item.is_file():
                seen_on_disk.add(item.relative_to(vr_dir).as_posix())

    for rel in sorted(seen_on_disk):
        if rel not in allowed_set:
            problems.append(f"unexpected file in managed kit tree: .verifyrig/{rel}")
            continue
        if rel in expected_files:
            dst = vr_dir / rel
            if dst.is_symlink() or not dst.is_file():
                continue  # already reported above
            try:
                actual = file_digest(dst.read_bytes())
            except OSError as exc:
                problems.append(f"cannot read .verifyrig/{rel}: {exc.strerror or exc}")
                continue
            if actual != expected_files[rel]:
                problems.append(
                    f"hash mismatch for .verifyrig/{rel} (expected {expected_files[rel][:12]}, got {actual[:12]})"
                )
    return problems


def approved_upgrade_decision(
    repo_root: Path,
    now: Optional[datetime] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Find an active D16 decision approving the installed ``CORE_TREE_SHA256`` or ``KIT_TREE_SHA256``."""
    if not CORE_TREE_SHA256 or not KIT_TREE_SHA256:
        return None, "embedded kit tree digest is missing"
    try:
        store = decisions.load_store(Path(repo_root))
    except (decisions.StoreError, decisions.DecisionError) as exc:
        return None, f"cannot verify D16 upgrade decision ({exc})"
    at = now or decisions.utc_now()
    tokens = (f"core_tree_sha256:{CORE_TREE_SHA256}", f"kit_tree_sha256:{KIT_TREE_SHA256}")
    target_path = f".verifyrig/{SELF_RELPATH}"
    # Iterate newest-first so the latest active approval wins deterministically.
    for rec in reversed(decisions.active_records(store.records, at)):
        if not decisions.scope_matches(rec, target_path):
            continue
        stmt = str(rec.get("statement") or "").lower()
        if any(tok in stmt for tok in tokens):
            return str(rec["id"]), None
    return (
        None,
        f"no active D16 decision covering {target_path} binds core_tree_sha256:{CORE_TREE_SHA256} "
        f"or kit_tree_sha256:{KIT_TREE_SHA256}",
    )


def verified_upgrade_exempt_paths(
    repo_root: Path,
    diff_paths: Sequence[str],
    *,
    head_tree: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[List[str], Optional[str], List[str]]:
    """Return ``(exempt_paths, decision_id, reasons)`` for per-file verified kit upgrade exemption.

    Fail-closed: returns empty ``exempt_paths`` whenever manifest verification fails or no active
    D16 decision approves the installed kit digest. Project-owned files and app code are NEVER exempt.
    """
    if not any(p.startswith(".verifyrig/") for p in diff_paths):
        return [], None, []
    problems = verify_installed(repo_root, head_tree=head_tree)
    if problems:
        return [], None, problems
    dec_id, dec_err = approved_upgrade_decision(repo_root, now=now)
    if dec_id is None:
        return [], None, [dec_err or "no active D16 kit upgrade decision"]
    managed = {f".verifyrig/{rel}" for rel in KIT_FILES_SHA256} | {f".verifyrig/{SELF_RELPATH}"}
    managed -= NEVER_EXEMPT_PATHS
    exempt = [p for p in diff_paths if p in managed]
    return exempt, dec_id, []


def _kit_source_for_export(cwd: Path) -> Path:
    """Choose ``.verifyrig/`` inside a repo when installed, else the kit repo root itself."""
    try:
        root = patchid.repo_toplevel(cwd)
    except patchid.PatchIdError:
        root = Path(cwd).resolve()
    if (root / ".verifyrig" / SELF_RELPATH).is_file():
        return root / ".verifyrig"
    if (root / SELF_RELPATH).is_file():
        return root
    raise ManifestError(f"cannot locate verifyrig files under {root}")


def run(cwd: Path, args: Any) -> int:
    """Dispatch ``vr kit <verify|manifest>``."""
    cmd = getattr(args, "kit_command", None)
    if cmd == "manifest":
        try:
            src = _kit_source_for_export(cwd)
            doc = export_manifest(src)
        except ManifestError as exc:
            sys.stderr.write(f"vr kit manifest: config error: {exc.message}\n")
            return EXIT_CONFIG
        rendered = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
        out = getattr(args, "out", None)
        if out is not None:
            out_path = Path(out)
            if not out_path.is_absolute():
                out_path = Path(cwd) / out_path
            try:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with open(str(out_path), "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(rendered)
            except OSError as exc:
                sys.stderr.write(f"vr kit manifest: config error: cannot write {out_path}: {exc.strerror or exc}\n")
                return EXIT_CONFIG
        if getattr(args, "json", False) or out is None:
            if getattr(args, "json", False):
                sys.stdout.write(rendered)
            else:
                print(f"kit_version: {doc['kit_version']}")
                print(f"core_tree_sha256: {doc['core_tree_sha256']}")
                print(f"kit_tree_sha256: {doc['kit_tree_sha256']}")
                print(f"files: {len(doc['files'])} ({len(doc['core_files'])} core)")
        return EXIT_OK

    if cmd == "verify":
        try:
            root = patchid.repo_toplevel(cwd)
            mpath = Path(args.manifest) if getattr(args, "manifest", None) else None
            if mpath is not None and not mpath.is_absolute():
                mpath = Path(cwd) / mpath
            problems = verify_installed(root, manifest_path=mpath)
        except (patchid.PatchIdError, ManifestError) as exc:
            sys.stderr.write(f"vr kit verify: config error: {getattr(exc, 'message', exc)}\n")
            return EXIT_CONFIG
        dec_id, dec_err = approved_upgrade_decision(root) if not problems else (None, None)
        payload = {
            "ok": len(problems) == 0,
            "kit_version": KIT_VERSION,
            "core_tree_sha256": CORE_TREE_SHA256,
            "kit_tree_sha256": KIT_TREE_SHA256,
            "approved_decision": dec_id,
            "approval_note": dec_err,
            "problems": problems,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
        elif problems:
            print(f"kit verify: INCONCLUSIVE ({len(problems)} problem(s))")
            for p in problems:
                print(f"  - {p}")
        else:
            note = f"D16 approved ({dec_id})" if dec_id else f"no D16 upgrade approval ({dec_err})"
            print(
                f"kit verify: PASS (core_tree_sha256={CORE_TREE_SHA256[:12]}, "
                f"kit_tree_sha256={KIT_TREE_SHA256[:12]}; {note})"
            )
        return EXIT_OK if not problems else EXIT_INCONCLUSIVE

    sys.stderr.write(f"vr kit: unknown subcommand {cmd!r}\n")
    return EXIT_CONFIG
