"""Kick/snare labels from ADTOF, a published drum transcription model (#284).

ADTOF (Zehren et al., https://github.com/MZehren/ADTOF) is a CRNN trained on 359 h of real
music, transcribing five classes at 100 frames/s. It replaces the band-onset generator because
it classifies a hit by what the instrument is, not by which frequency band fired first. On the
drum label suite (drum_label_suite.py) it scores:
- synthetic kick F1 0.93 and snare F1 1.00, against 0.66 and 0.16 for the band generator;
- 0 snares labeled kicks, against 106 of 120;
- edm/ timing 0 ms against consensus, against +26 ms;
- edm/ phantom snares 0.2 %, against 14.6 %.

It runs through ADTOF-pytorch (https://github.com/xavriley/ADTOF-pytorch), a PyTorch port of
the Frame_RNN with the original weights, pinned below and installed, not vendored. The port, not
the TensorFlow original: TensorFlow has no CUDA build for the Spark's aarch64 GPU, so the
original would label on CPU (my-spark #1561); the port scores within ~0.2 % F-measure of it.
Provenance: the port's author intends MIT for its code (xavriley/ADTOF-pytorch#3); ADTOF's model
and weights are CC BY-NC-SA 4.0 (non-commercial, which blinky_time is). Labels made with it
carry that attribution in their `generator` field.

ADTOF labels the audio it is given: a full mix or a drum stem. Kick (GM 35), snare (38) and
hi-hat (42, weight 0, kept so the schema matches the band generator's) are written; toms and
cymbals are dropped. A kick and a snare at the same instant are both kept: unlike the band
generator, there is no cross-band leakage to merge away.

Two generators live here:
- ``label_file`` (``GENERATOR``, version 1): ADTOF's own picks, as edm/drums_adtof/ was made and the
  drum label suite scores.
- ``refined_labels`` (``generator_refined()``, version 2): the same model, its activations kept, re-picked
  and refined by blinky-corpus's ``blinky_scoring.adtof_refine`` (V2 automatically, everything else
  flagged; blinky-corpus docs/DRUM_LABEL_FINDINGS.md). It records the decoder that read the audio:
  training prep decodes with the same ``librosa.load``, and refuses labels whose decoder differs from
  its own (``check_decoder``), so labels and mel frames can't sit an encoder delay apart.
"""

from __future__ import annotations

import hashlib
import sys
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

ADTOF_PYTORCH = "adtof-pytorch @ git+https://github.com/xavriley/ADTOF-pytorch@85c192e78f716ea0b111cc8a5ee4a8f6a3a4f8a9"
WEIGHTS_SHA256 = "1bc986e596ec47ba0b44916f87cd4a39f0b2bec23596df3fb5d0e87749217320"
# The port's tuned per-class peak-picking thresholds, in its class order (BD, SD, TT, HH, CY).
THRESHOLDS = [0.22, 0.24, 0.32, 0.22, 0.30]
FPS = 100
CLASSES = {35: ("kick", 1.0), 38: ("snare", 1.0), 42: ("hihat", 0.0)}
MIN_RMS = 0.005  # as the band generator: below it, a stem is a failed separation
RMS_SR = 16000

GENERATOR: dict[str, Any] = {
    "algorithm": "adtof_frame_rnn",
    "version": 1,
    "params": {
        "package": ADTOF_PYTORCH,
        "weights_sha256": WEIGHTS_SHA256,
        "thresholds": THRESHOLDS,
        "fps": FPS,
        "classes": {str(k): v[0] for k, v in CLASSES.items()},
        "weights": {v[0]: v[1] for v in CLASSES.values()},
        "min_rms": MIN_RMS,
    },
    "attribution": "ADTOF, Zehren et al. (github.com/MZehren/ADTOF), CC BY-NC-SA 4.0",
}


@lru_cache(maxsize=1)
def _model() -> Any:
    """Load once per process. Refuse weights that aren't the pinned ones, and refuse a partial
    load: the port defaults to strict=False, which would label with a half-loaded model."""
    import torch
    from adtof_pytorch import (
        FRAME_RNN_THRESHOLDS,
        calculate_n_bins,
        create_frame_rnn_model,
        get_default_weights_path,
        load_pytorch_weights,
    )

    path = get_default_weights_path()
    if path is None:
        raise RuntimeError("adtof_pytorch ships no weights")
    got = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    if got != WEIGHTS_SHA256:
        raise RuntimeError(f"ADTOF weights {got[:12]} are not the pinned {WEIGHTS_SHA256[:12]}; "
                           f"install {ADTOF_PYTORCH}")
    if list(FRAME_RNN_THRESHOLDS) != THRESHOLDS:
        raise RuntimeError(f"adtof_pytorch's thresholds {FRAME_RNN_THRESHOLDS} != {THRESHOLDS}")
    model = create_frame_rnn_model(calculate_n_bins())
    model = load_pytorch_weights(model, path, strict=True)
    model.eval()
    # The port's library API leaves the model on the CPU (only its CLI moves it): on the Spark,
    # the GPU is the reason for running the port at all (my-spark #1561).
    import torch

    return model.to("cuda" if torch.cuda.is_available() else "cpu")


def label_file(path: Path) -> dict[str, Any]:
    """The labels for one audio file, in the kick_weighted schema."""
    import librosa
    import numpy as np
    import torch
    from adtof_pytorch import LABELS_5, PeakPicker, load_audio_for_model

    y, _ = librosa.load(str(path), sr=RMS_SR, mono=True)
    rms = float(np.sqrt(np.mean(y**2))) if len(y) else 0.0
    base = {"source": GENERATOR["algorithm"], "rms": rms, "weights": GENERATOR["params"]["weights"],
            "generator": GENERATOR}
    if rms < MIN_RMS:
        return {**base, "onsets": [], "kick_count": 0, "snare_count": 0, "hihat_count": 0,
                "total": 0, "skipped": True,
                "skip_reason": f"silent audio (RMS={rms:.6f} < {MIN_RMS})"}

    with torch.no_grad():
        model = _model()
        x = load_audio_for_model(str(path)).to(next(model.parameters()).device)
        act = model(x).cpu().numpy()
    peaks = PeakPicker(thresholds=THRESHOLDS, fps=FPS).pick(act, labels=LABELS_5)[0]
    onsets = sorted(
        ({"time": round(float(t), 4), "weight": CLASSES[p][1], "type": CLASSES[p][0]}
         for p, times in peaks.items() if p in CLASSES for t in times),
        key=lambda o: (o["time"], o["type"]),
    )
    counts = {k: sum(1 for o in onsets if o["type"] == k) for k in ("kick", "snare", "hihat")}
    return {**base, "onsets": onsets, "kick_count": counts["kick"],
            "snare_count": counts["snare"], "hihat_count": counts["hihat"], "total": len(onsets)}


# --- version 2: refined labels ------------------------------------------------------------------

CORPUS_ROOT = Path(__file__).resolve().parents[2] / "corpus"  # the submodule, in a checkout


def refine_module() -> Any:
    """blinky_scoring.adtof_refine: installed, bundled beside these scripts in a Spark job (the bundle
    root holds ``blinky_scoring/``), or from the corpus submodule in a checkout."""
    try:
        from blinky_scoring import adtof_refine
        return adtof_refine
    except ImportError:
        pass
    for root in (Path(__file__).resolve().parents[1], CORPUS_ROOT):
        if (root / "blinky_scoring" / "adtof_refine.py").is_file():
            sys.path.insert(0, str(root))
            from blinky_scoring import adtof_refine
            return adtof_refine
    raise ImportError(f"blinky_scoring.adtof_refine not found beside the scripts or in {CORPUS_ROOT}: "
                      "run `git submodule update --init corpus`")


def adapt_module() -> Any:
    """blinky_scoring.adtof_adapt (the training-label method, with its frozen model), found as
    refine_module() finds adtof_refine."""
    refine_module()  # puts the bundle root or the submodule on sys.path when needed
    from blinky_scoring import adtof_adapt
    return adtof_adapt


def decoder_identity() -> dict[str, Any]:
    """What turns an mp3 into samples here. librosa.load reads through soundfile (libsndfile's mpg123);
    the encoder delay it trims, or doesn't, is libsndfile's."""
    return dict(_decoder_identity())


@lru_cache(maxsize=1)
def _decoder_identity() -> tuple[tuple[str, str], ...]:
    import librosa
    import soundfile

    return (("function", "librosa.load"), ("librosa", librosa.__version__), ("soundfile", soundfile.__version__),
            ("libsndfile", soundfile.__libsndfile_version__))


def check_decoder(generator: dict[str, Any] | None, here: dict[str, Any] | None = None) -> None:
    """Raise if labels were made from audio decoded differently than this environment decodes it. Labels
    without a recorded decoder (version 1, the band generator) pass: they predate the record."""
    want = (generator or {}).get("decoder")
    if want is None:
        return
    got = here if here is not None else decoder_identity()
    if want != got:
        raise RuntimeError(f"labels were made with decoder {want}, this environment decodes with {got}: an "
                           "mp3 decoder that trims a different encoder delay shifts every label against the "
                           "features. Prepare in the image that labelled, or relabel.")


def generator_refined(refine: Any, decoder: dict[str, Any]) -> dict[str, Any]:
    """Version 4 (2026-12-29), for whole songs: kicks by the per-track teacher, fitted on the owner's 18
    complete reviews; snares by V2 on songs whose pattern passes the gate, else by the teacher
    (blinky_scoring.adtof_adapt.label(): the method that scores highest on those reviews); hats ADTOF's."""
    adapt = adapt_module()
    fitted = adapt.load_model()["fitted"]
    return {**GENERATOR, "version": 4,
            "refine": {"module": "blinky_scoring.adtof_refine", "version": refine.REFINE_VERSION,
                       "automatic": ["teacher (kicks, songs with a grid)", "V2 (snares, gated songs)",
                                     "teacher (snares, songs with a grid that fail the gate)"],
                       "adapt": {"module": "blinky_scoring.adtof_adapt", "version": adapt.ADAPT_VERSION,
                                 "model_fitted_on": fitted["on"], "model_fitted_at": fitted["at"],
                                 "audio_sr": adapt.SR},
                       "flags": ["pattern_break", "pattern_break_uncapped", "kick_pattern_break", "stem_missing"],
                       "picker": "adtof-pytorch NotePeakPickingProcessor (copied)", "fps": refine.FPS},
            "decoder": decoder}


def activations(path: Path) -> np.ndarray:
    """ADTOF's frame activations for one audio file: (frames, 5) at 100 fps, kick/snare/tom/hihat/cymbal."""
    import numpy as np
    import torch
    from adtof_pytorch import load_audio_for_model

    with torch.no_grad():
        model = _model()
        x = load_audio_for_model(str(path)).to(next(model.parameters()).device)
        act = model(x).squeeze(0).cpu().numpy()
    if act.shape[0] == 5 and act.shape[1] != 5:
        act = act.T
    if act.ndim != 2 or act.shape[1] != 5 or act.shape[0] == 0:
        raise RuntimeError(f"{path.name}: ADTOF returned activations shaped {act.shape}")
    return np.asarray(act, np.float32)


def stock_parity(act: np.ndarray, refine: Any) -> dict[str, list[int]]:
    """blinky_scoring's copy of the picker against adtof-pytorch's own, on the same activations:
    {class: [matched within 10 ms, port's count, copy's count]}."""
    import numpy as np
    from adtof_pytorch import LABELS_5, PeakPicker

    port = PeakPicker(thresholds=THRESHOLDS, fps=FPS).pick(act[None, ...], labels=LABELS_5)[0]
    copy = refine.stock(act)
    out = {}
    for c, midi in ((refine.KICK, 35), (refine.SNARE, 38), (refine.HIHAT, 42)):
        p = np.array(sorted(port.get(midi, [])), float)
        out[refine.CLASSES[c]] = [refine.match(p, copy[c], 0.010), len(p), len(copy[c])]
    return out


def refined_labels(path: Path, stem: Path | None = None) -> tuple[dict[str, Any], np.ndarray | None, np.ndarray | None]:
    """(kick_weighted-schema labels with the refinement record, the mix's activations, the stem's) for one
    audio file. stem: its drum stem, for the stem_missing flag. A silent file is skipped, as label_file
    skips it, with no activations."""
    import librosa
    import numpy as np

    refine = refine_module()
    gen = generator_refined(refine, decoder_identity())
    y, _ = librosa.load(str(path), sr=RMS_SR, mono=True)
    rms = float(np.sqrt(np.mean(y**2))) if len(y) else 0.0
    base = {"source": gen["algorithm"], "rms": rms, "weights": gen["params"]["weights"], "generator": gen}
    if rms < MIN_RMS:
        return ({**base, "onsets": [], "kick_count": 0, "snare_count": 0, "hihat_count": 0, "total": 0,
                 "skipped": True, "skip_reason": f"silent audio (RMS={rms:.6f} < {MIN_RMS})"}, None, None)
    act = activations(path)
    stem_act = activations(stem) if stem is not None else None
    adapt = adapt_module()
    y_adapt, _ = librosa.load(str(path), sr=adapt.SR, mono=True)  # the teacher's sound features
    r = adapt.label(act, y_adapt, stem_act)
    onsets = sorted(({"time": round(float(t), 4), "weight": CLASSES[m][1], "type": CLASSES[m][0]}
                     for m, name in ((35, "kick"), (38, "snare"), (42, "hihat")) for t in r["labels"][name]),
                    key=lambda o: (o["time"], o["type"]))
    counts = {k: sum(1 for o in onsets if o["type"] == k) for k in ("kick", "snare", "hihat")}
    doc = {**base, "onsets": onsets, "kick_count": counts["kick"], "snare_count": counts["snare"],
           "hihat_count": counts["hihat"], "total": len(onsets),
           "refinement": {"rule": r["rule"], "method": r["method"], "refine_version": r["refine_version"],
                          "adapt_version": r["adapt_version"], "gated": r["gated"],
                          "gate": r["gate"], "grid": r["grid"], "snare_slot_share": r.get("snare_slot_share"),
                          "v0_snare_count": int(len(r["v0_snare"])), "changed_share": r["changed_share"],
                          "changes": r["changes"], "flags": r["flags"]},
           "stock_parity": stock_parity(act, refine)}
    return doc, act, stem_act
