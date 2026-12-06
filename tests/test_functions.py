"""Unit tests for the Lambda logic that does not need AWS.

Run from the repository root:  python -m pytest
"""
import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load(function_name):
    """Each function folder has its own lambda_function.py, so load by path."""
    path = ROOT / "functions" / function_name / "lambda_function.py"
    spec = importlib.util.spec_from_file_location(f"{function_name}_lambda", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prepare_job = load("prepare_job")
translate_subtitles = load("translate_subtitles")
create_dub = load("create_dub")
web_api = load("web_api")


# --- prepare_job -----------------------------------------------------------

def build(job_input, name="exec-1"):
    return prepare_job.build_job(name, job_input, "media", "output", "cdn.example.com")


def test_job_from_s3_event_uses_file_name_languages():
    event = {"detail": {"bucket": {"name": "media"},
                        "object": {"key": "input/nick speaking__en-GB__es.mp4"}}}
    job = build(event)
    assert job["source_uri"] == "s3://media/input/nick speaking__en-GB__es.mp4"
    assert job["source_language"] == "en-GB"
    assert job["translate_source_language"] == "en"
    assert job["target_language"] == "es"
    assert job["target_language_iso3"] == "SPA"
    assert job["voices"][0] == {"engine": "generative", "voice_id": "Sergio"}
    assert job["review"] is False
    assert job["audio_uri"] == "s3://media/work/exec-1/audio.wav"
    assert job["transcript_key"] == "work/exec-1/transcript.json"
    assert job["output_destination"] == "s3://output/exec-1/"
    assert job["manifest_url"] == "https://cdn.example.com/exec-1/nick speaking__en-GB__es.m3u8"
    assert job["playback_url"] == "https://cdn.example.com/player.html?video=exec-1/nick speaking__en-GB__es"
    assert job["title"] == "nick speaking"


def test_job_from_direct_input_with_explicit_languages():
    job = build({"video_file": "input/talk.mp4", "source_language": "fr-FR", "target_language": "de"})
    assert job["source_language"] == "fr-FR"
    assert job["target_language"] == "de"
    assert job["voices"][-1] == {"engine": "standard", "voice_id": "Hans"}


def test_review_is_requested_by_folder_or_input():
    event = {"detail": {"bucket": {"name": "media"}, "object": {"key": "input/review/abc/a__en-US__es.mp4"}}}
    assert build(event)["review"] is True
    assert build({"video_file": "input/a__en-US__es.mp4", "review": True})["review"] is True
    assert build({"video_file": "input/review/a__en-US__es.mp4", "review": False})["review"] is False


def test_job_id_is_safe_for_transcribe():
    job = build({"video_file": "a__en-US__es.mp4"}, name="my run: #1")
    assert job["job_id"] == "my-run---1"


@pytest.mark.parametrize("job_input", [
    {},
    {"video_file": "input/no-languages.mp4"},
    {"video_file": "input/a__en-US__xx.mp4"},
])
def test_invalid_jobs_are_rejected(job_input):
    with pytest.raises(prepare_job.InvalidJobError):
        build(job_input)


# --- translate_subtitles ---------------------------------------------------

def word(text, start, end):
    return {"type": "pronunciation", "start_time": str(start), "end_time": str(end),
            "alternatives": [{"content": text, "confidence": "1.0"}]}


def punctuation(text):
    return {"type": "punctuation", "alternatives": [{"content": text, "confidence": "0.0"}]}


def test_segments_split_on_sentences_and_pauses():
    transcript = {"results": {"items": [
        punctuation("."),  # leading punctuation must not crash
        word("Hello", 1.0, 1.3), word("there", 1.35, 1.6), punctuation("."),
        word("My", 1.65, 1.8), word("name", 1.85, 2.0),
        word("later", 5.0, 5.4),
    ]}}
    assert translate_subtitles.build_segments(transcript) == [
        ["Hello there.", 1.0, 1.6],
        ["My name", 1.65, 2.0],
        ["later", 5.0, 5.4],
    ]


def test_segments_from_a_real_transcript():
    # A real Amazon Transcribe result, and the subtitles expected from it.
    sample = ROOT / "tests" / "fixtures" / "transcript.json"
    expected = (ROOT / "tests" / "fixtures" / "original.srt").read_text(encoding="utf-8")
    built = translate_subtitles.build_segments(json.loads(sample.read_text(encoding="utf-8")))
    segments = [{"start": start, "end": end, "original": text} for text, start, end in built]
    assert create_dub.to_srt(segments, "original").split() == expected.split()


JOB = {"bucket": "media", "source_language": "en-GB", "translate_source_language": "en",
       "target_language": "es", "target_language_name": "Spanish",
       "transcript_key": "work/j/transcript.json", "segments_key": "work/j/segments.json"}


def three_segments():
    return [{"id": 1, "start": 0.0, "end": 1.0, "original": "Hello."},
            {"id": 2, "start": 1.5, "end": 3.0, "original": "My name is Nick."},
            {"id": 3, "start": 9.0, "end": 10.0, "original": "Bye."}]


@pytest.fixture
def amazon_translate(monkeypatch):
    calls = []

    def fake(text, source, target):
        calls.append(text)
        return f"[{target}] {text}"
    monkeypatch.setattr(translate_subtitles, "translate_with_amazon_translate", fake)
    return calls


def test_claude_translates_in_batches_with_context_and_timing(monkeypatch, amazon_translate):
    monkeypatch.setenv("TRANSLATION_ENGINE", "claude")
    monkeypatch.setattr(translate_subtitles, "BATCH_SIZE", 2)
    requests = []

    def fake_claude(system_prompt, request):
        requests.append(request)
        return {s["id"]: "ES " + s["text"] for s in request["segments"]}
    monkeypatch.setattr(translate_subtitles, "_ask_claude", fake_claude)

    segments = three_segments()
    assert translate_subtitles.translate_segments(segments, JOB) == "claude"
    assert [s["translated"] for s in segments] == ["ES Hello.", "ES My name is Nick.", "ES Bye."]
    assert amazon_translate == []
    # Time available is up to the next segment's start.
    assert [s["seconds"] for s in requests[0]["segments"]] == [1.5, 7.5]
    assert requests[1]["previous_segments_for_context"][-1] == {
        "original": "My name is Nick.", "translation": "ES My name is Nick."}


def test_amazon_translate_fills_in_when_claude_is_unavailable_or_skips_a_line(monkeypatch, amazon_translate):
    monkeypatch.setenv("TRANSLATION_ENGINE", "claude")

    def refuses(system_prompt, request):
        raise translate_subtitles.ClaudeUnavailable("stopped with refusal")
    monkeypatch.setattr(translate_subtitles, "_ask_claude", refuses)
    segments = three_segments()
    assert translate_subtitles.translate_segments(segments, JOB) == "translate"
    assert segments[0]["translated"] == "[es] Hello."

    monkeypatch.setattr(translate_subtitles, "_ask_claude", lambda system_prompt, request: {1: "Hola."})
    segments = three_segments()
    assert translate_subtitles.translate_segments(segments, JOB) == "claude"
    assert [s["translated"] for s in segments] == ["Hola.", "[es] My name is Nick.", "[es] Bye."]


def test_translate_engine_setting_skips_claude(monkeypatch, amazon_translate):
    monkeypatch.setenv("TRANSLATION_ENGINE", "translate")
    monkeypatch.setattr(translate_subtitles, "_ask_claude", lambda *args: pytest.fail("Claude must not be called"))
    assert translate_subtitles.translate_segments(three_segments(), JOB) == "translate"
    assert len(amazon_translate) == 3


def test_shorten_rewrites_only_the_lines_marked_too_long(monkeypatch):
    stored = {"translation_engine": "claude", "segments": [
        {"id": 1, "original": "a", "translated": "uno"},
        {"id": 2, "original": "b", "translated": "una frase demasiado larga",
         "overrun": {"spoken_seconds": 3.0, "available_seconds": 1.5}}]}
    written = {}
    monkeypatch.setattr(translate_subtitles, "_read_json", lambda bucket, key: stored)
    monkeypatch.setattr(translate_subtitles, "_write_json", lambda bucket, key, data: written.update(data))
    asked = []

    def fake_claude(system_prompt, request):
        asked.append(request)
        return {2: "frase corta"}
    monkeypatch.setattr(translate_subtitles, "_ask_claude", fake_claude)

    assert translate_subtitles.lambda_handler({"mode": "shorten", "job": JOB}, None) == {"shortened_count": 1}
    assert [line["id"] for line in asked[0]["lines"]] == [2]
    assert written["segments"][0] == {"id": 1, "original": "a", "translated": "uno"}
    assert written["segments"][1] == {"id": 2, "original": "b", "translated": "frase corta", "shortened": True}


# --- create_dub ------------------------------------------------------------

class FakeSpeaker:
    """Speaks at 10 characters a second at normal speed."""
    voice = {"engine": "generative", "voice_id": "Sergio"}

    def __init__(self):
        self.calls = []

    def speak(self, text, speed_percent=100):
        self.calls.append((text, speed_percent))
        seconds = len(text) / 10 * 100 / speed_percent
        return bytes(int(seconds * create_dub.SAMPLE_RATE) * 2)


def test_format_time_and_ssml():
    assert create_dub.format_time(73.045) == "00:01:13,045"
    assert create_dub.format_time(3600 * 25 + 0.5) == "25:00:00,500"
    assert create_dub.to_ssml("Señor & Señora", 100) == "<speak>Señor &amp; Señora</speak>"
    assert create_dub.to_ssml("a<b", 118) == "<speak><prosody rate='118%'>a&lt;b</prosody></speak>"


def test_speech_that_fits_is_left_at_normal_speed():
    speaker = FakeSpeaker()
    pcm, speed, overrun = create_dub.fit_segment(speaker, "x" * 10, 1.5, may_send_back=True)
    assert (create_dub.duration(pcm), speed, overrun) == (1.0, 100, None)
    assert speaker.calls == [("x" * 10, 100)]


def test_a_small_overrun_is_fixed_by_speaking_faster():
    speaker = FakeSpeaker()
    pcm, speed, overrun = create_dub.fit_segment(speaker, "x" * 11, 1.0, may_send_back=True)
    assert 110 < speed <= 113 and overrun is None
    assert create_dub.duration(pcm) <= 1.0


def test_a_large_overrun_is_sent_back_for_rewording_while_that_is_allowed():
    speaker = FakeSpeaker()
    pcm, speed, overrun = create_dub.fit_segment(speaker, "x" * 30, 1.0, may_send_back=True)
    assert pcm is None
    assert overrun == {"spoken_seconds": 3.0, "available_seconds": 1.0}
    assert speaker.calls == [("x" * 30, 100)]  # no wasted fast version


def test_a_large_overrun_is_spoken_at_top_speed_as_a_last_resort():
    speaker = FakeSpeaker()
    pcm, speed, overrun = create_dub.fit_segment(speaker, "x" * 30, 1.0, may_send_back=False)
    assert speed == create_dub.MAX_SPEED_PERCENT and overrun is not None
    assert create_dub.duration(pcm) == pytest.approx(3.0 * 100 / create_dub.MAX_SPEED_PERCENT, abs=0.01)


class FakeStore:
    """An in-memory stand-in for the S3 client used by create_dub's handler."""

    def __init__(self, segments):
        self.objects = {"work/j/segments.json": json.dumps(segments).encode()}

    def get_object(self, Bucket, Key):
        import io
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body


DUB_JOB = {"bucket": "media", "segments_key": "work/j/segments.json", "audio_key": "work/j/audio.wav",
           "audio_cache_prefix": "work/j/speech/", "voices": [{"engine": "generative", "voice_id": "Sergio"}],
           "original_subtitles_key": "work/j/original.srt", "translated_subtitles_key": "work/j/translated.srt"}


def run_dub(monkeypatch, segments, attempt=0):
    store = FakeStore({"translation_engine": "claude", "segments": segments})
    monkeypatch.setattr(create_dub, "_client", lambda name: store)
    monkeypatch.setattr(create_dub, "choose_voice", lambda *args: FakeSpeaker())
    result = create_dub.lambda_handler({"job": DUB_JOB, "dub": {"attempt": attempt}}, None)
    return result, store, json.loads(store.objects["work/j/segments.json"])["segments"]


def test_long_lines_are_sent_back_but_a_reviewers_wording_is_kept(monkeypatch):
    long_text = "x" * 30   # 3 seconds of speech for a 1 second slot
    result, store, saved = run_dub(monkeypatch, [
        {"id": 1, "start": 0.0, "end": 1.0, "original": "a", "translated": long_text},
        {"id": 2, "start": 1.0, "end": 2.0, "original": "b", "translated": long_text, "reviewed": True},
        {"id": 3, "start": 2.0, "end": 3.0, "original": "c", "translated": "ok"}])
    assert result["needs_shortening"] is True and result["too_long_count"] == 1
    assert "overrun" in saved[0] and "overrun" not in saved[1]
    assert "work/j/audio.wav" not in store.objects   # nothing is built until the wording is settled


def test_the_dub_is_built_when_only_reviewed_lines_run_long(monkeypatch):
    result, store, saved = run_dub(monkeypatch, [
        {"id": 1, "start": 0.0, "end": 1.0, "original": "a", "translated": "x" * 30, "reviewed": True},
        {"id": 2, "start": 1.0, "end": 2.0, "original": "b", "translated": "ok"}])
    assert result["needs_shortening"] is False and result["late_count"] == 1
    assert saved[0]["translated"] == "x" * 30 and saved[0]["speed_percent"] == create_dub.MAX_SPEED_PERCENT
    assert "x" * 30 in store.objects["work/j/translated.srt"].decode()
    assert store.objects["work/j/audio.wav"][:4] == b"RIFF"


def test_after_the_last_attempt_long_lines_are_spoken_fast_instead(monkeypatch):
    result, store, _ = run_dub(monkeypatch, [
        {"id": 1, "start": 0.0, "end": 1.0, "original": "a", "translated": "x" * 30}],
        attempt=create_dub.MAX_SHORTEN_ROUNDS)
    assert result["needs_shortening"] is False and "work/j/audio.wav" in store.objects


def test_clips_are_placed_at_their_start_times_and_never_overlap():
    second = bytes(create_dub.BYTES_PER_SECOND)
    segments = [{"start": 1.0, "end": 2.0}, {"start": 2.5, "end": 3.0}, {"start": 3.0, "end": 4.0}, {"start": 9.0, "end": 9.5}]
    #            fits               runs 2s, to 4.5     must wait until 4.6      empty: skipped
    track, late = create_dub.assemble(segments, [second, second * 2, second, None])
    assert create_dub.duration(track) == pytest.approx(5.6)
    assert late == 1


def test_available_seconds_runs_to_the_next_segment():
    segments = [{"start": 0.0, "end": 1.0}, {"start": 3.0, "end": 4.0}, {"start": 4.05, "end": 6.0}]
    assert create_dub.available_seconds(segments, 0) == pytest.approx(2.9)
    assert create_dub.available_seconds(segments, 1) == pytest.approx(1.0)   # never less than its own length
    assert create_dub.available_seconds(segments, 2) == pytest.approx(2.95)


def test_wav_is_16khz_mono():
    import io, wave
    with wave.open(io.BytesIO(create_dub.to_wav(bytes(32000))), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16000, 16000)


# --- web_api ---------------------------------------------------------------

class FakeS3:
    def generate_presigned_post(self, **kwargs):
        self.kwargs = kwargs
        return {"url": "https://s3.example.com/media", "fields": dict(kwargs["Fields"], key=kwargs["Key"])}


@pytest.fixture
def uploads(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(web_api, "_s3", lambda: fake)
    monkeypatch.setenv("MEDIA_BUCKET", "media")
    monkeypatch.setenv("UPLOAD_ACCESS_CODE", "let-me-in")
    monkeypatch.setenv("MAX_UPLOAD_MB", "10")
    return fake


def post_upload(**overrides):
    request = {"file_name": "My Talk (final).MP4", "source_language": "en-GB",
               "target_language": "es", "access_code": "let-me-in"}
    request.update(overrides)
    event = {"routeKey": "POST /api/uploads", "body": json.dumps(request)}
    response = web_api.lambda_handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_target_languages_match_the_workflow():
    assert set(web_api.TARGET_LANGUAGES) == set(prepare_job.TARGET_LANGUAGES)
    for code, name in web_api.TARGET_LANGUAGES.items():
        assert prepare_job.TARGET_LANGUAGES[code]["name"] == name


def test_upload_link_uses_a_name_the_workflow_understands(uploads):
    status, body = post_upload()
    assert status == 200
    key = body["key"]
    assert key.startswith("input/") and key.endswith("/My-Talk-final__en-GB__es.mp4")
    assert uploads.kwargs["Conditions"] == [
        {"Content-Type": "video/mp4"},
        ["content-length-range", 1, 10 * 1024 * 1024],
    ]
    # The workflow must read back the same languages and a tidy title.
    job = build({"detail": {"bucket": {"name": "media"}, "object": {"key": key}}})
    assert (job["source_language"], job["target_language"], job["title"]) == ("en-GB", "es", "My-Talk-final")


@pytest.mark.parametrize("overrides, expected_status", [
    ({"access_code": "wrong"}, 403),
    ({"access_code": ""}, 403),
    ({"target_language": "xx"}, 400),
    ({"source_language": "en"}, 400),
    ({"file_name": "movie.mov"}, 400),
    ({"file_name": "noextension"}, 400),
])
def test_bad_upload_requests_are_refused(uploads, overrides, expected_status):
    status, body = post_upload(**overrides)
    assert status == expected_status
    assert body["message"]


def test_uploads_are_off_without_an_access_code(uploads, monkeypatch):
    monkeypatch.setenv("UPLOAD_ACCESS_CODE", "")
    assert post_upload(access_code="")[0] == 403
    assert web_api.get_config()["uploads_enabled"] is False


def test_videos_are_listed_newest_first(monkeypatch):
    class FakeTable:
        def scan(self, **kwargs):
            if "ExclusiveStartKey" not in kwargs:
                return {"Items": [{"job_id": "a", "created_at": "2026-01-01T00:00:00Z"}], "LastEvaluatedKey": {"job_id": "a"}}
            return {"Items": [{"job_id": "b", "created_at": "2026-02-01T00:00:00Z"}]}
    monkeypatch.setattr(web_api, "_table", lambda: FakeTable())
    response = web_api.lambda_handler({"routeKey": "GET /api/videos"}, None)
    assert [video["job_id"] for video in json.loads(response["body"])["videos"]] == ["b", "a"]


def test_unknown_route():
    assert web_api.lambda_handler({"routeKey": "GET /api/other"}, None)["statusCode"] == 404


def test_review_uploads_go_to_the_review_folder(uploads):
    status, body = post_upload(review=True)
    assert status == 200 and body["key"].startswith("input/review/")
    assert build({"detail": {"bucket": {"name": "media"}, "object": {"key": body["key"]}}})["review"] is True


def test_the_review_token_is_never_listed(monkeypatch):
    class FakeTable:
        def scan(self, **kwargs):
            return {"Items": [{"job_id": "a", "job_status": "AWAITING_REVIEW", "review_token": "secret"}]}
    monkeypatch.setattr(web_api, "_table", lambda: FakeTable())
    response = web_api.lambda_handler({"routeKey": "GET /api/videos"}, None)
    assert "secret" not in response["body"]


class FakeReview:
    """Stands in for S3, DynamoDB and Step Functions in the review tests."""

    def __init__(self, waiting=True):
        self.segments = {"translation_engine": "claude", "segments": [
            {"id": 1, "start": 0, "end": 1, "original": "Hello", "translated": "Hola"},
            {"id": 2, "start": 1, "end": 2, "original": "Bye", "translated": "Adios"}]}
        self.item = {"job_id": "job-1", "title": "talk", "job_status": "AWAITING_REVIEW"}
        if waiting:
            self.item["review_token"] = "token-1"
        self.sent = []
        outer = self

        class ConditionalCheckFailedException(Exception):
            pass
        self.meta = type("meta", (), {"client": type("client", (), {"exceptions": type(
            "exceptions", (), {"ConditionalCheckFailedException": ConditionalCheckFailedException})})})

    # S3
    def put_object(self, **kwargs):
        self.segments = json.loads(kwargs["Body"])

    # DynamoDB table
    def get_item(self, Key):
        return {"Item": self.item}

    def update_item(self, **kwargs):
        if "review_token" not in self.item:
            raise self.meta.client.exceptions.ConditionalCheckFailedException()
        old = dict(self.item)
        del self.item["review_token"]
        self.item["job_status"] = kwargs["ExpressionAttributeValues"][":status"]
        return {"Attributes": old}

    # Step Functions
    def send_task_success(self, **kwargs):
        self.sent.append(("success", kwargs["taskToken"], json.loads(kwargs["output"])))

    def send_task_failure(self, **kwargs):
        self.sent.append(("failure", kwargs["taskToken"], kwargs["error"]))


@pytest.fixture
def review(monkeypatch):
    fake = FakeReview()
    monkeypatch.setattr(web_api, "_s3", lambda: fake)
    monkeypatch.setattr(web_api, "_table", lambda: fake)
    monkeypatch.setattr(web_api, "_stepfunctions", lambda: fake)
    monkeypatch.setattr(web_api, "_read_segments", lambda job_id: fake.segments)
    monkeypatch.setenv("MEDIA_BUCKET", "media")
    monkeypatch.setenv("UPLOAD_ACCESS_CODE", "let-me-in")
    return fake


def call_review(method, body=None, job_id="job-1"):
    event = {"routeKey": method + " /api/reviews/{job_id}", "pathParameters": {"job_id": job_id},
             "body": json.dumps(body or {})}
    response = web_api.lambda_handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_review_shows_both_languages_without_the_token(review):
    status, body = call_review("GET")
    assert status == 200
    assert body["segments"][0] == {"id": 1, "start": 0, "end": 1, "original": "Hello", "translated": "Hola"}
    assert "token-1" not in json.dumps(body)


def test_approving_saves_corrections_and_resumes_the_workflow(review):
    status, body = call_review("POST", {"action": "approve", "access_code": "let-me-in",
                                        "translations": {"2": " Hasta luego "}})
    assert (status, body) == (200, {"decision": "approve", "edited_count": 1})
    assert review.segments["segments"][1]["translated"] == "Hasta luego"
    assert review.segments["segments"][1]["reviewed"] is True
    assert review.sent == [("success", "token-1", {"decision": "approved", "edited_count": 1})]
    assert review.item["job_status"] == "PROCESSING"
    # A second submission finds no token and is refused.
    assert call_review("POST", {"action": "approve", "access_code": "let-me-in"})[0] == 409


def test_rejecting_fails_the_workflow(review):
    status, _ = call_review("POST", {"action": "reject", "access_code": "let-me-in"})
    assert status == 200
    assert review.sent == [("failure", "token-1", "TranslationRejected")]
    assert review.item["job_status"] == "REJECTED"


@pytest.mark.parametrize("body, job_id, expected_status", [
    ({"action": "approve", "access_code": "wrong"}, "job-1", 403),
    ({"action": "maybe", "access_code": "let-me-in"}, "job-1", 400),
    ({"action": "approve", "access_code": "let-me-in"}, "../etc", 404),
])
def test_bad_reviews_are_refused(review, body, job_id, expected_status):
    assert call_review("POST", body, job_id)[0] == expected_status
    assert review.sent == []
