from datetime import datetime

from pydantic import BaseModel, Field


class ReportDetails(BaseModel):
    id: str | None = Field(None, alias="_id")
    bucket: str | None = None
    filename: str = Field(..., min_length=1)
    download_url: str = Field(..., min_length=1)
    createdAt: datetime | None = None


class Reports(BaseModel):
    # Every report is required, for a new AIMBOM and for an update: every
    # AIMBOM is built from all the reports.
    risk_report: ReportDetails
    assessment_report: ReportDetails
    defence_report: ReportDetails
    gadgets_report: ReportDetails
    aimodelinfo_report: ReportDetails
    euaiact_report: ReportDetails
    datasets_report: ReportDetails

    # Reject unknown keys so a misspelled report (e.g. `gadget_report`) fails
    # validation instead of being silently dropped.
    model_config = {"extra": "forbid"}


class GenerationMetadata(BaseModel):
    model_uuid: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    previous_aimbom: ReportDetails | None = None
    reports: Reports

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "model_uuid": "e6a0d3f2-085a-4a32-8844-454666b293b1",
                    "version": "v1.0",
                    "reports": {
                        "risk_report": {
                            "filename": "risk_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/risk_report.json",
                        },
                        "assessment_report": {
                            "filename": "assessment_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/assessment_report.json",
                        },
                        "defence_report": {
                            "filename": "defence_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/defence_report.json",
                        },
                        "gadgets_report": {
                            "filename": "gadgets_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/gadgets_report.json",
                        },
                        "aimodelinfo_report": {
                            "filename": "aimodelinfo_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/aimodelinfo_report.json",
                        },
                        "euaiact_report": {
                            "filename": "euaiact_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/euaiact_report.json",
                        },
                        "datasets_report": {
                            "filename": "datasets_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/datasets_report.json",
                        },
                    },
                },
                {
                    "model_uuid": "e6a0d3f2-085a-4a32-8844-454666b293b1",
                    "version": "v1.0",
                    "previous_aimbom": {
                        "filename": "previous_aimbom.json",
                        "download_url": "aimboms/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/4707cbed-e4e7-4550-84bf-5e1e41c49786-v1.json",
                    },
                    "reports": {
                        "risk_report": {
                            "filename": "risk_report_2.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/risk_report_2.json",
                        },
                        "assessment_report": {
                            "filename": "assessment_report_2.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/assessment_report_2.json",
                        },
                        "defence_report": {
                            "filename": "defence_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/defence_report.json",
                        },
                        "gadgets_report": {
                            "filename": "gadgets_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/gadgets_report.json",
                        },
                        "aimodelinfo_report": {
                            "filename": "aimodelinfo_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/aimodelinfo_report.json",
                        },
                        "euaiact_report": {
                            "filename": "euaiact_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/euaiact_report.json",
                        },
                        "datasets_report": {
                            "filename": "datasets_report.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/datasets_report.json",
                        },
                    },
                },
            ]
        }
    }


class SigningFile(ReportDetails):
    # The orchestrator needs the original's ID to accept the signed copy.
    id: str = Field(..., min_length=1, alias="_id")


class SigningMetadata(BaseModel):
    """A signing request, in the format of the `strae_sign_requests` Kafka event.

    `tags` are sent with every signed copy, comma-separated. Other fields of
    the event (`event`, `model_name`, `pool`, ...) are not needed for signing
    and are ignored.
    """

    model_uuid: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    target_pool: str = Field(..., min_length=1)
    target_bucket: str = Field(..., min_length=1)
    tags: list[str] = []
    files: list[SigningFile] = Field(min_length=1)

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "model_uuid": "e6a0d3f2-085a-4a32-8844-454666b293b1",
                    "version": "v1.0",
                    "target_pool": "RP",
                    "target_bucket": "user-assessments",
                    "tags": [],
                    "files": [
                        {
                            "_id": "6ae735e37ceea4671026265d",
                            "bucket": "user-assessments",
                            "filename": "user-assessments.json",
                            "download_url": "reports/e6a0d3f2-085a-4a32-8844-454666b293b1/v1.0/user-assessments.json",
                        },
                    ],
                }
            ]
        }
    }
