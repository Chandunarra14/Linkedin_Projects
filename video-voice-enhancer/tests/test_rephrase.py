"""Rephrase full transcript, end to end, with a fake Sarvam client. Run: python tests/test_rephrase.py

Reuses the synthetic video, fake speech-to-text and helpers from test_natural.py.
"""

import array
import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_natural as tn  # noqa: E402  (sets up a temp jobs folder and a fake API key)
from test_natural import FREQ, RATE, TMP, appmod, ffprobe, to_wav, tone  # noqa: E402

import rephrase  # noqa: E402
from common import norm_word  # noqa: E402


def say(text, word_seconds=0.2, gap=0.06):
    """Fake speech: one tone per word (known words keep their test frequency)."""
    out = [0.0] * 4800
    for w in text.split():
        key = norm_word(w)
        freq = FREQ.get(key, 300 + 35 * (zlib.crc32(key.encode()) % 40))
        out += tone(freq, word_seconds, 0.25) + [0.0] * int(gap * RATE)
    return out + [0.0] * 4800


class FakeClient(tn.FakeClient):
    """Adds the rephrasing chat, stock voices and a clone that says any word."""

    def __init__(self):
        super().__init__()
        self.break_facts = None   # None, "once" or "always": swap PostgreSQL for MySQL
        self.bad_shape = False    # forget the [1] [2] paragraph numbers

        def chat(**kw):
            self.calls.append(("chat", kw))
            assert kw["model"] == "sarvam-105b"
            system, first = kw["messages"][0]["content"], kw["messages"][1]["content"]
            retry = len(kw["messages"]) > 2
            body = first.split("words in total.\n\n", 1)[1]
            paras = re.findall(r"\[(\d+)\] (.*?)(?=\n\n\[\d+\] |\Z)", body, re.S)
            out = "\n\n".join(f"[{n}] {rewrite(text, system)}" for n, text in paras)
            if self.break_facts == "always" or (self.break_facts == "once" and not retry):
                out = out.replace("PostgreSQL", "MySQL")
            if self.bad_shape:
                out = re.sub(r"\[\d+\] ", "", out)
            return NS(choices=[NS(message=NS(content="<think>plan</think>" + out))])

        def rewrite(text, system):
            out = re.sub(r"\b(um|uh)\b\s*", "", text)
            out = re.sub(r"\b(\w+) \1\b", r"\1", out)                       # "I I" -> "I"
            out = re.sub(r"(^|[.?!]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), out)
            if "casual" in system:
                out = "So, " + out[0].lower() + out[1:]
            elif "keynote" in system:
                out = out.replace("love", "value")
            elif "30% shorter" in system:
                words = out.split()
                out = " ".join(words[:math.ceil(len(words) * 0.7)]).rstrip(".?!,") + "."
            elif "fresh variation" in system:
                out = "Honestly, " + out[0].lower() + out[1:]
            return out

        def clone(**kw):
            self.calls.append(("clone", kw))
            assert kw["speech_sample_rate"] == 48000 and kw["ref_audio"][1][:4] == b"RIFF"
            return NS(audio_b64=base64.b64encode(to_wav(say(kw["text"]))).decode(), audio=None)

        def tts(**kw):
            self.calls.append(("tts", kw))
            assert kw["model"] in ("bulbul:v3", "bulbul:v4-flash")
            # Long words, so this audio is longer than the video (tests looping the video).
            audio = say(kw["text"], word_seconds=0.7)
            return NS(audios=[base64.b64encode(to_wav(audio, kw["speech_sample_rate"])).decode()])

        self.chat = NS(completions=chat)
        self.voice_cloning = NS(convert=clone)
        self.text_to_speech = NS(convert=tts)

    def count(self, name):
        return len(self.named(name))


def run_and_wait(client, url, body=None):
    res = client.post(url, json=body or {})
    assert res.status_code == 200, res.get_json()
    job = tn.wait(client, url.split("/")[3], {"review"})
    assert not job["error"], job["error"]
    return job


def state(client, job_id):
    return client.get(f"/api/job/{job_id}").get_json()["rephrase"]


def bright_pixels(video, t):
    """How many near-white pixels a frame has (captions are white on a dark background)."""
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
                          "-frames:v", "1", "-vf", "scale=270:-2,format=gray", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    return sum(1 for b in raw if b > 200)


def main():
    fake = FakeClient()
    appmod.get_client = lambda: fake
    client = appmod.app.test_client()
    video = TMP / "clip.mp4"
    _, video_len = tn.make_video(video)

    # ---- Phase 1: the word-level transcript becomes paragraphs (word fixes applied)
    with open(video, "rb") as f:
        res = client.post("/api/upload", content_type="multipart/form-data", data={
            "video": (f, "clip.mp4"), "mode": "rephrase", "language": "en-IN", "ai_cleanup": "1",
            "word_fixes": "post gress => PostgreSQL"})
    job_id = res.get_json()["job_id"]
    job = tn.wait(client, job_id, {"review"})
    assert fake.count("chat") == 0, "rephrase mode skips per-sentence cleanup suggestions"
    assert all(kw["timestamp_granularity"] == "word" for kw in fake.named("transcribe"))
    rp = job["rephrase"]
    print("paragraphs:", rp["raw"])
    assert len(rp["raw"]) == 2, "a pause of 1.5s+ starts a new paragraph"
    assert rp["raw"][0].startswith("so um I I love sequel today.")
    assert "use PostgreSQL daily." in rp["raw"][1] and "gress" not in rp["raw"][1]
    assert rp["original"] == rp["raw"] and rp["rephrased"] == ["", ""]
    folder = Path(appmod.jobs[job_id]["dir"])
    assert (folder / "original_edited.txt").read_text(encoding="utf-8") == "\n\n".join(rp["raw"])
    url = f"/api/job/{job_id}/rephrase"

    # Tone buttons need a rephrased version first.
    assert client.post(f"{url}/run", json={"action": "shorter"}).status_code == 409
    assert client.post(f"{url}/run", json={"action": "bogus"}).status_code == 400

    # ---- Rephrase with a rewrite that keeps swapping a tool name: flagged, original kept.
    # A tiny chunk size makes each paragraph its own call, to check the context hand-over.
    rephrase.CHUNK_WORDS = 10
    fake.break_facts = "always"
    calls = fake.count("chat")
    run_and_wait(client, f"{url}/run", {"action": "rephrase"})
    rp = state(client, job_id)
    assert fake.count("chat") - calls == 3, "paragraph 2 is retried once"
    retry = fake.named("chat")[-1]["messages"][-1]["content"]
    assert "PostgreSQL" in retry and "MySQL" in retry, retry
    assert rp["rephrased"][0] == "So I love sequel today.", rp["rephrased"]
    assert rp["rephrased"][1] == rp["original"][1], "flagged paragraph keeps your wording"
    flag = rp["flags"]["1"]
    assert flag["lost"] == ["PostgreSQL"] and flag["invented"] == ["MySQL"], flag
    assert rp["versions"][0]["label"] == "Rephrased"
    assert (folder / "rephrased.txt").read_text(encoding="utf-8") == "\n\n".join(rp["rephrased"])
    # The previous rewritten paragraph is passed along for flow.
    assert "So I love sequel today." in fake.named("chat")[1]["messages"][1]["content"]
    print("fact check flagged:", flag)

    # Normal size: both paragraphs in one call; a slip that the retry fixes is not flagged.
    rephrase.CHUNK_WORDS = 600
    fake.break_facts = "once"
    calls = fake.count("chat")
    run_and_wait(client, f"{url}/run", {"action": "rephrase"})
    assert fake.count("chat") - calls == 2 and "[2] " in fake.named("chat")[-1]["messages"][1]["content"]
    rp = state(client, job_id)
    assert rp["flags"] == {} and "We use PostgreSQL daily." in rp["rephrased"][1], rp
    fake.break_facts = None
    # A reply without the paragraph numbers (even after the retry) keeps your text, flagged.
    fake.bad_shape = True
    run_and_wait(client, f"{url}/run", {"action": "rephrase"})
    bad = state(client, job_id)
    assert bad["rephrased"] == bad["original"] and "wrong shape" in bad["flags"]["0"]["message"]
    fake.bad_shape = False
    client.post(f"{url}/restore", json={"version_id": bad["versions"][1]["id"]})
    rp = state(client, job_id)
    assert "We use PostgreSQL daily." in rp["rephrased"][1]
    n_orig = len(rp["original"][1].split())
    assert 0.8 * n_orig <= len(rp["rephrased"][1].split()) <= 1.2 * n_orig, "length within 20%"

    # ---- Edit the original, autosave, reload after an app restart
    edited = [rp["original"][0].replace("sequel", "SQL"), rp["original"][1]]
    assert client.post(f"{url}/save", json={"original": edited}).status_code == 200
    assert (folder / "original_edited.txt").read_text(encoding="utf-8") == "\n\n".join(edited)
    appmod.jobs.clear()                                   # simulate restarting the app
    rp = state(client, job_id)
    assert rp["original"] == edited and rp["rephrased"][0] == "So I love sequel today."
    print("reloaded after restart: ok")

    # "Rephrase from my edited original" uses the fixed word.
    run_and_wait(client, f"{url}/run", {"action": "rephrase"})
    rp = state(client, job_id)
    assert rp["rephrased"][0] == "So I love SQL today.", rp["rephrased"]

    # ---- Edit the rephrased panel: a burst of edits is one "Manual edit" version
    versions = len(rp["versions"])
    mine = ["So I love SQL today.", rp["rephrased"][1].replace("Is it fast", "Is it quick")]
    client.post(f"{url}/save", json={"rephrased": mine})
    mine[1] = mine[1].replace("quick", "really fast")
    res = client.post(f"{url}/save", json={"rephrased": mine}).get_json()
    assert len(res["versions"]) == versions + 1 and res["versions"][0]["label"] == "Manual edit"
    assert res["versions"][0]["text"] == mine
    assert (folder / "rephrased.txt").read_text(encoding="utf-8") == "\n\n".join(mine)

    # ---- Tone buttons, each a new version
    run_and_wait(client, f"{url}/run", {"action": "casual"})
    assert state(client, job_id)["rephrased"][0] == "So, so I love SQL today."
    run_and_wait(client, f"{url}/run", {"action": "professional"})
    assert "value" in state(client, job_id)["rephrased"][0]
    before = sum(len(p.split()) for p in state(client, job_id)["rephrased"])
    run_and_wait(client, f"{url}/run", {"action": "shorter"})
    rp = state(client, job_id)
    after = sum(len(p.split()) for p in rp["rephrased"])
    assert after <= 0.8 * before, (before, after)
    assert "PostgreSQL" in rp["rephrased"][1], "shorter still keeps the tool name"
    run_and_wait(client, f"{url}/run", {"action": "again"})
    rp = state(client, job_id)
    assert rp["rephrased"][0].startswith("Honestly,") and "SQL" in rp["rephrased"][0]
    labels = [v["label"] for v in rp["versions"]]
    assert labels[:4] == ["Rephrase again", "Shorter", "More professional", "More casual"], labels
    print("tone versions:", labels)

    # ---- Restore an old version: it becomes the newest, nothing newer is deleted
    target = next(v for v in rp["versions"] if v["label"] == "Manual edit")
    newer = [v["id"] for v in rp["versions"]][:rp["versions"].index(target)]
    assert client.post(f"{url}/restore", json={"version_id": target["id"]}).status_code == 200
    rp = state(client, job_id)
    assert rp["rephrased"] == target["text"] and rp["versions"][0]["label"].startswith("Restored Manual edit")
    assert all(v in [x["id"] for x in rp["versions"]] for v in newer[:8])
    assert client.post(f"{url}/restore", json={"version_id": "nope"}).status_code == 404
    for _ in range(4):
        run_and_wait(client, f"{url}/run", {"action": "casual"})
    assert len(state(client, job_id)["versions"]) == 10, "only the last 10 versions are kept"

    # ---- Reset original (the rephrased side is untouched)
    reph = state(client, job_id)["rephrased"]
    assert client.post(f"{url}/reset_original").status_code == 200
    rp = state(client, job_id)
    assert rp["original"] == rp["raw"] and rp["rephrased"] == reph
    client.post(f"{url}/restore", json={"version_id": rp["versions"][-1]["id"]})
    client.post(f"{url}/save", json={"rephrased": ["So I love SQL today.",
                                                   "Is it fast? We use PostgreSQL daily. Thanks for watching."]})

    # ---- Audio: cloned voice, sentence by sentence, joined with 0.25s / 0.6s gaps
    clone_voice = {"type": "clone", "pace": 1.0}
    run_and_wait(client, f"{url}/audio", {"voice": clone_voice})
    rp = state(client, job_id)
    a = rp["audio"]
    assert fake.count("clone") == 4 and a["made"] == 4, "one call per sentence"
    starts = [(s["p"], s["start"], s["end"]) for s in a["sentences"]]
    gaps = [round(starts[k][1] - starts[k - 1][2], 3) for k in range(1, len(starts))]
    assert gaps == [0.6, 0.25, 0.25], gaps
    assert -16.6 < a["loudness"] < -15.4 and a["true_peak"] < -1.5, (a["loudness"], a["true_peak"])
    wav = ffprobe(folder / "rephrased.wav")["audio"]
    assert abs(float(wav["duration"]) - a["duration"]) < 0.01
    assert ffprobe(folder / "rephrased.mp3")["audio"]["codec_name"] == "mp3"
    srt = (folder / "rephrased.srt").read_text(encoding="utf-8")
    assert srt.count("-->") == 4 and "We use PostgreSQL daily." in srt
    for name in ("rephrased.mp3", "rephrased.wav", "rephrased.txt", "rephrased.srt", a["sentences"][0]["file"]):
        assert client.get(f"/api/job/{job_id}/file/{name}").status_code == 200, name
    assert client.get(f"/api/job/{job_id}/file/job.json").status_code == 404
    # Each sentence's audio is loudness-matched: the joined file's sentences are within 1 dB.
    joined = rephrase.read_wav(folder / "rephrased.wav")
    levels = [rephrase.active_db(joined[int(s["start"] * RATE):int(s["end"] * RATE)]) for s in a["sentences"]]
    assert max(levels) - min(levels) < 1.0, levels
    print(f"audio: {a['duration']}s, {a['loudness']} LUFS, peak {a['true_peak']}, gaps {gaps}")

    # Edit one sentence after the audio exists: only that one is remade.
    client.post(f"{url}/save", json={"rephrased": ["So I love SQL today.",
                                                   "Is it fast? We use PostgreSQL every day. Thanks for watching."]})
    run_and_wait(client, f"{url}/audio", {"voice": clone_voice})
    assert fake.count("clone") == 5 and state(client, job_id)["audio"]["made"] == 1
    assert fake.named("clone")[-1]["text"] == "We use PostgreSQL every day."
    # Regenerate one sentence on request.
    run_and_wait(client, f"{url}/audio", {"voice": clone_voice, "force": ["Is it fast?"]})
    assert fake.count("clone") == 6 and fake.named("clone")[-1]["text"] == "Is it fast?"
    # Nothing changed: everything comes from the cache.
    run_and_wait(client, f"{url}/audio", {"voice": clone_voice})
    assert fake.count("clone") == 6

    # ---- Video 1: voiceover on the original video (audio shorter than the video: trimmed)
    clone_len = state(client, job_id)["audio"]["duration"]
    assert clone_len < video_len
    run_and_wait(client, f"{url}/video", {"kind": "voiceover"})
    out = folder / "rephrased_voiceover.mp4"
    info = ffprobe(out)
    assert info["video"]["codec_name"] == "h264" and info["audio"]["codec_name"] == "aac"
    assert (info["video"]["width"], info["video"]["height"]) == (320, 240)
    assert abs(float(info["video"]["duration"]) - clone_len) < 0.1, (info["video"]["duration"], clone_len)

    # Stock voice: everything is new (different cache key); this audio is longer than the video.
    stock = {"type": "stock", "model": "bulbul:v3", "speaker": appmod.SDK["speakers"]["bulbul:v3"][0], "pace": 1.1}
    run_and_wait(client, f"{url}/audio", {"voice": stock})
    a = state(client, job_id)["audio"]
    assert fake.count("tts") == 4 and a["made"] == 4 and fake.named("tts")[0]["pace"] == 1.1
    assert a["duration"] > video_len + 1
    run_and_wait(client, f"{url}/video", {"kind": "voiceover"})
    info = ffprobe(out)
    assert abs(float(info["video"]["duration"]) - a["duration"]) < 0.1, "video loops to fill the audio"
    # Back to the cloned voice: still cached.
    run_and_wait(client, f"{url}/audio", {"voice": clone_voice})
    assert fake.count("clone") == 6
    a = state(client, job_id)["audio"]

    # ---- Video 2: audio + captions, both shapes
    for orientation, size in (("vertical", (1080, 1920)), ("horizontal", (1920, 1080))):
        job = run_and_wait(client, f"{url}/video", {"kind": "captions", "orientation": orientation})
        out = folder / f"rephrased_captions_{orientation}.mp4"
        info = ffprobe(out)
        assert (info["video"]["width"], info["video"]["height"]) == size
        assert info["video"]["codec_name"] == "h264" and info["audio"]["codec_name"] == "aac"
        assert abs(float(info["video"]["duration"]) - a["duration"]) < 0.1
        first = a["sentences"][0]
        assert bright_pixels(out, (first["start"] + first["end"]) / 2) > 20, "caption is visible"
        assert bright_pixels(out, 0.1) == 0, "no caption before the first sentence"
        assert job["rephrase"]["video"]["file"] == out.name
        assert client.get(f"/api/job/{job_id}/file/{out.name}").status_code == 200
    print("videos: voiceover (trimmed and looped), captions vertical + horizontal")

    # ---- A step that was running when the app stopped comes back editable, with a message
    saved = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    saved["status"] = "working"
    (folder / "job.json").write_text(json.dumps(saved), encoding="utf-8")
    appmod.jobs.clear()
    job = client.get(f"/api/job/{job_id}").get_json()
    assert job["status"] == "review" and "restarted" in job["error"]
    assert job["rephrase"]["audio"]["sentences"] and job["rephrase"]["rephrased"][1].endswith("watching.")

    # Errors keep you on the rephrase screen.
    fake.chat = NS(completions=lambda **kw: (_ for _ in ()).throw(RuntimeError("chat is down")))
    res = client.post(f"{url}/run", json={"action": "rephrase"})
    job = tn.wait(client, job_id, {"review"})
    assert "chat is down" in job["error"] and job["rephrase"]["rephrased"][1].endswith("watching.")
    assert client.get("/api/job/../../etc").status_code == 404
    print("\nALL REPHRASE TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        if os.environ.get("KEEP_TEST_FILES"):
            print("kept test files in", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)
