import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcauto import backup, installer, loaders, modrinth, mrpack
from mcauto.config import Settings
from mcauto.manager import Instance, InstanceMeta


def _entry(name, data):
    return {"path": name, "hashes": {"sha1": hashlib.sha1(data).hexdigest()}, "fileSize": len(data)}


def _write_pack(path, *, entries=(), overrides=None, loader="0.16.0"):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(mrpack.INDEX_NAME, json.dumps({
            "files": list(entries), "dependencies": {"minecraft": "1.21.1", "fabric-loader": loader},
        }))
        for name, data in (overrides or {}).items():
            zf.writestr(name, data)


def _version(id_, path):
    data = path.read_bytes()
    return modrinth.Version(id_, id_, id_, "release", "", files=[modrinth.PackFile(
        f"https://example.invalid/{id_}/{path.name}", path.name, len(data), True,
        sha512=hashlib.sha512(data).hexdigest(),
    )])


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.settings = Settings(data_dir=folder / "data")
        self.settings.ensure()
        self.root = self.settings.servers_dir / "test"
        self.inst = Instance.create(self.root, InstanceMeta(
            name="test", pack_slug="test", pack_version_id="old", pack_version_number="old",
            minecraft="1.21.1", loader="fabric", loader_version="0.16.0",
        ), self.settings)
        self.old_pack = self.settings.cache_dir / "pack.mrpack"
        self.new_pack = folder / "new.mrpack"

    def put(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def update(self, *, clean_removed=True):
        versions = [_version("old", self.old_pack), _version("new", self.new_pack)]
        with patch.object(modrinth, "versions", return_value=versions), patch.object(
            mrpack, "download_mrpack", return_value=self.new_pack,
        ):
            return installer.update_instance(
                self.settings, self.inst, version="new", clean_removed=clean_removed, log=lambda _: None,
            )

    def test_cleanup_removes_only_unmodified_retired_pack_mods(self):
        _write_pack(self.old_pack, entries=[
            _entry("mods/retired.jar", b"old"), _entry("mods/modified.jar", b"stock"),
            _entry("mods/kept.jar", b"new"),
        ], overrides={"overrides/mods/retired-override.jar": b"old override"})
        _write_pack(self.new_pack, overrides={
            "server-overrides/mods/kept.jar": b"new", "overrides/mods/kept.jar": b"default",
        })
        retired = self.put("mods/retired.jar", b"old")
        retired_override = self.put("mods/retired-override.jar", b"old override")
        modified = self.put("mods/modified.jar", b"customized")
        manual = self.put("mods/manual.jar", b"manual")

        diff = self.update()

        self.assertCountEqual(diff.removed, ["mods/retired.jar", "mods/retired-override.jar"])
        self.assertFalse(retired.exists())
        self.assertFalse(retired_override.exists())
        self.assertEqual(modified.read_bytes(), b"customized")
        self.assertEqual(manual.read_bytes(), b"manual")
        self.assertEqual((self.root / "mods/kept.jar").read_bytes(), b"new")

    def test_cleanup_respects_flag_and_requires_verifiable_old_cache(self):
        _write_pack(self.old_pack, entries=[_entry("mods/old.jar", b"old")])
        _write_pack(self.new_pack)
        old = self.put("mods/old.jar", b"old")
        with self.subTest("disabled"):
            self.update(clean_removed=False)
            self.assertEqual(old.read_bytes(), b"old")
        with self.subTest("unverifiable"):
            self.inst = Instance.load(self.root, self.settings)
            self.inst.meta.pack_version_id = "old"
            old_version = _version("old", self.old_pack)
            self.old_pack.unlink()
            with patch.object(modrinth, "versions", return_value=[old_version, _version("new", self.new_pack)]), patch.object(
                mrpack, "download_mrpack", return_value=self.new_pack,
            ):
                installer.update_instance(self.settings, self.inst, version="new", log=lambda _: None)
            self.assertEqual(old.read_bytes(), b"old")

    def test_download_failure_keeps_old_version_mod_and_config(self):
        _write_pack(self.old_pack, entries=[_entry("mods/old.jar", b"old")])
        _write_pack(self.new_pack, entries=[_entry("mods/missing.jar", b"missing")], overrides={
            "overrides/config/test.txt": b"new config",
        })
        old_mod = self.put("mods/old.jar", b"old")
        config = self.put("config/test.txt", b"old config")

        with self.assertRaisesRegex(RuntimeError, "未更新版本记录"):
            self.update()

        self.assertEqual(old_mod.read_bytes(), b"old")
        self.assertEqual(config.read_bytes(), b"old config")
        self.assertEqual(Instance.load(self.root, self.settings).meta.pack_version_id, "old")

    def test_override_only_update_applies_config_without_reinstalling_loader(self):
        _write_pack(self.old_pack)
        _write_pack(self.new_pack, overrides={"overrides/config/test.txt": b"new config"})
        config = self.put("config/test.txt", b"old config")

        with patch.object(loaders, "fabric_installer_version", side_effect=AssertionError("unexpected network")):
            self.update()

        self.assertEqual(config.read_bytes(), b"new config")
        self.assertEqual(Instance.load(self.root, self.settings).meta.pack_version_id, "new")

    def test_loader_only_update_replaces_existing_fabric_jar(self):
        _write_pack(self.old_pack)
        _write_pack(self.new_pack, loader="0.16.1")
        jar = self.put("fabric-server-launch.jar", b"old launcher")

        def download(url, dest, **kwargs):
            if not dest.exists() and "/0.16.1/" in url:
                dest.write_bytes(b"new launcher")
            return dest

        with patch.object(installer.java_mod, "require_java", return_value=(Path("java"), "21")), patch.object(
            loaders, "fabric_installer_version", return_value="1.0.0",
        ), patch.object(loaders, "mojang_version_json", return_value={}), patch.object(
            loaders.http, "download", side_effect=download,
        ):
            self.update()

        self.assertEqual(jar.read_bytes(), b"new launcher")
        meta = Instance.load(self.root, self.settings).meta
        self.assertEqual((meta.pack_version_id, meta.loader_version), ("new", "0.16.1"))

    def test_same_name_pack_download_keeps_old_cache_usable(self):
        _write_pack(self.old_pack, entries=[_entry("mods/old.jar", b"old")])
        release_dir = self.new_pack.parent / "release"
        release_dir.mkdir()
        new = release_dir / self.old_pack.name
        _write_pack(new, loader="0.16.1")
        old_file = _version("old", self.old_pack).mrpack_file
        new_file = _version("new", new).mrpack_file

        def download(url, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(new.read_bytes())
            return dest

        with patch.object(mrpack.http, "download", side_effect=download):
            downloaded = mrpack.download_mrpack(new_file, self.settings.cache_dir, log=lambda _: None)

        self.assertEqual(mrpack.read_index(downloaded).loader_version, "0.16.1")
        self.assertIn(Path("mods/old.jar"), mrpack.cached_mods(old_file, self.settings.cache_dir))

    def test_forge_and_neoforge_use_requested_version_even_with_newer_args_present(self):
        suffix = "win_args.txt" if os.name == "nt" else "unix_args.txt"
        for install, artifact_root, wanted, newer in (
            (loaders.install_forge, "net/minecraftforge/forge", "1.21.1-52.0.1", "1.21.1-52.9.0"),
            (loaders.install_neoforge, "net/neoforged/neoforge", "21.1.1", "21.1.9"),
        ):
            with self.subTest(loader=install.__name__):
                args = f"libraries/{artifact_root}/{wanted}/{suffix}"
                self.put(args, b"requested")
                self.put(f"libraries/{artifact_root}/{newer}/{suffix}", b"newer")
                with patch.object(loaders, "_maven_download", return_value=Path("installer.jar")), patch.object(
                    loaders, "_run_installer",
                ):
                    result = install(self.root, "1.21.1", wanted, java=Path("java"), log=lambda _: None)
                self.assertEqual(result.args[0], f"@{args}")


class RestoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.inst = SimpleNamespace(path=self.root, running=False)
        self.archive = backup.backup_dir(self.root) / "incoming.zip"
        self.archive.parent.mkdir()
        self.current = self.root / "world" / "level.dat"
        self.current.parent.mkdir()
        self.current.write_bytes(b"current world")

    def archive_entries(self, entries):
        with zipfile.ZipFile(self.archive, "w") as zf:
            for name, data in entries:
                zf.writestr(name, data)

    def restore(self):
        return backup.restore(self.inst, self.archive.name, log=lambda _: None)

    def test_corrupt_later_member_leaves_live_files_untouched(self):
        self.archive_entries([
            ("world/level.dat", b"older world"), ("world/region/new.mca", b"crc payload"),
        ])
        self.archive.write_bytes(self.archive.read_bytes().replace(b"crc payload", b"bad payload"))

        with self.assertRaises(ValueError):
            self.restore()

        self.assertEqual(self.current.read_bytes(), b"current world")
        self.assertFalse((self.root / "world/region").exists())

    def test_failed_safety_snapshot_cancels_restore(self):
        self.archive_entries([("world/level.dat", b"older world")])
        with patch.object(zipfile.ZipFile, "write", side_effect=PermissionError("cannot back up")):
            with self.assertRaisesRegex(RuntimeError, "快照失败"):
                self.restore()
        self.assertEqual(self.current.read_bytes(), b"current world")
        self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])

    def test_replace_failure_rolls_back_existing_and_new_paths(self):
        self.archive_entries([
            ("extra/new.txt", b"new"), ("world/level.dat", b"older world"), ("world/z.dat", b"older data"),
        ])
        later = self.current.with_name("z.dat")
        later.write_bytes(b"current data")
        replace = os.replace

        def fail_late(src, dst):
            if Path(dst) == later and "staged" in Path(src).parts:
                raise PermissionError("replace denied")
            return replace(src, dst)

        with patch.object(backup.os, "replace", side_effect=fail_late):
            with self.assertRaisesRegex(RuntimeError, "replace denied"):
                self.restore()

        self.assertEqual(self.current.read_bytes(), b"current world")
        self.assertEqual(later.read_bytes(), b"current data")
        self.assertFalse((self.root / "extra").exists())
        self.assertFalse(list(self.root.glob(".mcauto-restore-*")))

    def test_failed_rollback_retains_original_for_recovery(self):
        self.archive_entries([("world/level.dat", b"older world")])
        replace = os.replace

        def deny_replace(src, dst):
            if Path(dst) == self.current:
                raise PermissionError("replace denied")
            return replace(src, dst)

        with patch.object(backup.os, "replace", side_effect=deny_replace):
            with self.assertRaisesRegex(RuntimeError, "未完全回滚"):
                self.restore()

        (work,) = self.root.glob(".mcauto-restore-*")
        self.assertEqual((work / "originals/world/level.dat").read_bytes(), b"current world")

    def test_success_keeps_pre_restore_snapshot(self):
        self.archive_entries([("world/level.dat", b"older world"), ("world/region/", b"")])
        unlisted = self.current.with_name("unlisted.dat")
        unlisted.write_bytes(b"keep me")

        self.restore()

        self.assertEqual(self.current.read_bytes(), b"older world")
        self.assertTrue((self.root / "world/region").is_dir())
        self.assertEqual(unlisted.read_bytes(), b"keep me")
        snapshots = set(self.archive.parent.glob("*.zip")) - {self.archive}
        self.assertEqual(len(snapshots), 1)
        with zipfile.ZipFile(snapshots.pop()) as snapshot:
            self.assertEqual(snapshot.read("world/level.dat"), b"current world")
