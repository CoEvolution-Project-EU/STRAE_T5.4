import asyncio
import json
from pathlib import Path

from app.utils.utils import ReportType

from tests.mock_storage import MockStorageClient

REPORTS_DIR = Path(__file__).resolve().parent.parent / "data/reports"
AIMBOMS_DIR = Path(__file__).resolve().parent.parent / "data/aimboms"
JSF_DIR = Path(__file__).resolve().parent.parent / "data/jsf"
MODEL_UUID = "4ff2dab7-bffe-414d-88a5-1826b9fea8df"
MODEL_VERSION = "1.0"


def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_url_for_report_type(
    model_uuid: str, model_version: str, report_type: ReportType
):
    return f"reports/{model_uuid}/{model_version}/{report_type.value}.json"


def create_empty_mock_storage():
    storage = MockStorageClient()
    return storage


def create_new_mock_storage():
    storage = create_empty_mock_storage()

    for report_type in ReportType:
        storage.data[
            get_url_for_report_type(MODEL_UUID, MODEL_VERSION, report_type)
        ] = load_json(REPORTS_DIR / f"{report_type.value}.json")

    storage.data[
        f"reports/{MODEL_UUID}/{MODEL_VERSION}/assessment_report_updated.json"
    ] = load_json(REPORTS_DIR / "assessment_report_updated.json")

    storage.data[f"reports/{MODEL_UUID}/{MODEL_VERSION}/risk_report_updated.json"] = (
        load_json(REPORTS_DIR / "risk_report_updated.json")
    )

    storage.data[
        f"reports/{MODEL_UUID}/{MODEL_VERSION}/gadgets_report_updated.json"
    ] = load_json(REPORTS_DIR / "gadgets_report_updated.json")

    storage.data[f"aimboms/{MODEL_UUID}/{MODEL_VERSION}/aimbom.json"] = load_json(
        AIMBOMS_DIR / "aimbom.json"
    )

    return storage


def get_generation_metadata(model_uuid: str, model_version: str):
    reports = {
        report_type.value: {
            "filename": f"{report_type.value}.json",
            "download_url": get_url_for_report_type(
                model_uuid, model_version, report_type
            ),
        }
        for report_type in ReportType
    }

    return {
        "model_uuid": model_uuid,
        "version": model_version,
        "previous_aimbom": None,
        "reports": reports,
    }


def get_generation_metadata_deprecation(model_uuid: str, model_version: str):
    """An update of the fixture AIMBOM: every report, with the assessment and
    risk reports at their updated version."""

    metadata = get_generation_metadata_deprecation_unchanged(model_uuid, model_version)
    for report_type in ("assessment_report", "risk_report"):
        metadata["reports"][report_type] = {
            "filename": f"{report_type}_updated.json",
            "download_url": f"reports/{model_uuid}/{model_version}/{report_type}_updated.json",
        }

    return metadata


def get_generation_metadata_deprecation_unchanged(model_uuid: str, model_version: str):
    """An update of the fixture AIMBOM with the same reports it references."""

    metadata = get_generation_metadata(model_uuid, model_version)
    metadata["previous_aimbom"] = {
        "filename": "aimbom.json",
        "download_url": f"aimboms/{model_uuid}/{model_version}/aimbom.json",
    }

    return metadata


def get_generation_metadata_deprecation_with_gadgets(
    model_uuid: str, model_version: str
):
    metadata = get_generation_metadata_deprecation(model_uuid, model_version)
    metadata["reports"]["gadgets_report"] = {
        "filename": "gadgets_report_updated.json",
        "download_url": f"reports/{model_uuid}/{model_version}/gadgets_report_updated.json",
    }

    return metadata


def get_generation_metadata_deprecation_gadgets_only(
    model_uuid: str, model_version: str
):
    metadata = get_generation_metadata_deprecation_unchanged(model_uuid, model_version)
    metadata["reports"]["gadgets_report"] = {
        "filename": "gadgets_report_updated.json",
        "download_url": f"reports/{model_uuid}/{model_version}/gadgets_report_updated.json",
    }

    return metadata


def get_signing_event(*download_urls: str):
    """Return a `strae_sign_requests` event for the given download URLs."""

    return {
        "event": "strae_sign_requests",
        "model_name": "MyModel",
        "model_uuid": MODEL_UUID,
        "version": MODEL_VERSION,
        "uploadedBy": "coevolution_user",
        "uploadedAt": "2026-11-01T12:51:47.754Z",
        "pool": "RP",
        "target_pool": "RP",
        "target_bucket": "risk-reports",
        "tags": [],
        "total_files": len(download_urls),
        "files": [
            {
                "_id": f"original-{index}",
                "bucket": "risk-reports-pending",
                "filename": download_url.rsplit("/", 1)[-1],
                "download_url": download_url,
            }
            for index, download_url in enumerate(download_urls)
        ],
    }


class Rendezvous:
    """Lets `parties` downloads through only once all of them have started.

    Sequential downloads never get that far, so `arrive` times out instead of
    hanging the test.
    """

    def __init__(self, parties: int, timeout: float = 1.0):
        self.parties = parties
        self.timeout = timeout
        self.arrived = 0
        self.all_arrived = asyncio.Event()

    async def arrive(self):
        self.arrived += 1
        if self.arrived == self.parties:
            self.all_arrived.set()
        await asyncio.wait_for(self.all_arrived.wait(), self.timeout)
