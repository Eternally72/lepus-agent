"""Exercise the release candidate without a registry or publisher credentials."""

import io
import os
import subprocess
import tarfile
import unittest
from email.parser import BytesHeaderParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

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

    def test_both_packages_include_the_project_mit_license(self):
        expected = (smoke_install.ROOT / "LICENSE").read_bytes()
        self.assertTrue(expected.startswith(b"MIT License"))
        with ZipFile(next(self.dist.glob("*.whl"))) as wheel:
            metadata = next(
                n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")
            )
            headers = BytesHeaderParser().parsebytes(wheel.read(metadata))
            self.assertEqual(headers["License-Expression"], "MIT")
            self.assertEqual(headers.get_all("License-File"), ["LICENSE"])
            info = metadata.removesuffix("/METADATA")
            self.assertEqual(wheel.read(f"{info}/licenses/LICENSE"), expected)
        with tarfile.open(next(self.dist.glob("*.tar.gz"))) as source:
            license_path = next(n for n in source.getnames() if n.endswith("/LICENSE"))
            self.assertEqual(source.extractfile(license_path).read(), expected)

    def test_wheel_rejects_substituted_license_or_license_expression(self):
        wheel = next(self.dist.glob("*.whl"))
        original = wheel.read_bytes()
        for suffix in ("/licenses/LICENSE", "/METADATA"):
            with self.subTest(suffix=suffix):
                with (
                    ZipFile(io.BytesIO(original)) as before,
                    ZipFile(wheel, "w") as after,
                ):
                    for item in before.infolist():
                        data = before.read(item)
                        if item.filename.endswith(suffix):
                            data = data.replace(b"MIT", b"BSD-3-Clause")
                        after.writestr(item, data)
                with self.assertRaisesRegex(SystemExit, "许可"):
                    smoke_install.check_wheel(wheel)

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
