"""Exercise the release candidate without a registry or publisher credentials."""

import io
import os
import subprocess
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import smoke_install


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.dist = Path(self.enterContext(TemporaryDirectory()))
        subprocess.run(
            [
                os.environ.get("UV", "uv"),
                "build",
                "--offline",
                "--no-cache",
                "-o",
                str(self.dist),
            ],
            cwd=smoke_install.ROOT,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def test_only_the_checked_pair_may_be_published(self):
        wheel = next(self.dist.glob("*.whl"))
        self.assertEqual(smoke_install.check_dist(self.dist), wheel)
        (self.dist / "stale.whl").touch()
        with self.assertRaisesRegex(SystemExit, "清单"):
            smoke_install.check_dist(self.dist)

    def test_sdist_rejects_private_files_even_if_the_wheel_is_clean(self):
        source = next(self.dist.glob("*.tar.gz"))
        with (
            tarfile.open(fileobj=io.BytesIO(source.read_bytes())) as original,
            tarfile.open(source, "w:gz") as archive,
        ):
            for member in original:
                archive.addfile(
                    member,
                    original.extractfile(member) if member.isfile() else None,
                )
            archive.addfile(
                tarfile.TarInfo(f"{source.name.removesuffix('.tar.gz')}/.env")
            )
        with self.assertRaisesRegex(SystemExit, "源码包"):
            smoke_install.check_dist(self.dist)

    def test_metadata_must_not_include_a_model_credential(self):
        # The project URL is present in METADATA. Use it as a fake leaked key.
        key = "https://github.com/Eternally72/lepus-agent"
        with (
            patch.dict(os.environ, LEPUS_API_KEY=key),
            self.assertRaisesRegex(SystemExit, "密钥") as caught,
        ):
            smoke_install.check_dist(self.dist)
        self.assertNotIn(key, str(caught.exception))
