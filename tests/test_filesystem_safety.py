import hashlib
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import inventory
import search_index
from api.core import config
from api.core.filesystem_safety import (
    UnsafeWriteDestinationError,
    validate_write_destination,
)
from api.services import intelligence as intelligence_service


class FilesystemWriteSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.base = Path(self.temporary_directory.name)
        self.account = self.base / "account"
        self.bp = self.account / "BP"
        self.bp.mkdir(parents=True)
        self.source = self.bp / "PROGRAM.BP"
        self.source.write_text(
            "SUBROUTINE PROGRAM(RESPONSE)\nRETURN\n",
            encoding="utf-8",
        )
        self.state = self.base / "agent-state"
        self.environment = patch.dict(
            os.environ,
            {
                "U2_ACCOUNT_ROOT": str(self.base),
                "UNIVERSE_ACCOUNT": "account",
                "U2_SOURCE_ROOTS": "",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    @staticmethod
    def _snapshot(root: Path):
        snapshot = []
        for path in sorted(root.rglob("*"), key=lambda item: str(item.relative_to(root))):
            relative = path.relative_to(root).as_posix()
            if path.is_dir():
                snapshot.append((relative, "directory"))
            else:
                snapshot.append((
                    relative,
                    "file",
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    path.stat().st_size,
                ))
        return snapshot

    def test_universe_account_path_resolves_existing_account_directory(self):
        account_path = self.base / "configured-account"
        account_path.mkdir()
        with patch.dict(
            os.environ,
            {
                "UNIVERSE_ACCOUNT_PATH": str(account_path),
                "UNIVERSE_ACCOUNT": "configured-account",
                "U2_ACCOUNT_ROOT": "",
            },
        ):
            resolved = config.configured_account_root()
            roots = config.source_roots()
        self.assertEqual(resolved, account_path)
        self.assertIn(account_path, roots)

    def test_rejects_sqlite_inventory_and_state_destinations_inside_account(self):
        destinations = (
            self.bp / "catalog.sqlite3",
            self.bp / "catalog.sqlite3-wal",
            self.bp / "catalog.sqlite3-shm",
            self.bp / "inventory.json",
            self.bp / ".inventory.json.tmp",
            self.account / "agent-state" / "catalog.sqlite3",
        )
        for destination in destinations:
            with self.subTest(destination=destination):
                with self.assertRaises(UnsafeWriteDestinationError):
                    validate_write_destination(destination)

        with self.assertRaises(UnsafeWriteDestinationError):
            search_index._connect(self.bp / "catalog.sqlite3")
        with self.assertRaises(UnsafeWriteDestinationError):
            inventory.write_inventory({"schema_version": 1}, self.bp / "inventory.json")

        self.assertFalse((self.bp / "catalog.sqlite3").exists())
        self.assertFalse((self.bp / "catalog.sqlite3-wal").exists())
        self.assertFalse((self.bp / "catalog.sqlite3-shm").exists())
        self.assertFalse((self.bp / "inventory.json").exists())

    def test_rejects_sqlite_sidecar_physical_aliases_before_database_open(self):
        catalog = self.state / "catalog.sqlite3"
        self.state.mkdir()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(catalog) + suffix)
            try:
                os.link(self.source, sidecar)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Hardlinks are unavailable: {exc}")
            try:
                with self.assertRaises(UnsafeWriteDestinationError):
                    search_index._connect(catalog)
                self.assertFalse(catalog.exists())
            finally:
                sidecar.unlink()

    def test_rejects_destination_that_is_an_ancestor_of_protected_root(self):
        with self.assertRaises(UnsafeWriteDestinationError):
            validate_write_destination(self.base)

    def test_rejects_symlink_to_protected_source_file(self):
        alias = self.state / "inventory.json"
        self.state.mkdir()
        try:
            os.symlink(self.source, alias)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"File symlinks are unavailable: {exc}")

        before = self._snapshot(self.account)
        with self.assertRaises(UnsafeWriteDestinationError):
            inventory.write_inventory({"schema_version": 1}, alias)
        self.assertEqual(self._snapshot(self.account), before)

    def test_rejects_directory_reparse_point_to_protected_source(self):
        alias = self.state / "linked-bp"
        self.state.mkdir()
        try:
            os.symlink(self.bp, alias, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Directory symlinks are unavailable: {exc}")

        with self.assertRaises(UnsafeWriteDestinationError):
            search_index._connect(alias / "catalog.sqlite3")
        with self.assertRaises(UnsafeWriteDestinationError):
            inventory.write_inventory(
                {"schema_version": 1},
                alias / "inventory.json",
            )
        self.assertFalse((self.bp / "catalog.sqlite3").exists())

    @unittest.skipUnless(os.name == "nt", "Windows junctions are platform-specific")
    def test_rejects_windows_junction_when_supported(self):
        junction = self.state / "bp-junction"
        self.state.mkdir()
        command = os.environ.get("COMSPEC", "cmd.exe")
        result = subprocess.run(
            [command, "/c", "mklink", "/J", str(junction), str(self.bp)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest("Unable to create a temporary Windows junction.")
        try:
            with self.assertRaises(UnsafeWriteDestinationError):
                validate_write_destination(junction / "catalog.sqlite3")
            self.assertFalse((self.bp / "catalog.sqlite3").exists())
        finally:
            junction.rmdir()

    def test_rejects_hardlink_alias_to_protected_source(self):
        alias = self.state / "catalog.sqlite3"
        self.state.mkdir()
        try:
            os.link(self.source, alias)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Hardlinks are unavailable: {exc}")

        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with self.assertRaises(UnsafeWriteDestinationError):
            search_index._connect(alias)
        with self.assertRaises(UnsafeWriteDestinationError):
            inventory.write_inventory({"schema_version": 1}, alias)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)

    def test_rechecks_roots_after_configuration_changes(self):
        external_root = self.base / "additional-source"
        external_bp = external_root / ".BP"
        external_bp.mkdir(parents=True)
        self.assertEqual(
            validate_write_destination(self.state / "catalog.sqlite3"),
            (self.state / "catalog.sqlite3").resolve(),
        )

        with patch.dict(os.environ, {"U2_SOURCE_ROOTS": str(external_root)}):
            with self.assertRaises(UnsafeWriteDestinationError):
                validate_write_destination(external_bp / "catalog.sqlite3")

        with patch.dict(os.environ, {"U2_SOURCE_ROOTS": ""}):
            self.assertEqual(
                validate_write_destination(external_bp / "catalog.sqlite3"),
                (external_bp / "catalog.sqlite3").resolve(),
            )

        changed_account = self.base / "changed-account-base" / "CURRENT"
        changed_bp = changed_account / "BP"
        changed_bp.mkdir(parents=True)
        with patch.dict(
            os.environ,
            {
                "U2_ACCOUNT_ROOT": str(changed_account.parent),
                "UNIVERSE_ACCOUNT": changed_account.name,
                "U2_SOURCE_ROOTS": "",
            },
        ):
            with self.assertRaises(UnsafeWriteDestinationError):
                validate_write_destination(changed_bp / "catalog.sqlite3")

    def test_full_phase1_lifecycle_preserves_source_files_and_directory_listing(self):
        source_text = self.source.read_text(encoding="utf-8")
        (self.bp / "COMMON.INC").write_text("* shared include\n", encoding="utf-8")
        catalog = self.state / "catalog.sqlite3"
        inventory_path = self.state / "inventory.json"
        baseline = self._snapshot(self.account)

        with (
            patch.object(intelligence_service, "ACCOUNT_ROOT", self.account),
            patch.object(intelligence_service, "CATALOG_PATH", catalog),
            patch.object(intelligence_service, "INVENTORY_PATH", inventory_path),
            patch.object(intelligence_service, "source_roots", lambda: [self.account]),
            patch.object(intelligence_service, "_enrich_inventory_dictionaries", lambda _inventory: []),
        ):
            initial = intelligence_service.ingest_code_inventory(
                incremental=False,
                batch_size=1,
            )
            self.assertEqual(initial["status"], "ingested")
            self.assertEqual(self._snapshot(self.account), baseline)

            self.source.write_text(source_text + "* changed for incremental scan\n", encoding="utf-8")
            changed_snapshot = self._snapshot(self.account)
            incremental = intelligence_service.ingest_code_inventory(
                incremental=True,
                batch_size=1,
            )
            self.assertGreaterEqual(incremental["changed_files"], 1)
            self.assertEqual(self._snapshot(self.account), changed_snapshot)

            full_rebuild = intelligence_service.ingest_code_inventory(
                incremental=False,
                batch_size=1,
            )
            self.assertEqual(self._snapshot(self.account), changed_snapshot)

            run_id = full_rebuild["sqlite_catalog"]["run_id"]
            with closing(sqlite3.connect(catalog)) as connection:
                connection.execute(
                    "UPDATE index_runs SET status='interrupted' WHERE run_id=?",
                    (run_id,),
                )
                connection.commit()
            resumed = intelligence_service.resume_inventory_index_run(run_id, batch_size=1)
            self.assertEqual(resumed["sqlite_catalog"]["run_id"], run_id)
            self.assertEqual(self._snapshot(self.account), changed_snapshot)

            search_index._test_cancel_hook = lambda active_run_id: search_index._cancel_requested.add(active_run_id)
            try:
                cancelled = intelligence_service.ingest_code_inventory(
                    incremental=True,
                    batch_size=1,
                )
            finally:
                search_index._test_cancel_hook = None
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(self._snapshot(self.account), changed_snapshot)

        self.assertTrue(catalog.is_file())
        self.assertTrue(inventory_path.is_file())
        self.assertFalse(catalog.resolve().is_relative_to(self.account.resolve()))
        self.assertFalse(inventory_path.resolve().is_relative_to(self.account.resolve()))


if __name__ == "__main__":
    unittest.main()
