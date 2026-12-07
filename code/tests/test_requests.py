import pytest
from app.models.requests import GenerationMetadata, SigningMetadata
from app.utils.utils import ReportType
from pydantic import ValidationError

from tests.utils import get_signing_event


def _ids():
    return {"model_uuid": "x", "version": "1.0"}


def test_new_generation_metadata_missing_all_reports_is_invalid():
    with pytest.raises(ValidationError) as exc_info:
        GenerationMetadata(**_ids(), reports={})

    for report_type in ReportType:
        assert report_type.value in str(exc_info.value)


def _all_reports():
    return {
        report_type.value: {
            "filename": f"{report_type.value}.json",
            "download_url": f"reports/x/1.0/{report_type.value}.json",
        }
        for report_type in ReportType
    }


_PREVIOUS_AIMBOM = {
    "filename": "aimbom.json",
    "download_url": "aimboms/x/1.0/aimbom.json",
}


@pytest.mark.parametrize("previous_aimbom", [None, _PREVIOUS_AIMBOM])
def test_generation_metadata_with_all_reports_is_valid(previous_aimbom):
    GenerationMetadata(
        **_ids(), previous_aimbom=previous_aimbom, reports=_all_reports()
    )


@pytest.mark.parametrize("previous_aimbom", [None, _PREVIOUS_AIMBOM])
@pytest.mark.parametrize("report_type", list(ReportType))
def test_generation_metadata_missing_any_report_is_invalid(
    previous_aimbom, report_type
):
    # Updates are built from every report too, so no report may be missing.
    reports = _all_reports()
    del reports[report_type.value]

    with pytest.raises(ValidationError, match=report_type.value):
        GenerationMetadata(**_ids(), previous_aimbom=previous_aimbom, reports=reports)


def test_reports_with_unknown_key_is_invalid():
    # A misspelled report key must be rejected rather than silently dropped.
    with pytest.raises(ValidationError, match="gadget_report"):
        GenerationMetadata(
            **_ids(),
            previous_aimbom={
                "filename": "aimbom.json",
                "download_url": "aimboms/x/1.0/aimbom.json",
            },
            reports={
                "assessment_report": {
                    "filename": "a.json",
                    "download_url": "reports/x/1.0/a.json",
                },
                "risk_report": {
                    "filename": "r.json",
                    "download_url": "reports/x/1.0/r.json",
                },
                "gadget_report": {
                    "filename": "g.json",
                    "download_url": "reports/x/1.0/g.json",
                },
            },
        )


def test_signing_event_without_files_is_invalid():
    event = get_signing_event()

    with pytest.raises(ValidationError, match="files"):
        SigningMetadata.model_validate(event)


def test_signing_event_without_tags_is_valid():
    event = get_signing_event("reports/a.json")
    del event["tags"]

    assert SigningMetadata.model_validate(event).tags == []


def test_signing_metadata_example_is_valid():
    for example in SigningMetadata.model_json_schema()["examples"]:
        SigningMetadata.model_validate(example)
