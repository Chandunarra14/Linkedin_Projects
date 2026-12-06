"""Fish Audio as a voice provider, with a fake Fish client. Run: python tests/test_fish.py

Covers the voice sample, saved-voice creation and reuse, per-request references, an uploaded voice
sample, all three speech modes with Fish, caching, Compare voices, and rate-limit retry.
"""

import array
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_natural as tn  # noqa: E402  (temp jobs folder, fake Sarvam key)
import test_rephrase as tr  # noqa: E402
from test_natural import RATE, TMP, appmod, ffprobe, to_wav  # noqa: E402

import fish  # noqa: E402
from fishaudio.exceptions import RateLimitError  # noqa: E402

appmod.VOICES_DIR = TMP / "voices"
appmod.get_fish_key = lambda: "fish-test-key-not-real"
fish.BACKOFF = (0, 0, 0)
tn.SCRIPT = tn.SCRIPT * 3          # ~20s of speech: Fish needs at least 10s for a voice


class FakeFish:
    def __init__(self):
        self.calls, self.created, self.fail_next = [], [], 0

        def convert(*, text, config, model, reference_id=None, references=None):
            self.calls.append(NS(text=text, config=config, model=model, reference_id=reference_id,
                                 references=references))
            if self.fail_next:
                self.fail_next -= 1
                raise RateLimitError(429, "Too many concurrent requests")
            assert model in fish.MODELS and config.format == "wav"
            assert (reference_id in {v.id for v in self.created}) != bool(references), "one way of cloning"
            if references:
                assert all(r.text and r.audio[:4] == b"RIFF" for r in references)
            speed = config.prosody.speed
            return to_wav(tr.say(text, word_seconds=0.2 / speed, gap=0.06 / speed), 44100)

        def create(*, title, voices, description, visibility, train_mode, enhance_audio_quality, texts=None):
            assert visibility == "private" and train_mode == "fast" and enhance_audio_quality is False
            assert 1 <= len(voices) <= 20 and all(v[:4] == b"RIFF" for v in voices)
            voice = NS(id=f"fishvoice{len(self.created)}", state="training", title=title,
                       voices=voices, texts=texts)
            self.created.append(voice)
            return voice

        def get(voice_id):
            assert voice_id in {v.id for v in self.created}
            return NS(id=voice_id, state="trained")

        self.tts = NS(convert=convert)
        self.voices = NS(create=create, get=get)

    def texts(self):
        return [c.text for c in self.calls]


def upload(client, video, mode):
    with open(video, "rb") as f:
        res = client.post("/api/upload", content_type="multipart/form-data", data={
            "video": (f, "talk.mp4"), "mode": mode, "language": "en-IN", "ai_cleanup": "0", "word_fixes": ""})
    assert res.status_code == 200, res.get_json()
    job_id = res.get_json()["job_id"]
    tn.wait(client, job_id, {"review"})
    return job_id


def fish_voice(**kw):
    return {"type": "fish", **fish.DEFAULTS, **kw}


def main():
    # ---- Unit: the voice sample is continuous speech in 15-28s clips, long pauses cut to 0.2s
    W, GAP, GROUP_GAP = 0.4, 0.1, 1.5
    units, t = [], 0.0
    for g in range(100):
        for k in range(5):
            units.append((t, t + W, f"w{g}_{k}" + ("." if k == 4 else "")))
            t += W + (GAP if k < 4 else GROUP_GAP)
    samples = array.array("h", [1000] * int((t + 1) * RATE))
    clips = fish.speech_clips(samples, units[:200])
    lengths = [round(len(c) / RATE, 1) for c, _ in clips]
    assert lengths == [15.4] * 6 + [10.2], lengths          # 6 groups of 2.4s + 5 pauses of 0.2s
    assert len(clips[0][1].split()) == 30 and clips[0][1].endswith("w5_4.")
    big = fish.speech_clips(samples, units)
    assert len(big) == 8 and sum(len(c) for c, _ in big) / RATE <= fish.MAX_SAMPLE + 15.4, "about 2 minutes max"
    print("  ok  voice sample: 15-28s clips at sentence ends, pauses capped, 2-minute cap")

    sarvam, fake = tr.FakeClient(), FakeFish()
    appmod.get_client = lambda: sarvam
    appmod.get_fish_client = lambda: fake
    client = appmod.app.test_client()
    video = TMP / "talk.mp4"
    tn.make_video(video)
    page = client.get("/").get_data(as_text=True)
    assert '"has_fish_key": true' in page and "s3-pro-free" in page

    # ---- Rephrase with Fish: saved voice from this video, then reused
    job_id = upload(client, video, "rephrase")
    url = f"/api/job/{job_id}/rephrase"
    folder = Path(appmod.jobs[job_id]["dir"])
    tr.run_and_wait(client, f"{url}/run", {"action": "rephrase"})
    job = tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice()})
    a = job["rephrase"]["audio"]
    n = len({x["text"] for x in a["sentences"]})   # repeated sentences share one cached clip
    assert len(fake.created) == 1 and len(fake.calls) == n, (len(fake.created), len(fake.calls))
    made = fake.created[0]
    meta = json.loads((folder / "fish_sample" / "meta.json").read_text(encoding="utf-8"))
    assert meta["voice_id"] == made.id and made.texts == [c["text"] for c in meta["clips"]]
    assert all("um" not in c["text"].split() for c in meta["clips"]), "fillers are cut out of the sample"
    assert 10 <= meta["seconds"] <= 120 and (folder / "fish_light.wav").exists()
    assert all(c.reference_id == made.id and c.model == "s3-pro-free" for c in fake.calls)
    assert a["provider"] == "Fish Audio" and a["voice_label"].startswith("Fish Audio s3-pro-free (saved voice")
    assert "Fish Audio s3-pro-free" in job["progress"] and -16.6 < a["loudness"] < -15.4
    print(f"  ok  rephrase: saved voice from {meta['seconds']}s in {len(meta['clips'])} clips, {n} unique sentences")

    # Same settings again: all cached, the saved voice is reused (not recreated).
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice()})
    assert len(fake.created) == 1 and len(fake.calls) == n
    # New settings: a new cache key, so every sentence is remade.
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice(speed=1.15)})
    assert len(fake.calls) == 2 * n and fake.calls[-1].config.prosody.speed == 1.15
    # S2.1 Pro honours temperature and top_p; S3 Pro doesn't, so they aren't sent for it.
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice(fish_model="s2.1-pro", temperature=0.4, top_p=0.5)})
    last = fake.calls[-1]
    assert last.model == "s2.1-pro" and last.config.temperature == 0.4 and last.config.top_p == 0.5
    assert fake.calls[0].config.temperature == 0.7, "s3 requests keep the SDK defaults"
    assert len(fake.created) == 1, "the saved voice works with every model"

    # Per-request reference: the best clip and its transcript go with each request.
    before = len(fake.calls)
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice(clone="reference")})
    ref_calls = fake.calls[before:]
    assert len(ref_calls) == n and all(c.reference_id is None and c.references for c in ref_calls)
    best = max(meta["clips"], key=lambda c: c["seconds"])
    assert ref_calls[0].references[0].text == best["text"]
    print("  ok  caching by text + provider + settings, s2.1-pro sampling, per-request reference")

    # ---- Compare voices: the same sentences in Sarvam clone and Fish clone
    clones = len(sarvam.named("clone"))
    job = tr.run_and_wait(client, f"{url}/compare", {"fish": fish_voice(), "sarvam": {"pace": 1.0}})
    cmp = job["rephrase"]["compare"]
    assert len(cmp["texts"]) == 3 and [v["provider"] for v in cmp["voices"]] == ["Sarvam", "Fish Audio"]
    assert len(sarvam.named("clone")) == clones + 3, "Sarvam voiced the 3 sentences"
    for v in cmp["voices"]:
        assert (folder / v["file"]).exists() and len(v["sentences"]) == 3
        assert client.get(f"/api/job/{job_id}/file/{v['file']}").status_code == 200
    assert cmp["voices"][1]["model"] == "s3-pro-free"
    print("  ok  compare voices:", [v["label"] for v in cmp["voices"]])

    # ---- Rate limits: retried with backoff, then a clear error (never a silent Sarvam fallback)
    first = job["rephrase"]["audio"]["sentences"][0]["text"]
    fake.fail_next, before = 2, len(fake.calls)
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice(), "force": [first]})
    assert len(fake.calls) - before == 3, "two 429s, then success"
    fake.fail_next, before, clones = 99, len(fake.calls), len(sarvam.named("clone"))
    client.post(f"{url}/audio", json={"voice": fish_voice(), "force": [first]})
    job = tn.wait(client, job_id, {"review"})
    assert "rate limit" in job["error"] and "Tried 4 times" in job["error"], job["error"]
    assert len(fake.calls) - before == 4 and len(sarvam.named("clone")) == clones
    fake.fail_next = 0
    print("  ok  rate limit: 3 retries then a clear message, no fallback")

    # Without a Fish key the option is refused (and hidden on the page).
    appmod.get_fish_key = lambda: ""
    assert client.post(f"{url}/audio", json={"voice": fish_voice()}).status_code == 400
    assert '"has_fish_key": false' in client.get("/").get_data(as_text=True)
    appmod.get_fish_key = lambda: "fish-test-key-not-real"

    # ---- Uploaded voice sample, reused across videos
    sample = TMP / "my_voice.wav"
    sample.write_bytes(to_wav(tr.say(" ".join(["I love sequel today. we use postgres daily."] * 30), 0.25)))
    with open(sample, "rb") as f:
        res = client.post("/api/voices", content_type="multipart/form-data",
                          data={"sample": (f, "my_voice.wav"), "name": "Studio mic"})
    up = res.get_json()
    assert res.status_code == 200, up
    vfolder = appmod.VOICES_DIR / up["id"]
    vmeta = json.loads((vfolder / "meta.json").read_text(encoding="utf-8"))
    assert up["clips"] >= 2 and all(c["text"] for c in vmeta["clips"]), "clips transcribed with saaras:v4"
    assert up["warning"] == "" and 60 <= vmeta["total_seconds"] <= 180, (up, vmeta["total_seconds"])
    assert client.get(f"/api/voices/{up['id']}/sample").status_code == 200
    assert client.get("/api/voices").get_json()["voices"][0]["name"] == "Studio mic"
    tr.run_and_wait(client, f"{url}/audio", {"voice": fish_voice(sample=up["id"])})
    assert len(fake.created) == 2 and len(fake.created[1].voices) == up["clips"]
    vid = json.loads((vfolder / "meta.json").read_text(encoding="utf-8"))["voice_id"]
    assert vid == fake.created[1].id and fake.calls[-1].reference_id == vid
    print(f"  ok  uploaded voice sample: {up['seconds']}s in {up['clips']} clips -> saved voice {vid}")

    # ---- Natural edit with Fish (a second video reuses the uploaded voice: nothing recreated)
    nat_id = upload(client, video, "natural")
    words = appmod.jobs[nat_id]["words"]
    seq = next(w["i"] for w in words if w["text"] == "sequel")
    req = {"edits": {str(seq): {"replace": "SQL"}}, "keep": [], "settings": {}, "pronunciations": "",
           "undone_cuts": [], "chosen_takes": {}, "voice": fish_voice(sample=up["id"])}
    before = len(fake.calls)
    assert client.post(f"/api/job/{nat_id}/natural/build", json=req).status_code == 200
    job = tn.wait(client, nat_id, {"report"})
    rep = job["report"]
    takes = fake.calls[before:]
    assert len(fake.created) == 2 and len(takes) == 3 and all(c.reference_id == vid for c in takes[:2])
    assert takes[0].config.prosody.speed == 1.0 and "SQL" in takes[0].text
    patch = rep["patches"][0]
    assert patch["provider"] == "Fish Audio" and patch["applied"] and rep["voice"]["model"] == "s3-pro-free"
    assert 0.85 - 1e-3 <= patch["tempo"] <= 1.15 + 1e-3
    # Rebuilding with the same voice reuses the takes; switching provider remakes them.
    assert client.post(f"/api/job/{nat_id}/natural/build", json=req).status_code == 200
    tn.wait(client, nat_id, {"report"})
    assert len(fake.calls) == before + 3
    assert client.post(f"/api/job/{nat_id}/natural/export").status_code == 200
    tn.wait(client, nat_id, {"done"})
    edit_list = json.loads((Path(appmod.jobs[nat_id]["dir"]) / "edit_list.json").read_text(encoding="utf-8"))
    assert edit_list["voice"]["provider"] == "Fish Audio" and edit_list["patches"][0]["model"] == "s3-pro-free"
    print("  ok  natural edit: 3 Fish takes per patch, fitted like Sarvam's, provider in report + edit_list.json")

    # ---- Fix words + re-voice with Fish (sample from this video's lines; pronunciations swapped in)
    rev_id = upload(client, video, "revoice")
    segs = appmod.jobs[rev_id]["segments"]
    before, voices_before = len(fake.calls), len(fake.created)
    body = {"segments": segs, "voice": {**fish_voice(), "pronunciations": "love = luv"}}
    assert client.post(f"/api/job/{rev_id}/generate", json=body).status_code == 200
    job = tn.wait(client, rev_id, {"done"})
    said = fake.texts()[before:]
    assert len(said) == len(segs) and len(fake.created) == voices_before + 1
    assert any("luv" in t for t in said) and not any(" love " in f" {t} " for t in said)
    assert job["voice_label"].startswith("Fish Audio s3-pro-free") and "Fish Audio" in job["progress"]
    info = ffprobe(Path(appmod.jobs[rev_id]["dir"]) / "final.mp4")
    assert info["audio"]["codec_name"] == "aac"
    print("  ok  fix words + re-voice with Fish, pronunciation fixes as text")

    print("\nALL FISH TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        if os.environ.get("KEEP_TEST_FILES"):
            print("kept test files in", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)
