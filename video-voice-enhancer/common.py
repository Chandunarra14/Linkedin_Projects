"""Shared helpers: ffmpeg calls, speech detection, and text fixes used by every mode."""

import json
import re
import subprocess
import unicodedata
from pathlib import Path

# Heavy cleanup: used for the classic modes and for the speech-to-text copy only.
AUDIO_FILTER = "highpass=f=80,lowpass=f=12000,afftdn=nf=-25,loudnorm=I=-16:TP=-1.5:LRA=11"
MAX_SEG = 14.0        # stay safely under the 30s REST speech-to-text limit
MERGE_GAP = 0.7       # pauses shorter than this are part of the same sentence
PAD = 0.12            # keep word edges when cutting a segment for transcription
MAX_KEYTERMS, MAX_KEYTERM_LEN = 50, 64  # documented limits for saaras:v4 keyterms

CLEANUP_PROMPT = (
    "You clean up speech transcripts. Remove filler words (like umm, uh, hmm, you know), "
    "stutters and accidental repeated words. Fix grammar and words that were clearly misheard. "
    "Keep the same language and the same script, keep the meaning, and keep roughly the same "
    "length. NEVER change names, job titles, numbers, companies, products or tools, even if they "
    "look misspelled. Do not translate, add or explain anything. Return only the cleaned text."
)


# ---------------------------------------------------------------- ffmpeg

def run(cmd, data=None, cwd=None):
    """Run ffmpeg/ffprobe and raise with the useful tail of stderr if it fails."""
    if data is None and cmd[0] == "ffmpeg":
        # ffmpeg listens on stdin for keypresses and can block on an inherited pipe.
        cmd = [cmd[0], "-nostdin", *cmd[1:]]
    try:
        proc = subprocess.run(cmd, input=data, capture_output=True, cwd=cwd,
                              stdin=subprocess.DEVNULL if data is None else None)
    except FileNotFoundError:
        raise RuntimeError(f"{cmd[0]} was not found. Install ffmpeg and make sure it is on PATH.")
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-6:]
        raise RuntimeError(f"{cmd[0]} failed: " + " | ".join(tail))
    return proc


def probe(path):
    """Duration, which streams exist, and the video's frame rate and size."""
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "format=duration:stream=codec_type,duration,avg_frame_rate,r_frame_rate,width,height",
               "-of", "json", str(path)]).stdout
    info = json.loads(out)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    result = {
        "duration": float(info.get("format", {}).get("duration") or 0),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "has_video": video is not None,
    }
    if video:
        rate = video.get("avg_frame_rate") or "0/1"
        if rate in ("0/0", "0/1"):
            rate = video.get("r_frame_rate") or "30/1"
        num, den = (int(x) for x in rate.split("/"))
        result.update(fps_str=rate, fps=num / den if den else 30.0,
                      width=video.get("width"), height=video.get("height"),
                      video_duration=float(video.get("duration") or result["duration"]))
    return result


def stream_durations(path):
    """Per-stream durations, used to check that audio and video lengths match."""
    out = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration",
               "-of", "json", str(path)]).stdout
    return {s["codec_type"]: float(s.get("duration") or 0) for s in json.loads(out)["streams"]}


def cut_wav(src, start, end, out):
    """Return WAV bytes of src between start and end (seconds).

    Written to a real file, not a pipe: over a pipe ffmpeg can't fill in the WAV length header.
    """
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(src),
         "-c:a", "pcm_s16le", str(out)])
    return Path(out).read_bytes()


def to_pcm(audio_bytes, tempo=1.0, rate=24000):
    """Decode any audio to raw 16-bit mono PCM, optionally changing speed without changing pitch."""
    cmd = ["ffmpeg", "-v", "error", "-i", "pipe:0"]
    if abs(tempo - 1.0) > 0.001:
        cmd += ["-af", f"atempo={tempo:.4f}"]
    cmd += ["-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(rate), "pipe:1"]
    return run(cmd, data=audio_bytes).stdout


def mux(video, audio, out):
    """Put new audio on the video. Copy the video stream; re-encode only if the container refuses it."""
    common = ["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(audio),
             *common, "-c:v", "copy", str(out)])
    except RuntimeError:
        # e.g. theora can't be copied into mp4, so encode to h264 instead.
        run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(audio),
             *common, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
             str(out)])


def silences(wav_path, noise="-35dB", min_len=0.35):
    """Silent stretches [(start, end)] found by ffmpeg silencedetect."""
    log = run(["ffmpeg", "-i", str(wav_path), "-af", f"silencedetect=noise={noise}:d={min_len}",
               "-f", "null", "-"]).stderr.decode("utf-8", "replace")
    found, start = [], None
    for line in log.splitlines():
        if m := re.search(r"silence_start: (-?[\d.]+)", line):
            start = max(0.0, float(m.group(1)))
        elif (m := re.search(r"silence_end: ([\d.]+)", line)) and start is not None:
            found.append((start, float(m.group(1))))
            start = None
    if start is not None:
        found.append((start, float("inf")))  # silence runs to the end of the file
    return found


def detect_speech(wav_path, duration):
    """Turn silences into speech intervals of at most 14s (for speech-to-text requests)."""
    speech, cursor = [], 0.0
    for s, e in silences(wav_path):
        if s - cursor > 0.15:
            speech.append([cursor, s])
        cursor = min(e, duration)
    if duration - cursor > 0.15:
        speech.append([cursor, duration])

    # Split long intervals into equal pieces of at most MAX_SEG.
    pieces = []
    for s, e in speech:
        n = int((e - s) // MAX_SEG) + 1 if (e - s) > MAX_SEG else 1
        step = (e - s) / n
        pieces += [[s + i * step, s + (i + 1) * step] for i in range(n)]

    # Merge pieces separated by short pauses, as long as the result stays within MAX_SEG.
    merged = []
    for s, e in pieces:
        if merged and s - merged[-1][1] < MERGE_GAP and e - merged[-1][0] <= MAX_SEG:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return [(round(s, 3), round(e, 3)) for s, e in merged]


# ---------------------------------------------------------------- text

def parse_pairs(text, sep):
    """Parse 'left <sep> right' lines into an ordered dict, skipping blank or malformed lines."""
    pairs = {}
    for line in (text or "").splitlines():
        if sep in line:
            left, right = (p.strip() for p in line.split(sep, 1))
            if left and right:
                pairs[left] = right
    return pairs


def replace_words(text, pairs):
    """Case-insensitive whole-word replacement (also works for multi-word phrases)."""
    for wrong, right in pairs.items():
        pattern = r"(?<!\w)" + re.escape(wrong) + r"(?!\w)"
        text = re.sub(pattern, lambda _m, r=right: r, text, flags=re.IGNORECASE)
    return text


def keyterms_from(fixes):
    """The correct words help speech-to-text recognise them in the first place."""
    return list(dict.fromkeys(v for v in fixes.values() if len(v) <= MAX_KEYTERM_LEN))[:MAX_KEYTERMS]


def norm_word(word):
    """Lowercase and drop punctuation, for comparing words."""
    return "".join(ch for ch in word.lower() if not unicodedata.category(ch).startswith("P")).strip()


def facts(text):
    """Names, brands and numbers: tokens with a digit, or a capital letter that isn't just
    the first word of a sentence. Scripts without capitals only get the digit check."""
    tokens = re.findall(r"[\w][\w.+#&'-]*", text)
    found, sentence_start = set(), True
    for tok in tokens:
        tok = tok.rstrip(".'-")
        if tok == "I":  # the pronoun is not a name
            sentence_start = False
            continue
        upper_inside = any(ch.isupper() for ch in tok[1:])
        if any(ch.isdigit() for ch in tok) or upper_inside or (tok[:1].isupper() and not sentence_start):
            found.add(tok.lower())
        sentence_start = False
    for end in re.finditer(r"[.?!।]\s+([\w][\w.+#&'-]*)", text):  # title-case after a full stop
        sentence_start_tok = end.group(1)
        if not any(ch.isdigit() or ch.isupper() for ch in sentence_start_tok[1:]):
            found.discard(sentence_start_tok.lower())
    return found


def fact_diff(original, cleaned):
    """Names and numbers that a rewrite dropped (lost) or made up (invented), as sorted lists."""
    orig_words = {norm_word(w) for w in original.split()}
    new_words = {norm_word(w) for w in cleaned.split()}
    lost = {f for f in facts(original) if norm_word(f) not in new_words}
    invented = {f for f in facts(cleaned) if norm_word(f) not in orig_words}
    return as_written(original, lost), as_written(cleaned, invented)


def as_written(text, keys):
    """facts() lowercases tokens; give them back the way the text spells them."""
    spelled = {}
    for tok in re.findall(r"[\w][\w.+#&'-]*", text):
        tok = tok.rstrip(".'-")
        spelled.setdefault(tok.lower(), tok)
    return sorted(spelled.get(k, k) for k in keys)


def facts_changed(original, cleaned):
    """True if cleanup dropped, altered or invented a name or number."""
    lost, invented = fact_diff(original, cleaned)
    return bool(lost or invented)


def strip_think(text):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    text = re.sub(r"^.*?</think>", "", text, flags=re.DOTALL)  # unclosed opening tag
    return text.strip().strip('"').strip()


def ai_cleanup(client, text):
    """Return (cleaned_text, flag). flag explains why the original was kept, or is None."""
    resp = client.chat.completions(
        model="sarvam-105b",
        messages=[{"role": "system", "content": CLEANUP_PROMPT}, {"role": "user", "content": text}],
        temperature=0.2,
        reasoning_effort=None,  # reasoning is on by default and can use up the whole token budget
        max_tokens=1024,
    )
    out = strip_think(resp.choices[0].message.content)
    # Guard against the model answering instead of cleaning: keep the original if it drifts a lot.
    if not out or len(out) > 2 * len(text) + 20:
        return text, None
    if facts_changed(text, out):
        return text, "AI cleanup tried to change a name or number, so the original was kept."
    return out, None


def srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"
