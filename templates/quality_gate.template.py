#!/usr/bin/env python3
"""verifyrig Layer 1 full gate shim (v0.5): the logic lives in scripts/verifyrig/gates.py.

Same as `python3 .verifyrig/scripts/vr.py gate --full`. Names below are re-exported for v0.4 callers.
"""

from __future__ import annotations

import sys
sys.dont_write_bytecode = True
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _scripts in (_HERE / "scripts", _HERE.parent / "scripts"):  # installed layout, then the kit checkout
    if (_scripts / "verifyrig" / "gates.py").is_file():
        sys.path.insert(0, str(_scripts))
        break
else:
    sys.exit("verifyrig: scripts/verifyrig/gates.py not found next to this shim; re-run the installer")

from verifyrig.gates import (  # noqa: E402,F401
    CheckResult, _ran_zero_tests, _resolve_command, _test_runner_kind, detect_test_weakening_in_diff,
    evaluate_gate, legacy_full_main as main,
)

if __name__ == "__main__":
    sys.exit(main())
