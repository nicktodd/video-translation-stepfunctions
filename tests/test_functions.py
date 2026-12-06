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
create_ssml = load("create_ssml")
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
    assert job["voice_id"] == "Miguel"
    assert job["transcript_key"] == "work/exec-1/transcript.json"
    assert job["output_destination"] == "s3://output/exec-1/"
    assert job["manifest_url"] == "https://cdn.example.com/exec-1/nick speaking__en-GB__es.m3u8"
    assert job["playback_url"] == "https://cdn.example.com/player.html?video=exec-1/nick speaking__en-GB__es"
    assert job["title"] == "nick speaking"


def test_job_from_direct_input_with_explicit_languages():
    job = build({"video_file": "input/talk.mp4", "source_language": "fr-FR", "target_language": "de"})
    assert job["source_language"] == "fr-FR"
    assert job["target_language"] == "de"
    assert job["voice_id"] == "Hans"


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


def test_format_time():
    assert translate_subtitles.format_time(73.045) == "00:01:13,045"
    assert translate_subtitles.format_time(3600 * 25 + 0.5) == "25:00:00,500"


def test_segments_match_the_original_sample():
    sample = ROOT / "samples" / "2012311511nickspeaking__en-GB__es.json"
    expected = (ROOT / "samples" / "2012311511nickspeaking__en-GB__es_original.srt").read_text(encoding="utf-8")
    segments = translate_subtitles.build_segments(json.loads(sample.read_text(encoding="utf-8")))
    assert translate_subtitles.to_srt(segments).split() == expected.split()


# --- create_ssml -----------------------------------------------------------

def test_srt_round_trip_and_ssml():
    srt = translate_subtitles.to_srt([["Señor & Señora", 1.75, 2.12], ["Привет", 15.0, 16.0]])
    subtitles = create_ssml.parse_srt(srt)
    assert subtitles == [(1750, 2120, "Señor & Señora"), (15000, 16000, "Привет")]

    assert create_ssml.build_ssml(subtitles) == (
        "<speak>"
        "<break time='1750ms'/>"
        "<prosody amazon:max-duration='770ms'>Señor &amp; Señora</prosody>"
        "<break time='10000ms'/><break time='2880ms'/>"  # long pauses are split
        "<prosody amazon:max-duration='1400ms'>Привет</prosody>"
        "</speak>"
    )


def test_ssml_matches_the_original_sample():
    srt = (ROOT / "samples" / "2012311511nickspeaking__en-GB__es_translated.srt").read_text(encoding="utf-8")
    expected = (ROOT / "samples" / "2012311511nickspeaking__en-GB__es_translated.ssml").read_text(encoding="utf-8")
    ssml = create_ssml.build_ssml(create_ssml.parse_srt(srt))
    assert ssml.replace(" ", "") == expected.replace(" ", "")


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
