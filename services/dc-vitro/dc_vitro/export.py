"""Exports what dc-vitro collected on Kafka, at the end of a run: one JSONL file per topic, in the run's
folder (data/<run id>/vitro/)."""

import json
import logging
import os
import sys
from pathlib import Path

from kafka import TopicPartition
from odt_common import load_config_from_env
from odt_common.utils import get_kafka_consumer

from dc_vitro.main import FILES

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def export(consumer, topic: str, path: Path) -> int:
    """Write the messages that are on `topic` now to `path`, a line each; returns how many."""
    partitions = [TopicPartition(topic, p) for p in consumer.partitions_for_topic(topic) or []]
    consumer.assign(partitions)
    consumer.seek_to_beginning(*partitions)
    ends = consumer.end_offsets(partitions)  # what arrives during the export is of the next one
    count = 0
    with path.open("w") as file:
        while any(consumer.position(partition) < ends[partition] for partition in partitions):
            for partition, records in consumer.poll(timeout_ms=1000).items():
                for record in records:
                    if record.offset < ends[partition]:
                        file.write(json.dumps(record.value) + "\n")
                        count += 1
    return count


def main() -> int:
    config = load_config_from_env()
    folder = Path(os.getenv("DATA_DIR", "/app/data")) / os.environ["RUN_ID"] / "vitro"
    folder.mkdir(parents=True, exist_ok=True)
    consumer = get_kafka_consumer([], group_id=None, enable_auto_commit=False)
    for key in FILES.values():
        topic = config.kafka.topics[key].name
        path = folder / f"{topic}.jsonl"
        logger.info(f"{topic}: {export(consumer, topic, path)} records in {path}")
    consumer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
