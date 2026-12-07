"""Unit tests for scripts/upload_curseforge.py: no network, gh and curl are stubbed."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("up", Path(__file__).resolve().parents[1] / "scripts" / "upload_curseforge.py")
up = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(up)

VERSION = "0.1.1"
TOC = "## Interface: 16001\n## Version: 0.1.1\n## Title: NAG Consumables\n"


def make_release(directory, toc=TOC, extra=None, version=VERSION, interface=16001):
    """The three release assets in `directory`, consistent with each other (callers then break one)."""
    zpath = directory / f"NAG_Consumables-{version}.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("NAG_Consumables/NAG_Consumables_camelot.toc", toc)
        z.writestr("NAG_Consumables/Core.lua", "local a=1")
        for name in extra or []:
            z.writestr(name, "x")
        count = len(z.namelist())
    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
    (directory / "SHA256SUMS").write_text(f"{digest}  {zpath.name}\n", encoding="ascii")
    (directory / f"NAG_Consumables-{version}-manifest.json").write_text(json.dumps({
        "product": "NAG_Consumables", "version": version,
        "package": {"filename": zpath.name, "sha256": digest, "size": zpath.stat().st_size, "fileCount": count},
        "supportedClient": {"folder": "_forever_", "interface": interface}}), encoding="utf-8")
    return zpath


class VerifyPackage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_consistent_release_passes_with_its_game_version(self):
        make_release(self.dir)
        package, game_version = up.verify_package(self.dir, VERSION)
        self.assertEqual((package.name, game_version), ("NAG_Consumables-0.1.1.zip", "1.60.1"))

    def test_a_changed_zip_fails_the_checksum(self):
        zpath = make_release(self.dir)
        zpath.write_bytes(zpath.read_bytes() + b"\0")
        with self.assertRaisesRegex(ValueError, "SHA256SUMS"):
            up.verify_package(self.dir, VERSION)

    def test_a_second_top_folder_fails(self):
        make_release(self.dir, extra=["Other/x.lua"])
        with self.assertRaisesRegex(ValueError, "invalid contents"):
            up.verify_package(self.dir, VERSION)

    def test_a_toc_version_other_than_the_tag_fails(self):
        make_release(self.dir, toc=TOC.replace("0.1.1", "0.1.0"))
        with self.assertRaisesRegex(ValueError, "Version"):
            up.verify_package(self.dir, VERSION)

    def test_a_non_forever_interface_fails(self):
        make_release(self.dir, toc=TOC.replace("16001", "11507"), interface=11507)
        with self.assertRaisesRegex(ValueError, "Forever"):
            up.verify_package(self.dir, VERSION)


class Versions(unittest.TestCase):
    def test_the_one_named_version_is_picked(self):
        listed = [{"id": 9, "name": "1.15.7"}, {"id": 13441, "name": "1.60.1"}, {"id": 12, "name": "11.0.2"}]
        self.assertEqual(up.resolve_version(listed, "1.60.1"), 13441)

    def test_none_or_two_with_the_name_fail(self):
        with self.assertRaisesRegex(ValueError, "found 0"):
            up.resolve_version([{"id": 9, "name": "1.15.7"}], "1.60.1")
        with self.assertRaisesRegex(ValueError, "found 2"):
            up.resolve_version([{"id": 1, "name": "1.60.1"}, {"id": 2, "name": "1.60.1"}], "1.60.1")

    def test_the_payload_fields(self):
        meta = up.metadata({"body": "- fixes"}, VERSION, False, 13441)
        self.assertEqual(meta, {"changelog": "- fixes", "changelogType": "markdown",
                                "displayName": "NAG Consumables 0.1.1", "gameVersions": [13441],
                                "releaseType": "release"})
        self.assertEqual(up.metadata({"body": ""}, "0.2.0-beta1", True, 1)["releaseType"], "beta")


class Main(unittest.TestCase):
    """main() with gh stubbed: the release JSON, the download into the asked folder, the refs POST."""
    ENV = {"RELEASE_TAG": "v0.1.1", "GITHUB_REPOSITORY": "EbonHold-Labs/NAG-Consumables-pub",
           "GITHUB_SHA": "a" * 40, "CURSEFORGE_PROJECT_ID": "1859591"}

    def run_main(self, env, curl_answers=None, ref_exists=False):
        calls = []
        release = {"tag_name": "v0.1.1", "draft": False, "published_at": "2026-12-07T20:26:00Z",
                   "prerelease": False, "body": "## 0.1.1\n- fixes"}

        def check_output(args, **_):
            calls.append(args)
            return json.dumps(release)

        def run(args, **kw):
            calls.append(args)
            if args[:3] == ["gh", "release", "download"]:
                make_release(Path(args[args.index("--dir") + 1]))
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:2] == ["gh", "api"] and "/git/ref/tags/" in args[2]:  # the reservation lookup
                return subprocess.CompletedProcess(args, 0 if ref_exists else 1, "", "")
            if args[0] == "curl":
                answer = (curl_answers or {})[args[-1].rsplit("/api", 1)[1]]
                body, code, curl_exit = answer if len(answer) == 3 else (*answer, 0)
                if body is not None:
                    Path(args[args.index("--output") + 1]).write_text(json.dumps(body), encoding="utf-8")
                self.assertNotIn("secret-token", " ".join(args))  # the token never on the command line
                self.assertEqual(kw.get("input"), "X-Api-Token: secret-token\n")
                return subprocess.CompletedProcess(args, curl_exit, code, "")
            return subprocess.CompletedProcess(args, 0, "", "")

        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(up.subprocess, "check_output", check_output), \
                mock.patch.object(up.subprocess, "run", run), contextlib.redirect_stdout(out):
            try:
                up.main()
            except ValueError as error:
                self.calls = calls
                raise error
        return calls, out.getvalue()

    def test_no_secret_on_a_real_run_fails_naming_it_before_any_call(self):
        with self.assertRaisesRegex(ValueError, "CF_API_TOKEN"):
            self.run_main(dict(self.ENV, DRY_RUN="false"))

    def test_dry_run_without_the_secret_prints_the_payload_and_calls_no_curseforge(self):
        calls, out = self.run_main(dict(self.ENV, DRY_RUN="true"))
        self.assertIn("DRY RUN, nothing uploaded", out)
        self.assertIn('"displayName": "NAG Consumables 0.1.1"', out)
        self.assertFalse([c for c in calls if c[0] == "curl"])
        self.assertFalse([c for c in calls if "git/refs" in " ".join(c)])

    def test_dry_run_with_the_secret_resolves_the_version_and_uploads_nothing(self):
        calls, out = self.run_main(dict(self.ENV, DRY_RUN="true", CF_API_TOKEN="secret-token"),
                                   {"/game/versions": ([{"id": 13441, "name": "1.60.1"}], "200")})
        self.assertIn('"gameVersions": [\n    13441\n  ]', out)
        self.assertEqual([c[-1] for c in calls if c[0] == "curl"], ["https://wow.curseforge.com/api/game/versions"])
        self.assertNotIn("secret-token", out)

    def test_a_real_run_reserves_the_tag_then_uploads_the_release_zip(self):
        calls, out = self.run_main(dict(self.ENV, DRY_RUN="false", CF_API_TOKEN="secret-token"),
                                   {"/game/versions": ([{"id": 13441, "name": "1.60.1"}], "200"),
                                    "/projects/1859591/upload-file": ({"id": 777}, "200")})
        order = [" ".join(c) for c in calls if c[0] == "curl" or "git/refs" in " ".join(c)]
        self.assertIn("refs/tags/curseforge-upload/v0.1.1", order[1])
        self.assertTrue(order[2].endswith("/projects/1859591/upload-file") and "NAG_Consumables-0.1.1.zip" in order[2])
        self.assertIn("file 777", out)



class Failures(Main):
    REAL = dict(Main.ENV, DRY_RUN="false", CF_API_TOKEN="secret-token")
    VERSIONS = {"/game/versions": ([{"id": 13441, "name": "1.60.1"}], "200")}

    def deletes(self):
        return [c for c in self.calls if "DELETE" in c]

    def test_a_refused_upload_says_why_and_releases_the_reservation(self):
        answers = dict(self.VERSIONS, **{"/projects/1859591/upload-file": ({"errorMessage": "Invalid game version"}, "400")})
        with self.assertRaisesRegex(ValueError, "HTTP 400.*Invalid game version.*reservation is released"):
            self.run_main(self.REAL, answers)
        self.assertEqual(len(self.deletes()), 1)
        self.assertIn("git/refs/tags/curseforge-upload/v0.1.1", self.deletes()[0][-1])

    def test_no_connection_releases_the_reservation(self):
        answers = dict(self.VERSIONS, **{"/projects/1859591/upload-file": (None, "000", 7)})
        with self.assertRaisesRegex(ValueError, "curl exit 7.*reservation is released") as caught:
            self.run_main(self.REAL, answers)
        self.assertEqual(len(self.deletes()), 1)
        self.assertNotIn("13441", str(caught.exception))  # the version list's answer is not shown as the reason

    def test_an_upload_answer_that_is_not_an_object_fails_cleanly(self):
        answers = dict(self.VERSIONS, **{"/projects/1859591/upload-file": ([], "200")})
        with self.assertRaisesRegex(ValueError, "no file id"):
            self.run_main(self.REAL, answers)
        self.assertEqual(self.deletes(), [])

    def test_a_timeout_or_a_5xx_keeps_the_reservation(self):
        for answer in ((None, "000", 28), ({"error": "busy"}, "503")):
            answers = dict(self.VERSIONS, **{"/projects/1859591/upload-file": answer})
            with self.assertRaisesRegex(ValueError, "outcome is unknown"):
                self.run_main(self.REAL, answers)
            self.assertEqual(self.deletes(), [])

    def test_a_version_list_that_is_not_a_list_fails_cleanly(self):
        with self.assertRaisesRegex(ValueError, "not a list of versions"):
            self.run_main(self.REAL, {"/game/versions": ({"errorMessage": "maintenance"}, "200")})

    def test_a_dry_run_warns_when_the_tag_is_already_reserved(self):
        _, out = self.run_main(dict(Main.ENV, DRY_RUN="true"), ref_exists=True)
        self.assertIn("already reserved", out)
        _, out = self.run_main(dict(Main.ENV, DRY_RUN="true"), ref_exists=False)
        self.assertNotIn("already reserved", out)


if __name__ == "__main__":
    unittest.main()
