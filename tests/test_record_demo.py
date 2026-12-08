import copy

import pytest

from scripts import record_demo as demo


def test_public_recording_filters_private_fields_and_rejects_unexpected_content(tmp_path):
    result = dict(analysis_id="private-id", youtube_video_id="PrivateID00", job_status="finished",
                  analysis_status="partial", verdict_status="abstained", verdict_label=None,
                  reason_code=None, abstention_reason="no_valid_fusion_model", coverage=None,
                  axes={}, explanations=[dict(template_id="ANY", reason_code="secret", message="private")],
                  media_provenance="registered_authorized_source", gate_bypassed=False)
    result["axes"]["alignment"] = {
        "status": "partial", "reason_code": None, "segments": [
            {"status": "completed", "reason_code": None, "tracks": ["private"]},
            {"status": "insufficient_input", "reason_code": "no_scene_meets_min_track"},
        ],
    }
    body = demo.public_result(result)
    assert body["axes"]["alignment"]["segments"][0] == {"status": "completed", "reason_code": None}
    assert body["analysis_id"] == "recorded-1" and body["youtube_video_id"] == "recorded"
    assert body["explanations"] == []
    data = demo.recording("a", [{"after_sec": 0, "body": {"job_status": "finished", "stage": None,
                          "completed_stages": []}}], body, "abc1234")
    demo.validate(data)
    for field, unsafe in [("label", "https://youtu.be/PrivateID00"), ("source", "mock")]:
        modified = copy.deepcopy(data)
        modified[field] = unsafe
        with pytest.raises(ValueError):
            demo.validate(modified)
    modified = copy.deepcopy(data)
    modified["result"]["unexpected_image"] = "anything"
    with pytest.raises(ValueError):
        demo.validate(modified)
    with pytest.raises(ValueError):
        demo.public_result(dict(result, gate_bypassed=True))


def test_replay_sequence_contract_is_shared_with_flutter():
    import json

    cases = json.loads((demo.ROOT / "app/test/fixtures/replay_sequences.json").read_text())
    for case in cases:
        jobs = case["jobs"]
        seq = [{"after_sec": i + case.get("first_sec", 0),
                "body": {"job_status": job, "stage": "waverep" if job == "processing" else None,
                         "completed_stages": []}} for i, job in enumerate(jobs)]
        result = dict(analysis_id="recorded-1", youtube_video_id="recorded", job_status=jobs[-1],
                      analysis_status="partial", verdict_status="abstained", verdict_label=None,
                      reason_code=None, abstention_reason="insufficient_evidence", coverage=None,
                      axes={}, explanations=[], media_provenance="registered_authorized_source", gate_bypassed=False)
        data = demo.recording("a", seq, result, "abcdef0")
        if case["valid"]:
            demo.validate(data)
        else:
            with pytest.raises(ValueError):
                demo.validate(data)
