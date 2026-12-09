#!/usr/bin/env python3
"""Extract mel spectrograms and onset activation targets from labeled audio.

Replicates the firmware's SharedSpectralAnalysis mel pipeline (raw path, v56+):
  - 16 kHz sample rate
  - Hamming window (alpha=0.54, beta=0.46)
  - FFT-256, hop-256 (no overlap)
  - Spectral noise subtraction (Martin 2001 min-statistics, v56)
  - 26 mel bands (60-8000 Hz), HTK mel scale
  - Triangular filterbank (area-normalized)
  - Log compression: 10*log10(x + 1e-10), mapped [-60, 0] dB -> [0, 1]
  - NO compressor or whitening (matches getRawMelBands() used at inference)

GPU-accelerated: STFT, mel filterbank, augmentation (noise, filtering,
RIR convolution) run on CUDA. Audio loading uses librosa for resampling
consistency with the original pipeline.

Acoustic environment augmentation for robustness across venues:
  - Room impulse responses (RIR convolution)
  - Background noise (crowd, outdoor, industrial)
  - Volume variation (-20 to +6 dB)
  - Low-pass filter (simulates muffled bass-heavy rooms)

Usage:
    python scripts/prepare_dataset.py --config configs/default.yaml
    python scripts/prepare_dataset.py --config configs/default.yaml --augment
"""

import argparse
import atexit
import gc
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import time as _time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

# Human edit overlay merge (see scripts/onset_label_merge.py).
# Imported via path-relative addition so this script remains runnable as
# `python scripts/prepare_dataset.py` without `pip install -e .`.
sys.path.insert(0, str(Path(__file__).parent))
from onset_label_merge import (  # noqa: E402
    HumanEditDriftError,
    apply_human_edits,
    find_human_edits_for_stem,
)

# Track active shard temp dirs for crash cleanup. Shard dirs are created
# in output_dir (not /tmp) so they're easy to find if orphaned. The atexit
# handler cleans them up on normal exit and Python exceptions. Note: atexit
# does NOT run on SIGKILL (OOM killer) — orphaned dirs must be found and
# deleted manually in that case. Placing them in output_dir (not /tmp)
# makes this straightforward: `find "$BLINKY_WORK" -name 'blinky_*' -type d`.
_active_shard_dirs: list[tuple[Path, Path]] = []  # (shard_dir, manifest_path)


def _cleanup_shard_dirs() -> None:
    """Clean up shard temp dirs on exit — but NOT if a resumption manifest exists.

    If the manifest (.prep_progress_*.json) is present, the shards are needed
    for resume-from-crash. Only clean shards whose manifest has already been
    deleted (i.e., the split completed successfully).
    """
    for shard_dir, manifest_path in _active_shard_dirs:
        if shard_dir.exists():
            if manifest_path.exists():
                print(f"NOTE: Keeping shard dir {shard_dir.name} for resumption "
                      f"(manifest exists)", file=sys.stderr)
                continue
            try:
                shutil.rmtree(shard_dir)
            except Exception as e:
                print(f"WARNING: Failed to clean up shard dir {shard_dir}: {e}",
                      file=sys.stderr)


atexit.register(_cleanup_shard_dirs)


def _atomic_json_save(obj: object, path: Path) -> None:
    """Save JSON atomically via write-to-tmp-then-rename."""
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)

def _check_disk_space(path: Path, required_gb: float, context: str) -> None:
    """Abort with clear message if disk space is insufficient."""
    free_gb = shutil.disk_usage(path).free / (1024 ** 3)
    if free_gb < required_gb:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"FATAL: Insufficient disk space for {context}.", file=sys.stderr)
        print(f"  Free:     {free_gb:.1f} GB", file=sys.stderr)
        print(f"  Required: {required_gb:.1f} GB", file=sys.stderr)
        print(f"  Path:     {path}", file=sys.stderr)
        print(f"  Tip: delete old processed_v* dirs or stale mel_cache entries.",
              file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)
        sys.exit(1)


def _disk_free_gb(path: Path) -> float:
    """Get free disk space in GB for the volume containing path."""
    return shutil.disk_usage(path).free / (1024 ** 3)


# Number of audio files to prefetch ahead of the main processing loop.
# librosa.load (MP3 decode + resample) takes 50-200ms per file and releases the GIL
# during the C extension calls, making it ideal for thread-based prefetching.
PREFETCH_AHEAD = 8


def _load_audio_quiet(path: str, sr: int) -> tuple:
    """Load audio file via librosa.

    Note: some MP3 files emit mpg123 'dequantization failed' warnings to stderr.
    These are harmless (librosa skips bad frames). We do NOT suppress stderr here
    because the fd redirect (os.dup2) is not thread-safe and caused SIGBUS crashes
    when called from the prefetch thread pool.
    """
    return librosa.load(path, sr=sr, mono=True)

import librosa
import numpy as np
import soundfile as sf
import torch
import torchaudio
from tqdm import tqdm


def _load_wav(path: Path) -> tuple[torch.Tensor, int]:
    """(channels, samples) float32 and the rate, like the old `torchaudio.load`. From torchaudio
    2.9 that call needs torchcodec, which the Spark's runtime image doesn't have (#305)."""
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    return torch.from_numpy(data.T.copy()), sr


# Ensure ml-training root is on sys.path for `from scripts.audio import ...`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def compute_mel_cache_key(cfg: dict, augment: bool, seed: int,
                          mic_profile_path: str | None = None,
                          rir_dir: str | None = None,
                          stems_dir: str | None = None,
                          stem_variants: list | None = None) -> str:
    """Compute a hash key for mel cache based on audio + augmentation config.

    Labels, targets, and training params are NOT included — those only affect
    target generation, not mel extraction. This allows reusing cached mels
    when only labels change.
    """
    cache_fields = {
        "audio": cfg.get("audio", {}),
        "features": cfg.get("features", {}),  # PCEN changes mel values
        "augmentation": cfg.get("augmentation", {}),
        "augment_enabled": augment,
        "seed": seed,
        "rir_dir": str(rir_dir) if rir_dir else None,
        "stems_dir": str(stems_dir) if stems_dir else None,
        "stem_variants": stem_variants,
    }
    # Hash mic profile content (not path) so moving the file doesn't invalidate
    if mic_profile_path and Path(mic_profile_path).exists():
        with open(mic_profile_path, "rb") as f:
            cache_fields["mic_profile_hash"] = hashlib.sha256(f.read()).hexdigest()[:12]
    canonical = json.dumps(cache_fields, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def _file_rng(seed: int, track_stem: str) -> np.random.Generator:
    """Create a deterministic per-file RNG from global seed + track name.

    This makes each track's augmentation reproducible regardless of processing
    order, enabling mel caching across runs.
    """
    track_hash = int(hashlib.md5(track_stem.encode()).hexdigest()[:8], 16)
    return np.random.default_rng(seed ^ track_hash)

from scripts.audio import (
    append_delta_features,
    append_band_flux_features,
    append_hybrid_features,
    build_mel_filterbank_torch as _build_mel_filterbank,
    check_mel_filterbank_cfg,
    compute_input_features,
    firmware_mel_spectrogram_torch as firmware_mel_spectrogram,
    load_config,
    resolve_hybrid_features,
)
from scripts.mel_frontend import (
    RECORD_FILE as MEL_FRONTEND_RECORD,
    frontend_record,
    write_record as write_mel_frontend_record,
)


def apply_spectral_conditioning(mel: np.ndarray) -> np.ndarray:
    """Apply dynamic range compression + whitening as feature augmentation.

    Approximates the firmware's spectral conditioning (soft-knee compressor +
    per-band whitening). Compressor stage is vectorized; whitening stage
    requires sequential processing (running_max depends on previous frame).
    """
    mel = mel.copy()
    n_frames, n_mels = mel.shape

    threshold_db = -30.0
    ratio = 3.0
    knee_db = 15.0
    makeup_db = 6.0
    half_knee = knee_db * 0.5

    # Vectorized soft-knee compressor: compute per-frame RMS and gain
    frame_rms = np.sqrt(np.mean(mel ** 2, axis=1) + 1e-10)  # (n_frames,)
    rms_db = 20.0 * np.log10(frame_rms + 1e-10)
    diff = rms_db - threshold_db

    gain_db = np.full(n_frames, makeup_db, dtype=np.float64)
    # Below knee: gain_db = 0 + makeup
    # Above knee: full ratio compression
    above = diff >= half_knee
    gain_db[above] += (1.0 - 1.0 / ratio) * (threshold_db - rms_db[above])
    # Within soft knee: quadratic interpolation
    within = (~above) & (diff > -half_knee)
    x = diff[within] + half_knee
    gain_db[within] += (1.0 / ratio - 1.0) * x * x / (2.0 * knee_db)

    linear_gain = 10 ** (gain_db / 20.0)  # (n_frames,)
    mel *= linear_gain[:, np.newaxis]
    mel = np.clip(mel, 0.0, 1.0)

    # Per-band whitening (sequential — running_max depends on previous frame)
    decay = 0.97
    floor = 0.01
    running_max = np.full(n_mels, floor, dtype=np.float32)

    for t in range(n_frames):
        running_max = np.maximum(mel[t], running_max * decay)
        denom = np.maximum(running_max, floor)
        mel[t] /= denom

    return np.clip(mel, 0.0, 1.0)


def _gaussian_targets(times: np.ndarray, n_frames: int, frame_rate: float,
                      sigma: float) -> np.ndarray:
    """Create Gaussian-smoothed activation targets from event times."""
    targets = np.zeros(n_frames, dtype=np.float32)
    for t in times:
        frame_idx = t * frame_rate
        frame_range = max(0, int(frame_idx - 4 * sigma)), min(n_frames, int(frame_idx + 4 * sigma) + 1)
        for i in range(frame_range[0], frame_range[1]):
            targets[i] = max(targets[i], np.exp(-0.5 * ((i - frame_idx) / sigma) ** 2))
    return targets


def _binary_targets(times: np.ndarray, n_frames: int,
                    frame_rate: float,
                    strengths: np.ndarray | None = None,
                    neighbor_weight: float = 0.0,
                    label_shift_frames: int = 0,
                    early_neighbor_frames: int = 0,
                    early_neighbor_weight: float = 0.0) -> np.ndarray:
    """Create binary activation targets (at nearest frame to each event).

    If strengths is provided, uses per-beat strength values (0-1) instead of
    binary 1.0. This gives softer supervision for lower-confidence beats
    (e.g., 2/4 system agreement → 0.5 target vs 4/4 → 1.0 target).

    If neighbor_weight > 0, sets the frames immediately adjacent to each onset
    (onset-1 and onset+1) to neighbor_weight × onset_value. This provides
    gradient signal at neighboring frames (Rong Gong et al. 2018).

    label_shift_frames: shift all targets earlier by N frames (negative = shift
    onset labels backward in time). Compensates for median-of-systems delay
    in consensus labels. Schluter & Böck (2014) validated that models faithfully
    track label timing shifts.

    early_neighbor_frames + early_neighbor_weight: Asymmetric target shape.
    Sets frames BEFORE the onset (up to early_neighbor_frames) to a decaying
    value. Trains the model to prefer early firing (wider acceptance before
    onset, narrow after). sigma_early > sigma_late effect.
    """
    targets = np.zeros(n_frames, dtype=np.float32)
    dropped = 0
    for i, t in enumerate(times):
        frame_idx = round(t * frame_rate) - label_shift_frames
        if not (0 <= frame_idx < n_frames):
            dropped += 1
            continue
        val = float(strengths[i]) if strengths is not None else 1.0
        targets[frame_idx] = max(targets[frame_idx], val)

        # Symmetric neighbor weighting (onset ± 1 frame)
        if neighbor_weight > 0:
            nval = val * neighbor_weight
            if frame_idx > 0:
                targets[frame_idx - 1] = max(targets[frame_idx - 1], nval)
            if frame_idx < n_frames - 1:
                targets[frame_idx + 1] = max(targets[frame_idx + 1], nval)

        # Asymmetric early-side weighting: wider acceptance BEFORE onset.
        # Decaying weight from onset backward: frame-1 gets full early_weight,
        # frame-2 gets early_weight * 0.5, etc.
        if early_neighbor_frames > 0 and early_neighbor_weight > 0:
            for ef in range(1, early_neighbor_frames + 1):
                eidx = frame_idx - ef
                if eidx >= 0:
                    decay = early_neighbor_weight * (1.0 - (ef - 1) / early_neighbor_frames)
                    targets[eidx] = max(targets[eidx], val * decay)
    # Stash drop count on array for caller to inspect (safer than changing API).
    # Callers that care can read `targets._dropped_labels` (set attr on a new array
    # subclass or via a module-level counter — see below).
    _record_dropped_labels(dropped, len(times))
    return targets


_DROPPED_LABEL_STATS = {"tracks_with_drops": 0, "total_dropped": 0, "total_labels": 0}

def _record_dropped_labels(dropped: int, total: int) -> None:
    """Record out-of-bounds label drops from _binary_targets for end-of-prep summary.

    Time-stretch augmentation (speed != 1.0) shifts beat_times by /speed; if
    any resulting frame_idx lands past the audio's last frame, the label is
    silently skipped. Previously this produced no warning; we now accumulate
    per-track counts and surface them at the prep summary.
    """
    if dropped > 0:
        _DROPPED_LABEL_STATS["tracks_with_drops"] += 1
        _DROPPED_LABEL_STATS["total_dropped"] += dropped
    _DROPPED_LABEL_STATS["total_labels"] += total


def load_soft_teacher_labels(teacher_soft_dir: Path, track_stem: str,
                            n_frames: int, frame_rate: float,
                            speed: float = 1.0) -> np.ndarray | None:
    """Load pre-generated madmom CNN onset activations and resample to firmware frame rate.

    Madmom outputs continuous [0,1] activations at 100 Hz. We resample to the
    firmware frame rate (62.5 Hz) via linear interpolation, which preserves the
    smooth activation shape. For time-stretched variants, the teacher activations
    are stretched by the same factor (a 1.2x speed track has 1.2x compressed labels).

    Returns None if the label file doesn't exist for this track.
    """
    label_path = teacher_soft_dir / f"{track_stem}.onsets_teacher.json"
    if not label_path.exists():
        return None

    with open(label_path) as f:
        data = json.load(f)

    teacher_fps = data["fps"]  # 100 Hz
    activations = np.array(data["activations"], dtype=np.float32)

    # For time-stretched audio (speed != 1.0), the audio is compressed/expanded
    # in time. Teacher labels cover the original duration — resample to match
    # the stretched duration. At speed=1.2x, the audio is shorter, so we need
    # fewer teacher frames covering a proportionally shorter time span.
    teacher_duration = len(activations) / teacher_fps  # original duration in seconds
    stretched_duration = teacher_duration / speed       # duration after time-stretch

    # Create timestamp arrays for interpolation
    teacher_times = np.arange(len(activations)) / teacher_fps  # original timestamps
    target_times = np.arange(n_frames) / frame_rate             # student frame timestamps

    # For stretched audio, teacher timestamps are scaled by 1/speed
    # (a kick at t=1.0s in original lands at t=0.833s at 1.2x speed)
    stretched_teacher_times = teacher_times / speed

    # Linear interpolation from stretched teacher times to student frame times
    resampled = np.interp(target_times, stretched_teacher_times, activations,
                          left=0.0, right=0.0)
    return resampled.astype(np.float32)


def make_teacher_targets(beat_times: np.ndarray, n_frames: int, frame_rate: float,
                        strengths: np.ndarray | None = None,
                        sigma: float = 1.5) -> np.ndarray:
    """Create soft teacher targets for knowledge distillation.

    Each beat gets a Gaussian peak with amplitude = consensus strength (0-1).
    Beats with 7/7 system agreement get full amplitude; 2/7 gets 0.29.
    Sigma = 1.5 frames (~24ms at 62.5 Hz) — wider than binary (0) but much
    narrower than the broken sigma=3.0 that produced 52% positive ratio.

    These soft labels encode the uncertainty of the consensus labeling system,
    providing richer supervision than binary labels for distillation.
    """
    targets = np.zeros(n_frames, dtype=np.float32)
    for i, t in enumerate(beat_times):
        frame_idx = t * frame_rate
        amplitude = float(strengths[i]) if strengths is not None else 1.0
        frame_range = max(0, int(frame_idx - 4 * sigma)), min(n_frames, int(frame_idx + 4 * sigma) + 1)
        for j in range(frame_range[0], frame_range[1]):
            val = amplitude * np.exp(-0.5 * ((j - frame_idx) / sigma) ** 2)
            targets[j] = max(targets[j], val)
    return targets


def make_onset_targets(beat_times: np.ndarray, n_frames: int, frame_rate: float,
                      sigma: float, target_type: str = "gaussian",
                      strengths: np.ndarray | None = None,
                      neighbor_weight: float = 0.0,
                      label_shift_frames: int = 0,
                      early_neighbor_frames: int = 0,
                      early_neighbor_weight: float = 0.0) -> np.ndarray:
    """Create onset activation targets (binary or Gaussian-smoothed).

    If target_type is "binary" and strengths is provided, uses per-beat
    strength values as targets instead of 1.0.

    If neighbor_weight > 0, adjacent frames get onset_value × neighbor_weight
    (Rong Gong et al. 2018 — provides gradient at neighboring frames).

    label_shift_frames: shift targets earlier by N frames (for snappy detection).
    early_neighbor_frames/weight: asymmetric early-side weighting.
    """
    if target_type == "binary":
        return _binary_targets(beat_times, n_frames, frame_rate, strengths,
                               neighbor_weight=neighbor_weight,
                               label_shift_frames=label_shift_frames,
                               early_neighbor_frames=early_neighbor_frames,
                               early_neighbor_weight=early_neighbor_weight)
    return _gaussian_targets(beat_times, n_frames, frame_rate, sigma)



INSTRUMENT_CHANNELS = {"kick": 0, "snare": 1, "hihat": 2}


def make_instrument_targets(beat_times: np.ndarray, beat_types: list[str],
                            n_frames: int, frame_rate: float) -> np.ndarray:
    """Create 3-channel per-instrument binary targets (kick/snare/hihat).

    Returns (n_frames, 3) array where each channel is an independent binary
    target for one instrument type. Multiple channels can be 1 at the same
    frame if two instruments coincide (e.g., kick+snare on beat 1).
    """
    targets = np.zeros((n_frames, 3), dtype=np.float32)
    for t, inst_type in zip(beat_times, beat_types):
        frame_idx = round(t * frame_rate)
        ch = INSTRUMENT_CHANNELS.get(inst_type)
        if ch is not None and 0 <= frame_idx < n_frames:
            targets[frame_idx, ch] = 1.0
    return targets


def _pink_noise_gpu(n: int, rng: np.random.Generator,
                    device: torch.device) -> torch.Tensor:
    """Generate pink (1/f) noise on GPU, with CPU fallback for OOM."""
    white = torch.from_numpy(rng.standard_normal(n).astype(np.float32))
    try:
        if n > 960_000:
            torch.cuda.empty_cache()  # Defragment before large FFT
        white_dev = white.to(device)
        fft = torch.fft.rfft(white_dev)
        freqs = torch.fft.rfftfreq(n, device=device)
        freqs[0] = 1
        fft *= 1.0 / torch.sqrt(freqs)
        pink = torch.fft.irfft(fft, n=n)
    except RuntimeError:
        fft = torch.fft.rfft(white)
        freqs = torch.fft.rfftfreq(n)
        freqs[0] = 1
        fft *= 1.0 / torch.sqrt(freqs)
        pink = torch.fft.irfft(fft, n=n).to(device)
    return pink / (pink.abs().max() + 1e-10)


def _design_butter_sos(order: int, cutoff, btype: str, fs: int) -> np.ndarray:
    """Design Butterworth filter coefficients (CPU)."""
    from scipy.signal import butter
    return butter(order, cutoff, btype=btype, fs=fs, output="sos")


def _sosfilt_gpu(sos: np.ndarray, x: torch.Tensor) -> torch.Tensor:
    """Apply SOS filter on GPU using torchaudio's lfilter (cascaded biquads)."""
    device = x.device
    sos_t = torch.from_numpy(sos.astype(np.float32)).to(device)

    for section in range(sos_t.shape[0]):
        b0, b1, b2 = sos_t[section, 0], sos_t[section, 1], sos_t[section, 2]
        a0, a1, a2 = sos_t[section, 3], sos_t[section, 4], sos_t[section, 5]
        b0, b1, b2 = b0 / a0, b1 / a0, b2 / a0
        a1, a2 = a1 / a0, a2 / a0

        b_coeffs = torch.tensor([b0, b1, b2], device=device)
        a_coeffs = torch.tensor([1.0, a1, a2], device=device)
        x = torchaudio.functional.lfilter(x.unsqueeze(0), a_coeffs, b_coeffs,
                                          clamp=False).squeeze(0)
    return x


def _load_noise_clip(path: Path, sr: int, n_samples: int,
                     rng: np.random.Generator, device: torch.device) -> torch.Tensor:
    """Load a noise clip, resample to sr, and tile/trim to n_samples."""
    noise_np, _ = librosa.load(str(path), sr=sr, mono=True)
    if len(noise_np) < n_samples:
        # Tile to fill
        reps = (n_samples // len(noise_np)) + 1
        noise_np = np.tile(noise_np, reps)
    # Random offset for variety
    max_start = len(noise_np) - n_samples
    start = 0 if max_start == 0 else rng.integers(0, max_start + 1)
    noise_np = noise_np[start:start + n_samples]
    return torch.from_numpy(noise_np.astype(np.float32)).to(device)


def _mix_at_snr(audio: torch.Tensor, noise: torch.Tensor,
                snr_db: float) -> torch.Tensor:
    """Mix noise into audio at a target SNR."""
    signal_power = (audio ** 2).mean() + 1e-10
    noise_power = (noise ** 2).mean() + 1e-10
    noise_scale = torch.sqrt(signal_power / (noise_power * 10 ** (snr_db / 10)))
    return (audio + noise * noise_scale).clamp(-1.0, 1.0)


# Speaker EQ profiles: approximate common playback systems.
# Each profile is a list of (filter_type, freq_hz, Q_or_bandwidth, gain_db).
# Peak filters use a Butterworth bandpass + additive gain, NOT a true
# parametric EQ (no constant-Q shape). This is intentional — the goal is
# approximate spectral coloring for augmentation diversity, not accurate
# speaker modeling. The Butterworth approximation is sufficient to teach
# the model that real audio can be spectrally colored.
SPEAKER_EQ_PROFILES = {
    "phone": [
        ("highpass", 200, 0.7, None),      # No bass below 200 Hz
        ("peak", 2000, 1.0, 6),            # Presence peak
        ("lowpass", 10000, 0.7, None),      # HF rolloff
    ],
    "bluetooth": [
        ("highpass", 80, 0.7, None),        # Gentle bass rolloff
        ("peak", 150, 1.0, 4),             # Bass boost
        ("lowpass", 12000, 0.7, None),      # Gentle HF rolloff
    ],
    "pa_system": [
        ("peak", 100, 1.0, 3),             # Sub-bass hump
        ("peak", 3000, 2.0, -2),           # Slight mid scoop
        ("lowpass", 14000, 0.7, None),      # PA HF limit
    ],
    "small_monitor": [
        ("highpass", 60, 0.7, None),        # Bass limit
        ("peak", 3000, 2.0, -4),           # Mid scoop
    ],
}


def _apply_speaker_eq(audio: torch.Tensor, sr: int, profile_name: str) -> torch.Tensor:
    """Apply a speaker EQ profile using cascaded biquad filters."""
    profile = SPEAKER_EQ_PROFILES[profile_name]
    result = audio
    nyquist = sr / 2 - 1
    for filt in profile:
        ftype = filt[0]
        freq = filt[1]
        Q = filt[2]
        if ftype in ("highpass", "lowpass"):
            sos = _design_butter_sos(2, min(freq, nyquist), ftype.replace("pass", ""), sr)
            result = _sosfilt_gpu(sos, result)
        elif ftype == "peak":
            gain_db = filt[3]
            # Bandwidth defined by Q: BW = freq/Q
            bw = freq / max(Q, 0.5)
            f_lo = max(20, freq - bw / 2)
            f_hi = min(nyquist, freq + bw / 2)
            if f_hi <= f_lo:
                continue
            sos_band = _design_butter_sos(1, [f_lo, f_hi], "band", sr)
            band = _sosfilt_gpu(sos_band, result)
            gain_lin = 10 ** (gain_db / 20.0) - 1.0
            result = (result + band * gain_lin).clamp(-1.0, 1.0)
    return result


def augment_audio(audio: torch.Tensor, sr: int, rir_dir: Path | None,
                  rng: np.random.Generator, device: torch.device,
                  noise_dir: Path | None = None) -> list[tuple[str, torch.Tensor]]:
    """Generate augmented versions of audio on GPU.

    Augmentation categories:
    - Gain variation: [-18, -12, -6, +6] dB
    - Pink noise: SNR [6, 12, 20] dB
    - Environmental noise: crowd/traffic/weather/hvac/ambient at random SNR
    - Low-pass filter: 4 kHz cutoff (muffled rooms)
    - Bass boost: 60-200 Hz resonance
    - Speaker EQ: phone/bluetooth/PA/monitor profiles
    - Distance attenuation: HF rolloff for 5-20m listening distances
    - Room impulse responses: synthetic venue acoustics
    """
    variants = [("clean", audio)]

    # Gain variation must cover device-realistic levels.
    # Device mic during music sees +13 dB above training calibration (mel mean
    # 0.74 vs 0.49). Previous range [-18, +6] never trained on device-like levels.
    # Extended to [-18, +18] dB based on April 10 mel distribution analysis.
    for gain_db in [-18, -12, -6, 6, 12, 18]:
        gain = 10 ** (gain_db / 20.0)
        clipped = (audio * gain).clamp(-1.0, 1.0)
        variants.append((f"gain{gain_db:+d}dB", clipped))

    for snr_db in [6, 12, 20]:
        noise = _pink_noise_gpu(len(audio), rng, device)
        noisy = _mix_at_snr(audio, noise, snr_db)
        variants.append((f"pink-snr{snr_db}dB", noisy))

    # Environmental noise (diverse real-world noise, not just pink)
    if noise_dir and noise_dir.exists():
        noise_categories = [d.name for d in noise_dir.iterdir() if d.is_dir()]
        for category in noise_categories:
            cat_files = list((noise_dir / category).glob("*.wav")) + \
                        list((noise_dir / category).glob("*.ogg"))
            if cat_files:
                chosen_file = rng.choice(cat_files)
                snr_db = rng.uniform(3, 15)
                try:
                    noise_clip = _load_noise_clip(chosen_file, sr, len(audio), rng, device)
                    noisy = _mix_at_snr(audio, noise_clip, snr_db)
                    variants.append((f"noise-{category}-snr{snr_db:.0f}dB", noisy))
                except (OSError, ValueError, RuntimeError) as e:
                    tqdm.write(f"  WARNING: noise clip {chosen_file.name}: {e}")

    # Low-pass filter
    sos_lp = _design_butter_sos(4, 4000, "low", sr)
    lp = _sosfilt_gpu(sos_lp, audio)
    variants.append(("lowpass-4k", lp))

    # Bass boost
    sos_bass = _design_butter_sos(2, [60, 200], "band", sr)
    bass = _sosfilt_gpu(sos_bass, audio)
    boosted = (audio + bass * 1.5).clamp(-1.0, 1.0)
    variants.append(("bass-boost", boosted))

    # Speaker EQ profiles (teach model about colored playback systems)
    eq_profile = rng.choice(list(SPEAKER_EQ_PROFILES.keys()))
    try:
        eq_audio = _apply_speaker_eq(audio, sr, eq_profile)
        variants.append((f"eq-{eq_profile}", eq_audio))
    except (ValueError, RuntimeError) as e:
        tqdm.write(f"  WARNING: speaker EQ '{eq_profile}': {e}")

    # Distance attenuation (HF rolloff for far-field listening)
    distance_m = rng.uniform(5, 20)
    cutoff = max(2000, 16000 / (1 + 0.3 * distance_m))
    sos_dist = _design_butter_sos(2, cutoff, "low", sr)
    dist_audio = _sosfilt_gpu(sos_dist, audio)
    variants.append((f"dist-{distance_m:.0f}m", dist_audio))

    # Speaker harmonic distortion (polynomial nonlinearity)
    # Speakers driven by kicks produce 1-8% THD, creating harmonics the model
    # hasn't seen in clean training audio. Even-order (H2) is asymmetric,
    # odd-order (H3) is symmetric — both affect transient shape.
    thd = rng.uniform(0.01, 0.08)
    even_coeff = thd * 0.7  # H2 (even-order, asymmetric)
    odd_coeff = thd * 0.3   # H3 (odd-order, symmetric)
    distorted = (audio + even_coeff * audio**2 + odd_coeff * audio**3).clamp(-1.0, 1.0)
    variants.append((f"spkr-thd{thd*100:.0f}pct", distorted))

    # Comb filter from early reflections (1-10ms delay = 0.3-3.4m reflector)
    # Creates notches in 100-1000 Hz that affect kick perception.
    # Uses causal zero-padded delay (not circular roll).
    delay = int(rng.integers(16, 160))  # 1-10ms at 16kHz
    comb_gain = rng.uniform(-0.4, 0.4)
    delayed = torch.cat([torch.zeros(delay, device=audio.device), audio[:-delay]])
    combed = (audio + comb_gain * delayed).clamp(-1.0, 1.0)
    variants.append((f"comb-{delay}smp", combed))

    # MEMS mic soft clipping (polynomial saturation at high SPL)
    # MEMS diaphragm nonlinearity is smooth and asymmetric, unlike digital clipping.
    clip_a3 = rng.uniform(0.05, 0.20)
    clip_a5 = rng.uniform(0.01, 0.05)
    soft_clipped = (audio - clip_a3 * audio**3 + clip_a5 * audio**5).clamp(-1.0, 1.0)
    variants.append(("mems-softclip", soft_clipped))

    # Room impulse responses
    if rir_dir and rir_dir.exists():
        rir_files = list(rir_dir.glob("*.wav")) + list(rir_dir.glob("*.npy"))
        if rir_files:
            chosen = rng.choice(rir_files, size=min(3, len(rir_files)), replace=False)
            for rir_path in chosen:
                if rir_path.suffix == ".npy":
                    rir_np = np.load(rir_path)
                    rir = torch.from_numpy(rir_np.astype(np.float32)).to(device)
                else:
                    rir, rir_sr = _load_wav(rir_path)
                    if rir.shape[0] > 1:
                        rir = rir.mean(dim=0)
                    else:
                        rir = rir.squeeze(0)
                    if rir_sr != sr:
                        rir = torchaudio.functional.resample(rir, rir_sr, sr)
                    rir = rir.to(device)

                rir = rir / (rir.abs().max() + 1e-10)
                # GPU FFT convolution (CPU fallback for OOM)
                n_conv = len(audio) + len(rir) - 1
                try:
                    if len(audio) > 960_000:
                        torch.cuda.empty_cache()  # Defragment before large FFT
                    convolved = torch.fft.irfft(
                        torch.fft.rfft(audio, n=n_conv) * torch.fft.rfft(rir, n=n_conv),
                        n=n_conv
                    )[:len(audio)]
                except RuntimeError:
                    a_cpu, r_cpu = audio.cpu(), rir.cpu()
                    convolved = torch.fft.irfft(
                        torch.fft.rfft(a_cpu, n=n_conv) * torch.fft.rfft(r_cpu, n=n_conv),
                        n=n_conv
                    )[:len(audio)].to(device)
                convolved = convolved / (convolved.abs().max() + 1e-10)
                variants.append((f"rir-{rir_path.stem}", convolved))

    return variants


def _apply_mic_profile(mel: np.ndarray, mic_profile: dict,
                       rng: np.random.Generator) -> np.ndarray:
    """Apply mic transfer function to simulate MEMS mic response.

    Scales per-band by measured gain ratio and adds noise floor.
    If gain-sweep data is available, randomly samples a HW gain level
    and uses the corresponding noise floor for that gain — this trains
    the model to be robust across the AGC's operating range.

    Uses the provided rng for reproducible noise generation.
    """
    n_mel = mel.shape[1]
    band_gain = mic_profile["band_gain"]
    if len(band_gain) != n_mel:  # main() refuses this at load; never interpolate a profile
        raise ValueError(f"mic profile has {len(band_gain)} bands, mel has {n_mel}")

    # Select noise floor: gain-aware (random gain per example) or static
    if "noise_floor_by_gain" in mic_profile:
        nf_by_gain = mic_profile["noise_floor_by_gain"]  # (G, n_mels)
        hw_gains = mic_profile["hw_gain_levels"]           # (G,)
        # Sample a random gain level, weighted toward the recommended range
        if "recommended_gain_min" in mic_profile and "recommended_gain_max" in mic_profile:
            rec_min = mic_profile["recommended_gain_min"]
            rec_max = mic_profile["recommended_gain_max"]
            # 70% chance within recommended range, 30% full range
            if rng.random() < 0.7:
                valid = np.where((hw_gains >= rec_min) & (hw_gains <= rec_max))[0]
                if len(valid) > 0:
                    g_idx = rng.choice(valid)
                else:
                    g_idx = rng.integers(len(hw_gains))
            else:
                g_idx = rng.integers(len(hw_gains))
        else:
            g_idx = rng.integers(len(hw_gains))
        noise_floor = nf_by_gain[g_idx]
    else:
        noise_floor = mic_profile["noise_floor"]

    if len(noise_floor) != n_mel:
        raise ValueError(f"mic profile noise floor has {len(noise_floor)} bands, mel has {n_mel}")

    mel_mic = mel * band_gain[np.newaxis, :]
    if noise_floor.max() > 0:
        noise = rng.normal(
            loc=noise_floor, scale=noise_floor * 0.3,
            size=mel.shape
        ).astype(np.float32)
        noise = np.maximum(noise, 0)
        mel_mic = np.maximum(mel_mic, noise)
    return np.clip(mel_mic, 0.0, 1.0)


def process_file(audio_path: Path, label_path: Path, cfg: dict,
                 augment: bool, rir_dir: Path | None,
                 rng: np.random.Generator,
                 device: torch.device,
                 mel_fb: torch.Tensor,
                 window: torch.Tensor,
                 mic_profile: dict | None = None,
                 stems_dir: Path | None = None,
                 stem_variants: list[str] | None = None,
                 mel_cache_dir: Path | None = None,
                 generate_teacher: bool = False,
                 teacher_soft_dir: Path | None = None,
                 noise_dir: Path | None = None,
                 preloaded_audio: np.ndarray | None = None,
                 hybrid_names: list[str] | None = None) -> list[dict]:
    """Process one audio file into (features, targets) pairs.

    Audio loaded with librosa (resampling consistency), then moved to GPU
    for STFT, mel extraction, and augmentation.

    When augmenting, also generates time-stretched variants (resample-based,
    changes pitch — fine for beat detection). Stretched variants get clean
    audio only (no noise/gain/RIR augmentation) to keep dataset size reasonable.

    Stem augmentation (stems_dir + stem_variants):
    If stems_dir is provided and contains Demucs-separated stems for this track,
    generates additional training variants from stem combinations. Each variant
    uses the SAME beat labels (beats happen at the same times regardless of mix).
    Stem variants get clean audio only — the stems themselves are the augmentation.

    Supported stem_variants:
      - "drums": Isolated percussion (teaches kick/snare mel patterns)
      - "no_vocals": drums+bass+other (simulates instrumental sections)
      - "drums_bass": Rhythmic foundation (kick+bass for onset detection)

    hybrid_names: the hybrid features to append, as main() resolved them (it drops them when
    delta or band flux wins); None resolves them from cfg.
    """
    if hybrid_names is None:
        hybrid_names = resolve_hybrid_features(cfg)
    sr = cfg["audio"]["sample_rate"]
    sigma = cfg["labels"]["sigma_frames"]
    frame_rate = cfg["audio"]["frame_rate"]
    target_type = cfg["labels"].get("target_type", "gaussian")

    # --- Fast label pre-check: skip tracks with missing/invalid labels BEFORE
    # loading audio on GPU. Prevents wasting GPU time on tracks that will be
    # discarded after the expensive augmentation step. ---
    labels_type = cfg.get("labels", {}).get("labels_type", "consensus")
    kick_weighted_dir = cfg.get("labels", {}).get("kick_weighted_dir", "")
    if labels_type == "kick_weighted" and kick_weighted_dir:
        kw_path = Path(kick_weighted_dir) / f"{audio_path.stem}.kick_weighted.json"
        if not kw_path.exists():
            return []
        with open(kw_path) as f:
            kw_data = json.load(f)
        if kw_data.get("skipped"):
            return []
        # Labels that record their decoder (ADTOF refined, version 2) must have read the audio exactly as
        # this prep does, or every label sits an mp3 encoder delay off the mel frames.
        from scripts.adtof_labels import check_decoder
        check_decoder(kw_data.get("generator"))
        n_ks = kw_data.get("kick_count", 0) + kw_data.get("snare_count", 0)
        if n_ks < 10:
            print(f"  WARNING: Skipping {audio_path.stem}: only {n_ks} kick+snare events "
                  f"(likely failed drum separation)", flush=True)
            return []

    # Load audio (or use pre-loaded from prefetch thread pool)
    if preloaded_audio is not None:
        audio_np = preloaded_audio
    else:
        audio_np, _ = _load_audio_quiet(str(audio_path), sr)

    # Normalize RMS to simulate firmware AGC level.
    target_rms_db = cfg["audio"].get("target_rms_db", -63)
    rms = np.sqrt(np.mean(audio_np ** 2) + 1e-10)
    target_rms = 10 ** (target_rms_db / 20)
    audio_np = audio_np * (target_rms / rms)

    audio_gpu = torch.from_numpy(audio_np).to(device)

    # Load labels — onset consensus, kick-weighted, or consensus beat labels.
    # Note: kick_weighted pre-check already done above; kw_data is still in scope.
    onset_consensus_dir = cfg.get("labels", {}).get("onset_consensus_dir", "")
    neighbor_weight = cfg.get("labels", {}).get("neighbor_weight", 0.0)
    label_shift_frames = cfg.get("labels", {}).get("label_shift_frames", 0)
    early_neighbor_frames = cfg.get("labels", {}).get("early_neighbor_frames", 0)
    early_neighbor_weight = cfg.get("labels", {}).get("early_neighbor_weight", 0.0)

    if labels_type == "onset_consensus" and onset_consensus_dir:
        # Multi-system onset consensus labels (5 systems).
        # These are acoustic onset positions, not metrical beats — directly
        # matching the onset detection task. Each onset has a strength field
        # encoding the number of agreeing systems (1/5 to 5/5).
        #
        # min_systems filters out low-confidence detections at prep time.
        # Investigation 2026-04-24 (post-v31 collapse) showed that 1- and 2-system
        # detections have mel-diff signal-to-baseline ratio BELOW 1.0× (i.e., they
        # mark frames where mel-energy change is *less* than random), while 3+
        # system events reach 1.65× — matching v29's working kick_weighted labels.
        # Default 1 (=keep everything) preserves backwards compatibility; v32+
        # configs should set min_systems: 3 for clean training signal.
        onset_path = Path(onset_consensus_dir) / f"{audio_path.stem}.onsets.json"
        if not onset_path.exists():
            raise FileNotFoundError(
                f"Onset consensus labels missing for {audio_path.stem}: {onset_path}\n"
                f"Run: python scripts/generate_onset_consensus.py"
            )
        with open(onset_path) as f:
            onset_data = json.load(f)
        min_systems = cfg.get("labels", {}).get("min_systems", 1)
        raw_auto_onsets = onset_data["onsets"]

        # Merge human edit overlay if present (see tools/label-reviewer/).
        # Created entries are human-confirmed and bypass the min_systems filter
        # below; edited/removed entries flow through it like the original auto
        # entries (a removed entry simply doesn't reach this point).
        human_dirs = cfg.get("labels", {}).get("onset_human_dirs", [])
        if human_dirs:
            hit = find_human_edits_for_stem(audio_path.stem, human_dirs)
            if hit is not None:
                edits_path, edits_doc = hit
                try:
                    raw_onsets, merge_stats = apply_human_edits(raw_auto_onsets, edits_doc)
                except HumanEditDriftError as exc:
                    raise HumanEditDriftError(
                        f"{audio_path.stem}: {exc} (overlay: {edits_path})"
                    ) from None
                if merge_stats["edited"] or merge_stats["removed"] or merge_stats["created"]:
                    # Stable single-line marker for grep-able prep summaries.
                    print(
                        f"HUMAN_EDITS_APPLIED {audio_path.stem} "
                        f"edited={merge_stats['edited']} "
                        f"removed={merge_stats['removed']} "
                        f"created={merge_stats['created']} "
                        f"(auto={len(raw_auto_onsets)} -> {merge_stats['total']}) "
                        f"src={edits_path.name}",
                        file=sys.stderr,
                    )
            else:
                raw_onsets = raw_auto_onsets
        else:
            raw_onsets = raw_auto_onsets

        if min_systems > 1:
            # Any entry a human has touched (created from scratch OR edited an
            # auto entry) is curated ground truth and bypasses the min_systems
            # gate. Without `auto_edited` in the bypass list, a human-corrected
            # 1- or 2-system onset would still be dropped — silently discarding
            # the curation work for any onset weak enough to need correcting in
            # the first place. Untouched auto entries (`source == "auto"`) keep
            # the consensus gate.
            HUMAN_TOUCHED = {"human", "auto_edited"}
            filtered = [
                o for o in raw_onsets
                if o.get("source") in HUMAN_TOUCHED or o.get("systems", 0) >= min_systems
            ]
            # Catch the silent-empty-track failure mode: if a label file
            # uses a different schema (e.g. older format with no `systems`
            # field), the filter drops everything and produces empty
            # frame targets, which would otherwise only surface as a
            # mysterious zero-loss-on-this-track much later. Log per
            # track and globally so the precheck or tail of the prep
            # log makes it obvious.
            if len(filtered) == 0 and len(raw_onsets) > 0:
                # Stable single-line marker so a post-prep summary can grep:
                #   grep -c MIN_SYSTEMS_DROPPED_ALL <prep.log>
                # Goes to stderr because all-zero training targets are a
                # silent contamination class — easy to lose in normal stdout
                # progress noise, hard to detect post-hoc once mixed in.
                print(f"MIN_SYSTEMS_DROPPED_ALL {audio_path.stem} "
                      f"min_systems={min_systems} raw_count={len(raw_onsets)} "
                      f"-- training will see all-zero targets for this track. "
                      f"Check label file schema.",
                      file=sys.stderr)
            elif len(raw_onsets) > 0:
                drop_frac = 1.0 - (len(filtered) / len(raw_onsets))
                # Only log when drop is unusually large (> 70% of onsets cut)
                # — the typical filter at min_systems=3 cuts ~50%, so 70%+
                # signals a per-track schema oddity worth investigating.
                # Also grep-able: `grep MIN_SYSTEMS_HEAVY_FILTER <prep.log>`
                if drop_frac > 0.70:
                    print(f"MIN_SYSTEMS_HEAVY_FILTER {audio_path.stem} "
                          f"{len(raw_onsets)} -> {len(filtered)} onsets "
                          f"({100*drop_frac:.0f}% dropped at min_systems={min_systems})",
                          file=sys.stderr)
        else:
            filtered = raw_onsets
        beat_times = np.array([o["time"] for o in filtered])
        beat_strengths = np.array([o["strength"] for o in filtered])
    elif labels_type == "instrument" and kick_weighted_dir:
        # Per-instrument onset targets: 3 channels (kick/snare/hihat).
        # Each channel gets an independent binary target from the kick_weighted
        # label type field. The model learns to classify onset type, and the
        # firmware can choose which channels to use for visual pulse.
        kw_path = Path(kick_weighted_dir) / f"{audio_path.stem}.kick_weighted.json"
        if not kw_path.exists():
            raise FileNotFoundError(
                f"Kick-weighted labels missing for {audio_path.stem}: {kw_path}\n"
                f"Run: python scripts/generate_kick_weighted_targets.py"
            )
        with open(kw_path) as f:
            kw_data = json.load(f)
        from scripts.adtof_labels import check_decoder
        check_decoder(kw_data.get("generator"))
        # Build per-instrument time/type arrays (used later by make_instrument_targets)
        beat_times = np.array([o["time"] for o in kw_data["onsets"]])
        beat_types = [o["type"] for o in kw_data["onsets"]]
        beat_strengths = None  # not used for instrument targets
    elif labels_type == "kick_weighted" and kick_weighted_dir:
        # kw_data already loaded and validated in fast pre-check above
        beat_times = np.array([o["time"] for o in kw_data["onsets"]])
        beat_strengths = np.array([o["weight"] for o in kw_data["onsets"]])
    elif labels_type == "consensus_kick_weighted" and kick_weighted_dir:
        # Consensus beats for timing accuracy, kick_weighted for instrument type.
        # Each consensus beat is matched to the nearest kick_weighted onset within
        # ±70ms. Kicks/snares keep weight 1.0, hihats get weight 0.0 (suppress),
        # unmatched beats keep their consensus strength (musically important).
        with open(label_path) as f:
            labels = json.load(f)
        hits = [h for h in labels["hits"] if h.get("expectTrigger", True)]
        beat_times = np.array([h["time"] for h in hits])
        beat_strengths = np.array([h.get("strength", 1.0) for h in hits])

        kw_path = Path(kick_weighted_dir) / f"{audio_path.stem}.kick_weighted.json"
        if kw_path.exists() and len(beat_times) > 0:
            with open(kw_path) as f:
                kw_data = json.load(f)
            from scripts.adtof_labels import check_decoder
            check_decoder(kw_data.get("generator"))
            kw_times = np.array([o["time"] for o in kw_data["onsets"]])
            kw_types = [o["type"] for o in kw_data["onsets"]]
            if len(kw_times) > 0:
                for i, bt in enumerate(beat_times):
                    nearest_idx = int(np.argmin(np.abs(kw_times - bt)))
                    if abs(kw_times[nearest_idx] - bt) <= 0.07:
                        if kw_types[nearest_idx] == "hihat":
                            beat_strengths[i] = 0.0
    else:
        # Default fallback: load timestamps from a "hits" array in label_path.
        # SAFETY: this codepath has historically been used for both onset-style
        # labels and beat-consensus labels with identical schema, which silently
        # injected beat-detection bias when the labels_dir pointed at a beat
        # tracker output. The task is ONSET detection (see CLAUDE.md "Task is
        # onset detection, not beat detection"). Refuse to load if the path
        # name marks the labels as beat-only.
        ld = str(label_path).lower()
        if any(marker in ld for marker in ('consensus_v', 'consensus-3sys',
                                            'consensus-combined', 'beat_this',
                                            'beatnet', 'demucs_beats', 'allin1')):
            raise ValueError(
                f"Refusing to load beat-consensus labels for onset training: "
                f"{label_path}\n"
                f"This directory contains beat tracker output (4-on-the-floor "
                f"metrical positions), not onset events. Loading it would teach "
                f"the model to fire only on beats, which is not the deployment "
                f"task. Point --labels-dir at an onset-labeled directory "
                f"(onsets_consensus/, kick_weighted_drums/, etc.). See CLAUDE.md."
            )
        with open(label_path) as f:
            labels = json.load(f)
        hits = [h for h in labels["hits"] if h.get("expectTrigger", True)]
        # Note: variable kept as `beat_times` for downstream-compat with the
        # rest of this function. These are ONSET times when the path is an
        # onset directory; the variable name is a legacy from when this code
        # also supported beat targets (now refused above).
        beat_times = np.array([h["time"] for h in hits])
        beat_strengths = np.array([h.get("strength", 1.0) for h in hits])

    results = []

    # Time-stretch factors: original speed + stretched variants when augmenting.
    # Resample-based stretch changes pitch (fine for onset detection — onsets
    # happen at the same scaled times regardless of pitch).
    # Diversifies BPM distribution — training data is 33.5% at 120-140 BPM.
    time_stretch_factors = [1.0]
    if augment:
        ts_factors = cfg.get("augmentation", {}).get("time_stretch_factors", [])
        time_stretch_factors.extend(ts_factors)

    # Pitch-shift semitones: key-invariant augmentation.
    # Beat This! ablation: removing pitch shift drops F1 by 4.3 points.
    # Applied to original speed audio only (pitch-shifted + time-stretched
    # would be redundant and triple the dataset size).
    pitch_shifts = [0]  # 0 = no shift (original)
    if augment:
        ps_semitones = cfg.get("augmentation", {}).get("pitch_shift_semitones", [])
        pitch_shifts.extend(ps_semitones)

    for speed in time_stretch_factors:
        if speed == 1.0:
            src_audio = audio_gpu
            src_beats = beat_times
            src_strengths = beat_strengths
        else:
            # Resample to simulate tempo change: speed > 1 = faster
            try:
                src_audio = torchaudio.functional.resample(
                    audio_gpu.unsqueeze(0), int(sr * speed), sr).squeeze(0)
            except Exception as e:
                import logging
                logging.warning(f"Time-stretch {speed:.2f}x failed for "
                                f"{audio_path.name}: {e}")
                continue
            src_beats = beat_times / speed
            src_strengths = beat_strengths  # Strengths don't change with speed

        # Full augmentation only for original speed; clean only for stretched
        if augment and speed == 1.0:
            variants = augment_audio(src_audio, sr, rir_dir, rng, device,
                                        noise_dir=noise_dir)
        else:
            tag = f"stretch{speed:.2f}" if speed != 1.0 else "clean"
            variants = [(tag, src_audio)]

        # Pitch-shifted variants (original speed only, clean audio)
        # Beat times don't change with pitch shift — only key/timbre changes.
        #
        # We avoid torchaudio.functional.pitch_shift because its internal
        # resample step builds a sinc kernel proportional to orig_freq * new_freq / GCD².
        # With exact semitone ratios the GCD is 1-2, creating 0.5-1.3 GB kernels
        # that OOM on 10 GB GPUs. Instead: phase_vocoder + resample with a rounded
        # frequency ratio (GCD increases ~1000x, kernel drops to < 2 KB, <0.35% error).
        if augment and speed == 1.0:
            for semitones in pitch_shifts:
                if semitones == 0:
                    continue
                try:
                    rate = 2 ** (semitones / 12)
                    # Run pitch shift on CPU to avoid GPU OOM on long tracks.
                    # The augmented variants list holds ~10 GPU tensors; adding
                    # STFT workspace on top exceeds 10 GB for tracks > 5 min.
                    # CPU pitch shift takes ~1s/track — negligible vs GPU savings.
                    src_cpu = src_audio.cpu()
                    n_fft = 512
                    hop = n_fft // 4
                    freq_bins = n_fft // 2 + 1
                    win = torch.hann_window(n_fft)
                    spec = torch.stft(src_cpu, n_fft=n_fft, hop_length=hop,
                                      window=win, return_complex=True)
                    phase_advance = torch.linspace(
                        0, math.pi * hop, freq_bins)[..., None]
                    stretched_spec = torchaudio.functional.phase_vocoder(
                        spec.unsqueeze(0), rate, phase_advance)
                    stretched = torch.istft(stretched_spec.squeeze(0), n_fft=n_fft,
                                           hop_length=hop, window=win)
                    # Resample back to original length (restores duration, shifts pitch).
                    # Round source freq to nearest 100 for large GCD → tiny sinc kernel.
                    orig_freq = round(int(sr / rate) / 100) * 100
                    if orig_freq < 100:
                        orig_freq = 100
                    shifted = torchaudio.functional.resample(
                        stretched.unsqueeze(0), orig_freq, sr).squeeze(0)
                    # Trim or pad to original length
                    if len(shifted) > len(src_audio):
                        shifted = shifted[:len(src_audio)]
                    elif len(shifted) < len(src_audio):
                        shifted = torch.nn.functional.pad(shifted, (0, len(src_audio) - len(shifted)))
                    variants.append((f"pitch{semitones:+d}st", shifted.to(device)))
                    del src_cpu, spec, stretched_spec, stretched
                except Exception as e:
                    import logging
                    logging.warning(f"Pitch shift {semitones:+d}st failed for "
                                    f"{audio_path.name}: {e}")

        for aug_name, aug_audio in variants:
            cache_key = f"{speed:.2f}_{aug_name}"
            cached_path = (mel_cache_dir / audio_path.stem / f"{cache_key}.npy"
                           if mel_cache_dir else None)

            if cached_path and cached_path.exists():
                mel = np.load(cached_path)
            else:
                mel = firmware_mel_spectrogram(aug_audio, cfg, mel_fb, window)
                # Apply mic transfer function if calibration profile provided.
                if mic_profile is not None:
                    mel = _apply_mic_profile(mel, mic_profile, rng)
                if cached_path:
                    try:
                        cached_path.parent.mkdir(parents=True, exist_ok=True)
                        np.save(cached_path, mel)
                    except OSError:
                        # Disk full or mkdir fail — delete partial file, skip caching
                        cached_path.unlink(missing_ok=True)

            n_frames = mel.shape[0]
            if labels_type == "instrument":
                targets = make_instrument_targets(
                    src_beats, beat_types, n_frames, frame_rate)
            else:
                targets = make_onset_targets(src_beats, n_frames, frame_rate, sigma,
                                            target_type=target_type,
                                            strengths=src_strengths,
                                            neighbor_weight=neighbor_weight,
                                            label_shift_frames=label_shift_frames,
                                            early_neighbor_frames=early_neighbor_frames,
                                            early_neighbor_weight=early_neighbor_weight)

            # Save raw mel (before hybrid features) for spectral conditioning variant.
            # Spectral conditioning operates on mel bands, not hybrid features.
            # NOTE: This is an alias (not a copy). This is safe because
            # append_hybrid_features() returns a NEW array via np.concatenate,
            # so `mel` gets rebound while `mel_raw` still points at the original.
            # apply_spectral_conditioning() also copies internally. If a future
            # refactor adds in-place modification of `mel` before this point,
            # change to mel_raw = mel.copy().
            mel_raw = mel

            # Compute hybrid features inline if enabled. The list of hybrid
            # feature names is resolved via `resolve_hybrid_features` — works
            # for both the legacy `use_hybrid: true` (→ [flatness, raw_flux])
            # and the new `hybrid_features: [flatness, raw_flux, crest, hfc]`
            # config forms; main() passes the list it settled on.
            if hybrid_names:
                mel = append_hybrid_features(
                    mel_raw, audio=audio_np,
                    mel_db_range=cfg["audio"].get("mel_db_range", 60.0),
                    features=hybrid_names)

            result = {
                "mel": mel,
                "target": targets,
                "aug": aug_name,
                "source": audio_path.stem,
            }

            # Teacher targets for knowledge distillation
            if generate_teacher:
                if teacher_soft_dir is not None:
                    # Madmom CNN soft labels: continuous [0,1] activations resampled
                    # from 100 Hz to firmware frame rate. Preserves activation shape
                    # (rise/attack/decay) for MSE distillation.
                    soft = load_soft_teacher_labels(
                        teacher_soft_dir, audio_path.stem, n_frames, frame_rate,
                        speed=speed)
                    if soft is not None:
                        result["teacher"] = soft
                    else:
                        # Soft label missing for this track — fall back to Gaussians
                        result["teacher"] = make_teacher_targets(
                            src_beats, n_frames, frame_rate, strengths=src_strengths, sigma=1.5)
                else:
                    # Fallback: consensus-strength-weighted Gaussians
                    result["teacher"] = make_teacher_targets(
                        src_beats, n_frames, frame_rate, strengths=src_strengths, sigma=1.5)

            results.append(result)

            # Spectral conditioning variant (only for original speed, clean)
            if augment and aug_name == "clean" and speed == 1.0:
                cond_cache_key = f"{speed:.2f}_conditioned"
                cond_cached = (mel_cache_dir / audio_path.stem / f"{cond_cache_key}.npy"
                               if mel_cache_dir else None)
                if cond_cached and cond_cached.exists():
                    conditioned_mel = np.load(cond_cached)
                else:
                    # Use mel_raw (30-dim) — spectral conditioning operates on
                    # mel bands, not hybrid features. Hybrid appended after.
                    conditioned_mel = apply_spectral_conditioning(mel_raw)
                    if cond_cached:
                        np.save(cond_cached, conditioned_mel)
                if hybrid_names:
                    conditioned_mel = append_hybrid_features(
                        conditioned_mel, audio=audio_np,
                        mel_db_range=cfg["audio"].get("mel_db_range", 60.0),
                        features=hybrid_names)
                cond_result = {
                    "mel": conditioned_mel,
                    "target": targets,
                    "aug": "conditioned",
                    "source": audio_path.stem,
                }
                if generate_teacher and "teacher" in result:
                    cond_result["teacher"] = result["teacher"]  # Same beats, different mel
                results.append(cond_result)

    # Stem augmentation: generate additional variants from Demucs-separated stems.
    # Uses the same beat labels — beats happen at the same times regardless of mix.
    # Only at original speed, clean audio (the stem itself is the augmentation).
    if stems_dir and stem_variants:
        # Check both {stems_dir}/htdemucs/{track}/ and {stems_dir}/{track}/
        stem_dir = stems_dir / "htdemucs" / audio_path.stem
        if not stem_dir.exists():
            stem_dir = stems_dir / audio_path.stem
        if stem_dir.exists():
            stem_mixes = {
                "drums": ["drums"],
                "no_vocals": ["drums", "bass", "other"],
                "drums_bass": ["drums", "bass"],
            }
            for variant_name in stem_variants:
                stem_names = stem_mixes.get(variant_name)
                if not stem_names:
                    continue
                # Load and sum the requested stems
                stem_audio = None
                all_found = True
                for sn in stem_names:
                    stem_path = stem_dir / f"{sn}.wav"
                    if not stem_path.exists():
                        all_found = False
                        break
                    sw, stem_sr = _load_wav(stem_path)
                    # Mix to mono
                    sw = sw.mean(dim=0)
                    # Resample to training sample rate if needed
                    if stem_sr != sr:
                        sw = torchaudio.functional.resample(sw, stem_sr, sr)
                    if stem_audio is None:
                        stem_audio = sw
                    else:
                        # Align lengths (stems should be same length but be safe)
                        min_len = min(len(stem_audio), len(sw))
                        stem_audio = stem_audio[:min_len] + sw[:min_len]

                if not all_found or stem_audio is None:
                    continue

                # Normalize RMS to match firmware AGC level (same as full mix)
                stem_np = stem_audio.numpy()
                rms = np.sqrt(np.mean(stem_np ** 2) + 1e-10)
                if rms > 1e-8:  # Skip near-silent stems
                    target_rms = 10 ** (target_rms_db / 20)
                    stem_np = stem_np * (target_rms / rms)

                    stem_cache_key = f"1.00_stem_{variant_name}"
                    stem_cached = (mel_cache_dir / audio_path.stem / f"{stem_cache_key}.npy"
                                   if mel_cache_dir else None)
                    if stem_cached and stem_cached.exists():
                        mel = np.load(stem_cached)
                    else:
                        stem_gpu = torch.from_numpy(stem_np).to(device)
                        mel = firmware_mel_spectrogram(stem_gpu, cfg, mel_fb, window)
                        if mic_profile is not None:
                            mel = _apply_mic_profile(mel, mic_profile, rng)
                        if stem_cached:
                            stem_cached.parent.mkdir(parents=True, exist_ok=True)
                            np.save(stem_cached, mel)
                    n_frames = mel.shape[0]
                    targets = make_onset_targets(beat_times, n_frames, frame_rate,
                                                sigma, target_type=target_type,
                                                strengths=beat_strengths,
                                                neighbor_weight=neighbor_weight,
                                                label_shift_frames=label_shift_frames,
                                                early_neighbor_frames=early_neighbor_frames,
                                                early_neighbor_weight=early_neighbor_weight)
                    if hybrid_names:
                        mel = append_hybrid_features(
                            mel, audio=stem_np,
                            mel_db_range=cfg["audio"].get("mel_db_range", 60.0),
                            features=hybrid_names)
                    stem_result = {
                        "mel": mel,
                        "target": targets,
                        "aug": f"stem_{variant_name}",
                        "source": audio_path.stem,
                    }
                    if generate_teacher:
                        soft = (load_soft_teacher_labels(teacher_soft_dir, audio_path.stem, n_frames, frame_rate)
                                if teacher_soft_dir is not None else None)
                        if soft is not None:
                            stem_result["teacher"] = soft
                        else:  # no soft labels asked for, or none for this track: Gaussians, as the main path
                            stem_result["teacher"] = make_teacher_targets(
                                beat_times, n_frames, frame_rate,
                                strengths=beat_strengths, sigma=1.5)
                    results.append(stem_result)

    return results


def chunk_data(mel: np.ndarray, target: np.ndarray,
               chunk_frames: int, chunk_stride: int,
               teacher_target: np.ndarray | None = None,
               use_delta: bool = False,
               use_band_flux: bool = False) -> tuple:
    """Split mel/target arrays into overlapping fixed-length chunks.

    If use_delta=True, appends first-order mel differences as additional
    channels: mel[t] - mel[t-1]. Output shape becomes (N, chunk_frames, 2*n_mels).
    If use_band_flux=True, appends 3 band-grouped HWR flux channels.
    Hybrid features (flatness + flux) are pre-computed in process_file, not here.
    """
    n_frames = mel.shape[0]

    if use_delta:
        mel = append_delta_features(mel)
    elif use_band_flux:
        mel = append_band_flux_features(mel)
    has_teacher = teacher_target is not None

    if n_frames < chunk_frames:
        pad_mel = np.zeros((chunk_frames, mel.shape[1]), dtype=mel.dtype)
        target_shape = (chunk_frames,) + target.shape[1:]
        pad_target = np.zeros(target_shape, dtype=target.dtype)
        pad_mel[:n_frames] = mel
        pad_target[:n_frames] = target
        pad_teacher = None
        if has_teacher:
            pad_teacher = np.zeros(chunk_frames, dtype=teacher_target.dtype)
            pad_teacher[:n_frames] = teacher_target
        return pad_mel[np.newaxis], pad_target[np.newaxis], \
               pad_teacher[np.newaxis] if pad_teacher is not None else None

    chunks_mel = []
    chunks_target = []
    chunks_teacher = [] if has_teacher else None
    for start in range(0, n_frames - chunk_frames + 1, chunk_stride):
        chunks_mel.append(mel[start:start + chunk_frames])
        chunks_target.append(target[start:start + chunk_frames])
        if has_teacher:
            chunks_teacher.append(teacher_target[start:start + chunk_frames])

    teacher_arr = np.array(chunks_teacher) if has_teacher else None
    return np.array(chunks_mel), np.array(chunks_target), teacher_arr


def main():
    parser = argparse.ArgumentParser(description="Prepare dataset for onset activation CNN")
    parser.add_argument("--config", default="configs/default.yaml", help="Config file path")
    parser.add_argument("--augment", action="store_true", help="Apply acoustic environment augmentation")
    parser.add_argument("--audio-dir", default=None, help="Override audio directory from config")
    parser.add_argument("--labels-dir", default=None, help="Override labels directory from config")
    parser.add_argument("--output-dir", default=None, help="Override output directory from config")
    parser.add_argument("--rir-dir", default=None, help="Directory of room impulse responses (.wav/.npy)")
    parser.add_argument("--noise-dir", default=None,
                        help="Directory of environmental noise clips organized by category "
                             "(e.g., crowd/, traffic/, weather/). Mixed at random SNR 3-15 dB.")
    parser.add_argument("--mic-profile", default=None,
                        help="Mic calibration profile (.npz from calibrate_mic.py). "
                             "Applied to all mel spectrograms to simulate mic response.")
    parser.add_argument("--exclude-dir", action="append", default=None,
                        help="Directory of audio files to exclude from training (e.g., test set). "
                             "Files with matching stems are filtered out to prevent data leakage. "
                             "Can be passed multiple times to exclude from multiple directories.")
    parser.add_argument("--auto-clean-stale", action="store_true",
                        help="In non-interactive mode, auto-delete stale processed_v* dirs and "
                             "mel_cache entries whose config hash doesn't match. Prevents silent "
                             "disk exhaustion mid-run.")
    parser.add_argument("--stems-dir", default=None,
                        help="Directory of Demucs-separated stems (from batch_demucs_separate.py). "
                             "Generates additional training variants from stem combinations.")
    parser.add_argument("--stem-variants", default=None,
                        help="Comma-separated stem variants to generate. "
                             "Options: drums, no_vocals, drums_bass (default: drums)")
    parser.add_argument("--teacher", action="store_true",
                        help="Generate consensus-strength-weighted teacher labels (Y_teacher_*.npy) for distillation")
    parser.add_argument("--teacher-soft-dir", default=None,
                        help="Directory of madmom soft onset labels (.onsets_teacher.json at 100 Hz). "
                             "Resampled to firmware frame rate for MSE distillation. Implies --teacher.")
    parser.add_argument("--delta", action="store_true",
                        help="Append first-order mel differences as additional input channels (26→52 features)")
    parser.add_argument("--band-flux", action="store_true", dest="band_flux",
                        help="Append 3 band-grouped HWR mel flux channels (26→29 features)")
    parser.add_argument("--seed", default=None, type=int, help="Random seed for augmentation")
    parser.add_argument("--device", default=None, help="Device: cuda, cpu, or auto (default: auto)")
    parser.add_argument("--no-cache", action="store_true",
                        help="Disable mel spectrogram caching (recompute everything)")
    parser.add_argument("--clear-cache", action="store_true",
                        help="Clear existing mel cache before starting")
    args = parser.parse_args()

    cfg = load_config(args.config)

    # A config that trains on a label set (scripts/label_set.py) reads its kick_weighted_dir only
    # when that dir was assembled from exactly that set: never a partial download, another set's
    # dir, or the old band-generator labels left at the same path.
    label_set_path = cfg.get("labels", {}).get("label_set")
    if label_set_path:
        from scripts import label_set
        record = label_set.check_assembled(Path(cfg["labels"]["kick_weighted_dir"]),
                                           label_set.load(label_set_path))
        print(f"Label set {record['label_set']['name']}: {record['clips']} clips, "
              f"{len(record['jobs'])} jobs")

    audio_dir = Path(args.audio_dir or cfg["data"]["audio_dir"])
    labels_dir = Path(args.labels_dir or cfg["data"]["labels_dir"])
    output_dir = Path(args.output_dir or cfg["data"]["processed_dir"])
    rir_dir = Path(args.rir_dir) if args.rir_dir else Path(cfg["data"].get("rir_dir", "data/rir"))
    _noise = args.noise_dir or cfg["data"].get("noise_dir")
    noise_dir = Path(_noise) if _noise else None
    stems_dir = Path(args.stems_dir) if args.stems_dir else None
    stem_variant_list = None
    if stems_dir:
        valid_variants = {"drums", "no_vocals", "drums_bass"}
        stem_variant_list = [v.strip() for v in (args.stem_variants or "drums").split(",")]
        unknown = set(stem_variant_list) - valid_variants
        if unknown:
            print(f"ERROR: Unknown stem variants: {unknown}. "
                  f"Valid options: {sorted(valid_variants)}", file=sys.stderr)
            sys.exit(1)
    seed = args.seed if args.seed is not None else cfg["training"]["seed"]

    if args.device is None or args.device == "auto":
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    else:
        device = torch.device(args.device)
    print(f"Using device: {device}")

    output_dir.mkdir(parents=True, exist_ok=True)

    # Which mel front end these features are (#291). train.py and export_tflite.py carry the
    # record into the model header, and the firmware refuses a front end it doesn't run. A dir
    # holding another front end's work (or work from before the record existed) is refused,
    # not resumed: a resume would merge both into one dataset.
    frontend = frontend_record(check_mel_filterbank_cfg(cfg))
    record_path = output_dir / MEL_FRONTEND_RECORD
    if record_path.exists():
        if json.loads(record_path.read_text()) != frontend:
            print(f"ERROR: {output_dir} was prepared with mel front end "
                  f"{record_path.read_text().strip()}, not this run's {frontend}. "
                  f"Use another --output-dir or delete it.", file=sys.stderr)
            sys.exit(1)
    else:
        earlier = sorted(p.name for p in output_dir.iterdir()
                         if p.name.startswith((".prep_", "X_", "Y_")))
        if earlier:
            print(f"ERROR: {output_dir} holds earlier prep output ({', '.join(earlier[:4])}) "
                  f"with no {MEL_FRONTEND_RECORD}, so its front end is unknown. "
                  f"Use another --output-dir or delete it.", file=sys.stderr)
            sys.exit(1)
        write_mel_frontend_record(output_dir, frontend)

    # --- Disk space pre-check ---
    # Actual merge step requires:
    #   - final X+Y arrays (~100-130 GB each = ~260 GB for both)
    #   - shard intermediates kept during merge (~120 GB at end of shard phase)
    #   - merge temp workspace (≈final_size × 1.2 via os.replace rename)
    # The disk precheck below uses a CONFIG-DRIVEN estimate calibrated
    # against v32 (30 mel × 6732 input files → ~250 GB peak during merge
    # transition). Linear scaling with n_mels and file count.
    #
    # History: v30 merge failed 2026-04-23 with 200 GB free → bumped to
    # 450 GB hardcoded → lowered to 300 GB once v31 ran cleanly at 334
    # GB → still over-conservative at 30 mel and catastrophically under-
    # conservative at 60+ mel (2026-04-25/26 v33 crashes at 60 and 80 mel
    # both passed the 300 GB precheck and crashed mid-pipeline). The
    # dynamic formula below catches under-sized volumes at startup.
    def estimate_peak_disk_gb(n_files: int) -> tuple[float, str]:
        """Upper-bound peak disk during prep, calibrated against v33 actuals.
        Returns (gb, reasoning) for the error message.

        Recalibrated 2026-04-27 from 250 → 150 GB after v33 50-mel
        post-reclaim peak measured at 205 GB (= 150 × 50/30 × 1.0 + 30
        scratch ≈ 280 GB upper bound, with 75 GB margin to actual). The
        old 250 GB baseline was from pre-reclaim measurements where the
        mel_cache was pinned across merges; the per-merge reclaim landed
        in #95 cuts peak disk by ~40%.
        """
        n_mels_cfg = cfg["audio"].get("n_mels", 30)
        chunk_frames_cfg = cfg["training"].get("chunk_frames", 128)
        REF_PEAK_GB = 150  # v33 post-reclaim baseline at 30-mel-equivalent
        REF_MELS = 30
        REF_FILES = 6732
        REF_CHUNK_FRAMES = 128
        scale = (
            (n_mels_cfg / REF_MELS)
            * (max(1, n_files) / REF_FILES)
            * (chunk_frames_cfg / REF_CHUNK_FRAMES)
        )
        # Merge buffers scale with the data too: a fixed 30 GB refused a 100-track prep (or a
        # test's eight) on a volume that holds it many times over. Full size is unchanged.
        scratch = 30 * min(1.0, scale)
        peak = REF_PEAK_GB * scale + scratch
        reasoning = (
            f"~{REF_PEAK_GB} GB v32 baseline × n_mels/{REF_MELS}={n_mels_cfg/REF_MELS:.2f} "
            f"× n_files/{REF_FILES}={max(1, n_files)/REF_FILES:.2f} "
            f"× chunk_frames/{REF_CHUNK_FRAMES}={chunk_frames_cfg/REF_CHUNK_FRAMES:.2f} "
            f"+ {scratch:.0f} GB scratch = {peak:.0f} GB"
        )
        return peak, reasoning

    # --- Clean up old processed dirs ---
    # Each version creates a new processed_v{N} dir but old ones were never
    # auto-cleaned, causing 100+ GB of dead data to accumulate.
    output_parent = output_dir.parent
    output_name = output_dir.name
    old_processed = sorted(
        d for d in output_parent.iterdir()
        if d.is_dir() and d.name.startswith("processed_") and d.name != output_name
    )
    if old_processed:
        old_processed_sizes = [
            (d, sum(f.stat().st_size for f in d.rglob("*") if f.is_file()))
            for d in old_processed
        ]
        old_total = sum(s for _, s in old_processed_sizes)
        old_total_gb = old_total / (1024 ** 3)
        print(f"\nFound {len(old_processed)} old processed dir(s) "
              f"({old_total_gb:.1f} GB total):")
        for d, d_size in old_processed_sizes:
            print(f"  {d.name}: {d_size / (1024**3):.1f} GB")
        auto_clean = getattr(args, "auto_clean_stale", False)
        if auto_clean or sys.stdin.isatty():
            if auto_clean:
                resp = "y"
                print("  --auto-clean-stale: deleting all old processed dirs.")
            else:
                resp = input("Delete old processed dirs to free space? [y/N] ").strip().lower()
            if resp == "y":
                for d in old_processed:
                    shutil.rmtree(d)
                    print(f"  Deleted {d.name}")
                # Re-check free space
                free_gb = shutil.disk_usage(output_dir).free / (1024 ** 3)
                print(f"  Free space now: {free_gb:.1f} GB")
        else:
            print("  (Non-interactive — skipping auto-delete. "
                  "Run interactively or pass --auto-clean-stale.)")

    # --- Prune stale mel cache entries ---
    mel_cache_base = Path(cfg.get("data", {}).get("mel_cache_dir", "data/mel_cache"))
    if mel_cache_base.exists():
        current_cache_key = compute_mel_cache_key(
            cfg, args.augment, seed,
            mic_profile_path=getattr(args, 'mic_profile', None),
            rir_dir=str(rir_dir) if rir_dir else None,
            stems_dir=str(stems_dir) if stems_dir else None,
            stem_variants=stem_variant_list,
        )
        stale_caches = [
            d for d in mel_cache_base.iterdir()
            if d.is_dir() and d.name != current_cache_key
        ]
        if stale_caches:
            stale_cache_sizes = {
                d: sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                for d in stale_caches
            }
            stale_total = sum(stale_cache_sizes.values())
            stale_gb = stale_total / (1024 ** 3)
            if stale_gb > 1.0:
                print(f"\nFound {len(stale_caches)} stale mel cache dir(s) "
                      f"({stale_gb:.1f} GB, config hash mismatch):")
                for d in stale_caches:
                    d_size = stale_cache_sizes[d]
                    print(f"  {d.name}: {d_size / (1024**3):.1f} GB")
                auto_clean = getattr(args, "auto_clean_stale", False)
                if auto_clean or sys.stdin.isatty():
                    if auto_clean:
                        resp = "y"
                        print("  --auto-clean-stale: deleting all stale mel caches.")
                    else:
                        resp = input("Delete stale mel caches? [y/N] ").strip().lower()
                    if resp == "y":
                        for d in stale_caches:
                            shutil.rmtree(d)
                            print(f"  Deleted {d.name}")
                else:
                    print("  (Non-interactive — skipping. Delete manually or "
                          "pass --auto-clean-stale.)")

    # The dynamic disk precheck has been moved AFTER pairs construction
    # (post-exclude-dirs, post-quality-filter) so we know the actual file
    # count for the run. See `estimate_peak_disk_gb()` definition above
    # and the precheck below the val_split block.

    rng = np.random.default_rng(seed)

    # Load mic calibration profile if provided
    mic_profile = None
    if args.mic_profile:
        profile_path = Path(args.mic_profile)
        if not profile_path.exists():
            print(f"ERROR: Mic profile not found: {profile_path}", file=sys.stderr)
            sys.exit(1)
        data = np.load(profile_path)
        mic_profile = {
            "band_gain": data["band_gain"].astype(np.float32),
            "noise_floor": data["noise_floor"].astype(np.float32),
        }
        # Load gain-aware fields if present
        if "noise_floor_by_gain" in data:
            mic_profile["noise_floor_by_gain"] = data["noise_floor_by_gain"].astype(np.float32)
            mic_profile["hw_gain_levels"] = data["hw_gain_levels"]
            if "recommended_gain_min" in data:
                mic_profile["recommended_gain_min"] = int(data["recommended_gain_min"])
                mic_profile["recommended_gain_max"] = int(data["recommended_gain_max"])
        # A profile is per mel band, measured on a device. One measured with a different band
        # count describes other bands: interpolating it onto this front end (what this used to
        # do, 26 -> 50) would train on a mic response nobody measured. Re-capture instead.
        n_mels = cfg["audio"]["n_mels"]
        widths = {k: v.shape[-1] for k, v in mic_profile.items()
                  if k in ("band_gain", "noise_floor", "noise_floor_by_gain")}
        if any(w != n_mels for w in widths.values()):
            print(f"ERROR: mic profile {profile_path} has {widths} bands, the front end has "
                  f"{n_mels}. Re-capture it on a {n_mels}-band firmware "
                  f"(scripts/calibrate_mic.py), or run without --mic-profile.", file=sys.stderr)
            sys.exit(1)
        print(f"Mic profile loaded: {profile_path}")
        print(f"  Band gain range: [{mic_profile['band_gain'].min():.3f}, {mic_profile['band_gain'].max():.3f}]")
        print(f"  Noise floor range: [{mic_profile['noise_floor'].min():.4f}, {mic_profile['noise_floor'].max():.4f}]")
        # Override recommended gain max with config hw_gain_max if set
        # This must agree with firmware AdaptiveMic.h hwGainMaxSignal
        hw_gain_max = cfg.get("audio", {}).get("hw_gain_max")
        if hw_gain_max is not None and "noise_floor_by_gain" in mic_profile:
            mic_profile["recommended_gain_max"] = int(hw_gain_max)
            if "recommended_gain_min" not in mic_profile:
                mic_profile["recommended_gain_min"] = 0
        if "noise_floor_by_gain" in mic_profile:
            g = mic_profile["hw_gain_levels"]
            print(f"  Gain-aware: {len(g)} levels ({g[0]}-{g[-1]})")
            if "recommended_gain_min" in mic_profile:
                print(f"  AGC range: [{mic_profile['recommended_gain_min']} - {mic_profile['recommended_gain_max']}]"
                      f"{' (from config hw_gain_max)' if hw_gain_max is not None else ''}")

    # Precompute mel filterbank and window on device (reused for every file)
    mel_fb = _build_mel_filterbank(cfg, device)
    n_fft = cfg["audio"]["n_fft"]
    window = torch.hamming_window(n_fft, periodic=False).to(device)

    # Mel cache: reuse computed mels when only labels change
    mel_cache_dir = None
    if not args.no_cache:
        cache_key = compute_mel_cache_key(
            cfg, args.augment, seed,
            mic_profile_path=args.mic_profile,
            rir_dir=str(rir_dir) if rir_dir else None,
            stems_dir=str(stems_dir) if stems_dir else None,
            stem_variants=stem_variant_list,
        )
        mel_cache_base = Path(cfg.get("data", {}).get("mel_cache_dir", "data/mel_cache"))
        mel_cache_dir = mel_cache_base / cache_key
        if args.clear_cache and mel_cache_dir.exists():
            shutil.rmtree(mel_cache_dir)
            print(f"Cleared mel cache: {mel_cache_dir}")
        mel_cache_dir.mkdir(parents=True, exist_ok=True)
        cached_count = sum(1 for d in mel_cache_dir.iterdir() if d.is_dir())
        print(f"Mel cache: {mel_cache_dir} ({cached_count} tracks cached)")

    # Find paired audio + label files (non-recursive — audio_dir should be flat)
    audio_extensions = {".mp3", ".wav", ".flac", ".ogg"}
    subdirs = [d for d in audio_dir.iterdir() if d.is_dir()]
    if subdirs:
        print(f"WARNING: audio_dir has {len(subdirs)} subdirectories that will be ignored "
              f"(iterdir is non-recursive). Use audio/combined/ for flat namespace.",
              file=sys.stderr)
    audio_files = sorted(f for f in audio_dir.iterdir() if f.is_file() and f.suffix.lower() in audio_extensions)

    pairs = []
    seen_stems = set()
    for af in audio_files:
        if af.stem in seen_stems:
            print(f"WARNING: Duplicate stem '{af.stem}' — skipping {af}", file=sys.stderr)
            continue
        seen_stems.add(af.stem)
        # Marker file just needs to exist for the audio to enter the trainset;
        # the actual label content is loaded later from the labels_type-specific
        # dir (kick_weighted_dir / onset_consensus_dir / etc.). We accept any of
        # the historical marker shapes so we can drop legacy beat-tracker
        # symlinks in labels/combined without breaking pairing.
        label_candidates = [
            af.parent / f"{af.stem}.beats.json",
            labels_dir / f"{af.stem}.beats.json",
            labels_dir / f"{af.stem}.onsets.json",
            labels_dir / f"{af.stem}.kick_weighted.json",
        ]
        for lf in label_candidates:
            if lf.exists():
                pairs.append((af, lf))
                break

    if not pairs:
        print(f"No paired audio+label files found.\n"
              f"  Audio dir: {audio_dir}\n"
              f"  Labels dir: {labels_dir}", file=sys.stderr)
        sys.exit(1)

    # Exclude test tracks to prevent data leakage.
    # args.exclude_dir is a list (action='append') so multiple dirs can be passed.
    if args.exclude_dir:
        audio_exts = {".mp3", ".wav", ".flac", ".ogg"}
        exclude_stems: set[str] = set()
        for exclude_entry in args.exclude_dir:
            exclude_path = Path(exclude_entry)
            if not exclude_path.exists():
                raise FileNotFoundError(
                    f"--exclude-dir path does not exist: {exclude_path}\n"
                    f"  (silent-skip prevention per 2026-04-23 bug — all exclude "
                    f"dirs must exist or the command is ambiguous)")
            dir_stems = {f.stem for f in exclude_path.rglob("*")
                         if f.suffix.lower() in audio_exts}
            exclude_stems.update(dir_stems)
            print(f"  Exclude list: {exclude_path} → {len(dir_stems)} stems")
        before = len(pairs)
        pairs = [(a, l) for a, l in pairs if a.stem not in exclude_stems]
        excluded = before - len(pairs)
        print(f"Excluded {excluded} test tracks from training data "
              f"(from {len(args.exclude_dir)} exclude dir(s))")
        if excluded == 0 and exclude_stems:
            print(f"  WARNING: 0 training tracks matched any excluded stem. "
                  f"Check that --exclude-dir paths point at the intended corpora.")

    # Filter by label quality score (v2 consensus labels include quality_score)
    min_quality = cfg.get("training", {}).get("min_quality", 0.0)
    if min_quality > 0:
        before = len(pairs)
        filtered = []
        for a, l in pairs:
            with open(l) as f:
                q = json.load(f).get("quality_score", 1.0)
            if q >= min_quality:
                filtered.append((a, l))
        pairs = filtered
        dropped = before - len(pairs)
        if dropped > 0:
            print(f"Filtered {dropped} tracks below quality {min_quality} "
                  f"({len(pairs)} remaining)")

    # File-level train/val split (prevents data leakage between splits).
    # Save split assignment so resumed runs use the same split.
    splits_path = output_dir / ".prep_splits.json"
    if splits_path.exists():
        split_data = json.loads(splits_path.read_text())
        train_stems = set(split_data["train"])
        val_stems = set(split_data["val"])
        train_pairs = [(a, l) for a, l in pairs if a.stem in train_stems]
        val_pairs = [(a, l) for a, l in pairs if a.stem in val_stems]
        print(f"Loaded saved split: {len(train_pairs)} train, {len(val_pairs)} val")
    else:
        pairs_shuffled = list(pairs)
        rng.shuffle(pairs_shuffled)
        val_split = cfg["training"]["val_split"]
        n_val_files = max(1, int(len(pairs_shuffled) * val_split))
        val_pairs = pairs_shuffled[:n_val_files]
        train_pairs = pairs_shuffled[n_val_files:]
        _atomic_json_save({
            "train": [a.stem for a, _ in train_pairs],
            "val": [a.stem for a, _ in val_pairs],
        }, splits_path)

    # --- Dynamic disk-space precheck ---
    # Catches under-sized volumes BEFORE the multi-hour prep+merge cycle
    # rather than mid-pipeline. v33 80-mel and 60-mel attempts both
    # passed the prior hardcoded 300 GB threshold and crashed mid-run;
    # the formula below would have rejected both at startup.
    #
    # Resumption: if a train manifest exists, shards are already on disk
    # and we only need merge-time space (~final_size × 1.2). The from-
    # scratch peak estimate would over-reject in that case. Skip the
    # startup precheck when resuming; the per-merge `_check_disk_space`
    # gate (existing) catches insufficient space at the right moment.
    train_manifest_exists = (output_dir / ".prep_progress_train.json").exists()
    if train_manifest_exists:
        free_gb = shutil.disk_usage(output_dir).free / (1024 ** 3)
        print(f"\nResuming from train manifest — skipping from-scratch peak "
              f"estimate. {free_gb:.1f} GB free; per-merge check will gate.")
    else:
        n_files_total = len(train_pairs) + len(val_pairs)
        peak_gb, peak_reasoning = estimate_peak_disk_gb(n_files_total)
        free_gb = shutil.disk_usage(output_dir).free / (1024 ** 3)
        print(f"\nDisk precheck: {free_gb:.1f} GB free, est. peak {peak_gb:.0f} GB needed "
              f"({n_files_total} files at n_mels={cfg['audio'].get('n_mels', 30)}).")
        if free_gb < peak_gb:
            print(f"ERROR: Only {free_gb:.1f} GB free on {output_dir.parent}; "
                  f"need ~{peak_gb:.0f} GB peak.\n"
                  f"  Estimate: {peak_reasoning}\n"
                  f"  Tip: reduce n_mels, drop augmentation variants, exclude "
                  f"large stems, or use a bigger volume.",
                  file=sys.stderr)
            sys.exit(1)

    teacher_soft_dir = Path(args.teacher_soft_dir) if args.teacher_soft_dir else None
    generate_teacher = getattr(args, 'teacher', False) or teacher_soft_dir is not None
    use_delta = getattr(args, 'delta', False) or cfg.get("features", {}).get("use_delta", False)
    use_band_flux = getattr(args, 'band_flux', False) or cfg.get("features", {}).get("use_band_flux", False)
    hybrid_names = resolve_hybrid_features(cfg)
    use_hybrid = bool(hybrid_names)
    if sum([use_delta, use_band_flux, use_hybrid]) > 1:
        print("WARNING: Multiple feature modes enabled. Using first enabled.")
        if use_delta:
            use_band_flux = use_hybrid = False
            hybrid_names = []
        elif use_hybrid:
            use_band_flux = False
    teacher_src = "madmom soft" if teacher_soft_dir else "consensus Gaussian" if generate_teacher else None
    feat_str = (" + Delta features" if use_delta
                else " + Band flux (3ch)" if use_band_flux
                else f" + Hybrid ({'+'.join(hybrid_names)})" if use_hybrid else "")
    print(f"Found {len(pairs)} paired files. Augmentation: {'ON' if args.augment else 'OFF'}"
          f"{f' + Teacher labels ({teacher_src})' if generate_teacher else ''}"
          f"{feat_str}")
    if stems_dir:
        # Count how many tracks have stems available
        stems_found = sum(
            1 for a, _ in pairs
            if (stems_dir / "htdemucs" / a.stem).exists() or (stems_dir / a.stem).exists()
        )
        stems_missing = len(pairs) - stems_found
        print(f"Stem augmentation: {stem_variant_list} from {stems_dir}")
        print(f"  Stems available: {stems_found}/{len(pairs)} tracks"
              f"{f' ({stems_missing} missing — will use full mix only)' if stems_missing else ''}")
    print(f"File-level split: {len(train_pairs)} train, {len(val_pairs)} val")

    chunk_frames = cfg["training"]["chunk_frames"]
    chunk_stride = cfg["training"]["chunk_stride"]
    n_mels = cfg["audio"]["n_mels"]
    # files per shard. Limits RAM growth from accumulated mel arrays + futures.
    # Empirical: at 30 mel × 6 gain variants (v32 era), 500 files held ~3 GB.
    # At 50 mel × restored gain aug (v34, 2026-04-27), 500 files OOM'd a 62 GB
    # box at file 5500 (~58 GB anon-rss). The 15× growth over the original
    # estimate likely comes from teacher activations + augmentation stacking
    # (clean / conditioned / stretched / gain-augmented variants compose).
    # Lowering to 150 keeps peak in-flight ~5-7 GB even at 50 mel.
    SHARD_BATCH = 150

    # Thread pool for audio prefetching and parallel chunking.
    # librosa.load and numpy operations release the GIL, so threads give
    # real parallelism for these CPU-bound operations.
    n_chunk_workers = max(1, min(16, os.cpu_count() - 2)) if os.cpu_count() else 4

    SLOW_THRESHOLD = 30  # seconds — log files that take longer than this

    for split_name, split_pairs in [("train", train_pairs), ("val", val_pairs)]:
        shard_dir = None
        shard_idx = 0
        shard_counts = []
        batch_X, batch_Y, batch_T = [], [], []
        total_variants = 0
        error_list: list[tuple[str, str, str]] = []  # (filename, error_type, message)
        slow_files: list[tuple[str, float]] = []      # (filename, elapsed_seconds)
        completed_stems: list[str] = []                # for resumption manifest

        # --- Resumption: load progress from previous crashed run ---
        manifest_path = output_dir / f".prep_progress_{split_name}.json"
        skip_stems: set[str] = set()
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text())
                skip_stems = set(manifest.get("completed_stems", []))
                shard_idx = manifest.get("shard_idx", 0)
                shard_counts = manifest.get("shard_counts", [])
                completed_stems = list(skip_stems)
                # Reuse shard_dir from previous run if it still exists
                saved_shard_dir = manifest.get("shard_dir")
                if saved_shard_dir and Path(saved_shard_dir).exists():
                    shard_dir = Path(saved_shard_dir)
                    print(f"  Resuming {split_name}: {len(skip_stems)} files done, "
                          f"shard_idx={shard_idx}, reusing {shard_dir.name}",
                          flush=True)
                else:
                    # Shard dir was cleaned up — start fresh for this split
                    shard_idx = 0
                    shard_counts = []
                    skip_stems = set()
                    completed_stems = []
                    print(f"  Resuming {split_name}: shard dir gone, "
                          f"restarting from scratch", flush=True)
            except (json.JSONDecodeError, KeyError) as e:
                print(f"  WARNING: Corrupt manifest {manifest_path}, starting fresh: {e}",
                      flush=True)
                skip_stems = set()

        if shard_dir is None:
            shard_dir = Path(tempfile.mkdtemp(prefix=f"blinky_{split_name}_",
                                              dir=str(output_dir)))
        _active_shard_dirs.append((shard_dir, manifest_path))

        # Filter out already-completed files
        if skip_stems:
            orig_len = len(split_pairs)
            split_pairs = [(a, l) for a, l in split_pairs if a.stem not in skip_stems]
            print(f"  Skipping {orig_len - len(split_pairs)} completed files, "
                  f"{len(split_pairs)} remaining", flush=True)

        # --- Audio prefetch: load upcoming files in background threads ---
        prefetch_pool = ThreadPoolExecutor(max_workers=PREFETCH_AHEAD)
        audio_futures: dict[int, Future] = {}
        sr = cfg["audio"]["sample_rate"]
        for j in range(min(PREFETCH_AHEAD, len(split_pairs))):
            path = split_pairs[j][0]
            audio_futures[j] = prefetch_pool.submit(_load_audio_quiet, str(path), sr)

        # --- Chunk thread pool: parallelize chunk_data (pure numpy, GIL-free) ---
        chunk_pool = ThreadPoolExecutor(max_workers=n_chunk_workers)
        chunk_futures: list[Future] = []

        # --- Progress tracking ---
        split_start = _time.time()
        last_progress = split_start
        PROGRESS_INTERVAL = 30  # seconds between progress lines

        for i, (audio_path, label_path) in enumerate(split_pairs):
            try:
                # Collect completed chunk futures from previous iterations
                for cf in chunk_futures:
                    try:
                        mc, tc, thc = cf.result(timeout=60)
                        batch_X.append(mc)
                        batch_Y.append(tc)
                        if generate_teacher and thc is not None:
                            batch_T.append(thc)
                        total_variants += 1
                    except Exception as e:
                        print(f"  WARNING: chunk_data failed: {type(e).__name__}: {e}",
                              flush=True)
                chunk_futures.clear()

                # Get prefetched audio (or load synchronously if prefetch missed)
                preloaded = None
                if i in audio_futures:
                    future = audio_futures.pop(i)
                    try:
                        audio_data, _ = future.result(timeout=120)
                        preloaded = audio_data
                    except TimeoutError:
                        future.cancel()  # Attempt to stop the background thread
                        print(f"  WARNING: prefetch timed out for {audio_path.name} "
                              f"(120s), cancelled", flush=True)
                        # Fall back to loading inside process_file
                    except Exception as e:
                        print(f"  WARNING: prefetch failed for {audio_path.name}: "
                              f"{type(e).__name__}: {e}", flush=True)
                        # Fall back to loading inside process_file

                # Submit prefetch for upcoming file
                next_idx = i + PREFETCH_AHEAD
                if next_idx < len(split_pairs):
                    path = split_pairs[next_idx][0]
                    audio_futures[next_idx] = prefetch_pool.submit(
                        _load_audio_quiet, str(path), sr)

                # Per-file deterministic RNG for reproducible augmentation
                file_rng = _file_rng(seed, audio_path.stem)
                file_start = _time.time()
                results = process_file(audio_path, label_path, cfg, args.augment,
                                       rir_dir, file_rng, device, mel_fb, window,
                                       mic_profile=mic_profile,
                                       stems_dir=stems_dir,
                                       stem_variants=stem_variant_list,
                                       mel_cache_dir=mel_cache_dir,
                                       generate_teacher=generate_teacher,
                                       teacher_soft_dir=teacher_soft_dir,
                                       noise_dir=noise_dir,
                                       preloaded_audio=preloaded,
                                       hybrid_names=hybrid_names)
                file_elapsed = _time.time() - file_start

                if file_elapsed > SLOW_THRESHOLD:
                    slow_files.append((audio_path.name, file_elapsed))
                    print(f"  SLOW: {audio_path.name} took {file_elapsed:.1f}s", flush=True)

                # Submit chunking to thread pool (pure numpy, releases GIL).
                # Hybrid features are already in mel (computed in process_file).
                for r in results:
                    cf = chunk_pool.submit(
                        chunk_data, r["mel"], r["target"], chunk_frames, chunk_stride,
                        teacher_target=r.get("teacher"),
                        use_delta=use_delta, use_band_flux=use_band_flux)
                    chunk_futures.append(cf)

                completed_stems.append(audio_path.stem)
            except Exception as e:
                error_list.append((audio_path.name, type(e).__name__, str(e)[:200]))
                print(f"  ERROR: {audio_path.name}: {type(e).__name__}: {e}", flush=True)
                gc.collect()
                torch.cuda.empty_cache()

            # --- Periodic progress logging (every PROGRESS_INTERVAL seconds) ---
            now = _time.time()
            if now - last_progress >= PROGRESS_INTERVAL or i == len(split_pairs) - 1:
                elapsed = now - split_start
                rate = (i + 1) / elapsed if elapsed > 0 else 0
                remaining = (len(split_pairs) - i - 1) / rate if rate > 0 else 0
                free_gb = _disk_free_gb(output_dir)
                print(f"  [{split_name}] {i+1}/{len(split_pairs)} files | "
                      f"{len(error_list)} errors | {elapsed:.0f}s elapsed | "
                      f"ETA {remaining:.0f}s | {rate:.1f} files/s | "
                      f"disk {free_gb:.0f}G free", flush=True)
                last_progress = now

            # --- Periodic maintenance (every 50 files) ---
            if (i + 1) % 50 == 0:
                gc.collect()
                torch.cuda.empty_cache()
                # cuFFT plan cache: each unique FFT size (track length) creates a
                # permanent GPU-resident plan (~2-8 MB each). With thousands of
                # varying-length tracks, these accumulate to GB of non-PyTorch GPU
                # memory that empty_cache() can't reclaim. Clear periodically.
                torch.backends.cuda.cufft_plan_cache.clear()
            if (i + 1) % 100 == 0:
                _check_disk_space(output_dir, 10.0,
                                  f"continuing data prep ({i+1}/{len(split_pairs)})")

            # Flush batch to disk periodically to limit RAM usage
            if (i + 1) % SHARD_BATCH == 0 or i == len(split_pairs) - 1:
                # Drain remaining chunk futures before flush
                for cf in chunk_futures:
                    try:
                        mc, tc, thc = cf.result(timeout=60)
                        batch_X.append(mc)
                        batch_Y.append(tc)
                        if generate_teacher and thc is not None:
                            batch_T.append(thc)
                        total_variants += 1
                    except Exception as e:
                        print(f"  WARNING: chunk_data failed: {type(e).__name__}: {e}",
                              flush=True)
                chunk_futures.clear()
                if batch_X:
                    # Check disk before writing shard
                    shard_bytes = sum(x.nbytes for x in batch_X) + sum(y.nbytes for y in batch_Y)
                    shard_gb = shard_bytes / (1024 ** 3) * 1.2  # 20% margin
                    _check_disk_space(output_dir, shard_gb,
                                      f"shard flush {shard_idx} ({shard_gb:.1f} GB)")

                    X_s = np.concatenate(batch_X)
                    Y_s = np.concatenate(batch_Y)
                    x_path = shard_dir / f"X_{shard_idx}.npy"
                    y_path = shard_dir / f"Y_{shard_idx}.npy"
                    try:
                        np.save(x_path, X_s)
                        np.save(y_path, Y_s)
                        if batch_T:
                            T_s = np.concatenate(batch_T)
                            np.save(shard_dir / f"T_{shard_idx}.npy", T_s)
                            del T_s
                    except OSError as e:
                        # Disk full mid-write: delete partial files to avoid
                        # corrupt shards that crash on resume.
                        for p in [x_path, y_path, shard_dir / f"T_{shard_idx}.npy"]:
                            p.unlink(missing_ok=True)
                        print(f"\nFATAL: Shard write failed (disk full?): {e}",
                              file=sys.stderr, flush=True)
                        sys.exit(1)
                    shard_counts.append(len(X_s))
                    del X_s, Y_s
                    shard_idx += 1

                    # Save resumption manifest (atomic write)
                    _atomic_json_save({
                        "completed_stems": completed_stems,
                        "shard_idx": shard_idx,
                        "shard_counts": shard_counts,
                        "shard_dir": str(shard_dir),
                    }, manifest_path)

                batch_X, batch_Y, batch_T = [], [], []
                gc.collect()
                torch.cuda.empty_cache()

        # Shut down thread pools for this split (wait=True to avoid zombie threads
        # accessing freed memory or GPU handles after the main thread exits)
        prefetch_pool.shutdown(wait=True)
        chunk_pool.shutdown(wait=True)

        # --- Error and slow file summary ---
        if error_list:
            from collections import Counter
            print(f"\n  --- Error Summary ({split_name}) ---", flush=True)
            type_counts = Counter(etype for _, etype, _ in error_list)
            for etype, count in type_counts.most_common():
                print(f"    {etype}: {count}")
                for fname, et, msg in error_list:
                    if et == etype:
                        print(f"      {fname}: {msg[:100]}")
            print(f"  --- {len(error_list)} total errors ---", flush=True)

        if slow_files:
            print(f"\n  --- Slow Files ({split_name}, >{SLOW_THRESHOLD}s) ---", flush=True)
            for fname, elapsed in sorted(slow_files, key=lambda x: -x[1]):
                print(f"    {elapsed:.1f}s  {fname}")

        # Check disk before merge
        expected_features = compute_input_features(cfg)
        merge_est_gb = sum(shard_counts) * chunk_frames * expected_features * 4 / (1024**3)
        # Reclaim mel_cache before merge: by the time we reach merge, the
        # current split's shards already contain the augmented mel features
        # baked in. The cache contains per-stem entries — and since the
        # train/val split is file-level (disjoint stem sets), the cache
        # built during train shard write has no entries the val phase
        # would re-read. So the cache has zero within-run value after
        # this point; reclaim it on every merge to free space.
        #
        # History: v33 50-mel crashed at train merge with 90 GB mel_cache
        # pinned (137 GB free vs 205 GB needed). v33 60-mel crashed
        # similarly. The earlier "keep cache through train for val mel
        # reads" comment was incorrect — val stems weren't in the train
        # cache to begin with.
        # Reclaim only THIS run's cache, not the parent dir (which holds
        # caches for all other config variants). Earlier code wiped the
        # parent and forced re-computation of unrelated configs on next
        # run, AND broke val-phase cache reads in this run since val mels
        # share keys with train. Targeted reclaim per gemini PR 133 review.
        if mel_cache_dir is not None and mel_cache_dir.exists():
            cache_size_gb = sum(
                f.stat().st_size for f in mel_cache_dir.rglob("*") if f.is_file()
            ) / (1024**3)
            if cache_size_gb > 1.0:
                print(f"\n  Reclaiming run-specific mel_cache ({cache_size_gb:.1f} GB) "
                      f"before {split_name} merge — features are baked into "
                      f"shards now and the cache has no within-run value left.",
                      flush=True)
                shutil.rmtree(mel_cache_dir)
        _check_disk_space(output_dir, merge_est_gb * 1.2,
                          f"merge ({merge_est_gb:.1f} GB final array)")

        # Merge shards into final .npy using memmap (never holds full dataset in RAM)
        total = sum(shard_counts)
        if total == 0:
            print(f"  WARNING: No data for {split_name} split!")
            shutil.rmtree(shard_dir)
            continue

        # Detect X feature dimension from first shard
        x_first = np.load(shard_dir / "X_0.npy", mmap_mode='r')
        x_features = x_first.shape[2]
        del x_first

        # Pre-allocate memmap output files. If disk is full, open_memmap
        # can leave a partial/corrupt file. Clean up on failure.
        memmap_paths = []
        try:
            x_path = output_dir / f"X_{split_name}.npy"
            memmap_paths.append(x_path)
            X_out = np.lib.format.open_memmap(
                str(x_path), mode='w+',
                dtype=np.float32, shape=(total, chunk_frames, x_features))
            y_first = np.load(shard_dir / "Y_0.npy", mmap_mode='r')
            y_shape = (total,) + y_first.shape[1:]
            del y_first
            y_path = output_dir / f"Y_{split_name}.npy"
            memmap_paths.append(y_path)
            Y_out = np.lib.format.open_memmap(
                str(y_path), mode='w+',
                dtype=np.float32, shape=y_shape)

            has_teacher = (shard_dir / "T_0.npy").exists()
            T_out = None
            if has_teacher:
                t_path = output_dir / f"Y_teacher_{split_name}.npy"
                memmap_paths.append(t_path)
                T_out = np.lib.format.open_memmap(
                    str(t_path), mode='w+',
                    dtype=np.float32, shape=(total, chunk_frames))
        except Exception as e:
            print(f"  FATAL: Failed to allocate memmap output (disk full?): "
                  f"{type(e).__name__}: {e}", flush=True)
            for p in memmap_paths:
                p.unlink(missing_ok=True)
            sys.exit(1)

        # Copy shards into memmap (don't delete yet — verify output first). At full size this is
        # ~180 GB of copying with no other output, so it reports progress like the per-file loop
        # (spark_entry.py turns these lines into the Spark's STEP lines; #315).
        offset = 0
        last_progress = _time.time()
        for s in range(shard_idx):
            X_s = np.load(shard_dir / f"X_{s}.npy")
            Y_s = np.load(shard_dir / f"Y_{s}.npy")
            n = len(X_s)
            X_out[offset:offset + n] = X_s
            Y_out[offset:offset + n] = Y_s
            if has_teacher and (shard_dir / f"T_{s}.npy").exists():
                T_s = np.load(shard_dir / f"T_{s}.npy")
                T_out[offset:offset + n] = T_s
                del T_s
            offset += n
            del X_s, Y_s
            now = _time.time()
            if now - last_progress >= PROGRESS_INTERVAL or s == shard_idx - 1:
                print(f"  [{split_name}] merged {s + 1}/{shard_idx} shards", flush=True)
                last_progress = now

        X_out.flush()
        Y_out.flush()
        if T_out is not None:
            T_out.flush()
            pos_ratio = (T_out > 0.1).mean()
            print(f"  Teacher labels: {T_out.shape}, pos_ratio={pos_ratio:.3f}")

        # Verify merged output file sizes before deleting shards.
        # If disk corruption caused a silent write failure, shard data is
        # still available for re-merge.
        x_path = output_dir / f"X_{split_name}.npy"
        y_path = output_dir / f"Y_{split_name}.npy"
        expected_x_bytes = total * chunk_frames * x_features * 4  # float32
        expected_y_bytes = total * np.prod(y_shape[1:]) * 4
        x_actual = x_path.stat().st_size
        y_actual = y_path.stat().st_size
        # npy header is typically 128-256 bytes; allow generous margin
        if x_actual < expected_x_bytes or y_actual < expected_y_bytes:
            print(f"  FATAL: Merged output size mismatch! "
                  f"X: {x_actual} bytes (expected >= {expected_x_bytes}), "
                  f"Y: {y_actual} bytes (expected >= {expected_y_bytes}). "
                  f"Shard directory preserved: {shard_dir}", flush=True)
            del X_out, Y_out
            if T_out is not None:
                del T_out
            sys.exit(1)

        del X_out, Y_out
        if T_out is not None:
            del T_out

        shutil.rmtree(shard_dir)
        _active_shard_dirs.remove((shard_dir, manifest_path))
        # Clean up resumption manifest (split completed successfully)
        manifest_path.unlink(missing_ok=True)

        split_elapsed = _time.time() - split_start
        print(f"\n  {split_name}: {total} chunks from {total_variants} variants "
              f"({len(error_list)} errors) in {split_elapsed:.0f}s", flush=True)

    # Print summary
    if not (output_dir / "X_train.npy").exists():
        print("\nFATAL: X_train.npy was not created (all tracks failed?)", file=sys.stderr)
        sys.exit(1)
    X_train = np.load(output_dir / "X_train.npy", mmap_mode='r')
    Y_train = np.load(output_dir / "Y_train.npy", mmap_mode='r')
    X_val = np.load(output_dir / "X_val.npy", mmap_mode='r')
    Y_val = np.load(output_dir / "Y_val.npy", mmap_mode='r')

    print(f"\nDataset saved to {output_dir}/")
    print(f"  Tracks: {len(pairs)}")
    print(f"  Train: {len(X_train)} chunks {X_train.shape}")
    print(f"  Val:   {len(X_val)} chunks {X_val.shape}")

    # === Post-prep validation ===
    # Catches silent data corruption before burning GPU hours on training.
    print("\n--- Post-prep validation ---")
    issues = []

    # 1. Positive ratio sanity check
    sample_size = min(50000, len(Y_train))
    val_sample_size = min(50000, len(Y_val))
    sample_rng = np.random.default_rng(42)
    train_idx = sample_rng.choice(len(Y_train), size=sample_size, replace=False)
    val_idx = sample_rng.choice(len(Y_val), size=val_sample_size, replace=False)
    train_pos = (Y_train[train_idx] > 0.5).mean()
    val_pos = (Y_val[val_idx] > 0.5).mean()
    print(f"  Positive ratio: train={train_pos:.4f}, val={val_pos:.4f}")
    if train_pos < 0.005:
        issues.append(f"Train positive ratio suspiciously low ({train_pos:.4f}) — labels may be wrong")
    if train_pos > 0.30:
        issues.append(f"Train positive ratio suspiciously high ({train_pos:.4f}) — labels may be wrong")
    if abs(train_pos - val_pos) > train_pos * 0.5:
        issues.append(f"Train/val positive ratio mismatch: {train_pos:.4f} vs {val_pos:.4f}")

    # 2. Mel range check (only first n_mels columns — delta/band-flux can be negative)
    mel_sample = X_train[train_idx[:1000], :, :n_mels]  # Only mel bands, not delta/flux
    mel_min, mel_max = mel_sample.min(), mel_sample.max()
    mel_mean = mel_sample.mean()
    print(f"  Mel range: [{mel_min:.3f}, {mel_max:.3f}], mean={mel_mean:.3f}")
    if mel_min < -0.1 or mel_max > 1.1:
        issues.append(f"Mel values out of [0,1] range: [{mel_min:.3f}, {mel_max:.3f}]")
    if mel_mean < 0.01 or mel_mean > 0.95:
        issues.append(f"Mel mean suspicious ({mel_mean:.3f}) — may be clipped or empty")

    # 3. Check augmentation variant count (detect silently skipped augmentations)
    expected_variants_per_track = 1  # clean only
    if args.augment:
        # clean + 4 gain + 3 noise + lowpass + bass-boost + conditioned = 11
        expected_variants_per_track = 11
        ts = cfg.get("augmentation", {}).get("time_stretch_factors", [])
        ps = cfg.get("augmentation", {}).get("pitch_shift_semitones", [])
        expected_variants_per_track += len(ps)  # pitch shifts
        expected_variants_per_track += len(ts)  # time stretches (clean only each)
    actual_per_track = len(X_train) / max(len(train_pairs), 1) / (chunk_frames / chunk_stride)
    print(f"  Variants/track: expected~{expected_variants_per_track}, "
          f"actual~{actual_per_track:.1f} chunks/track/stride")

    # 4. Check for NaN/Inf
    if np.any(~np.isfinite(mel_sample)):
        issues.append("NaN or Inf detected in mel spectrograms!")

    # 5. Label strength distribution (audit A6) — catches the
    # continuous-strength vs binary-label divergence that caused v30's
    # compressed output. Values 0, 0.25 (neighbor), 1.0 (center) for
    # kick_weighted; continuous for onsets_consensus.
    y_nonzero = Y_train[train_idx].ravel()
    y_nonzero = y_nonzero[y_nonzero > 0]
    if len(y_nonzero) > 0:
        strength_bins = [0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.7, 0.9, 1.01]
        hist, _ = np.histogram(y_nonzero, bins=strength_bins)
        total = hist.sum()
        print(f"  Label strength histogram (nonzero values, n={total:,}):")
        for i in range(len(strength_bins) - 1):
            lo, hi = strength_bins[i], strength_bins[i + 1]
            pct = 100.0 * hist[i] / max(total, 1)
            bar = "▇" * int(pct / 2)
            print(f"    [{lo:4.2f}, {hi:4.2f}):  {hist[i]:>8,} ({pct:5.2f}%) {bar}")
        # Warn if distribution is too continuous (regression-like) vs bimodal.
        # A bimodal distribution has most mass at the extremes (≤0.05 or ≥0.9).
        extremes_pct = 100.0 * (hist[0] + hist[-1]) / max(total, 1)
        if extremes_pct < 50.0:
            print(f"    WARNING: only {extremes_pct:.1f}% of nonzero labels are at extremes "
                  f"(<0.05 or ≥0.9). Continuous-strength distribution may train a "
                  f"soft-regression model with compressed output. See v30 case study "
                  f"(docs/archive/AUDIO_SYSTEM_AUDIT_2026_04_24.md).",
                  file=sys.stderr)

    # 6. Onset density estimate (audit A5) — events per second of audio.
    # Uses first-channel target "peaks" (value≥0.5 after any max-pooling of
    # neighbors) as a proxy for onset events. This is approximate but useful
    # for flagging label-source regressions like kick_weighted's 2x bleed.
    frame_rate = cfg["audio"].get("frame_rate", 62.5)
    chunk_duration_sec = Y_train.shape[1] / frame_rate
    sample_chunks = Y_train[train_idx[:1000]]
    if sample_chunks.ndim == 3:  # multi-channel
        peak_vals = sample_chunks[..., 0]
    else:
        peak_vals = sample_chunks
    # Count positive-valued frames per chunk (rough proxy for onsets since
    # plateaus of adjacent 1s over-count — we divide by expected plateau
    # width to get events).
    events_per_chunk = (peak_vals > 0.5).sum(axis=1)  # (n_chunks,)
    mean_events_per_chunk = events_per_chunk.mean()
    density = mean_events_per_chunk / chunk_duration_sec
    print(f"  Onset density estimate: {density:.2f} events/sec "
          f"(p50={np.percentile(events_per_chunk, 50):.1f}/chunk)")
    if density > 12.0:
        print(f"    WARNING: density {density:.1f}/s exceeds 12/s — possible "
              f"label-source contamination (e.g., demucs stem bleed in "
              f"kick_weighted). Clean percussion is typically 3-8 events/s.",
              file=sys.stderr)

    # Report out-of-bounds label drops (e.g., from time-stretch misalignment).
    s = _DROPPED_LABEL_STATS
    if s["total_dropped"] > 0:
        pct = 100.0 * s["total_dropped"] / max(s["total_labels"], 1)
        msg = (f"  Dropped labels (out-of-bounds frame_idx): "
               f"{s['total_dropped']}/{s['total_labels']} ({pct:.2f}%) "
               f"across {s['tracks_with_drops']} tracks")
        if pct > 0.5:
            issues.append(msg + " — exceeds 0.5% threshold; check time-stretch audio/label alignment")
        else:
            print(msg)

    if issues:
        print(f"\n  VALIDATION FAILED — {len(issues)} issue(s):")
        for issue in issues:
            print(f"    ✗ {issue}")
        print("\n  Fix the issues above before training. Use --no-cache to force recompute.")
        sys.exit(1)
    else:
        print("  All checks passed.")


if __name__ == "__main__":
    main()
