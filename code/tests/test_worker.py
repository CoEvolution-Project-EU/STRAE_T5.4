import logging
from functools import partial
from unittest.mock import AsyncMock, patch

import pytest
from aiokafka import TopicPartition
from app.consumers.generation import handle_generation_event
from app.consumers.signing import handle_signing_event
from app.core.config import settings
from app.models.requests import GenerationMetadata, SigningMetadata
from app.services.generator import AIMBOMGenerator, GeneratorStorageError
from app.services.report_signer import SigningResult
from app.worker import _deserialize, consume_messages

from tests.signing_utils import expired_example_certificate
from tests.utils import (
    MODEL_UUID,
    MODEL_VERSION,
    create_new_mock_storage,
    get_generation_metadata,
    get_generation_metadata_deprecation,
    get_signing_event,
)


class FakeMessage:
    def __init__(self, value, topic, partition, offset):
        self.value = value
        self.topic = topic
        self.partition = partition
        self.offset = offset


class FakeConsumer:
    """Minimal stand-in for `AIOKafkaConsumer` driving `consume_messages`.

    Messages are delivered once, in order, from partition 0.
    """

    def __init__(self, values, topic=settings.KAFKA_TOPIC):
        self._messages = [
            FakeMessage(value, topic, partition=0, offset=offset)
            for offset, value in enumerate(values)
        ]
        self.commits = []

    @property
    def commit_calls(self):
        return len(self.commits)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def commit(self, offsets):
        self.commits.append(offsets)


async def run_generation(consumer, generator):
    await consume_messages(
        consumer, partial(handle_generation_event, generator=generator)
    )


async def run_signing(consumer, signer):
    await consume_messages(consumer, partial(handle_signing_event, signer=signer))


def make_generator(side_effect=None, return_value=None):
    generator = AsyncMock()
    if side_effect is not None:
        generator.generate.side_effect = side_effect
    else:
        generator.generate.return_value = return_value or AsyncMock(
            serial_number="urn:uuid:test"
        )
    return generator


def make_signer(side_effect=None):
    signer = AsyncMock()
    signer.sign_and_upload.side_effect = side_effect
    signer.sign_and_upload.return_value = SigningResult(signed=1)
    return signer


def base_event(**overrides):
    event = {"model_uuid": MODEL_UUID, "version": MODEL_VERSION}
    event.update(overrides)
    return event


# ============ Malformed payloads: must be committed (poison-message safe) and never reach the generator ============


@pytest.mark.anyio
async def test_missing_required_fields_is_committed_and_skipped():
    consumer = FakeConsumer([{"model_uuid": MODEL_UUID}])  # missing "version"
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_non_dict_payload_is_committed_and_skipped():
    consumer = FakeConsumer(["not-an-object", ["also", "not"], None])
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 3
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_new_event_missing_reports_is_committed_and_skipped():
    # No "event" key and no "reports" key: previously this raised an
    # uncaught KeyError that skipped the commit, wedging the partition.
    consumer = FakeConsumer([base_event()])
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_updated_event_missing_aimbom_report_is_committed_and_skipped():
    consumer = FakeConsumer(
        [
            base_event(
                event="updated-aimbom-requested",
                reports=get_generation_metadata(MODEL_UUID, MODEL_VERSION)["reports"],
            )
        ]
    )
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_updated_event_with_null_aimbom_report_is_committed_and_skipped():
    reports = dict(get_generation_metadata(MODEL_UUID, MODEL_VERSION)["reports"])
    reports["aimbom_report"] = None
    consumer = FakeConsumer(
        [base_event(event="updated-aimbom-requested", reports=reports)]
    )
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_updated_event_with_only_changed_reports_is_committed_and_skipped():
    # Updates carry every report, like new generations.
    metadata = get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
    reports = {
        "aimbom_report": metadata["previous_aimbom"],
        "assessment_report": metadata["reports"]["assessment_report"],
        "risk_report": metadata["reports"]["risk_report"],
    }
    consumer = FakeConsumer(
        [base_event(event="updated-aimbom-requested", reports=reports)]
    )
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


@pytest.mark.anyio
async def test_reports_failing_schema_validation_is_committed_and_skipped():
    # "reports" is an object but has a value that cannot be parsed as a
    # ReportDetails entry, so GenerationMetadata(...) construction fails.
    consumer = FakeConsumer([base_event(reports={"risk_report": "not-a-report"})])
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_not_called()


# ============ Well-formed payloads: reach the generator with the expected GenerationMetadata ============


@pytest.mark.anyio
async def test_valid_new_event_calls_generator_and_commits():
    metadata = get_generation_metadata(MODEL_UUID, MODEL_VERSION)
    consumer = FakeConsumer([base_event(reports=metadata["reports"])])
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_awaited_once_with(
        GenerationMetadata(**metadata),
    )


@pytest.mark.anyio
async def test_valid_updated_event_calls_generator_and_commits():
    metadata = get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
    reports = dict(metadata["reports"])
    reports["aimbom_report"] = metadata["previous_aimbom"]

    consumer = FakeConsumer(
        [
            base_event(
                event="updated-aimbom-requested",
                reports=reports,
            )
        ]
    )
    generator = make_generator()

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1
    generator.generate.assert_awaited_once_with(
        GenerationMetadata(**metadata),
    )


# ============ Commits: every message is committed, even if it fails, only on its own partition ============


@pytest.mark.anyio
async def test_commit_only_covers_the_message_partition():
    metadata = get_generation_metadata(MODEL_UUID, MODEL_VERSION)
    consumer = FakeConsumer(
        [base_event(), base_event(reports=metadata["reports"])]  # offsets 0 and 1
    )

    await run_generation(consumer, make_generator())

    partition = TopicPartition(settings.KAFKA_TOPIC, 0)
    assert consumer.commits == [{partition: 1}, {partition: 2}]


@pytest.mark.anyio
async def test_failed_message_does_not_block_subsequent_message():
    metadata = get_generation_metadata(MODEL_UUID, MODEL_VERSION)
    consumer = FakeConsumer(
        [
            base_event(reports=metadata["reports"]),
            base_event(reports=metadata["reports"]),
        ]
    )
    generator = make_generator()
    generator.generate.side_effect = [
        GeneratorStorageError("storage down"),
        AsyncMock(serial_number="urn:uuid:test"),
    ]

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 2
    assert generator.generate.await_count == 2


@pytest.mark.anyio
async def test_unexpected_error_is_committed():
    metadata = get_generation_metadata(MODEL_UUID, MODEL_VERSION)
    consumer = FakeConsumer([base_event(reports=metadata["reports"])])
    generator = make_generator(side_effect=RuntimeError("unexpected"))

    await run_generation(consumer, generator)

    assert consumer.commit_calls == 1


def test_invalid_json_is_deserialized_as_none():
    assert _deserialize(b"not json") is None
    assert _deserialize(b"\xff\xfe") is None
    assert _deserialize(b'{"model_uuid": "x"}') == {"model_uuid": "x"}


# ============ Signing consumer: events are signed with the expected SigningMetadata ============


@pytest.mark.anyio
async def test_signing_event_calls_signer_and_commits():
    event = get_signing_event("reports/a.json", "reports/b.json")
    consumer = FakeConsumer([event], topic=settings.KAFKA_SIGNING_TOPIC)
    signer = make_signer()

    await run_signing(consumer, signer)

    assert consumer.commits == [{TopicPartition(settings.KAFKA_SIGNING_TOPIC, 0): 1}]
    signer.sign_and_upload.assert_awaited_once_with(
        SigningMetadata.model_validate(event)
    )


@pytest.mark.anyio
async def test_invalid_signing_event_is_committed_and_skipped():
    event = get_signing_event("reports/a.json")
    del event["target_bucket"]
    consumer = FakeConsumer([event], topic=settings.KAFKA_SIGNING_TOPIC)
    signer = make_signer()

    await run_signing(consumer, signer)

    assert consumer.commit_calls == 1
    signer.sign_and_upload.assert_not_called()


@pytest.mark.anyio
async def test_unexpected_signing_error_is_committed():
    consumer = FakeConsumer(
        [get_signing_event("reports/a.json")], topic=settings.KAFKA_SIGNING_TOPIC
    )
    signer = make_signer(side_effect=RuntimeError("unexpected"))

    await run_signing(consumer, signer)

    assert consumer.commit_calls == 1


@pytest.mark.anyio
async def test_expired_certificate_drops_generation_request(caplog):
    # Dropped (committed) and logged with the event, so it can be replayed
    # once the certificate is renewed.
    storage = create_new_mock_storage()
    event = get_generation_metadata(MODEL_UUID, MODEL_VERSION)
    consumer = FakeConsumer([event])

    with (
        patch(
            "app.services.signing.get_certificate",
            return_value=expired_example_certificate(),
        ),
        caplog.at_level(logging.ERROR),
    ):
        await run_generation(consumer, AIMBOMGenerator(storage))

    assert consumer.commit_calls == 1
    assert "Signing material error" in caplog.text
    assert "request dropped" in caplog.text
    assert "Signing certificate expired" in caplog.text
    assert storage.uploads == []
