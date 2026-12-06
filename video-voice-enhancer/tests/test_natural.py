"""Natural edit mode, end to end, with a fake Sarvam client. Run: python tests/test_natural.py

Each fake "word" is a tone with its own frequency, so the fake speech-to-text can decode words
from any audio (including the edited result) and the fake voice clone can "speak" text as tones.
That makes the re-transcription check in the quality report meaningful.
"""

import array
import base64
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app as appmod  # noqa: E402
import natural  # noqa: E402
from common import facts_changed, norm_word  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="vve_nat_"))
appmod.JOBS_DIR = TMP / "jobs"
appmod.DICT_ID_FILE = TMP / "dict_id"
appmod.get_api_key = lambda: "test-key-not-real"

RATE = 48000
VOCAB = ["so", "um", "I", "love", "sequel", "today.", "is", "it", "fast", "right?", "we", "use",
         "post", "gress", "daily.", "thanks", "for", "watching.", "SQL", "really", "very", "postgres"]
FREQ = {norm_word(w): 250 + 70 * k for k, w in enumerate(VOCAB)}  # wide spacing for a robust decoder
DISPLAY = {norm_word(w): w for w in VOCAB}

# (word, gap after it). Gaps chosen to exercise every rule.
SCRIPT = [("so", .25), ("um", .25), ("I", .15), ("I", .08), ("love", .08), ("sequel", .08),
          ("today.", 1.6),                                         # between sentences -> 0.5
          ("is", .08), ("it", .08), ("fast", .08), ("right?", 1.4),  # after a question -> keep
          ("we", .08), ("use", .08), ("post", .08), ("gress", .08), ("daily.", .6),
          ("thanks", .08), ("for", .9),                            # inside a sentence -> 0.3
          ("watching.", .6)]
LEAD_IN = 0.5


def word_len(word):
    return min(0.6, max(0.15, 0.06 * len(norm_word(word))))


def tone(freq, seconds, amp):
    n = int(seconds * RATE)
    ramp = int(0.005 * RATE)
    return [amp * math.sin(2 * math.pi * freq * i / RATE) * min(1, i / ramp, (n - i) / ramp)
            for i in range(n)]


def speak(words, amp, gap=0.08, scale=1.0):
    out = []
    for k, w in enumerate(words):
        out += tone(FREQ[norm_word(w)], word_len(w) * scale, amp)
        if k + 1 < len(words):
            out += [0.0] * int(gap * scale * RATE)
    return out


def to_wav(floats, rate=RATE):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array.array("h", (int(max(-1, min(1, x)) * 32767) for x in floats)).tobytes())
    return buf.getvalue()


def make_video(path):
    rng = random.Random(1)
    audio = [0.0] * int(LEAD_IN * RATE)
    timeline = []
    for word, gap in SCRIPT:
        timeline.append((word, len(audio) / RATE, len(audio) / RATE + word_len(word)))
        audio += tone(FREQ[norm_word(word)], word_len(word), 0.3) + [0.0] * int(gap * RATE)
    audio += [0.0] * int(0.4 * RATE)
    audio = [x + rng.uniform(-0.001, 0.001) for x in audio]  # a quiet room-noise floor
    wav = TMP / "speech.wav"
    wav.write_bytes(to_wav(audio))
    dur = len(audio) / RATE
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"testsrc=size=320x240:rate=25:duration={dur:.3f}", "-i", str(wav),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                    "-shortest", str(path)], check=True)
    return timeline, dur


def decode_words(wav_bytes):
    """Fake speech-to-text: find tone bursts and read each one's frequency."""
    with wave.open(io.BytesIO(wav_bytes)) as w:
        rate = w.getframerate()
        s = array.array("h", w.readframes(w.getnframes()))
    n = int(rate * 0.005)
    rms = [math.sqrt(sum(x * x for x in s[i:i + n]) / n) for i in range(0, len(s) - n, n)]
    if not rms or max(rms) < 300:
        return []
    th = max(rms) * 0.15
    bursts, start, quiet = [], None, 0
    for k, r in enumerate(rms):
        if r > th:
            if start is None:
                start = k
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet >= 4:  # 20ms of quiet ends a word (fast takes have short gaps)
                bursts.append((start, k - quiet + 1))
                start, quiet = None, 0
    if start is not None:
        bursts.append((start, len(rms)))
    words = []
    for a, b in bursts:
        if (b - a) * 0.005 < 0.06:
            continue
        seg = s[a * n:b * n]
        # Plain upward zero crossings over the middle 80%: robust to the amplitude ripple that
        # time-stretching leaves on a pure tone (a threshold-based count misses cycles there).
        core = seg[len(seg) // 10: len(seg) - len(seg) // 10]
        ups = [k for k in range(len(core) - 1) if core[k] <= 0 < core[k + 1]]
        # cycles between the first and last crossing / the time between them: exact for any length
        freq = (len(ups) - 1) / ((ups[-1] - ups[0]) / rate) if len(ups) > 2 else 0
        key = min(FREQ, key=lambda k: abs(FREQ[k] - freq))
        words.append(NS(text=DISPLAY[key], start=round(a * 0.005, 3), end=round(b * 0.005, 3)))
    return words


class FakeClient:
    def __init__(self):
        self.calls = []

        def transcribe(**kw):
            self.calls.append(("transcribe", kw))
            assert kw["model"] == "saaras:v4"
            with wave.open(io.BytesIO(kw["file"][1])) as w:
                assert w.getnframes() / w.getframerate() <= 30, "REST STT only accepts < 30s"
            words = decode_words(kw["file"][1])
            return NS(transcript=" ".join(w.text for w in words), language_code="en-IN",
                      words=words if kw.get("timestamp_granularity") == "word" else None)

        def chat(**kw):
            self.calls.append(("chat", kw))
            text = kw["messages"][-1]["content"]
            if text.startswith("thanks"):
                out = "Thanks for watching, Google."  # invents a name -> must be rejected
            else:
                out = re.sub(r"\bum\s+", "", text).replace("I I ", "I ")
            return NS(choices=[NS(message=NS(content="<think>hmm</think>" + out))])

        def clone(**kw):
            self.calls.append(("clone", kw))
            assert "ref_text" not in kw
            words = [w for w in kw["text"].split()]
            pace = kw.get("pace", 1.0)
            natural_len = len(speak(words, 0.2)) / RATE / pace
            scale = 1 / pace
            if kw.get("max_audio_duration") and natural_len > kw["max_audio_duration"]:
                scale *= kw["max_audio_duration"] / natural_len
            audio = [0.0] * 2400 + speak(words, 0.2, scale=scale) + [0.0] * 2400
            b64 = base64.b64encode(to_wav(audio, kw["speech_sample_rate"])).decode()
            return NS(audio_b64=b64, audio=b64)

        self.speech_to_text = NS(transcribe=transcribe)
        self.chat = NS(completions=chat)
        self.voice_cloning = NS(convert=clone)

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


def wait(client, job_id, until, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/job/{job_id}").get_json()
        if job["status"] == "error":
            raise AssertionError(f"Job failed: {job['error']}")
        if job["status"] in until:
            return job
        time.sleep(0.25)
    raise AssertionError(f"Timed out; last: {job['status']} / {job['progress']}")


def ffprobe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_type,codec_name,duration,width,height,avg_frame_rate",
                          "-of", "json", str(path)], capture_output=True, check=True).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


def srt_times(text):
    to_s = lambda h, m, s, ms: int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
    pat = r"(\d+):(\d+):(\d+),(\d+) --> (\d+):(\d+):(\d+),(\d+)\n(.+)"
    return [(to_s(*m[:4]), to_s(*m[4:8]), m[8]) for m in re.findall(pat, text)]


def main():
    print("Unit checks")
    assert facts_changed("I use Sarvam 5 times", "I use Survam 5 times")
    assert facts_changed("we hired 3 engineers", "we hired three engineers")
    assert not facts_changed("so um I I love Postgres", "So I love Postgres.")
    assert not facts_changed("umm the CEO said yes", "The CEO said yes.")
    words = [{"i": 0, "text": "love"}, {"i": 1, "text": "SQL"}]
    p = {"first": 0, "last": 1, "edited": [1]}
    assert natural.patch_text(words, {"1": {"replace": None, "fix_pron": True}}, p,
                              {"SQL": "sequel"}) == "love sequel"
    assert natural.patch_text(words, {}, {"first": 0, "last": 1, "edited": []},
                              {"love": "luv"}) == "love SQL", "prons only apply to edited words"
    # A real take can start with clicks and breath: trim must skip them and keep the speech.
    clicks = [0.0] * int(0.6 * RATE)
    for at in (0.1, 0.3, 0.45):
        k = int(at * RATE)
        clicks[k:k + 96] = [0.9] * 96            # 2ms clicks
    take = array.array("h", (int(x * 32767) for x in clicks + tone(400, 0.5, 0.5) + [0.0] * 9600))
    trimmed = natural.trim_silence(take)
    assert 0.5 <= len(trimmed) / RATE <= 0.58, len(trimmed) / RATE
    # A long silence inside a take is shortened to 60ms; edges and the speech stay.
    gappy = array.array("h", (int(x * 32767) for x in tone(400, 0.3, 0.5) + [0.0] * 24000 + tone(500, 0.3, 0.5)))
    tight = natural.tighten_pauses(gappy)
    assert abs(len(tight) / RATE - 0.66) < 0.015, len(tight) / RATE
    # Too long for the window and the pause after it -> not squeezed, marked as not fitting.
    long_take = array.array("h", (int(x * 32767) for x in tone(300, 2.0, 0.3)))
    _, _, meta = natural.fit_take(long_take, 1.0, 0.2, 2.0)
    assert meta["fits"] is False and meta["tempo"] <= 1.15 + 1e-3
    _, slot, meta = natural.fit_take(long_take, 1.0, 1.0, 2.0)
    assert meta["fits"] and slot > 1.0 and meta["warn"], "spills into the pause, with a lip-sync warning"
    print("  ok  fact guard, pronunciation scope, take trimming, no over-squeezing")

    video = TMP / "talk.mp4"
    timeline, duration = make_video(video)
    fake = FakeClient()
    appmod.get_client = lambda: fake
    client = appmod.app.test_client()

    print("Phase 1: word-level transcript")
    with open(video, "rb") as f:
        res = client.post("/api/upload", content_type="multipart/form-data", data={
            "video": (f, "talk.mp4"), "mode": "natural", "language": "unknown", "ai_cleanup": "1",
            "word_fixes": "post gress => postgres"})
    assert res.status_code == 200, res.get_json()
    job_id = res.get_json()["job_id"]
    job = wait(client, job_id, {"review"})
    words = job["words"]
    texts = [w["text"] for w in words]
    assert texts == [w for w, _ in SCRIPT], texts
    stt = fake.named("transcribe")[0]
    assert stt["mode"] == "verbatim" and stt["timestamp_granularity"] == "word"
    assert stt["keyterms"] == ["postgres"]
    # Word times line up with the real tone positions (within the 40ms snap window + a frame).
    for w, (_, s, e) in zip(words, timeline):
        assert abs(w["start"] - s) <= 0.05 and abs(w["end"] - e) <= 0.05, (w, s, e)
    folder = appmod.JOBS_DIR / job_id
    track = natural.Track(natural.read_wav(folder / "base.wav"))
    loud = [w for w in words if track.db_at(w["start"]) > track.quiet_db or track.db_at(w["end"]) > track.quiet_db]
    assert not loud, f"word edges not on quiet points: {loud}"
    assert [w["filler"] for w in words[:4]] == [False, True, True, False], "um + stuttered I"
    idx = {w["text"]: w["i"] for w in words}
    assert job["edits"] == {str(idx["post"]): {"replace": "postgres"}, str(idx["gress"]): {"replace": ""}}
    assert job["settings"]["language"] == "en-IN"
    sug = job["suggestions"]
    assert len(sug) == 1 and sug[0]["ops"] == {str(idx["um"]): "", "2": ""}, sug
    assert "um" in texts, "suggestions must not be applied automatically"
    assert list(job["sentence_flags"].values()) == [
        "AI cleanup tried to change a name or number, so the original was kept."]
    print(f"  ok  {len(words)} words, edges snapped to quiet points, fillers, word fix -> edit, "
          "suggestion (not applied), fact-guard flag")

    print("Phase 2: build (patches + cuts + quality check)")
    edits = {**job["edits"],
             str(idx["sequel"]): {"replace": "SQL"},              # shorter than the original
             str(idx["fast"]): {"replace": "really very fast"}}   # much longer
    req = {"edits": edits, "keep": [], "settings": {}, "pronunciations": "", "undone_cuts": [],
           "chosen_takes": {}}
    assert client.post(f"/api/job/{job_id}/natural/build", json=req).status_code == 200
    job = wait(client, job_id, {"report"})
    rep = job["report"]
    clones = len(fake.named("clone"))
    assert clones == 9, f"3 patches x 3 takes, got {clones}"
    texts = {p["text"]: p for p in rep["patches"]}
    print("  patches:", [(p["text"], p["window"], p["slot"], p["tempo"], p["warnings"]) for p in rep["patches"]])
    find = lambda word: next(p for p in rep["patches"] if word in p["text"].split())
    short, long_, fixed = find("SQL"), find("really"), find("postgres")
    assert "sequel" not in short["text"] and "fast" in long_["text"]
    for p in rep["patches"]:  # total speed change always stays inside 0.85-1.15x
        assert 0.85 - 1e-3 <= p["tempo"] <= 1.15 + 1e-3 or p["slot"] > p["window"], p
    assert not any("lip sync" in w for w in short["warnings"] + fixed["warnings"])
    # The much longer replacement fits because take 3 is generated at a faster pace (not stretched).
    paces = [kw.get("pace") for kw in fake.named("clone") if "really" in kw["text"]]
    assert long_["chosen"] == 2 and paces[2] > 1.3 and long_["applied"], (long_, paces)
    for p in rep["patches"]:
        assert len(p["takes"]) == 3 and p["loud_diff"] <= 1.5, p
    cuts = {c["key"]: c for c in rep["cuts"]}
    print("  cuts:", [(c["key"], c["gap_before"], c["gap_after"]) for c in rep["cuts"]])
    print("  skipped:", [(s["key"], s["reason"]) for s in rep["skipped"]])
    assert f"filler:{idx['um']}" in cuts, "um + stuttered I removed as one cut"
    assert f"pause:{idx['today.']}" in cuts and 0.5 <= cuts[f"pause:{idx['today.']}"]["gap_after"] <= 0.5 + 1 / 25 + 1e-3
    assert f"pause:{idx['for']}" in cuts and 0.3 <= cuts[f"pause:{idx['for']}"]["gap_after"] <= 0.3 + 1 / 25 + 1e-3
    assert f"pause:{idx['right?']}" not in cuts, "pause after a question is kept"
    for c in rep["cuts"]:  # cut points land on quiet samples and on frame boundaries
        for t in (c["a"], c["b"]):
            assert track.db_at(t) <= track.quiet_db, (c, t)
            assert abs(t * 25 - round(t * 25)) < 1e-6, (c, t)
    L = rep["lengths"]
    assert L["ok"], L
    assert rep["loudness"]["ok_loudness"] and rep["loudness"]["ok_peak"], rep["loudness"]
    assert rep["mismatches"] == [], (rep["expected_text"], rep["heard_text"], rep["mismatches"])
    removed = sum(c["b"] - c["a"] + 2 / 25 for c in rep["cuts"] if not c["undone"])
    assert abs(rep["length_before"] - removed - rep["length_after"]) < 0.01
    print(f"  ok  length {rep['length_before']:.2f}s -> {rep['length_after']:.2f}s, "
          f"{rep['loudness']['integrated']} LUFS, TP {rep['loudness']['true_peak']} dBFS, "
          f"a/v diff {L['diff']}s, re-transcription matches")
    for name in ["preview.mp4", short["before"], short["after"], short["takes"][2]["file"]]:
        assert client.get(f"/api/job/{job_id}/file/{name}").status_code == 200, name

    print("Rebuild: undo a cut and swap a take (no new voice calls)")
    pause_key = f"pause:{idx['for']}"
    other = (long_["chosen"] + 1) % 3
    req2 = {**req, "undone_cuts": [pause_key], "chosen_takes": {long_["key"]: other}}
    assert client.post(f"/api/job/{job_id}/natural/build", json=req2).status_code == 200
    job = wait(client, job_id, {"report"})
    rep2 = job["report"]
    assert len(fake.named("clone")) == clones, "takes must come from the cache"
    assert {c["key"]: c for c in rep2["cuts"]}[pause_key]["undone"]
    assert next(p for p in rep2["patches"] if p["key"] == long_["key"])["chosen"] == other
    assert rep2["length_after"] > rep["length_after"]
    print(f"  ok  length now {rep2['length_after']:.2f}s, take {other + 1} used")

    print("Export")
    assert client.post(f"/api/job/{job_id}/natural/export").status_code == 200
    job = wait(client, job_id, {"done"})
    out = ffprobe(folder / job["outputs"]["video"])
    assert out["video"]["codec_name"] == "h264" and out["audio"]["codec_name"] == "aac"
    assert (out["video"]["width"], out["video"]["height"]) == (320, 240)
    assert out["video"]["avg_frame_rate"] == "25/1", out["video"]["avg_frame_rate"]
    vd, ad = float(out["video"]["duration"]), float(out["audio"]["duration"])
    assert abs(vd - ad) <= 1 / 25 + 1e-3, (vd, ad)
    assert abs(vd - rep2["length_after"]) <= 1 / 25 + 1e-3, (vd, rep2["length_after"])
    cues = srt_times((folder / "subtitles.srt").read_text(encoding="utf-8"))
    print("  srt:", [(round(a, 2), round(b, 2), t) for a, b, t in cues])
    assert [t for *_, t in cues] == ["so I love SQL today.", "is it really very fast right?",
                                     "we use postgres daily.", "thanks for watching."]
    assert all(a < b for a, b, _ in cues) and all(cues[k][1] <= cues[k + 1][0] for k in range(len(cues) - 1))
    edl = json.loads((folder / "edit_list.json").read_text(encoding="utf-8"))
    assert len(edl["patches"]) == 3 and pause_key in edl["undone_cuts"]
    print(f"  ok  h264 + aac, 320x240 @ 25fps, video {vd:.3f}s / audio {ad:.3f}s, srt + edit list")

    print("\nAll natural-edit tests passed.")


if __name__ == "__main__":
    try:
        main()
    finally:
        if os.environ.get("KEEP_TEST_FILES"):  # for debugging: keep the synthetic jobs
            print("kept test files in", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)
