"""Refresh generated repositories from a disposable SQLite snapshot."""

import argparse
import logging
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import OperationalError

from exforparser import json_converter
from exforparser.config import EXFOR_DB, EXFOR_JSON_GIT_REPO_PATH, EXFORTABLES_PY_GIT_REPO_PATH, engines
from exforparser.parser.exfor_entry import get_entry_update_date
from exforparser.parser.list_x4files import entry_blobs, entry_index_rows, repo
from exforparser.sql.indexes import create_db_indexes
from exforparser.sql.initialize import initialize_db
from exforparser.sql.stored_insert import entry_transaction, insert_history_bulk, remove_entry_data
from exforparser.sql.stored_query import get_all_current_shas, observable_export_scope, observable_groups
from exforparser.tabulate import process
from exforparser.tabulator import data_dir_files
from exforparser.tabulator.data_observables import export_all


_TABLE_DATE_HEADER = re.compile(
    rb"^([ \t]*#[ \t]+date created[ \t]*:[ \t]*)\d{4}-\d{2}-\d{2}([ \t]*\r?)$",
    re.IGNORECASE | re.MULTILINE,
)


def _copy_updated_table(source, destination):
    """Keep the original file if the export only changed its date header."""
    if destination.is_file():
        old = destination.read_bytes()
        new = source.read_bytes()
        without_date = rb"\1\2"
        if _TABLE_DATE_HEADER.sub(without_date, old, count=1) == _TABLE_DATE_HEADER.sub(
            without_date, new, count=1
        ):
            return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def _render(root):
    old_root = data_dir_files.OUT_PATH
    data_dir_files.OUT_PATH = str(root)
    try:
        export_all()
    finally:
        data_dir_files.OUT_PATH = old_root
    tables = root / "exfortables_py"
    return {path.relative_to(tables) for path in tables.rglob("*.txt")}


def refresh(*, bootstrap=False, baseline=None):
    """Apply the current master revision in an isolated workflow checkout."""
    database = Path(EXFOR_DB)
    if bootstrap == database.exists():
        raise ValueError(
            "Bootstrap needs a fresh SQLite path." if bootstrap
            else "Incremental export needs a saved SQLite snapshot."
        )
    current = entry_blobs()
    if not current:
        raise ValueError("No EXFOR entries found in the checked-out master revision.")
    if bootstrap:
        initialize_db()
    previous = get_all_current_shas()
    if not bootstrap and not previous:
        raise ValueError("The saved SQLite snapshot has no current entries.")

    old_dates = (
        get_entry_update_date(repo.git.show(f"{baseline}:entry_updatedate.dat").splitlines())
        if baseline else json_converter.update_date
    )
    changed = {
        entry: sha for entry, sha in current.items()
        if previous.get(entry) != sha
        or old_dates.get(entry) != json_converter.update_date.get(entry)
    }
    deleted = previous.keys() - current.keys()
    affected = set(changed) | deleted
    print(f"{len(changed)} added or changed entries, {len(deleted)} deleted entries")
    if not affected:
        return

    json_output = Path(EXFOR_JSON_GIT_REPO_PATH) / "json"
    tables_output = Path(EXFORTABLES_PY_GIT_REPO_PATH)

    with TemporaryDirectory() as work:
        stage = Path(work)
        before = set()
        groups = set()
        if not bootstrap:
            groups = observable_groups(affected)
            with observable_export_scope(affected, groups):
                before = _render(stage / "before")
            remove_entry_data(deleted, deleted)

        json_stage = stage / "exfor_json" / "json"
        json_stage.mkdir(parents=True)
        old_root = json_converter.OUT_PATH
        json_converter.OUT_PATH = str(stage)
        successful = {}
        try:
            for entry, sha in changed.items():
                try:
                    with entry_transaction():
                        if entry in previous:
                            remove_entry_data((entry,), ())
                        process(entry, write_files=False)
                except OperationalError:
                    raise
                except Exception:
                    logging.exception("Skipping EXFOR entry %s after tabulation failed", entry)
                else:
                    successful[entry] = sha
        finally:
            json_converter.OUT_PATH = old_root

        if bootstrap and not successful:
            raise RuntimeError("No EXFOR entry could be tabulated for the initial build")
        failed = changed.keys() - successful.keys()
        logging.info("Tabulated %d entries, skipped %d", len(successful), len(failed))

        if bootstrap:
            create_db_indexes(engines["exfor"])
            after = _render(stage)
            for path in tables_output.glob("*/*/**/*.txt"):
                relative = path.relative_to(tables_output)
                if not any(part.startswith(".") for part in relative.parts):
                    before.add(relative)
        else:
            with observable_export_scope(set(changed), groups | observable_groups(successful)):
                after = _render(stage)

        for path in before - after:
            (tables_output / path).unlink(missing_ok=True)
        for path in after:
            _copy_updated_table(stage / "exfortables_py" / path, tables_output / path)

        for entry in deleted:
            (json_output / entry[:3] / f"{entry}.json").unlink(missing_ok=True)
        for entry in successful:
            path = Path(entry[:3]) / f"{entry}.json"
            destination = json_output / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(json_stage / path, destination)
        if bootstrap:
            for path in json_output.glob("*/*.json"):
                if path.stem not in successful:
                    path.unlink()

        insert_history_bulk(entry_index_rows(successful))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bootstrap", action="store_true")
    mode.add_argument("--baseline", help="Previously published exfor_master revision")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    refresh(bootstrap=args.bootstrap, baseline=args.baseline)


if __name__ == "__main__":
    main()
