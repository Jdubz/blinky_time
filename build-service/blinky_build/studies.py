"""Tracker studies of a firmware commit (docs/DEV_LOOP.md, "Studies").

A study is the commit's own ``scripts/ci/tracker_study.sh OUT_DIR``: the harnesses, the test gate
and the study, the same script GitHub's tracker-study.yml runs. It gets the commit with its
history, the repo's branch heads (before_after builds its base from one) and the corpus's current
main, and its inputs as environment variables. What it leaves in OUT_DIR comes back as one
results.tar.gz.

The inputs go to a shell script, so each has its own narrow form here; which study names exist is
the script's business.
"""

import re

KIND = "study"
SCRIPT = "scripts/ci/tracker_study.sh"
CORPUS_BRANCH = "main"
TIMEOUT_S = 4 * 3600
RESULTS = "results.tar.gz"
MAX_RESULTS = 256 << 20

# request field -> (environment variable, its form)
INPUTS = {
    "study": ("STUDY", re.compile(r"[a-z0-9_]{1,40}")),
    "base": ("BASE", re.compile(r"(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,120}")),
    "fps": ("FPS", re.compile(r"[0-9]{1,3}(\.[0-9]{1,3})?")),
    "features": ("FEATURES", re.compile(r"[A-Za-z0-9_,]{0,400}")),
    "shifts": ("SHIFTS", re.compile(r"[0-9.,-]{1,100}")),
}


def parse(inputs):
    """``inputs`` checked: {field: text}, `study` required. Raises ValueError."""
    if not isinstance(inputs, dict) or "study" not in inputs:
        raise ValueError('inputs must be an object with at least "study"')
    extra = set(inputs) - set(INPUTS)
    if extra:
        raise ValueError(f"unknown inputs: {', '.join(sorted(map(str, extra)))}")
    for k, v in inputs.items():
        if not isinstance(v, str) or not INPUTS[k][1].fullmatch(v):
            raise ValueError(f"bad {k}: {str(v)[:80]!r}")
    return dict(inputs)


def environment(inputs):
    return {INPUTS[k][0]: v for k, v in parse(inputs).items()}
