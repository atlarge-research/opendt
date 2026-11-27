"""The export writes what is on a topic when it starts, a line per message."""

import json
from types import SimpleNamespace

from dc_vitro.export import export
from kafka import TopicPartition

PARTITION = TopicPartition("dc.status", 0)


class Kafka:
    """A consumer of one partition that hands out `messages` two at a time."""

    def __init__(self, messages):
        self.messages, self.at = messages, None

    def partitions_for_topic(self, topic):
        return {0}

    def assign(self, partitions):
        assert partitions == [PARTITION]

    def seek_to_beginning(self, *partitions):
        self.at = 0

    def end_offsets(self, partitions):
        return {PARTITION: 3}  # a fourth message arrives during the export

    def position(self, partition):
        return self.at

    def poll(self, timeout_ms):
        batch = range(self.at, min(self.at + 2, len(self.messages)))
        self.at = batch.stop
        return {PARTITION: [SimpleNamespace(offset=i, value=self.messages[i]) for i in batch]}


def test_the_export_writes_the_messages_on_the_topic_when_it_starts(tmp_path):
    messages = [{"n": 1}, {"n": 2}, {"n": 3}, {"n": 4}]
    path = tmp_path / "dc.status.jsonl"

    assert export(Kafka(messages), "dc.status", path) == 3
    assert [json.loads(line) for line in path.read_text().splitlines()] == messages[:3]


def test_a_topic_without_messages_gives_an_empty_file(tmp_path):
    kafka = Kafka([])
    kafka.end_offsets = lambda partitions: {PARTITION: 0}

    assert export(kafka, "dc.status", tmp_path / "empty.jsonl") == 0
    assert (tmp_path / "empty.jsonl").read_text() == ""
