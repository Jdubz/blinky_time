"""Shared audio processing utilities for the ML training pipeline.

Single source of truth for the firmware-matching mel spectrogram computation.
Both GPU (torch) and CPU (numpy) implementations are provided here to avoid
duplication across scripts.

Firmware pipeline (SharedSpectralAnalysis::getRawMelBands):
  - 16 kHz sample rate, int16 / 32768
  - Hamming window (alpha=0.54, symmetric)
  - FFT-256, hop-256 (no overlap); bins 0..127 (Nyquist dropped)
  - Spectral noise subtraction (Martin 2001 min-statistics) only when enabled
    (off by default on both sides: firmware noiseest=0, base.yaml enabled: false)
  - 50 mel bands from the firmware's integer table MEL_BANDS[] (not an HTK
    filterbank), each a weighted average of its bins
  - band energy < 1e-6 -> 0, else 10*log10(x + 1e-7), mapped [-60, 0] dB -> [0, 1]
  - NO compressor or whitening (raw mel path for NN input)

The table and the arithmetic live in spec/mel_frontend_v1.json (scripts/mel_frontend.py);
analysis/test_mel_parity.py checks them against the spec's golden vectors (the firmware's
own output) in CI (#295); blinky-firmware checks its side against its copy of the spec.
"""

from __future__ import annotations

import os
import re

import numpy as np


# ---- Firmware audio constants (must match SharedSpectralAnalysis.h) ----
SAMPLE_RATE = 16000
N_FFT = 256
HOP_LENGTH = 256
N_MELS = 50
FMIN = 30
FMAX = 8000
FRAME_RATE = SAMPLE_RATE / HOP_LENGTH  # 62.5 Hz
LOG_EPSILON = 1e-7   # Matches firmware (1e-7 avoids ARM Cortex-M4 denormals)
SILENCE_THRESHOLD = 1e-6  # Firmware: band energy below this is exactly 0, before the log

# `audio.mel_filterbank` in a config. Only the firmware's table matches what the NN runs on;
# the librosa filterbank (every model through v36) is kept so historical runs reproduce.
MEL_FILTERBANKS = ("firmware_table", "librosa_htk")


def build_mel_filterbank_np() -> np.ndarray:
    """The firmware's mel filterbank (CPU). Shape: (n_mels, n_fft//2 + 1).

    Built from the firmware's own table (spec/mel_frontend_v1.json), each row divided by
    its weight sum, so ``mel_fb @ magnitudes`` is the firmware's
    ``sum(mag*weight) / sum(weight)``.
    """
    from scripts.mel_frontend import filterbank
    return filterbank().astype(np.float32)


def _check_firmware_table_cfg(audio_cfg: dict) -> None:
    from scripts.mel_frontend import load_spec
    spec = load_spec()
    want = {k: spec[k] for k in ("sample_rate", "n_fft", "n_mels", "fmin", "fmax")}
    got = {k: audio_cfg.get(k) for k in want}
    if any(float(got[k]) != float(want[k]) for k in want):
        raise ValueError(
            f"mel_filterbank 'firmware_table' exists only for {want}; this config has {got}. "
            f"The firmware runs that table, so a model on other mel settings can't deploy. "
            f"To reproduce a historical run, set audio.mel_filterbank: librosa_htk.")


def check_mel_filterbank_cfg(cfg: dict) -> str:
    """The config's `audio.mel_filterbank`, refused loudly if unknown or if it names the
    firmware table for mel settings the table wasn't built for."""
    kind = cfg["audio"].get("mel_filterbank")
    if kind not in MEL_FILTERBANKS:
        raise ValueError(f"audio.mel_filterbank must be one of {MEL_FILTERBANKS}, got {kind!r}")
    if kind == "firmware_table":
        _check_firmware_table_cfg(cfg["audio"])
    return kind


def build_mel_filterbank_torch(cfg: dict, device) -> "torch.Tensor":
    """Build mel filterbank as torch tensor on device. Shape: (n_mels, n_fft//2 + 1).

    ``audio.mel_filterbank`` picks it: ``firmware_table`` (the firmware's own table, what
    the NN runs on) or ``librosa_htk`` (the HTK approximation every model through v36 was
    trained on; up to 0.30 apart per weight, #295). Both are weighted averages, matching
    firmware ``computeMelBandsFrom()``.
    """
    kind = check_mel_filterbank_cfg(cfg)  # before importing torch, so it is testable without it
    import torch

    if kind == "firmware_table":
        from scripts.mel_frontend import filterbank
        fb = filterbank(n_freqs=cfg["audio"]["n_fft"] // 2 + 1).astype(np.float32)
        return torch.from_numpy(fb).to(device)

    import librosa
    mel_basis = librosa.filters.mel(
        sr=cfg["audio"]["sample_rate"],
        n_fft=cfg["audio"]["n_fft"],
        n_mels=cfg["audio"]["n_mels"],
        fmin=cfg["audio"]["fmin"],
        fmax=cfg["audio"]["fmax"],
        htk=True, norm=None,
    ).astype(np.float32)
    # Normalize: divide each band's weights by their sum → weighted average
    # Matches firmware SharedSpectralAnalysis::computeMelBandsFrom() which
    # computes sum(mag*weight)/sum(weight), not just sum(mag*weight).
    row_sums = mel_basis.sum(axis=1, keepdims=True)
    row_sums = np.maximum(row_sums, 1e-10)
    mel_basis /= row_sums
    return torch.from_numpy(mel_basis).to(device)


def apply_spectral_noise_subtraction(magnitudes: np.ndarray,
                                      smooth_alpha: float = 0.92,
                                      release_factor: float = 0.999,
                                      oversubtract: float = 1.5,
                                      floor_ratio: float = 0.02) -> np.ndarray:
    """Minimum-statistics noise estimation + spectral subtraction (Martin 2001).

    Mirrors firmware SharedSpectralAnalysis::estimateAndSubtractNoise().
    Per-bin smoothed power tracking -> running minimum -> oversubtraction.
    Applied to FFT magnitudes before mel projection.

    Args:
        magnitudes: (n_freqs, n_frames) FFT magnitude array
        smooth_alpha: power smoothing EMA coefficient (0.9-0.99)
        release_factor: noise floor release rate (0.99-0.9999)
        oversubtract: oversubtraction factor (1.0-3.0)
        floor_ratio: spectral floor as fraction of original (prevents zero-out)

    Returns: (n_freqs, n_frames) noise-subtracted magnitudes
    """
    mags = magnitudes.copy()
    n_freqs, n_frames = mags.shape

    # State arrays — skip DC bin 0 (matching firmware)
    smoothed_power = np.zeros(n_freqs - 1, dtype=np.float32)
    noise_floor_est = np.zeros(n_freqs - 1, dtype=np.float32)

    for t in range(n_frames):
        mag = mags[1:, t]
        power = mag * mag

        # Smooth power estimate (EMA)
        smoothed_power[:] = smooth_alpha * smoothed_power + (1.0 - smooth_alpha) * power

        # Noise floor: instant attack to new minimums, exponential release
        new_min = (smoothed_power < noise_floor_est) | (noise_floor_est == 0.0)
        noise_floor_est[:] = np.where(
            new_min,
            smoothed_power,
            release_factor * noise_floor_est + (1.0 - release_factor) * smoothed_power,
        )

        # Spectral subtraction
        noise_mag = oversubtract * np.sqrt(noise_floor_est)
        floor = floor_ratio * mag
        clean = mag - noise_mag
        mags[1:, t] = np.maximum(clean, floor)

    return mags


def firmware_mel_spectrogram_torch(audio: "torch.Tensor", cfg: dict,
                                   mel_fb: "torch.Tensor",
                                   window: "torch.Tensor") -> np.ndarray:
    """Compute mel spectrogram matching firmware (GPU-accelerated torch).

    Chunks audio longer than 480,000 samples (30 s at 16 kHz) to avoid CUDA OOM.

    Args:
        audio: (samples,) tensor on GPU/CPU
        cfg: config dict with audio section
        mel_fb: precomputed mel filterbank (n_mels, n_freqs) on same device
        window: precomputed Hamming window on same device

    Returns: (n_frames, n_mels) numpy array with values in [0, 1].
    """
    import torch

    n_fft = cfg["audio"]["n_fft"]
    hop_length = cfg["audio"]["hop_length"]

    # Guard: audio must be at least n_fft samples for STFT.
    # Short/corrupt files (some LOFI mp3s decode to < 256 samples) would crash torch.stft.
    if len(audio) < n_fft:
        raise ValueError(
            f"Audio too short for STFT: {len(audio)} samples < n_fft={n_fft}"
        )

    # Chunk long audio to avoid GPU OOM. 30s at 16kHz = 480K samples.
    # STFT of 480K samples needs ~75 MB GPU; safe even when augmentation
    # variants consume most of the 10 GB GPU memory.
    # Note: chunk boundaries lose n_fft samples of context (16ms at 16kHz).
    # Acceptable for training data; not suitable for frame-exact evaluation.
    # Each chunk's magnitudes are moved to CPU immediately to avoid accumulating
    # GPU memory — torch.cat on GPU with many chunks caused OOM on long tracks.
    max_samples = 480_000  # 30s at 16kHz
    if len(audio) > max_samples:
        chunks = []
        for start in range(0, len(audio), max_samples):
            chunk = audio[start:start + max_samples]
            if len(chunk) < n_fft:
                break  # Last chunk too short for STFT, discard
            stft = torch.stft(chunk, n_fft=n_fft, hop_length=hop_length,
                              window=window, center=False, return_complex=True)
            chunks.append(stft.abs().cpu())
        magnitudes = torch.cat(chunks, dim=1).to(audio.device)
    else:
        stft = torch.stft(audio, n_fft=n_fft, hop_length=hop_length,
                          window=window, center=False, return_complex=True)
        magnitudes = stft.abs()  # (n_freqs, n_frames)

    # Spectral noise subtraction (v56, Martin 2001 min-statistics)
    ns_cfg = cfg.get("audio", {}).get("noise_subtraction", {})
    if ns_cfg.get("enabled", False):
        mags_np = magnitudes.cpu().numpy()
        mags_np = apply_spectral_noise_subtraction(
            mags_np,
            smooth_alpha=ns_cfg.get("smooth_alpha", 0.92),
            release_factor=ns_cfg.get("release_factor", 0.999),
            oversubtract=ns_cfg.get("oversubtract", 1.5),
            floor_ratio=ns_cfg.get("floor_ratio", 0.02),
        )
        magnitudes = torch.from_numpy(mags_np).to(magnitudes.device)

    mel_spec = mel_fb @ magnitudes  # (n_mels, n_frames)

    use_pcen = cfg.get("features", {}).get("use_pcen", False)
    if use_pcen:
        # PCEN requires causal frame-by-frame IIR — run on CPU numpy
        mel_np = mel_spec.T.cpu().numpy()  # (n_frames, n_mels)
        pcen_cfg = cfg.get("audio", {}).get("pcen", {})
        return pcen_transform(mel_np,
                              s=pcen_cfg.get("s", PCEN_S),
                              delta=pcen_cfg.get("delta", PCEN_DELTA),
                              eps=pcen_cfg.get("eps", PCEN_EPS),
                              norm=pcen_cfg.get("norm", PCEN_NORM))
    else:
        log_eps = cfg.get("audio", {}).get("log_epsilon", LOG_EPSILON)
        db_range = float(cfg.get("audio", {}).get("mel_db_range", 60))
        log_mel = 10.0 * torch.log10(mel_spec + log_eps)
        log_mel = (log_mel + db_range) / db_range
        log_mel = log_mel.clamp(0.0, 1.0)
        log_mel = torch.where(mel_spec < SILENCE_THRESHOLD, torch.zeros_like(log_mel), log_mel)
        return log_mel.T.cpu().numpy()  # (n_frames, n_mels)


def firmware_mel_spectrogram_np(audio: np.ndarray,
                                noise_subtraction: bool = False,
                                use_pcen: bool = False,
                                mel_db_range: float = 60.0) -> np.ndarray:
    """Compute mel spectrogram matching firmware (CPU-only numpy).

    For use in calibration scripts and tools that don't need GPU or config.

    Args:
        audio: mono audio samples at 16 kHz
        noise_subtraction: if True, apply min-statistics noise subtraction
        use_pcen: if True, use PCEN instead of log compression
        mel_db_range: log-mel dB range (must match firmware MEL_DB_RANGE, default 60)

    Returns: (n_frames, n_mels) numpy array with values in [0, 1].
    """
    from scipy.signal.windows import hamming

    window = hamming(N_FFT, sym=True).astype(np.float32)
    mel_fb = build_mel_filterbank_np()

    n_frames = len(audio) // HOP_LENGTH

    if noise_subtraction:
        # Build full magnitude spectrogram, apply noise subtraction, then mel
        n_freqs = N_FFT // 2 + 1
        all_mags = np.zeros((n_freqs, n_frames), dtype=np.float32)
        for i in range(n_frames):
            frame = audio[i * HOP_LENGTH:(i * HOP_LENGTH) + N_FFT]
            if len(frame) < N_FFT:
                break
            windowed = frame * window
            all_mags[:, i] = np.abs(np.fft.rfft(windowed))
        all_mags = apply_spectral_noise_subtraction(all_mags)
        mel_spec = mel_fb @ all_mags  # (n_mels, n_frames)
        if use_pcen:
            return pcen_transform(mel_spec.T)
        log_mel = 10.0 * np.log10(mel_spec + LOG_EPSILON)
        log_mel = np.clip((log_mel + mel_db_range) / mel_db_range, 0.0, 1.0)
        return np.where(mel_spec < SILENCE_THRESHOLD, 0.0, log_mel).T

    # Build mel spectrogram frame by frame
    n_freqs = N_FFT // 2 + 1
    all_mags = np.zeros((n_freqs, n_frames), dtype=np.float32)
    for i in range(n_frames):
        frame = audio[i * HOP_LENGTH:(i * HOP_LENGTH) + N_FFT]
        if len(frame) < N_FFT:
            break
        windowed = frame * window
        all_mags[:, i] = np.abs(np.fft.rfft(windowed))

    mel_spec = mel_fb @ all_mags  # (n_mels, n_frames)
    if use_pcen:
        return pcen_transform(mel_spec.T)
    log_mel = 10.0 * np.log10(mel_spec + LOG_EPSILON)
    log_mel = np.clip((log_mel + mel_db_range) / mel_db_range, 0.0, 1.0)
    return np.where(mel_spec < SILENCE_THRESHOLD, 0.0, log_mel).T


# ---- PCEN constants (must match firmware SharedSpectralAnalysis) ----
PCEN_S = 0.025       # IIR smoother coefficient (~0.64s time constant at 62.5 Hz)
PCEN_DELTA = 2.0     # Stabilizer bias
PCEN_EPS = 1e-6      # Numerical floor
PCEN_NORM = 4.0      # Output normalization divisor


def pcen_transform(mel_linear: np.ndarray,
                   s: float = PCEN_S,
                   delta: float = PCEN_DELTA,
                   eps: float = PCEN_EPS,
                   norm: float = PCEN_NORM) -> np.ndarray:
    """Per-Channel Energy Normalization (Lostanlen & Salamon 2019).

    Replaces log compression with adaptive gain normalization. Processes
    frames causally (matching firmware order). More robust to mic gain
    and room variation than static log compression.

    With alpha=1.0 and r=0.5, the formula simplifies to:
      M[f,t] = s * E + (1-s) * M[f,t-1]   (IIR smoother)
      P[f,t] = sqrt(E/(eps+M) + delta) - sqrt(delta)

    Args:
        mel_linear: (n_frames, n_mels) raw mel energies (linear, NOT log-compressed)

    Returns: (n_frames, n_mels) PCEN-normalized values clipped to [0, 1].
    """
    n_frames, n_mels = mel_linear.shape
    out = np.zeros_like(mel_linear)
    sqrt_delta = np.sqrt(delta)

    # Initialize IIR state from first frame (avoids startup transient)
    M = mel_linear[0].copy()

    for t in range(n_frames):
        E = mel_linear[t]
        M = s * E + (1.0 - s) * M
        agc = E / (eps + M)
        out[t] = np.sqrt(agc + delta) - sqrt_delta

    # Normalize to [0, 1]
    return np.clip(out / norm, 0.0, 1.0)


def load_config(config_path: str) -> dict:
    """Load a YAML config file, merging with base.yaml if present.

    Model configs (default.yaml, wider_rf.yaml) only contain overrides.
    base.yaml in the same directory provides shared audio/training/data settings.
    The model config's values take precedence over base.yaml on conflict.
    """
    import yaml
    from pathlib import Path

    config_dir = Path(config_path).parent
    base_path = config_dir / "base.yaml"

    # Start with base config if it exists
    if base_path.exists() and Path(config_path).name != "base.yaml":
        with open(base_path) as f:
            cfg = yaml.safe_load(f) or {}
    else:
        cfg = {}

    # Merge model-specific overrides
    with open(config_path) as f:
        overrides = yaml.safe_load(f) or {}

    _deep_merge(cfg, overrides)
    return expand_roots(cfg)


# Storage roots in config paths (#286). Configs name `${BLINKY_DATA}` (warm
# tier: audio corpora, labels, RIR, noise) and `${BLINKY_WORK}` (hot tier:
# prepared tensors, mel cache, outputs) instead of one machine's mounts; set
# them to wherever a local copy lives. There are no defaults: the old build-host
# layout they once fell back to is gone from every machine (docs/ML_STORAGE_LAYOUT.md),
# so an unset root fails here, naming the variable, instead of as a missing file
# under a dead mount much later. On the Spark, spark_entry.py sets both.
STORAGE_ROOTS = {
    "BLINKY_DATA": "audio corpora, labels, RIR and noise (on the Spark: the corpus input)",
    "BLINKY_WORK": "prepared tensors, mel cache and outputs (on the Spark: the checkpoint dir's work/)",
}
_ROOT_REF = re.compile(r"\$\{([^}]*)\}")


class StorageRootUnset(RuntimeError):
    """A storage root a config or script needs isn't set in the environment."""


def storage_root(name: str) -> str:
    """The value of a storage root, from the environment. Unset or empty raises
    StorageRootUnset naming the variable: there is no default (see STORAGE_ROOTS)."""
    if name not in STORAGE_ROOTS:
        raise ValueError(f"unknown storage root ${{{name}}}; known: {sorted(STORAGE_ROOTS)}")
    value = os.environ.get(name, "")
    if not value:
        raise StorageRootUnset(
            f"${name} is unset: set it to the directory holding {STORAGE_ROOTS[name]}. "
            "There is no default; the old build-host layout is retired (docs/ML_STORAGE_LAYOUT.md)"
        )
    return value.rstrip("/") or "/"


def expand_roots(obj):
    """Expand `${BLINKY_DATA}` / `${BLINKY_WORK}` in every string of a config.

    Any other `${...}` is an error (a typo would otherwise become a literal
    directory name and a confusing missing-file failure much later), and so is
    a root that isn't set (StorageRootUnset, naming it).
    """
    if isinstance(obj, dict):
        return {k: expand_roots(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [expand_roots(v) for v in obj]
    if isinstance(obj, str) and "${" in obj:
        return _ROOT_REF.sub(lambda m: storage_root(m.group(1)), obj)
    return obj


def root_path(value: str):
    """An argparse `type` for a path that may name a storage root
    (`default="${BLINKY_DATA}/labels/onsets_consensus"`). argparse converts a string
    default only when the option isn't given, so an unset root stops the script, naming
    the option and the variable, only when its default is actually used."""
    import argparse
    from pathlib import Path

    try:
        return Path(expand_roots(value))
    except StorageRootUnset as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _deep_merge(base: dict, overrides: dict) -> None:
    """Recursively merge overrides into base dict (mutates base)."""
    for key, value in overrides.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


HYBRID_FEATURE_NAMES = ("flatness", "raw_flux", "crest", "hfc")
"""Ordered list of hybrid feature names supported by `append_hybrid_features`.

Column order in the output tensor is deterministic: [mel..., flatness,
raw_flux, crest, hfc]. A config's `features.hybrid_features` list must be
a subset of this tuple. Older configs that use the boolean `use_hybrid`
flag map to `["flatness", "raw_flux"]` automatically for backwards compat.
"""


def resolve_hybrid_features(cfg: dict) -> list[str]:
    """Return the list of hybrid feature names enabled by this config.

    Prefers new `features.hybrid_features: [...]` list; falls back to the
    legacy `features.use_hybrid: bool` flag. Returns [] if neither set.
    Guarantees the result is ordered per HYBRID_FEATURE_NAMES and contains
    only recognised names.
    """
    features = cfg.get("features", {})
    explicit = features.get("hybrid_features")
    if explicit is not None:
        unknown = set(explicit) - set(HYBRID_FEATURE_NAMES)
        if unknown:
            raise ValueError(
                f"Unknown hybrid feature(s): {unknown}. "
                f"Supported: {HYBRID_FEATURE_NAMES}"
            )
        return [n for n in HYBRID_FEATURE_NAMES if n in explicit]
    if features.get("use_hybrid", False):
        return ["flatness", "raw_flux"]
    return []


def compute_input_features(cfg: dict) -> int:
    """Compute total input feature count from config (mel + optional extras).

    Single source of truth for the feature-count calculation used in
    train.py, evaluate.py, export_tflite.py, and prepare_dataset.py.
    """
    n_mels = cfg["audio"]["n_mels"]
    if cfg.get("features", {}).get("use_delta", False):
        return n_mels * 2
    elif cfg.get("features", {}).get("use_band_flux", False):
        return n_mels + 3
    hybrids = resolve_hybrid_features(cfg)
    if hybrids:
        return n_mels + len(hybrids)
    return n_mels


def compute_feature_indices(cfg: dict, stored_hybrid_features: list[str] | None = None) -> list[int]:
    """Return the column indices to read from stored X_{train,val}.npy.

    Supports single-feature ablations where the stored dataset was prepared
    with the full hybrid set (e.g. ['flatness', 'raw_flux', 'crest', 'hfc'])
    but a training run only wants a subset (e.g. just 'crest'). Previous
    slicing was `x[..., :N]` — first-N only — which couldn't pick a
    non-contiguous subset like mel + crest.

    Storage convention (see append_hybrid_features): columns are
      [mel_0, ..., mel_{n_mels-1}, <stored_hybrid_features in order>]

    If `stored_hybrid_features` is None we assume storage used the full
    HYBRID_FEATURE_NAMES order (what v28 prep writes).

    Returns a list of column indices into the stored matrix. Always includes
    every mel band; adds one column per config-enabled hybrid feature.

    Raises ValueError if a config-requested feature wasn't in storage.
    """
    n_mels = cfg["audio"]["n_mels"]
    indices = list(range(n_mels))

    features_cfg = cfg.get("features", {})
    if features_cfg.get("use_delta", False) or features_cfg.get("use_band_flux", False):
        # Delta / band-flux paths don't live in the shared processed_v28
        # storage — they are computed by prep into a different dataset.
        # Just return mel indices; caller's max_features check will catch
        # any mismatch.
        return indices

    if stored_hybrid_features is None:
        stored_hybrid_features = list(HYBRID_FEATURE_NAMES)

    wanted = resolve_hybrid_features(cfg)
    for name in wanted:
        if name not in stored_hybrid_features:
            raise ValueError(
                f"Config requests hybrid feature '{name}' but storage only has "
                f"{stored_hybrid_features}. Re-run prepare_dataset.py with that "
                f"feature in hybrid_features, or drop it from the config."
            )
        indices.append(n_mels + stored_hybrid_features.index(name))
    return indices


def append_delta_features(mel: np.ndarray) -> np.ndarray:
    """Append first-order mel differences as additional input channels.

    Input shape: (n_frames, n_mels)
    Output shape: (n_frames, 2*n_mels)

    Delta features explicitly provide spectral flux -- the #1 traditional onset
    detection signal (Rong Gong et al. 2018, Schluter & Bock 2014).
    """
    delta = np.zeros_like(mel)
    delta[1:] = mel[1:] - mel[:-1]
    return np.concatenate([mel, delta], axis=-1)


def append_band_flux_features(mel: np.ndarray) -> np.ndarray:
    """Append 3 band-grouped HWR mel flux channels.

    Compact alternative to 26 per-band delta channels. Computes
    half-wave-rectified (positive-only) mel differences within 3 frequency
    bands matching firmware's bass/mid/high grouping:
      - Bass: mel bands 0-5   (roughly 60-375 Hz, kicks)
      - Mid:  mel bands 6-13  (roughly 400-2000 Hz, vocals/pads)
      - High: mel bands 14-25 (roughly 2-8 kHz, snares/hi-hats)

    Each band's flux is normalized by the number of mel bands in that group.

    Input shape: (n_frames, 26)
    Output shape: (n_frames, 29)
    """
    n_frames = mel.shape[0]
    flux = np.zeros((n_frames, 3), dtype=np.float32)

    # Band boundaries (mel band indices)
    BASS = slice(0, 6)    # 6 bands
    MID = slice(6, 14)    # 8 bands
    HIGH = slice(14, 26)  # 12 bands

    for t in range(1, n_frames):
        diff = mel[t] - mel[t - 1]
        pos_diff = np.maximum(diff, 0.0)  # HWR: only positive changes (onsets)
        flux[t, 0] = pos_diff[BASS].sum() / 6.0
        flux[t, 1] = pos_diff[MID].sum() / 8.0
        flux[t, 2] = pos_diff[HIGH].sum() / 12.0

    return np.concatenate([mel, flux], axis=-1)


def append_hybrid_features(
    mel: np.ndarray,
    audio: np.ndarray | None = None,
    sr: int = 16000,
    n_fft: int = 256,
    hop: int = 256,
    mel_db_range: float = 60.0,
    features: list[str] | None = None,
) -> np.ndarray:
    """Append deterministic shape features to mel bands.

    Supported feature names (HYBRID_FEATURE_NAMES, fixed order in output):

      - `flatness`  — Wiener entropy on raw STFT magnitudes (tonal↔noise).
      - `raw_flux`  — SuperFlux (Bock & Widmer 2013) with 3-wide frequency
                      max filter and bass/mid/high band weights.
      - `crest`     — peak / RMS of the magnitude spectrum (transient-peakiness).
      - `hfc`       — Masri 1996 high-frequency content: Σ k · |X[k]|².

    All four are bit-parity-tested against firmware's
    `SharedSpectralAnalysis::computeShapeFeaturesRaw` and
    `computeRawSpectralFluxAndSavePrev` (see `tests/parity/`). This
    function is the single source of truth for training-time feature
    computation — DO NOT reimplement these elsewhere.

    Default (for backwards compatibility with pre-v28 callers) is
    `['flatness', 'raw_flux']`, matching v27-hybrid.

    Input shape: (n_frames, n_mels)
    Output shape: (n_frames, n_mels + len(features))

    If `audio` is None or shorter than `n_fft`, the hybrid columns are
    zero-filled (with a warning) so shapes still match; those values do
    not match device behavior (the old mel-derived fallback was removed
    for v28+). Raises ValueError for an unknown feature name.
    """
    if features is None:
        features = ["flatness", "raw_flux"]
    unknown = set(features) - set(HYBRID_FEATURE_NAMES)
    if unknown:
        raise ValueError(
            f"append_hybrid_features: unknown feature(s) {unknown}. "
            f"Supported: {HYBRID_FEATURE_NAMES}"
        )
    # Enforce output order matching HYBRID_FEATURE_NAMES so training and
    # inference always slice the same columns in the same order.
    ordered = [n for n in HYBRID_FEATURE_NAMES if n in features]
    n_features = len(ordered)

    n_frames, n_mels = mel.shape
    # Guard against double-append: raw mel should be ≤30 bands (v27 max).
    assert n_mels <= 30, (
        f"append_hybrid_features: got {n_mels} mel features, expected ≤30. "
        f"Input may have been double-appended."
    )
    if audio is None or len(audio) < n_fft:
        # No audio available (e.g. replaying device mel captures). Zero-fill
        # the hybrid columns so downstream tensor shapes still match. Caller
        # must know the resulting values don't correspond to device behavior
        # — this path only makes sense for "run the model with zeroed hybrid
        # inputs" ablation experiments, not for parity replay.
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "append_hybrid_features: no audio provided — zero-filling %d "
            "hybrid columns. This WILL NOT match device behavior; prefer "
            "reloading the source audio for honest feature values.",
            n_features,
        )
        extra = np.zeros((n_frames, n_features), dtype=np.float32)
        return np.concatenate([mel, extra], axis=-1)

    # --- Batch STFT matching firmware SharedSpectralAnalysis exactly ---
    # Hamming window (symmetric, 2π/(N−1) denominator) → numpy rfft →
    # magnitudes → skip DC → floor at 1e-10 for flatness compatibility.
    # See tests/parity/ for bit-level verification.
    n_valid = min(n_frames, (len(audio) - n_fft) // hop + 1)
    extra = np.zeros((n_frames, n_features), dtype=np.float32)
    if n_valid <= 0:
        return np.concatenate([mel, extra], axis=-1)

    starts = np.arange(n_valid) * hop
    indices = starts[:, np.newaxis] + np.arange(n_fft)
    frames = audio[indices] * np.hamming(n_fft).astype(np.float32)
    spectra = np.fft.rfft(frames, axis=1)  # (n_valid, n_fft/2+1)
    # Firmware's preWhitenMagnitudes_ stores NUM_BINS = FFT_SIZE/2 = 128 bins
    # (DC + 127 positive freqs, Nyquist dropped). The feature math skips DC.
    # So for parity we use spectra[:, 1:128] → 127 bins, same as firmware's
    # i=1..127 loop. My analysis/features.py + tests/parity/ verify bit match.
    mags_unfloored = np.abs(spectra[:, 1:128])  # (n_valid, 127)

    # Flatness needs floored mags (matches firmware 1e-10 per-bin floor).
    # Crest / centroid / hfc / raw_flux use unfloored mags — near-zero values
    # get clipped by the early-zero branches inside those computations.
    mags = np.maximum(mags_unfloored, 1e-10)

    # Precompute name → output column index (O(1) lookup per feature instead
    # of O(n) list.index per branch).
    slot = {name: i for i, name in enumerate(ordered)}

    # --- flatness ---
    if "flatness" in slot:
        log_mean = np.log(mags).mean(axis=1)
        geo_mean = np.exp(log_mean)
        ari_mean = mags.mean(axis=1)
        flatness = np.where(ari_mean > 1e-10, geo_mean / ari_mean, 0.0)
        extra[:n_valid, slot["flatness"]] = np.clip(flatness, 0.0, 1.0)

    # --- raw_flux (SuperFlux on UNFLOORED mags — matches firmware) ---
    if "raw_flux" in slot:
        src = mags_unfloored
        n_bins = src.shape[1]  # 127
        BASS_COUNT = 6.0
        MID_COUNT = 26.0
        HIGH_COUNT = float(n_bins - 32)  # 95
        prev = src[:-1]
        ref = prev.copy()
        ref[:, 1:] = np.maximum(ref[:, 1:], prev[:, :-1])
        ref[:, :-1] = np.maximum(ref[:, :-1], prev[:, 1:])
        diff = np.maximum(src[1:] - ref, 0.0)
        bass_flux = diff[:, 0:6].sum(axis=1) / BASS_COUNT
        mid_flux = diff[:, 6:32].sum(axis=1) / MID_COUNT
        high_flux = diff[:, 32:].sum(axis=1) / HIGH_COUNT
        flux = 0.5 * bass_flux + 0.2 * mid_flux + 0.3 * high_flux
        extra[1:n_valid, slot["raw_flux"]] = flux

    # --- crest — peak / RMS, with firmware's silence-guard ---
    if "crest" in slot:
        src = mags_unfloored
        peak = src.max(axis=1)
        energy = (src**2).sum(axis=1)
        rms = np.sqrt(energy / float(src.shape[1]))
        mask = (energy > 1e-10) & np.isfinite(energy) & (rms > 1e-10)
        crest = np.zeros_like(peak)
        crest[mask] = peak[mask] / rms[mask]
        extra[:n_valid, slot["crest"]] = crest

    # --- hfc — Σ k · |X|² using firmware bin indices (1..127) ---
    if "hfc" in slot:
        src = mags_unfloored
        k = np.arange(1, src.shape[1] + 1, dtype=np.float32)
        hfc = ((src**2) * k).sum(axis=1)
        extra[:n_valid, slot["hfc"]] = hfc

    return np.concatenate([mel, extra], axis=-1)
