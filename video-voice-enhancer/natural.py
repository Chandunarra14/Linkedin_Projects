"""Natural edit: keep the real recording and only touch what needs fixing.

Edited words are re-spoken with a clone of your own voice, but only inside a short window around
them; long pauses and fillers are cut out of video and audio together. Everything else is your
original take, with light cleanup.
"""

import array
import base64
import difflib
import io
import json
import math
import operator
import re
import statistics
import sys
import wave
from pathlib import Path

from common import (AUDIO_FILTER, MAX_SEG, PAD, ai_cleanup, cut_wav, keyterms_from, norm_word,
                    parse_pairs, probe, replace_words, run, silences, srt_time, stream_durations,
                    to_pcm)

RATE = 48000                 # the whole natural-edit audio path runs at 48kHz mono
FRAME = 0.005                # 5ms energy frames for snapping and loudness
FRAME_N = int(RATE * FRAME)
GENTLE_FILTER = "highpass=f=70,afftdn=nf=-30:nr=6"   # light denoise; loudness is set at the very end
SNAP = 0.04                  # move cut points up to 40ms to the quietest spot
MICRO_PAUSE = 0.06           # a gap this long counts as a natural break for a patch window
PAUSE_SEARCH = 0.4           # how far a patch window may grow to reach such a break
TEMPO_MIN, TEMPO_MAX = 0.85, 1.15
EDGE_FADE = 0.025            # crossfade where a patch meets the original audio
JOIN_FADE = 0.02             # audio crossfade at each cut
LEAD = 0.012                 # tiny lead-in of room tone before patched speech (for the crossfade)
CONTEXT = 0.3                # context played around words and patches
SENTENCE_END = tuple(".?!।॥؟")
FILLERS = {"um", "umm", "uh", "uhh", "uhm", "er", "erm", "hmm", "hm", "ah", "mm", "mmm",
           "अं", "उम", "उम्म", "हम्म", "अम"}
DEFAULT_SETTINGS = {
    "inside_gap": 0.6, "inside_target": 0.3,     # gaps inside a sentence
    "between_gap": 1.0, "between_target": 0.5,   # gaps between sentences
    "min_gap": 0.15, "keep_questions": True, "remove_fillers": True,
}


# ---------------------------------------------------------------- sample helpers

def read_wav(path):
    with wave.open(str(path)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2, "expected 16-bit mono"
        samples = array.array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def wav_bytes(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def write_wav(path, samples):
    Path(path).write_bytes(wav_bytes(samples))


def decode(audio_bytes, tempo=1.0):
    """Any audio -> 48kHz mono samples, optionally sped up or slowed down (pitch kept)."""
    return array.array("h", to_pcm(audio_bytes, tempo=tempo, rate=RATE))


def stretch(samples, tempo):
    return decode(wav_bytes(samples), tempo) if abs(tempo - 1) > 0.003 else samples


def clip16(x):
    return -32768 if x < -32768 else 32767 if x > 32767 else int(x)


def frame_energy(samples):
    """Mean square per 5ms frame (sum of products runs in C, so this stays fast)."""
    mul = operator.mul
    return [sum(map(mul, samples[i:i + FRAME_N], samples[i:i + FRAME_N])) / FRAME_N
            for i in range(0, len(samples) - FRAME_N + 1, FRAME_N)]


def to_db(ms):
    return 10 * math.log10(ms / (32768.0 ** 2) + 1e-12)


def active_db(samples):
    """Loudness of the speech in a clip: average power of frames within 30dB of its loudest frame."""
    energy = frame_energy(samples)
    if not energy:
        return -120.0
    top = max(energy)
    active = [e for e in energy if e >= top / 1000] or energy
    return to_db(sum(active) / len(active))


def pitch_hz(samples):
    """Rough median pitch from autocorrelation of the 15 loudest 40ms frames (no numpy needed)."""
    small = array.array("f", (sum(samples[i:i + 6]) / 6 for i in range(0, len(samples) - 6, 6)))  # 8kHz
    size, mul = 320, operator.mul
    frames = [small[i:i + size] for i in range(0, len(small) - size, 160)]
    frames.sort(key=lambda f: sum(map(mul, f, f)), reverse=True)
    found = []
    for f in frames[:15]:
        r0 = sum(map(mul, f, f))
        if r0 <= 0:
            continue
        best_lag, best = 0, 0.0
        for lag in range(20, 161):  # 400Hz down to 50Hz
            r = sum(map(mul, f[:-lag], f[lag:]))
            if r > best:
                best_lag, best = lag, r
        if best_lag and best / r0 > 0.3:
            found.append(8000 / best_lag)
    return statistics.median(found) if found else None


def trim_silence(samples):
    """Keep only the speech in a generated take. Real takes can start with up to a second of
    clicks and breath, so speech starts at the first 60ms run within 25dB of the peak (isolated
    clicks are skipped). Keeps 15ms before and 40ms after, so word edges aren't clipped."""
    energy = frame_energy(samples)
    if not energy:
        return samples
    level = max(energy) / 316  # 25dB below the loudest frame
    loud = [e > level for e in energy]
    run = 12                   # 12 frames = 60ms of sustained sound

    def first_run(flags):
        count = 0
        for i, f in enumerate(flags):
            count = count + 1 if f else 0
            if count >= run:
                return i - run + 1
        return None

    start = first_run(loud)
    end_rev = first_run(loud[::-1])
    if start is None or end_rev is None:
        return samples
    end = len(loud) - end_rev
    a = max(0, start * FRAME_N - int(0.015 * RATE))
    b = min(len(samples), end * FRAME_N + int(0.04 * RATE))
    return samples[a:b]


def tighten_pauses(samples, longest=0.06):
    """Shorten silences inside a take to `longest` seconds. Real clone takes can pause for
    half a second mid-phrase, which never fits the slot of words you spoke without a break."""
    energy = frame_energy(samples)
    if not energy:
        return samples
    level = max(energy) / 3162  # 35dB below the loudest frame counts as silence
    quiet = [e < level for e in energy]
    keep_frames = int(longest / FRAME)
    out, k = array.array("h"), 0
    while k < len(quiet):
        if not quiet[k]:
            out.extend(samples[k * FRAME_N:(k + 1) * FRAME_N])
            k += 1
            continue
        j = k
        while j < len(quiet) and quiet[j]:
            j += 1
        inside = k > 0 and j < len(quiet)
        n = min(j - k, keep_frames) if inside else j - k
        # keep half the allowed silence from each side of the gap, so the joins stay quiet
        half = n // 2
        out.extend(samples[k * FRAME_N:(k + half) * FRAME_N])
        out.extend(samples[(j - (n - half)) * FRAME_N:j * FRAME_N])
        k = j
    out.extend(samples[len(quiet) * FRAME_N:])
    return out


def ping_pong(tone, n):
    """Loop room tone forwards then backwards, so there are no clicks at the loop points."""
    out, rev = array.array("h"), tone[::-1]
    while len(out) < n:
        out.extend(tone if (len(out) // max(1, len(tone))) % 2 == 0 else rev)
    return out[:n]


# ---------------------------------------------------------------- analysis of the original audio

class Track:
    """The original (lightly cleaned) audio with its frame energies, for snapping and stats."""

    def __init__(self, samples):
        self.s = samples
        self.energy = frame_energy(samples)
        ordered = sorted(self.energy) or [0.0]
        self.floor_db = to_db(ordered[len(ordered) // 10])          # 10th percentile = noise floor
        self.quiet_db = self.floor_db + 10                          # below this counts as "quiet"
        self.speech_db = self.quiet_db + 30                         # until calibrate() is called
        self.no_speech_db = self.speech_db - 15

    def calibrate(self, words):
        """Set thresholds relative to how loud you speak, not just the noise floor. Real rooms
        have breaths and reverb in pauses, so floor + 10dB alone is too strict."""
        centres = [self.db_at((w["start"] + w["end"]) / 2) for w in words]
        if centres:
            self.speech_db = statistics.median(centres)
            self.quiet_db = max(self.floor_db + 10, self.speech_db - 22)   # safe to cut here
        self.no_speech_db = self.speech_db - 15                             # breaths, not words

    def quiet_runs(self, a, b, margin=0.03):
        """Stretches inside [a, b] with no speech-level sound, as (start, end), longest first."""
        k0, k1 = int(a / FRAME), min(int(b / FRAME), len(self.energy))
        runs, start = [], None
        for k in range(k0, k1):
            calm = to_db(self.energy[k]) <= self.no_speech_db
            if calm and start is None:
                start = k
            elif not calm and start is not None:
                runs.append((start * FRAME + margin, k * FRAME - margin))
                start = None
        if start is not None:
            runs.append((start * FRAME + margin, k1 * FRAME - margin))
        return sorted((r for r in runs if r[1] > r[0]), key=lambda r: r[0] - r[1])

    def db_at(self, t):
        k = min(max(0, int(t / FRAME)), len(self.energy) - 1)
        return to_db(self.energy[k]) if self.energy else -120.0

    def snap(self, t, lo=None, hi=None):
        """Quietest 5ms frame within ±40ms of t (and inside [lo, hi] if given)."""
        lo = max(t - SNAP, lo if lo is not None else 0.0, 0.0)
        hi = min(t + SNAP, hi if hi is not None else t + SNAP)
        k0, k1 = int(lo / FRAME), int(hi / FRAME)
        k1 = min(k1, len(self.energy) - 1)
        if k1 < k0:
            return t
        lowest = min(self.energy[k0:k1 + 1])
        # Among frames within 3dB of the quietest, take the one nearest t, so edges don't
        # wander across flat room noise.
        near_quiet = [k for k in range(k0, k1 + 1) if self.energy[k] <= lowest * 2 + 1e-9]
        best = min(near_quiet, key=lambda k: abs((k + 0.5) * FRAME - t))
        return round((best + 0.5) * FRAME, 4)

    def slice(self, a, b):
        return self.s[max(0, int(a * RATE)):max(0, int(b * RATE))]


# ---------------------------------------------------------------- phase 1: word-level transcript

def stt_chunks(stt_path, duration):
    """Group speech into ≤14s requests, splitting only inside silences when possible."""
    gaps = [(s, min(e, duration)) for s, e in silences(stt_path, min_len=0.15)]
    spans, cursor = [], 0.0
    for s, e in gaps:
        if s - cursor > 0.1:
            spans.append([cursor, s])
        cursor = e
    if duration - cursor > 0.1:
        spans.append([cursor, duration])

    chunks, cur = [], None
    for s, e in spans:
        while e - s > MAX_SEG:  # a long stretch with no pause at all: split it hard
            if cur:
                chunks.append(cur)
                cur = None
            chunks.append([s, s + MAX_SEG])
            s += MAX_SEG
        if cur and e - cur[0] <= MAX_SEG:
            cur[1] = e
        else:
            if cur:
                chunks.append(cur)
            cur = [s, e]
    if cur:
        chunks.append(cur)
    return chunks


def interpolate_untimed(words, duration):
    """Words the API couldn't time get spread evenly between their timed neighbours."""
    i = 0
    while i < len(words):
        if words[i]["timed"]:
            i += 1
            continue
        j = i
        while j < len(words) and not words[j]["timed"]:
            j += 1
        left = words[i - 1]["end"] if i > 0 else 0.0
        right = words[j]["start"] if j < len(words) else duration
        step = max(0.05, (right - left) / (j - i))
        for k in range(i, j):
            words[k]["start"] = round(left + (k - i) * step, 3)
            words[k]["end"] = round(left + (k - i + 1) * step, 3)
        i = j


def snap_words(words, track):
    """Move every word edge to the quietest point within ±40ms, so cuts never land mid-sound."""
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if i == 0:
            w["start"] = track.snap(w["start"], hi=w["end"] - 0.02)
        if nxt and nxt["start"] - w["end"] < 0.03:
            # Touching words share one boundary.
            b = track.snap((w["end"] + nxt["start"]) / 2, lo=w["start"] + 0.02, hi=nxt["end"] - 0.02)
            w["end"] = nxt["start"] = b
        else:
            w["end"] = track.snap(w["end"], lo=w["start"] + 0.02,
                                  hi=(nxt["start"] if nxt else None))
            if nxt:
                nxt["start"] = track.snap(nxt["start"], lo=w["end"], hi=nxt["end"] - 0.02)


def sentence_break(prev, gap, settings):
    """A gap is 'between sentences' after end punctuation, or when it is long anyway."""
    return prev["text"].endswith(SENTENCE_END) or gap >= settings["between_gap"]


def suggestion_ops(words, cleaned):
    """Turn an AI-cleaned sentence into word edits: {word_index: replacement ('' = remove)}."""
    orig = [norm_word(w["text"]) for w in words]
    new_tokens = cleaned.split()
    new = [norm_word(t) for t in new_tokens]
    ops = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=orig, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        text = " ".join(new_tokens[j1:j2])
        if tag == "insert":  # attach new words to a neighbouring word
            if i1 > 0:
                k = words[i1 - 1]["i"]
                ops[k] = (ops.get(k) or words[i1 - 1]["text"]) + " " + text
            elif words:
                k = words[0]["i"]
                ops[k] = text + " " + (ops.get(k) or words[0]["text"])
            continue
        ops[words[i1]["i"]] = text            # replace (or '' for delete)
        for k in range(i1 + 1, i2):
            ops[words[k]["i"]] = ""
    return ops


def transcribe(job, client, progress):
    """Phase 1: light-cleaned base audio, word timestamps, snapping, fillers, flags, suggestions."""
    folder, settings = Path(job["dir"]), job["settings"]
    src = folder / job["source"]
    info = probe(src)
    duration = info["video_duration"]

    progress("Preparing audio (light cleanup for the video, heavy cleanup for speech-to-text)…")
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-af", GENTLE_FILTER,
         "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(folder / "base.wav")])
    stt = folder / "stt16.wav"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-af", AUDIO_FILTER,
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(stt)])

    progress("Finding where you speak…")
    chunks = stt_chunks(stt, duration)
    if not chunks:
        raise RuntimeError("No speech was found in this video (it may be silent or very quiet).")

    fixes = parse_pairs(settings["word_fixes"], "=>")
    keyterms = keyterms_from(fixes)
    words, detected = [], []
    for n, (start, end) in enumerate(chunks):
        progress(f"Transcribing {n + 1}/{len(chunks)}…")
        offset = max(0.0, start - PAD)
        audio = cut_wav(stt, offset, min(duration, end + PAD), folder / "segment.wav")
        kwargs = {"keyterms": keyterms} if keyterms else {}
        # verbatim keeps fillers like "um" so we can find and cut them; "word" gives word timings.
        resp = client.speech_to_text.transcribe(
            file=("segment.wav", audio, "audio/wav"), model="saaras:v4", mode="verbatim",
            language_code=settings["language"], timestamp_granularity="word", **kwargs)
        if resp.language_code:
            detected.append(resp.language_code)
        # Padding overlaps neighbouring chunks: keep each word only in the chunk that owns it.
        lo = (chunks[n - 1][1] + start) / 2 if n else -1
        hi = (end + chunks[n + 1][0]) / 2 if n + 1 < len(chunks) else duration + 1
        got = list(resp.words or [])
        if not got and (resp.transcript or "").strip():
            got = [type("W", (), {"text": t, "start": None, "end": None})
                   for t in resp.transcript.split()]
        for w in got:
            text = (w.text or "").strip()
            if not text:
                continue
            timed = w.start is not None and w.end is not None
            ws = w.start + offset if timed else None
            we = w.end + offset if timed else None
            if timed and not lo <= (ws + we) / 2 <= hi:
                continue
            words.append({"text": text, "start": ws, "end": we, "timed": timed})
    if not words:
        raise RuntimeError("Speech-to-text returned no words for this video.")

    interpolate_untimed(words, duration)

    progress("Lining up word edges with quiet points…")
    track = Track(read_wav(folder / "base.wav"))
    snap_words(words, track)

    # Number words, group into sentences, and flag what needs a look.
    nat = {**DEFAULT_SETTINGS}
    sentence, sentences = 0, [[]]
    for i, w in enumerate(words):
        w["i"] = i
        if i and sentence_break(words[i - 1], w["start"] - words[i - 1]["end"], nat):
            sentence += 1
            sentences.append([])
        w["sentence"] = sentence
        sentences[-1].append(i)
        length, chars = w["end"] - w["start"], len(norm_word(w["text"])) or 1
        w["flag"] = None
        if not w["timed"]:
            w["flag"] = "Speech-to-text couldn't time this word"
        elif length < 0.05:
            w["flag"] = "Very short, may be misheard"
        elif length > max(1.2, 0.25 * chars):
            w["flag"] = "Unusually long, may be misheard"
        w["filler"] = norm_word(w["text"]) in FILLERS
    for i in range(len(words) - 1):  # stutters: "I I love" -> the first "I" is a filler
        a, b = norm_word(words[i]["text"]), norm_word(words[i + 1]["text"])
        if a and a == b and not a.isdigit() and words[i]["sentence"] == words[i + 1]["sentence"]:
            words[i]["filler"] = True

    # Word fixes become edits (replacements), matched on whole words, multi-word phrases too.
    edits, normed = {}, [norm_word(w["text"]) for w in words]
    for wrong, right in fixes.items():
        target = [norm_word(t) for t in wrong.split()]
        for i in range(len(words) - len(target) + 1):
            if normed[i:i + len(target)] == target and str(i) not in edits:
                edits[str(i)] = {"replace": right}
                for k in range(i + 1, i + len(target)):
                    edits[str(k)] = {"replace": ""}

    # AI cleanup only *suggests* edits in this mode; nothing is applied automatically.
    suggestions, sentence_flags = [], {}
    if settings["ai_cleanup"]:
        for n, ids in enumerate(sentences):
            progress(f"Smart cleanup suggestions {n + 1}/{len(sentences)}…")
            sw = [words[i] for i in ids]
            text = " ".join(w["text"] for w in sw)
            cleaned, flag = ai_cleanup(client, text)
            if flag:
                sentence_flags[n] = flag
                continue
            ops = suggestion_ops(sw, cleaned)
            if ops:
                suggestions.append({"id": n, "sentence": n, "original": text, "suggested": cleaned,
                                    "ops": {str(k): v for k, v in ops.items()}})

    language = settings["language"]
    if language == "unknown":
        language = max(set(detected), key=detected.count) if detected else "en-IN"
    return {
        "words": words, "edits": edits, "suggestions": suggestions,
        "sentence_flags": {str(k): v for k, v in sentence_flags.items()},
        "settings": {**settings, "language": language}, "duration": duration,
        "video_info": {k: info[k] for k in ("fps_str", "fps", "width", "height", "video_duration")},
        "natural_defaults": DEFAULT_SETTINGS,
    }


# ---------------------------------------------------------------- phase 2 planning: patches

def edited_text(word, edit):
    if edit and edit.get("replace") is not None:
        return edit["replace"]
    return word["text"]


def plan_patches(words, edits, duration):
    """Group edited words into patches with a natural window around them."""
    def is_edit(i):
        e = edits.get(str(i))
        return bool(e) and (e.get("replace") is not None or e.get("fix_pron"))

    def is_lone_delete(i):
        e = edits.get(str(i)) or {}
        if e.get("replace") != "" or e.get("fix_pron"):
            return False
        neighbours = [k for k in (i - 1, i + 1) if 0 <= k < len(words)]
        return not any(is_edit(k) and (edits[str(k)].get("replace") or edits[str(k)].get("fix_pron"))
                       for k in neighbours)

    runs, i = [], 0
    while i < len(words):
        if is_edit(i) and not is_lone_delete(i):
            j = i
            while j + 1 < len(words) and is_edit(j + 1) and not is_lone_delete(j + 1):
                j += 1
            runs.append([i, j])
            i = j + 1
        else:
            i += 1

    def gap_before(k):
        return words[k]["start"] - (words[k - 1]["end"] if k > 0 else 0.0)

    def gap_after(k):
        return (words[k + 1]["start"] if k + 1 < len(words) else duration) - words[k]["end"]

    patches = []
    for i, j in runs:
        a, b = max(0, i - 1), min(len(words) - 1, j + 1)  # one word of context each side
        # Grow outward to a natural micro-pause if one is within 0.4s.
        k = a
        while gap_before(k) < MICRO_PAUSE and k > 0 and words[a]["start"] - words[k - 1]["start"] <= PAUSE_SEARCH:
            k -= 1
        a = k if gap_before(k) >= MICRO_PAUSE or k == 0 else a
        k = b
        while gap_after(k) < MICRO_PAUSE and k + 1 < len(words) and words[k + 1]["end"] - words[b]["end"] <= PAUSE_SEARCH:
            k += 1
        b = k if gap_after(k) >= MICRO_PAUSE or k == len(words) - 1 else b
        if patches and a <= patches[-1]["last"]:  # overlapping windows become one patch
            patches[-1]["last"] = max(b, patches[-1]["last"])
            patches[-1]["edited"] += list(range(i, j + 1))
        else:
            patches.append({"first": a, "last": b, "edited": list(range(i, j + 1))})

    lone_deletes = [i for i in range(len(words)) if is_edit(i) and is_lone_delete(i)]
    for p in patches:
        p["start"] = words[p["first"]]["start"]
        p["end"] = words[p["last"]]["end"]
        p["key"] = f"{p['first']}-{p['last']}"
        p["slot_end"] = p["end"]
    return patches, lone_deletes


def patch_text(words, edits, patch, prons):
    parts = []
    for k in range(patch["first"], patch["last"] + 1):
        text = edited_text(words[k], edits.get(str(k)))
        if k in patch["edited"] and prons:
            text = replace_words(text, prons)  # pronunciation fixes apply to edited words only
        if text:
            parts.append(text)
    return " ".join(parts)


def pick_references(words, track, duration):
    """Best 8-15s stretches of your voice for cloning: few pauses, steady volume, no fillers."""
    db = [to_db(e) for e in track.energy]
    candidates = []
    for i, w in enumerate(words):
        j = i
        while j + 1 < len(words) and words[j + 1]["end"] - w["start"] <= 15:
            j += 1
        start, end = max(0.0, w["start"] - 0.05), min(duration, words[j]["end"] + 0.05)
        length = end - start
        if length < 3:
            continue
        spoken = sum(x["end"] - x["start"] for x in words[i:j + 1])
        frames = [d for d in db[int(start / FRAME):int(end / FRAME)] if d > track.quiet_db]
        steady = statistics.pstdev(frames) if len(frames) > 2 else 20
        fillers = sum(1 for x in words[i:j + 1] if x.get("filler"))
        short = max(0.0, 8 - length)  # under 8s is allowed only when nothing longer exists
        score = (1 - spoken / length) + steady / 20 + fillers * 0.1 + abs(length - 12) / 40 + short
        candidates.append((score, start, end))
    if not candidates:
        raise RuntimeError("Not enough speech (need at least 3 seconds) to clone your voice.")
    candidates.sort()
    best = candidates[0]
    second = next((c for c in candidates[1:] if c[2] <= best[1] or c[1] >= best[2]), None)
    return [best[1:]] + ([second[1:]] if second else [])


def room_tone(words, track, duration):
    """The quietest real background between words, to lay under patches."""
    gaps = [((words[i]["end"] if i >= 0 else 0.0), (words[i + 1]["start"] if i + 1 < len(words) else duration))
            for i in range(-1, len(words))]
    gaps = [(a + 0.05, b - 0.05) for a, b in gaps if b - a >= 0.3]
    if not gaps:
        return None
    a, b = max(gaps, key=lambda g: g[1] - g[0])
    mid = (a + b) / 2
    half = min(0.5, (b - a) / 2)
    return track.slice(mid - half, mid + half)


def generate_takes(client, text, refs, language, window):
    """Three takes. The API has no seed, so the takes differ on purpose:
    1) natural pace, 2) server fits it to the window length, 3) pace tuned from take 1
    (using the second-best reference clip when there is one)."""
    def clone(ref, **extra):
        resp = client.voice_cloning.convert(
            text=text, ref_audio=("reference.wav", ref, "audio/wav"), language_code=language,
            speech_sample_rate=RATE, output_audio_codec="wav", remove_background_noise=True, **extra)
        data = getattr(resp, "audio_b64", None) or resp.audio
        return tighten_pauses(trim_silence(decode(base64.b64decode(data))))

    first = clone(refs[0], pace=1.0)
    second = clone(refs[0], max_audio_duration=round(max(0.3, window), 2))
    # Sarvam generates speech at this pace (0.5-2.0 accepted); it isn't a time-stretch.
    pace = min(1.8, max(0.7, (len(first) / RATE) / max(window, 0.1)))
    third = clone(refs[-1], pace=round(pace, 2))
    return [first, second, third]


def fit_take(take, window, room_after, natural_len):
    """Fit a take into the window with atempo, keeping the time-stretch within 0.85-1.15x.

    natural_len is the length this take would have without any time-stretching. For take 2 the
    server already time-stretched it (max_audio_duration), so that counts towards the limit.
    Takes made with Sarvam's pace setting are generated at that speed, not stretched, so they
    don't. A take that still doesn't fit (even using the pause after it) is marked fits=False:
    it is never squeezed further, because that makes speech unintelligible.
    """
    usable = window - LEAD
    length = len(take) / RATE
    server = natural_len / max(length, 0.01)            # time-stretch the server already applied
    ratio = length / max(usable, 0.05)                  # atempo this take would need
    tempo = min(TEMPO_MAX / server, max(TEMPO_MIN / server, ratio))
    fitted = stretch(take, tempo)
    flen = len(fitted) / RATE
    slot, fits = window, True
    if flen > usable:
        if flen <= usable + room_after:
            slot = flen + LEAD          # spill into the following pause instead of speeding up more
        else:
            fits = False
            slot = flen + LEAD
    needed = natural_len / max(usable, 0.05)            # stretch the words need at natural length
    warn = None
    if fits and not TEMPO_MIN - 0.001 <= needed <= TEMPO_MAX + 0.001:
        warn = (f"Needed {needed:.2f}x to fit (allowed {TEMPO_MIN}-{TEMPO_MAX}x), "
                "so lip sync may drift on this word.")
    total = server * tempo
    return fitted, slot, {"tempo": round(total, 3), "ratio": round(needed, 3), "fits": fits,
                          "length_diff": abs(min(flen, usable + room_after) - usable) / usable,
                          "speed_change": abs(math.log(total)), "warn": warn}


def build_slot(fitted, slot, gain_db, tone):
    """Room tone for the whole slot with the gain-matched take laid on top. The buffer has
    EDGE_FADE of room tone before and after the slot: the crossfades happen there, on the quiet
    points outside the slot, so they never blend the take with the start of an original word."""
    pad = int(EDGE_FADE * RATE)
    n = int(round(slot * RATE)) + 2 * pad
    buf = ping_pong(tone, n) if tone else array.array("h", bytes(2 * n))
    g = 10 ** (gain_db / 20)
    lead = pad + int(LEAD * RATE)
    for k, x in enumerate(fitted[: max(0, n - pad - lead)]):
        buf[lead + k] = clip16(buf[lead + k] + x * g)
    return buf


def apply_slot(target, start, buf, original):
    """Write a build_slot buffer for a slot starting at `start`, crossfading (equal power) in
    the room-tone pads just outside the slot."""
    a = int(round(start * RATE)) - int(EDGE_FADE * RATE)
    if a < 0:  # slot at the very start of the video: no room for the lead-in pad
        buf, a = buf[-a:], 0
    n = len(buf)
    fade = min(int(EDGE_FADE * RATE), n // 2)
    end = min(len(target), a + n)
    target[a + fade:max(a + fade, end - fade)] = buf[fade:max(fade, end - a - fade)]
    for k in range(fade):
        w = math.sin(0.5 * math.pi * (k + 0.5) / fade)
        if a + k < len(target):
            target[a + k] = clip16(original[a + k] * math.cos(0.5 * math.pi * (k + 0.5) / fade) + buf[k] * w)
        t = end - fade + k
        if 0 <= t < len(target):
            target[t] = clip16(buf[t - a] * math.cos(0.5 * math.pi * (k + 0.5) / fade)
                               + original[t] * w)


# ---------------------------------------------------------------- phase 2 planning: cuts

def plan_cuts(words, edits, keep, settings, patches, lone_deletes, track, quiet, fps, total, undone):
    """Pause trims, filler removals and word deletions, as (start, end) ranges to cut out."""
    D = 2 / fps  # the 2-frame crossfade at each cut also removes this much time
    # Cuts land on frame boundaries (see on_grid below) so audio and video stay in step.
    in_patch = lambda a, b: any(a < p["slot_end"] + 0.05 and b > p["start"] - 0.05 for p in patches)
    patched_words = {k for p in patches for k in range(p["first"], p["last"] + 1)}
    removable = set(lone_deletes)
    if settings["remove_fillers"]:
        removable |= {w["i"] for w in words if w.get("filler") and str(w["i"]) not in edits}
    removable -= patched_words

    def silent(t):
        return track.db_at(t) <= track.quiet_db and any(s - 0.01 <= t <= e + 0.01 for s, e in quiet)

    def rules(prev, gap):
        if sentence_break(prev, gap, settings):
            return settings["between_gap"], settings["between_target"]
        return settings["inside_gap"], settings["inside_target"]

    proposals, skipped = [], []
    # Fillers and deleted words: a run of removable words is cut as one piece.
    i, covered = 0, set()
    while i < len(words):
        if i not in removable:
            i += 1
            continue
        j = i
        while j + 1 < len(words) and j + 1 in removable:
            j += 1
        prev_end = words[i - 1]["end"] if i > 0 else 0.0
        next_start = words[j + 1]["start"] if j + 1 < len(words) else total
        left, right = words[i]["start"] - prev_end, next_start - words[j]["end"]
        combined = left + right
        thr, tgt = rules(words[i - 1] if i > 0 else words[i], combined)
        g = combined if combined <= thr else tgt
        g = min(g, combined - D)
        label = " ".join(words[k]["text"] for k in range(i, j + 1))
        kind = "deleted" if all(k in lone_deletes for k in range(i, j + 1)) else "filler"
        key = f"{kind}:{i}"
        if g < settings["min_gap"]:
            skipped.append({"key": key, "kind": kind, "words": label, "word": i,
                            "reason": "No clean join: the pause around it is too short."})
        else:
            L = min(left, (g + D) / 2)
            R = g + D - L
            if R > right:
                R, L = right, g + D - right
            proposals.append({"key": key, "kind": kind, "word": i, "words": label,
                              "a": prev_end + L, "b": next_start - R,
                              # edges must stay in the pauses around the removed words
                              "a_range": (prev_end + 0.005, words[i]["start"] - 0.005),
                              "b_range": (words[j]["end"] + 0.005, next_start - 0.005),
                              "prev_end": prev_end, "next_start": next_start,
                              "g": g, "g_min": settings["min_gap"],
                              "gap_before": round(combined + (words[j]["end"] - words[i]["start"]), 3),
                              "need_silence_span": False})
        covered |= set(range(i - 1, j + 1))
        i = j + 1

    # Long pauses between kept words.
    kept = [w for w in words if w["i"] not in removable]
    for prev, nxt in zip(kept, kept[1:]):
        if prev["i"] in covered or nxt["i"] - prev["i"] != 1:
            continue
        gap = nxt["start"] - prev["end"]
        thr, tgt = rules(prev, gap)
        if gap <= thr:
            continue
        key = f"pause:{prev['i']}"
        if prev["i"] in keep:
            skipped.append({"key": key, "kind": "pause", "word": prev["i"], "words": "",
                            "reason": "You marked this pause 'keep'."})
            continue
        if settings["keep_questions"] and prev["text"].rstrip().endswith(("?", "؟")):
            skipped.append({"key": key, "kind": "pause", "word": prev["i"], "words": "",
                            "reason": "Pause after a question is kept."})
            continue
        g = max(tgt, settings["min_gap"])
        need = gap - g - D
        if need < 3 / fps:
            continue
        # Cut only inside the longest stretch with no speech-level sound, so a breath-free
        # pause is trimmed and any stray sound in the gap (a word STT missed) is left alone.
        runs = track.quiet_runs(prev["end"], nxt["start"])
        if not runs or runs[0][1] - runs[0][0] < 3 / fps:
            skipped.append({"key": key, "kind": "pause", "word": prev["i"], "words": "",
                            "reason": "There's sound all through this pause, so it wasn't cut."})
            continue
        ra, rb = runs[0]
        length = min(need, rb - ra)
        centre = min(max((prev["end"] + nxt["start"]) / 2, ra + length / 2), rb - length / 2)
        proposals.append({"key": key, "kind": "pause", "word": prev["i"], "words": "",
                          "a": centre - length / 2, "b": centre + length / 2,
                          "a_range": (ra, rb), "b_range": (ra, rb),
                          "prev_end": prev["end"], "next_start": nxt["start"],
                          "g": gap - length - D, "g_min": g,  # rounding may only lengthen a pause
                          "gap_before": round(gap, 3), "need_silence_span": True})

    # Quantize to frames and check every cut is clean and doesn't touch a patch.
    cuts = []
    def grid(lo, hi):
        return [k / fps for k in range(math.ceil(lo * fps - 1e-9), math.floor(hi * fps + 1e-9) + 1)]

    def solve(c):
        """Frame-aligned (a, b) inside the allowed ranges whose leftover pause is closest to the
        target without going under the minimum. The cut length is a whole number of frames, so
        the leftover pause can only be within one frame of the target."""
        span = c["next_start"] - c["prev_end"]
        b_lo, b_hi = c["b_range"]
        best = None
        b_grid = grid(b_lo, b_hi)
        for a in grid(*c["a_range"]):
            ideal_b = a + (span - D - c["g"])
            near = (math.floor(ideal_b * fps + 1e-9) / fps, math.ceil(ideal_b * fps - 1e-9) / fps)
            # Short ranges (fillers): try every end point. Long pauses: the two nearest the ideal.
            for b in (b_grid if len(b_grid) <= 50 else near):
                if not b_lo - 1e-9 <= b <= b_hi + 1e-9 or b - a < 3 / fps:
                    continue
                left = span - (b - a) - D
                if left < c["g_min"] - 1e-6:
                    continue
                balance = abs((a - c["prev_end"]) - (c["next_start"] - b))
                cost = (abs(left - c["g"]), balance)
                if best is None or cost < best[0]:
                    best = (cost, a, b)
        return (best[1], best[2]) if best else (None, None)

    for c in sorted(proposals, key=lambda c: c["a"]):
        a, b = solve(c)
        reason = None
        if a is None or b is None:
            reason = "No clean join: the pause is too short for a frame-accurate cut."
        elif b - a < 3 / fps:
            reason = "Too short to cut."
        elif in_patch(a, b):
            reason = "Overlaps a patched word."
        elif not (silent(a) and silent(b)):
            reason = "No clean join: a cut point isn't quiet."
        elif c["need_silence_span"] and not any(s - 0.01 <= a and b <= e + 0.01 for s, e in quiet):
            reason = "Silence detection didn't confirm this pause."
        gap_after = None if reason else (a - c["prev_end"]) + (c["next_start"] - b) - D
        if not reason and gap_after < settings["min_gap"] - 1e-6:
            reason = f"Would leave a pause under {settings['min_gap']}s."
        if reason:
            skipped.append({**{k: c[k] for k in ("key", "kind", "word", "words")}, "reason": reason})
            continue
        cuts.append({**c, "a": a, "b": b, "gap_after": round(gap_after, 3), "undone": c["key"] in undone})

    # Every remaining piece must be long enough for a crossfade on both sides.
    active, last_b = [], 0.0
    for c in cuts:
        if c["undone"]:
            continue
        if c["a"] - last_b < 2 * D + 2 / fps:
            c["undone"], c["dropped"] = True, "Too close to the previous cut."
            continue
        active.append(c)
        last_b = c["b"]
    if active and total - active[-1]["b"] < 2 * D + 2 / fps:
        active[-1]["undone"], active[-1]["dropped"] = True, "Too close to the end."
        active.pop()
    return cuts, active, skipped


def kept_segments(active, total):
    segs, cursor = [], 0.0
    for c in active:
        segs.append((cursor, c["a"]))
        cursor = c["b"]
    segs.append((cursor, total))
    return segs


def make_mapper(segs, D):
    """Map a time in the original video to the edited video."""
    starts, acc = [], 0.0
    for k, (a, b) in enumerate(segs):
        starts.append(acc)
        acc += (b - a) - (D if k < len(segs) - 1 else 0)
    new_total = acc

    def mapper(t):
        for k, (a, b) in enumerate(segs):
            if t <= b:
                return starts[k] + max(0.0, t - a)
        return new_total
    return mapper, new_total


def join_audio(samples, segs, D):
    """Concatenate kept pieces; each join overlaps by the same 2 frames as the video crossfade,
    with a 20ms equal-power crossfade centred in that overlap."""
    out = array.array("h")
    n_over = int(round(D * RATE))
    fade = int(JOIN_FADE * RATE)
    for k, (a, b) in enumerate(segs):
        piece = samples[int(round(a * RATE)):int(round(b * RATE))]
        if k == 0 or n_over == 0:
            out.extend(piece)
            continue
        base = len(out) - n_over
        f0 = (n_over - fade) // 2
        for m in range(n_over):
            x, y = out[base + m], piece[m] if m < len(piece) else 0
            if m < f0:
                v = x
            elif m >= f0 + fade:
                v = y
            else:
                p = (m - f0 + 0.5) / fade
                v = x * math.cos(0.5 * math.pi * p) + y * math.sin(0.5 * math.pi * p)
            out[base + m] = clip16(v)
        out.extend(piece[n_over:])
    return out


def video_filter(segs, fps_str, D):
    """trim each kept piece, then chain xfade (2 frames) between them."""
    head = f"[0:v]fps={fps_str},format=yuv420p"
    if len(segs) == 1:
        a, b = segs[0]
        return f"{head},trim=start={a:.6f}:end={b:.6f},setpts=PTS-STARTPTS[vout]"
    parts = [head + f",split={len(segs)}" + "".join(f"[s{k}]" for k in range(len(segs)))]
    for k, (a, b) in enumerate(segs):
        parts.append(f"[s{k}]trim=start={a:.6f}:end={b:.6f},setpts=PTS-STARTPTS[t{k}]")
    prev, acc = "t0", segs[0][1] - segs[0][0]
    for k in range(1, len(segs)):
        out = "vout" if k == len(segs) - 1 else f"x{k}"
        parts.append(f"[{prev}][t{k}]xfade=transition=fade:duration={D:.6f}:offset={acc - D:.6f}[{out}]")
        acc += (segs[k][1] - segs[k][0]) - D
        prev = out
    return ";".join(parts)


def render(src, audio, graph, out, preset, crf, fps_str):
    script = Path(out).with_suffix(".filter.txt")
    script.write_text(graph, encoding="utf-8")  # long graphs can exceed the command-line limit
    rest = ["-map", "[vout]", "-map", "1:a:0", "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-r", fps_str, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out)]
    head = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-i", str(audio)]
    try:
        run(head + ["-/filter_complex", str(script)] + rest)        # ffmpeg 7+
    except RuntimeError:
        run(head + ["-filter_complex_script", str(script)] + rest)  # older ffmpeg


def loudnorm(src, dst):
    """Two-pass loudnorm in linear mode: hits -16 LUFS without pumping. TP -2 leaves AAC headroom."""
    target = "I=-16:TP=-2:LRA=11"
    log = run(["ffmpeg", "-i", str(src), "-af", f"loudnorm={target}:print_format=json",
               "-f", "null", "-"]).stderr.decode("utf-8", "replace")
    m = json.loads(log[log.rfind("{"):log.rfind("}") + 1])
    if "inf" in str(m.get("input_i")):  # silent audio: nothing to normalise
        run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c:a", "pcm_s16le", str(dst)])
        return
    af = (f"loudnorm={target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
          f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
          f":offset={m['target_offset']}:linear=true")
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-af", af, "-ar", str(RATE), "-ac", "1",
         "-c:a", "pcm_s16le", str(dst)])


def measure_loudness(path):
    log = run(["ffmpeg", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"]
              ).stderr.decode("utf-8", "replace")
    summary = log[log.rfind("Summary:"):]
    i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
    p = re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    val = lambda m: float(m.group(1)) if m and m.group(1) != "-inf" else -120.0
    return val(i), val(p)


# ---------------------------------------------------------------- phase 2: build + report

def final_tokens(words, edits, removed):
    """The transcript you expect to hear: [(word_index, token)]."""
    out = []
    for w in words:
        if w["i"] in removed:
            continue
        for tok in edited_text(w, edits.get(str(w["i"]))).split():
            out.append((w["i"], tok))
    return out


SARVAM_LABEL = "Sarvam voice cloning"


def build(job, client, req, progress, takes_fn=None, voice=None):
    """takes_fn(text, window) -> (3 takes, index of the server-stretched take or None) swaps in
    another voice provider; voice = {"label", "provider", "model"} describes it in the report."""
    voice = voice or {"label": SARVAM_LABEL, "provider": "Sarvam", "model": "voice cloning"}
    folder = Path(job["dir"])
    words, info = job["words"], job["video_info"]
    edits = {k: v for k, v in (req.get("edits") or {}).items() if v}
    keep = {int(k) for k in req.get("keep") or []}
    settings = {**DEFAULT_SETTINGS, **(req.get("settings") or {})}
    for k in ("inside_gap", "inside_target", "between_gap", "between_target", "min_gap"):
        settings[k] = max(0.05, float(settings[k]))
    prons = parse_pairs(req.get("pronunciations", ""), "=")
    undone = set(req.get("undone_cuts") or [])
    chosen = req.get("chosen_takes") or {}
    language = job["settings"]["language"]
    fps, fps_str = info["fps"], info["fps_str"]
    D = 2 / fps
    n_frames = int(round(info["video_duration"] * fps))
    total = n_frames / fps

    progress("Loading the original audio…")
    base = read_wav(folder / "base.wav")
    want = int(round(total * RATE))
    base = base[:want] if len(base) >= want else base + array.array("h", bytes(2 * (want - len(base))))
    track = Track(base)
    track.calibrate(words)
    # Silence check on the loudness-normalised copy, so quiet recordings aren't "all silence".
    quiet = [(s, min(e, total)) for s, e in silences(folder / "stt16.wav", min_len=0.1)]

    patches, lone_deletes = plan_patches(words, edits, total)
    patched = array.array("h", base)
    files = set()
    patch_report = []
    if patches:
        if takes_fn is None:
            if language not in job["clone_langs"]:
                raise RuntimeError(f"Voice cloning doesn't support '{language}'. "
                                   f"Supported: {', '.join(job['clone_langs'])}.")
            refs_t = job.get("references") or pick_references(words, track, total)
            job["references"] = refs_t
            refs = [cut_wav(folder / "base.wav", a, b, folder / f"reference{n}.wav")
                    for n, (a, b) in enumerate(refs_t)]
            # Sarvam: take 2 is fitted to the window by the server (a stretch).
            takes_fn = lambda text, window: (generate_takes(client, text, refs, language, window), 1)  # noqa: E731
        tone = room_tone(words, track, total)
        cache = job.setdefault("take_cache", {})
        for n, p in enumerate(patches):
            text = patch_text(words, edits, p, prons)
            window = p["end"] - p["start"]
            nxt = words[p["last"] + 1]["start"] if p["last"] + 1 < len(words) else total
            room_after = max(0.0, nxt - p["end"] - 0.08)
            ckey = f"{voice['label']}|{p['key']}|{text}"
            if ckey not in cache:
                progress(f"Generating patch {n + 1}/{len(patches)} (3 takes, {voice['label']})…")
                made, stretched = takes_fn(text, window)
                cache[ckey] = {"takes": [t.tobytes() for t in made], "stretched": stretched}
            takes = [array.array("h", t) for t in cache[ckey]["takes"]]
            stretched = cache[ckey]["stretched"]

            progress(f"Fitting patch {n + 1}/{len(patches)}…")
            original = track.slice(p["start"] - 0.5, p["end"] + 0.5)
            target_db, target_pitch = active_db(original), pitch_hz(track.slice(p["start"], p["end"]))
            options = []
            for k, take in enumerate(takes):
                # Only a server-stretched take counts against the speed limit; others are natural speech.
                natural_len = (len(takes[0]) if k == stretched else len(take)) / RATE
                fitted, slot, meta = fit_take(take, window, room_after, natural_len)
                pre_db = active_db(fitted)
                gain = max(-12.0, min(12.0, target_db - pre_db))
                buf = build_slot(fitted, slot, gain, tone)
                tp = pitch_hz(fitted)
                semis = abs(12 * math.log2(tp / target_pitch)) if tp and target_pitch else 0.0
                score = (meta["length_diff"] + meta["speed_change"] + abs(target_db - pre_db) / 20
                         + semis / 12)
                options.append({"buf": buf, "slot": slot, "meta": meta, "score": score,
                                "loud_diff": round(abs(active_db(buf) - target_db), 2),
                                "pitch_diff": round(semis, 2)})
            fitting = [k for k in range(3) if options[k]["meta"]["fits"]]
            best = min(fitting or range(3), key=lambda k: options[k]["score"])
            pick = int(chosen.get(p["key"], best))
            pick = pick if 0 <= pick < 3 else best
            applied = options[pick]["meta"]["fits"]
            p["slot_end"] = p["start"] + (options[pick]["slot"] if applied else window)

            # Playable files: each take in context, plus before/after.
            for k, opt in enumerate(options):
                lo = max(0.0, p["start"] - CONTEXT)
                excerpt = track.slice(lo, p["start"] + opt["slot"] + CONTEXT)
                local = array.array("h", excerpt)
                apply_slot(local, p["start"] - lo, opt["buf"], excerpt)
                name = f"patch{n}_take{k}.wav"
                write_wav(folder / name, local)
                files.add(name)
            if applied:
                apply_slot(patched, p["start"], options[pick]["buf"], base)
            write_wav(folder / f"patch{n}_before.wav", track.slice(p["start"] - CONTEXT, p["end"] + CONTEXT))
            files.add(f"patch{n}_before.wav")
            meta = options[pick]["meta"]
            warnings = []
            if not applied:
                warnings.append(f"Too long to fit: needs {meta['ratio']:.2f}x even using the pause after it, "
                                "so your original audio was kept here. Try shorter wording, or include "
                                "the next word in your edit.")
            if meta["warn"]:
                warnings.append(meta["warn"])
            if meta["length_diff"] > 0.08:
                warnings.append(f"Length differs from the original window by {meta['length_diff'] * 100:.0f}% (over 8%).")
            if options[pick]["loud_diff"] > 1.5:
                warnings.append(f"Loudness differs by {options[pick]['loud_diff']} dB (over 1.5).")
            patch_report.append({
                "key": p["key"], "n": n, "word": p["edited"][0], "text": text,
                "original": " ".join(words[k]["text"] for k in range(p["first"], p["last"] + 1)),
                "start": p["start"], "window": round(window, 3), "slot": round(options[pick]["slot"], 3),
                "tempo": meta["tempo"], "length_diff_pct": round(meta["length_diff"] * 100, 1),
                "loud_diff": options[pick]["loud_diff"], "pitch_diff": options[pick]["pitch_diff"],
                "best": best, "chosen": pick, "warnings": warnings, "applied": applied,
                "voice": voice["label"], "provider": voice["provider"], "model": voice["model"],
                "takes": [{"file": f"patch{n}_take{k}.wav", "score": round(o["score"], 3), "fits": o["meta"]["fits"],
                           "length_diff_pct": round(o["meta"]["length_diff"] * 100, 1),
                           "loud_diff": o["loud_diff"], "pitch_diff": o["pitch_diff"]}
                          for k, o in enumerate(options)],
                "before": f"patch{n}_before.wav",
                "after": f"patch{n}_take{pick}.wav" if applied else f"patch{n}_before.wav",
            })

    # A patch that couldn't be applied keeps the original words everywhere (transcript, subtitles).
    unapplied = {k for pr, p in zip(patch_report, patches) if not pr["applied"] for k in p["edited"]}
    edits = {k: v for k, v in edits.items() if int(k) not in unapplied}

    progress("Planning pause trims and filler cuts…")
    cuts, active, skipped = plan_cuts(words, edits, keep, settings, patches, lone_deletes,
                                      track, quiet, fps, total, undone)
    segs = kept_segments(active, total)
    mapper, new_total = make_mapper(segs, D)

    progress("Joining the audio…")
    joined = join_audio(patched, segs, D)
    write_wav(folder / "assembled.wav", joined)
    loudnorm(folder / "assembled.wav", folder / "final_audio.wav")

    progress("Rendering a preview…")
    graph = video_filter(segs, fps_str, D)
    render(folder / job["source"], folder / "final_audio.wav", graph, folder / "preview.mp4",
           "veryfast", 23, fps_str)
    files.add("preview.mp4")

    # ---- quality check
    progress("Checking quality…")
    loud_i, peak = measure_loudness(folder / "preview.mp4")
    durs = stream_durations(folder / "preview.mp4")
    av_diff = abs(durs.get("video", 0) - durs.get("audio", 0))

    removed = {w["i"] for w in words for c in active if c["a"] <= (w["start"] + w["end"]) / 2 <= c["b"]}
    expected = final_tokens(words, edits, removed)
    heard = retranscribe(client, folder, words, removed, mapper, new_total, language)
    mismatches = compare(expected, heard)
    # Differences next to a patch or cut point at the edit; elsewhere they're speech-to-text noise.
    near = {k for p in patches for k in range(p["first"] - 1, p["last"] + 2)}
    for c in active:
        inside = [w["i"] for w in words if c["a"] - 0.3 <= w["start"] <= c["b"] + 0.3]
        near |= set(inside) | {c["word"] - 1, c["word"] + 1}
    for m in mismatches:
        m["near_edit"] = m["word"] in near

    for c in cuts:
        c["new_time"] = round(mapper(c["a"]), 3)
    report = {
        "voice": voice,
        "length_before": round(total, 3), "length_after": round(new_total, 3),
        "patches": patch_report,
        "cuts": [{k: c.get(k) for k in ("key", "kind", "word", "words", "a", "b", "gap_before",
                                        "gap_after", "undone", "dropped", "new_time")} for c in cuts],
        "skipped": skipped,
        "loudness": {"integrated": loud_i, "true_peak": peak,
                     "ok_loudness": abs(loud_i + 16) <= 1.0, "ok_peak": peak < -1.5},
        "lengths": {"video": round(durs.get("video", 0), 3), "audio": round(durs.get("audio", 0), 3),
                    "diff": round(av_diff, 4), "frame": round(1 / fps, 4), "ok": av_diff <= 1 / fps},
        "mismatches": mismatches,
        "expected_text": " ".join(t for _, t in expected),
        "heard_text": " ".join(heard),
    }
    plan = {"segs": segs, "D": D, "fps_str": fps_str, "graph": graph, "total": total,
            "new_total": new_total, "patches": patch_report, "cuts": [c for c in report["cuts"]],
            "edits": edits, "settings": settings, "removed": sorted(removed), "voice": voice}
    srt = make_srt(words, edits, removed, mapper, patches)
    return report, plan, files, srt


def retranscribe(client, folder, words, removed, mapper, new_total, language):
    """Speech-to-text on the edited audio, chunked at word gaps (≤14s per request)."""
    kept = [w for w in words if w["i"] not in removed]
    if not kept:
        return []
    chunks, start, last_end = [], mapper(kept[0]["start"]), mapper(kept[0]["end"])
    for w in kept[1:]:
        ws, we = mapper(w["start"]), mapper(w["end"])
        if we - start > MAX_SEG:
            chunks.append((start, last_end))
            start = ws
        last_end = we
    chunks.append((start, last_end))
    heard = []
    for a, b in chunks:
        audio = cut_wav(folder / "final_audio.wav", max(0.0, a - PAD), min(new_total, b + PAD),
                        folder / "check.wav")
        resp = client.speech_to_text.transcribe(
            file=("check.wav", audio, "audio/wav"), model="saaras:v4", mode="verbatim",
            language_code=language)
        heard += (resp.transcript or "").split()
    return heard


def compare(expected, heard):
    """Words in your edited transcript that the re-transcription didn't hear the same way.
    Fillers are ignored on both sides: speech-to-text often drops them on one pass and not another."""
    expected = [(i, t) for i, t in expected if norm_word(t) not in FILLERS]
    heard = [t for t in heard if norm_word(t) not in FILLERS]
    a = [norm_word(t) for _, t in expected]
    b = [norm_word(t) for t in heard]
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        got = " ".join(heard[j1:j2]) or "(nothing)"
        if i1 == i2:  # extra words heard
            anchor = expected[min(i1, len(expected) - 1)][0] if expected else 0
            out.append({"word": anchor, "expected": "(nothing)", "heard": got})
        else:
            out.append({"word": expected[i1][0], "expected": " ".join(t for _, t in expected[i1:i2]),
                        "heard": got})
    return out


def make_srt(words, edits, removed, mapper, patches):
    """Subtitles from the final word timings, one cue per sentence."""
    slot_end = {k: p["slot_end"] for p in patches for k in range(p["first"], p["last"] + 1)}
    cues, current = [], None
    for w in words:
        if w["i"] in removed:
            continue
        text = edited_text(w, edits.get(str(w["i"])))
        if current is None or current["sentence"] != w["sentence"]:
            current = {"sentence": w["sentence"], "start": mapper(w["start"]), "end": 0.0, "parts": []}
            cues.append(current)
        current["end"] = mapper(max(w["end"], slot_end.get(w["i"], 0)))
        if text:
            current["parts"].append(text)
    lines, n = [], 0
    for c in cues:
        if c["parts"]:
            n += 1
            lines.append(f"{n}\n{srt_time(c['start'])} --> {srt_time(c['end'])}\n{' '.join(c['parts'])}\n")
    return "\n".join(lines)


def export(job, progress):
    """Final encode: libx264 medium crf 18 at the original frame rate and size, plus .srt and edit list."""
    folder, plan = Path(job["dir"]), job["plan"]
    progress("Exporting the final video (libx264, medium, crf 18)…")
    render(folder / job["source"], folder / "final_audio.wav", plan["graph"], folder / "final.mp4",
           "medium", 18, plan["fps_str"])
    durs = stream_durations(folder / "final.mp4")
    frame = 1 / job["video_info"]["fps"]
    diff = abs(durs.get("video", 0) - durs.get("audio", 0))
    if diff > frame:
        raise RuntimeError(f"Exported video and audio lengths differ by {diff:.3f}s (more than 1 frame).")
    out = probe(folder / "final.mp4")
    info = job["video_info"]
    if (out["width"], out["height"]) != (info["width"], info["height"]):
        raise RuntimeError(f"Exported size {out['width']}x{out['height']} doesn't match the original "
                           f"{info['width']}x{info['height']}.")
    edit_list = {
        "source": job["video_name"], "length_before": plan["total"], "length_after": plan["new_total"],
        "frame_rate": plan["fps_str"], "settings": plan["settings"],
        "voice": plan.get("voice"),
        "patches": [{k: p.get(k) for k in ("key", "original", "text", "start", "window", "slot", "tempo",
                                            "length_diff_pct", "loud_diff", "chosen", "warnings",
                                            "provider", "model", "voice")}
                    for p in plan["patches"]],
        "cuts": [c for c in plan["cuts"] if not c.get("undone")],
        "undone_cuts": [c["key"] for c in plan["cuts"] if c.get("undone")],
    }
    (folder / "edit_list.json").write_text(json.dumps(edit_list, indent=2, ensure_ascii=False), encoding="utf-8")
    (folder / "subtitles.srt").write_text(job["srt"], encoding="utf-8")
    return diff
