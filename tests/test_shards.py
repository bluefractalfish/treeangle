from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from treeangle.shards import ShardWriter


class ShardWrites(unittest.TestCase):
    def test_append_rollback_retry_and_rollover(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / "staging"
            staging.mkdir()
            tile, labels = staging / "tile", staging / "labels"
            tile.write_bytes(b"x" * 6000)
            labels.write_text("{}")
            writer = ShardWriter(root, 20480)

            def write(key):
                return writer.write_family([(key + ".tif", tile), (key + ".json", labels)], staging)

            first = write("a")
            before = first.read_bytes()
            addfile = tarfile.TarFile.addfile

            def fail_on_labels(archive, info, source):
                if info.name == "b.json":
                    raise OSError("SIMULATED SHARD WRITE FAILURE")
                addfile(archive, info, source)

            with patch.object(tarfile.TarFile, "addfile", fail_on_labels):
                with self.assertRaises(OSError):
                    write("b")
            self.assertEqual(first.read_bytes(), before)
            self.assertEqual(write("b"), first)
            second = write("c")
            self.assertEqual((first.name, second.name), ("shard-000000.tar", "shard-000001.tar"))
            with tarfile.open(first) as archive:
                self.assertEqual(archive.getnames(), ["a.tif", "a.json", "b.tif", "b.json"])
            with tarfile.open(second) as archive:
                self.assertEqual(archive.getnames(), ["c.tif", "c.json"])
