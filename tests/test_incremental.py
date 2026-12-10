import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import create_engine, select

from exforparser import incremental
from exforparser.sql.models_core import exfor_bib, exfor_indexes
from exforparser.sql.stored_insert import insert_bib, insert_reaction_index
from exforparser.sql.stored_query import get_all_current_shas, list_of_reactions_and_entries


@pytest.mark.parametrize("header", [
    "#   Date created: ",
    " #   Date Created          : ",
    "#   date created: ",
])
def test_table_date_updates_only_when_content_changes(tmp_path, header):
    source = tmp_path / "generated.txt"
    destination = tmp_path / "published.txt"
    original = f"{header}2026-12-09\n1.0 2.0\n"
    destination.write_text(original)
    source.write_text(f"{header}2026-12-10\n1.0 2.0\n")
    timestamp = destination.stat().st_mtime_ns

    incremental._copy_updated_table(source, destination)
    assert destination.read_text() == original
    assert destination.stat().st_mtime_ns == timestamp

    source.write_text(f"{header}2026-12-10\n1.0 3.0\n")
    incremental._copy_updated_table(source, destination)
    assert destination.read_bytes() == source.read_bytes()


def test_refresh_preserves_unchanged_files_and_rows_in_shared_tables(monkeypatch, tmp_path, caplog):
    database = tmp_path / "exfortables.sqlite"
    json_output = tmp_path / "exfor_json"
    tables_output = tmp_path / "exfortables_py"
    engine = create_engine(f"sqlite:///{database}")
    monkeypatch.setitem(incremental.engines, "exfor", engine)
    monkeypatch.setattr(incremental, "EXFOR_DB", database)
    monkeypatch.setattr(incremental, "EXFOR_JSON_GIT_REPO_PATH", json_output)
    monkeypatch.setattr(incremental, "EXFORTABLES_PY_GIT_REPO_PATH", tables_output)
    current = {"10001": "a", "10002": "b", "10003": "c", "10004": "d"}
    monkeypatch.setattr(incremental, "entry_blobs", lambda: current)
    monkeypatch.setattr(
        incremental, "entry_index_rows",
        lambda entries: pd.DataFrame(
            [(entry, sha, "") for entry, sha in entries.items()],
            columns=["entry", "sha1", "latest_trans"],
        ),
    )
    targets = {"10003": "2-HE-4", "10004": "3-LI-7"}
    processed = []

    def tabulate(entry, *, write_files):
        assert not write_files
        processed.append(entry)
        insert_bib({"entry": entry, "title": current[entry]})
        insert_reaction_index({
            "entry": entry, "entry_id": f"{entry}-002-0",
            "target": targets.get(entry, "1-H-1"), "process": "N,G", "sf6": "LDP",
        })
        incremental.json_converter.write_dict_to_json(entry, {"sha": current[entry]})

    def export():
        root = Path(incremental.data_dir_files.OUT_PATH) / "exfortables_py" / "n"
        with engine.connect() as conn:
            titles = dict(conn.execute(select(exfor_bib.c.entry, exfor_bib.c.title)).all())
        for shared in (False, True):
            groups = list_of_reactions_and_entries("level_density", shared=shared)
            for target, reactions in groups.items():
                directory = root / target
                directory.mkdir(parents=True, exist_ok=True)
                entries = reactions["N,G"]
                if shared:
                    (directory / "shared.txt").write_text("\n".join(sorted(entries)))
                else:
                    for entry_id in entries:
                        (directory / f"{entry_id}.txt").write_text(titles[entry_id[:5]])

    monkeypatch.setattr(incremental, "process", tabulate)
    monkeypatch.setattr(incremental, "export_all", export)
    incremental.refresh(bootstrap=True)
    processed.clear()
    untouched = tables_output / "n/3-LI-7/shared.txt"
    timestamp = untouched.stat().st_mtime_ns
    untouched_json = json_output / "json/100/10004.json"
    json_timestamp = untouched_json.stat().st_mtime_ns

    current = {"10001": "new", "10002": "b", "10004": "d", "10005": "e"}
    incremental.refresh()

    assert processed == ["10001", "10005"]
    assert get_all_current_shas() == current
    with engine.connect() as conn:
        assert dict(conn.execute(select(exfor_bib.c.entry, exfor_bib.c.title)).all()) == current
    assert json.loads((json_output / "json/100/10001.json").read_text()) == {"sha": "new"}
    assert not (json_output / "json/100/10003.json").exists()
    assert not (tables_output / "n/2-HE-4/10003-002-0.txt").exists()
    assert not (tables_output / "n/2-HE-4/shared.txt").exists()
    assert (tables_output / "n/1-H-1/shared.txt").read_text().splitlines() == [
        "10001-002-0", "10002-002-0", "10005-002-0",
    ]
    assert (tables_output / "n/1-H-1/10001-002-0.txt").read_text() == "new"
    assert untouched.stat().st_mtime_ns == timestamp
    assert untouched_json.stat().st_mtime_ns == json_timestamp
    processed.clear()
    incremental.refresh()
    assert not processed

    monkeypatch.setattr(
        incremental, "repo",
        SimpleNamespace(git=SimpleNamespace(show=lambda _: "10002 2026-01-01 1")),
    )
    monkeypatch.setattr(
        incremental.json_converter, "update_date",
        {"10002": {"last_update": "2026-01-02", "revisions": "2"}},
    )
    incremental.refresh(baseline="previous")
    assert processed == ["10002"]

    def tabulate_with_error(entry, *, write_files):
        tabulate(entry, write_files=write_files)
        if entry == "10001":
            raise ValueError("invalid test entry")

    monkeypatch.setattr(incremental, "process", tabulate_with_error)
    current = {**current, "10001": "failed", "10006": "f"}
    incremental.refresh()

    assert "Skipping EXFOR entry 10001" in caplog.text
    with engine.connect() as conn:
        assert conn.scalar(select(exfor_bib.c.title).where(exfor_bib.c.entry == "10001")) == "new"
    assert get_all_current_shas() == {**current, "10001": "new"}
    assert json.loads((json_output / "json/100/10001.json").read_text()) == {"sha": "new"}
    assert json.loads((json_output / "json/100/10006.json").read_text()) == {"sha": "f"}
    assert (tables_output / "n/1-H-1/10001-002-0.txt").read_text() == "new"
