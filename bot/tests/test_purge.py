from datetime import datetime, timedelta, timezone

from bin import purge
from lib.util import iso_utc


def test_purge_marks_old_rows_and_keeps_them(conn, add_source, add_article):
    source = add_source()
    now = datetime.now(timezone.utc)
    old = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    recent = add_article(
        source, "recent", first_seen_at=iso_utc(now - timedelta(days=2))
    )

    rows = purge.purge(conn, now=now)

    assert [row["id"] for row in rows] == [old]
    old_row = conn.execute("SELECT * FROM articles WHERE id = ?", (old,)).fetchone()
    assert old_row["has_full"] == 0
    assert old_row["purged_at"] is not None
    assert conn.execute(
        "SELECT COUNT(*) FROM articles WHERE id = ?", (old,)
    ).fetchone()[0] == 1

    recent_row = conn.execute(
        "SELECT * FROM articles WHERE id = ?", (recent,)
    ).fetchone()
    assert recent_row["has_full"] == 1
    assert recent_row["purged_at"] is None


def test_purge_dry_run_does_not_modify(conn, add_source, add_article):
    source = add_source()
    now = datetime.now(timezone.utc)
    old = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )

    rows = purge.purge(conn, dry_run=True, now=now)

    assert [row["id"] for row in rows] == [old]
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (old,)).fetchone()
    assert row["has_full"] == 1
    assert row["purged_at"] is None


def test_purge_is_idempotent(conn, add_source, add_article):
    source = add_source()
    now = datetime.now(timezone.utc)
    add_article(source, "old", first_seen_at=iso_utc(now - timedelta(days=40)))

    assert len(purge.purge(conn, now=now)) == 1
    assert purge.purge(conn, now=now) == []


import os
import pathlib


def _purge_dirs(tmp_path):
    dirs = {name: tmp_path / name for name in ("audio", "raw", "text")}
    for directory in dirs.values():
        directory.mkdir()
    return dirs


def _write(path, *, age_days, now):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    stamp = (now.timestamp() - age_days * 86400)
    os.utime(path, (stamp, stamp))
    return path


def test_purge_deletes_old_files_and_clears_payload_columns(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    audio_full = _write(tmp_path / "audio" / f"{article_id}_full.ogg", age_days=40, now=now)
    audio_summary = _write(
        tmp_path / "audio" / f"{article_id}_summary.ogg", age_days=40, now=now
    )
    conn.execute(
        """
        UPDATE articles SET body='corpo', body_pt='corpo pt',
               audio_full=?, audio_summary=?, image_captions='["cap"]'
        WHERE id = ?
        """,
        (str(audio_full), str(audio_summary), article_id),
    )
    conn.commit()

    result = purge.run_purge(
        conn, now=now, dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"}
    )

    assert not audio_full.exists()
    assert not audio_summary.exists()
    assert result["by_dir"]["audio"] == 2
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row is not None  # metadata row is never deleted
    assert row["has_full"] == 0
    assert row["purged_at"] is not None
    assert row["body"] is None
    assert row["body_pt"] is None
    assert row["audio_full"] is None
    assert row["audio_summary"] is None
    assert row["image_captions"] is None


def test_purge_never_deletes_files_younger_than_30_days(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    young = _write(tmp_path / "audio" / f"{article_id}_full.ogg", age_days=1, now=now)

    result = purge.run_purge(
        conn, now=now, dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"}
    )

    assert young.exists()
    assert result["files"] == []


def test_purge_dry_run_reports_files_but_keeps_them(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    old = _write(tmp_path / "audio" / f"{article_id}_full.ogg", age_days=40, now=now)

    result = purge.run_purge(
        conn,
        dry_run=True,
        now=now,
        dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"},
    )

    assert old.exists()
    assert [item["path"] for item in result["files"]] == [old]
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row["has_full"] == 1
    assert row["purged_at"] is None


def test_purge_ignores_files_that_do_not_match_an_article(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    add_article(source, "old", first_seen_at=iso_utc(now - timedelta(days=40)))
    stray = _write(tmp_path / "audio" / "unrelated.ogg", age_days=40, now=now)

    result = purge.run_purge(
        conn, now=now, dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"}
    )

    assert stray.exists()
    assert result["files"] == []


def test_purge_matches_raw_file_by_url_hash(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    url_hash = conn.execute(
        "SELECT url_hash FROM articles WHERE id = ?", (article_id,)
    ).fetchone()[0]
    raw = _write(tmp_path / "raw" / url_hash, age_days=40, now=now)
    text = _write(tmp_path / "text" / f"{url_hash}.txt", age_days=40, now=now)

    result = purge.run_purge(
        conn, now=now, dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"}
    )

    assert not raw.exists()
    assert not text.exists()
    assert result["by_dir"] == {"audio": 0, "raw": 1, "text": 1}


def test_purge_keeps_row_when_a_matched_file_is_too_young(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    young = _write(tmp_path / "audio" / f"{article_id}_summary.ogg", age_days=1, now=now)

    result = purge.run_purge(
        conn, now=now,
        dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"},
    )

    assert young.exists()
    assert result["files"] == []
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row["purged_at"] is None
    assert row["has_full"] == 1


def test_purge_keeps_row_when_one_matched_file_survives(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    old = _write(tmp_path / "audio" / f"{article_id}_full.ogg", age_days=40, now=now)
    young = _write(tmp_path / "audio" / f"{article_id}_summary.ogg", age_days=1, now=now)

    result = purge.run_purge(
        conn, now=now,
        dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"},
    )

    assert not old.exists()
    assert young.exists()
    assert result["rows"] == []
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row["purged_at"] is None
    assert row["has_full"] == 1


def test_purge_keeps_row_when_deletion_fails(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    doomed = _write(tmp_path / "audio" / f"{article_id}_full.ogg", age_days=40, now=now)

    def refuse(self, *args, **kwargs):
        if self == doomed:
            raise OSError("busy")
        return original_unlink(self, *args, **kwargs)

    original_unlink = pathlib.Path.unlink
    monkeypatch.setattr(pathlib.Path, "unlink", refuse)

    result = purge.run_purge(
        conn, now=now,
        dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"},
    )

    assert doomed.exists()
    assert result["rows"] == []
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert row["purged_at"] is None
    assert row["has_full"] == 1


def test_purge_id_pattern_does_not_match_inside_a_hash(
    conn, add_source, add_article, tmp_path
):
    source = add_source()
    now = datetime.now(timezone.utc)
    article_id = add_article(
        source, "old", first_seen_at=iso_utc(now - timedelta(days=40))
    )
    lookalike = _write(
        tmp_path / "audio" / f"a{article_id}b_unrelated.ogg", age_days=40, now=now
    )

    result = purge.run_purge(
        conn, now=now,
        dirs={"audio": tmp_path / "audio", "raw": tmp_path / "raw", "text": tmp_path / "text"},
    )

    assert lookalike.exists()
    assert result["files"] == []
