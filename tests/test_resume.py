"""Resume must preserve source-first deduplication and the full checkpoint."""
import csv
import pathlib
import sqlite3
import subprocess
import sys

import pytest

from extract_outlook import load_processed_uuids, run
from tests.test_dedup import make_mime
from writer import CSV_FIELDS, EmlWriter


@pytest.fixture
def profile(tmp_path):
    profile = tmp_path / "profile"
    data = profile / "Data"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "Outlook.sqlite") as conn:
        conn.executescript("""
            CREATE TABLE Mail (
                Record_RecordID INTEGER, PathToDataFile TEXT,
                Message_SenderList TEXT, Message_SenderAddressList TEXT,
                Message_DisplayTo TEXT, Message_ToRecipientAddressList TEXT,
                Message_CCRecipientAddressList TEXT, Message_NormalizedSubject TEXT,
                Message_TimeReceived REAL, Message_TimeSent REAL,
                Message_MessageID TEXT, Threads_ThreadID INTEGER
            );
            CREATE TABLE Blocks (BlockID INTEGER, PathToDataFile TEXT, BlockTag INTEGER);
            CREATE TABLE Mail_OwnedBlocks (Record_RecordID INTEGER, BlockID INTEGER);
        """)
    return profile


def add_source(profile, uuid, mime):
    directory = profile / "Data" / "Message Sources" / "0"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{uuid}.olk15MsgSource").write_bytes(mime)


def export(profile, output, *flags):
    command = [
        sys.executable, str(pathlib.Path(__file__).resolve().parents[1] / "extract_outlook.py"),
        "--profile", str(profile), "--output", str(output), *flags,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (output / "extract.log").read_text() == ""


def mail_files(output):
    return {path.name: path.read_bytes() for path in (output / "Maildir" / "cur").iterdir()}


def read_summary(output):
    with (output / "summary.csv").open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.parametrize("flags", [(), ("--eml-extension",)])
def test_cli_resume_preserves_source_priority(profile, tmp_path, flags):
    original = make_mime("<shared@example.com>", "Original source")
    add_source(profile, "source-uuid", original)
    directory = profile / "Data" / "Messages" / "0"
    directory.mkdir(parents=True)
    (directory / "message-uuid.olk15Message").write_bytes(b"<html><body>Cached body</body></html>")
    with sqlite3.connect(profile / "Data" / "Outlook.sqlite") as conn:
        conn.execute("""
            INSERT INTO Mail (Record_RecordID, PathToDataFile, Message_MessageID,
                              Message_TimeReceived, Message_TimeSent)
            VALUES (1, 'Messages/0/message-uuid.olk15Message', 'shared@example.com', 0, 0)
        """)

    uninterrupted = tmp_path / "uninterrupted"
    export(profile, uninterrupted, *flags)
    assert len(read_summary(uninterrupted)) == 1
    expected = list(mail_files(uninterrupted).values())
    assert expected == [original.replace(b"\r\n", b"\n")]

    resumed = tmp_path / "resumed"
    export(profile, resumed, *flags, "--max-messages", "1")
    before = mail_files(resumed)
    export(profile, resumed, *flags)
    export(profile, resumed, *flags)
    assert mail_files(resumed) == before
    assert list(before.values()) == expected
    assert read_summary(resumed) == read_summary(uninterrupted)
    suffix = ".eml" if flags else ":2,"
    assert all(name.endswith(suffix) for name in before)


@pytest.mark.parametrize("flags", [(), ("--eml-extension",)])
def test_cli_resume_accepts_long_folded_subject(profile, tmp_path, flags):
    # Each physical header line stays below RFC 5322's line-length limit.
    subject = "\r\n ".join(["x" * 78] * 1800)
    assert len(subject) > 131072
    for index, value in enumerate(["Short", subject, "After long subject"]):
        add_source(profile, f"uuid{index}", make_mime(f"<{index}@example.com>", value))
    output = tmp_path / "output"
    export(profile, output, *flags)
    before = mail_files(output)
    summary = (output / "summary.csv").read_bytes()
    assert len(before) == 3
    assert load_processed_uuids(output / "summary.csv") == {"uuid0", "uuid1", "uuid2"}
    export(profile, output, *flags)
    assert mail_files(output) == before
    assert (output / "summary.csv").read_bytes() == summary


def test_resume_csv_quotes_newlines_and_append(tmp_path):
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid1", make_mime("<one@example.com>", 'Comma, "quotes"\r\n folded line'), "sources")
    writer.flush()
    before = read_summary(tmp_path)
    assert load_processed_uuids(tmp_path / "summary.csv") == {"uuid1"}
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid2", make_mime("<two@example.com>"), "sources")
    writer.flush()
    after = read_summary(tmp_path)
    assert after[0] == before[0]
    assert [row["uuid"] for row in after] == ["uuid1", "uuid2"]


@pytest.mark.parametrize("message_id", ["shared@example.com", " <shared@example.com> "])
def test_writer_restores_normalized_message_ids(tmp_path, message_id):
    with (tmp_path / "summary.csv").open("w", newline="", encoding="utf-8") as handle:
        summary = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        summary.writeheader()
        summary.writerow({"uuid": "old-uuid", "message_id": message_id})
    writer = EmlWriter(tmp_path)
    assert writer.write_eml("new-uuid", make_mime("<shared@example.com>"), "messages") is False
    writer.flush()
    assert [row["uuid"] for row in read_summary(tmp_path)] == ["old-uuid"]


def test_resume_false_resets_checkpoint_and_dedup(tmp_path):
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid1", make_mime("<shared@example.com>"), "sources")
    writer.flush()
    writer = EmlWriter(tmp_path, resume=False)
    assert writer.write_eml("uuid2", make_mime("<shared@example.com>"), "sources") is True
    writer.flush()
    assert [row["uuid"] for row in read_summary(tmp_path)] == ["uuid2"]


@pytest.mark.parametrize("contents", [None, "", ",".join(CSV_FIELDS) + "\r\n"])
def test_missing_empty_or_header_only_checkpoint(tmp_path, contents):
    if contents is not None:
        (tmp_path / "summary.csv").write_text(contents, encoding="utf-8")
    assert load_processed_uuids(tmp_path / "summary.csv") == set()
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid1", make_mime("<one@example.com>"), "sources")
    writer.flush()
    assert [row["uuid"] for row in read_summary(tmp_path)] == ["uuid1"]


@pytest.mark.parametrize("damage", [
    b'"unterminated', b"incomplete,row\r\n", b"\xff",
    b"uuid2,sources,id,from,to,subject,date,source,extra\r\n",
])
def test_invalid_checkpoint_aborts_before_appending(profile, tmp_path, damage):
    output = tmp_path / "output"
    writer = EmlWriter(output)
    writer.write_eml("uuid1", make_mime("<one@example.com>"), "sources")
    writer.flush()
    checkpoint = output / "summary.csv"
    checkpoint.write_bytes(checkpoint.read_bytes() + damage)
    before = checkpoint.read_bytes()
    files_before = mail_files(output)
    original_limit = csv.field_size_limit()
    with pytest.raises(ValueError, match="Could not load resume checkpoint"):
        load_processed_uuids(checkpoint)
    assert csv.field_size_limit() == original_limit
    with pytest.raises(ValueError, match="Could not load resume checkpoint"):
        EmlWriter(output)
    result = subprocess.run([
        sys.executable, str(pathlib.Path(__file__).resolve().parents[1] / "extract_outlook.py"),
        "--profile", str(profile), "--output", str(output),
    ], capture_output=True, text=True)
    assert result.returncode != 0
    assert checkpoint.read_bytes() == before
    assert mail_files(output) == files_before


def test_invalid_checkpoint_header_is_rejected(tmp_path):
    checkpoint = tmp_path / "summary.csv"
    checkpoint.write_text("uuid,message_id\r\nuuid1,one@example.com\r\n", encoding="utf-8")
    before = checkpoint.read_bytes()
    with pytest.raises(ValueError, match="unexpected summary.csv header"):
        EmlWriter(tmp_path)
    assert checkpoint.read_bytes() == before


def test_missing_message_ids_are_not_deduplicated_across_runs(tmp_path):
    mime = b"Subject: No Message-ID\r\n\r\nBody\r\n"
    for uuid in ["uuid1", "uuid2"]:
        writer = EmlWriter(tmp_path)
        assert writer.write_eml(uuid, mime, "sources") is True
        writer.flush()
    assert len(mail_files(tmp_path)) == 2
    assert [row["uuid"] for row in read_summary(tmp_path)] == ["uuid1", "uuid2"]


def test_checkpoint_reader_restores_csv_field_limit(tmp_path):
    original_limit = csv.field_size_limit()
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid1", make_mime("<one@example.com>", "x" * 140000), "sources")
    writer.flush()
    assert load_processed_uuids(tmp_path / "summary.csv") == {"uuid1"}
    assert csv.field_size_limit() == original_limit


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r", b"\r\n"])
@pytest.mark.parametrize("existing_row", [False, True])
def test_append_preserves_record_boundaries(tmp_path, ending, existing_row):
    writer = EmlWriter(tmp_path)
    if existing_row:
        writer.write_eml("uuid1", make_mime("<one@example.com>"), "sources")
    writer.flush()
    checkpoint = tmp_path / "summary.csv"
    before = checkpoint.read_bytes().rstrip(b"\r\n") + ending
    checkpoint.write_bytes(before)
    writer = EmlWriter(tmp_path)
    writer.write_eml("uuid2", make_mime("<two@example.com>"), "sources")
    writer.flush()
    expected = ["uuid1", "uuid2"] if existing_row else ["uuid2"]
    assert [row["uuid"] for row in read_summary(tmp_path)] == expected
    assert load_processed_uuids(checkpoint) == set(expected)
    # No extra separator is inserted when the existing record already has one.
    separator = b"" if ending else b"\r\n"
    assert checkpoint.read_bytes().startswith(before + separator + b"uuid2,")


@pytest.mark.parametrize("fallback", [False, True])
def test_failed_mail_write_can_retry_in_same_writer(tmp_path, monkeypatch, fallback):
    if fallback:
        def fail_parse(*args, **kwargs):
            raise ValueError("Simulated MIME parser failure")
        monkeypatch.setattr("writer.BytesParser.parsebytes", fail_parse)
    writer = EmlWriter(tmp_path)
    writer.maildir_path.mkdir()
    blocker = writer.maildir_path / "cur"
    blocker.write_bytes(b"Not a directory")
    mime = make_mime("<retry@example.com>")
    with pytest.raises(OSError):
        writer.write_eml("uuid1", mime, "sources")
    blocker.unlink()
    assert writer.write_eml("uuid1", mime, "sources") is True
    writer.flush()
    assert [row["uuid"] for row in read_summary(tmp_path)] == ["uuid1"]
    assert list(mail_files(tmp_path).values()) == [mime]


def test_failed_mail_write_is_not_checkpointed_on_resume(profile, tmp_path):
    original = make_mime("<retry@example.com>")
    add_source(profile, "source-uuid", original)
    output = tmp_path / "output"
    directory = output / "Maildir"
    directory.mkdir(parents=True)
    blocker = directory / "cur"
    blocker.write_bytes(b"Not a directory")
    run(output, False, profile)
    assert read_summary(output) == []
    assert load_processed_uuids(output / "summary.csv") == set()
    assert "ERROR\tsources\t" in (output / "extract.log").read_text()
    blocker.unlink()
    run(output, False, profile)
    assert [row["uuid"] for row in read_summary(output)] == ["source-uuid"]
    assert list(mail_files(output).values()) == [original.replace(b"\r\n", b"\n")]
