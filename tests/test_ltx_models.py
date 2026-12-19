"""Jasna 0.13 LTX model preparation for the Windows runner (no terminal to answer Jasna's download
prompt) and the decensor wrapper's Jasna-version-dependent flags. No network, no real Jasna."""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "winrunner"))

import decensor_cli   # noqa: E402
import ltx_models     # noqa: E402


class Response(io.BytesIO):
    def __init__(self, data, status=200, content_range=""):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Range": content_range}


class Net:
    """Serves FILES from `_open`, remembering every (url, offset) asked for."""

    def __init__(self, files):
        self.files, self.asked = files, []

    def __call__(self, url, offset):
        self.asked.append((url, offset))
        data = self.files[url.rsplit("/", 1)[1]]
        if offset:
            return Response(data[offset:], 206, "bytes %d-%d/%d" % (offset, len(data) - 1, len(data))), offset
        return Response(data), 0


def manifest_of(files):
    return {n: (len(d), hashlib.sha256(d).hexdigest()) for n, d in files.items()}


class NeededNamesTest(unittest.TestCase):
    def test_basic_quality_takes_the_distilled_vae_pair(self):
        self.assertEqual(ltx_models.needed_names("ltx-basic"), [
            "ltx-restore-alpha1-distill1-int8.safetensors.enc", "vae.safetensors.enc",
            "vae-decoder-max.safetensors.enc", "vae-encoder-half.safetensors.enc"])

    def test_the_other_models_take_the_full_vae(self):
        for model, name in (("ltx", "ltx-restore-alpha2-distill2-int8"), ("ltx-4step", "ltx-restore-alpha2-distill4-int8"),
                            ("ltx-8step", "ltx-restore-alpha1-distill8-int8"), ("ltx-undistilled", "ltx-restore-alpha1-int8")):
            self.assertEqual(ltx_models.needed_names(model), [
                name + ".safetensors.enc", "vae.safetensors.enc", "vae-decoder-full.safetensors.enc"])

    def test_an_unknown_model_is_an_error_not_a_silent_default(self):
        with self.assertRaises(ValueError):
            ltx_models.needed_names("ltx-fast")


class EnsureTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="stashify-ltx-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.files = {n: (n.encode() * 50) for n in ltx_models.needed_names("ltx")}
        self.manifest = manifest_of(self.files)
        self.logs = []

    def ensure(self, net, model="ltx"):
        with mock.patch.object(ltx_models, "_open", net):
            return ltx_models.ensure(self.dir, model, "0.13.0", self.logs.append, manifest=self.manifest)

    def test_downloads_what_is_missing_from_the_branch_of_this_jasna_version(self):
        net = Net(self.files)
        self.assertEqual(sorted(self.ensure(net)), sorted(self.files))
        for name, data in self.files.items():
            with open(os.path.join(self.dir, name), "rb") as fh:
                self.assertEqual(fh.read(), data)
            self.assertFalse(os.path.exists(os.path.join(self.dir, name + ".part")))
        self.assertTrue(all(u.startswith("https://huggingface.co/Kruk2/ltx-restore/resolve/0.13.0/")
                            for u, _ in net.asked))

    def test_verified_files_are_not_downloaded_or_hashed_again(self):
        self.ensure(Net(self.files))
        net = Net({})
        with mock.patch.object(ltx_models, "_hash_file", side_effect=AssertionError("hashed again")):
            self.assertEqual(self.ensure(net), [])
        self.assertEqual(net.asked, [])

    def test_a_file_of_the_wrong_size_is_an_older_jasnas_model_and_is_replaced(self):
        old = os.path.join(self.dir, "vae.safetensors.enc")
        with open(old, "wb") as fh:
            fh.write(b"old release")
        self.assertIn("vae.safetensors.enc", self.ensure(Net(self.files)))
        with open(old, "rb") as fh:
            self.assertEqual(fh.read(), self.files["vae.safetensors.enc"])

    def test_a_same_size_file_with_other_content_is_replaced(self):
        name = "vae.safetensors.enc"
        with open(os.path.join(self.dir, name), "wb") as fh:
            fh.write(b"x" * len(self.files[name]))
        self.assertIn(name, self.ensure(Net(self.files)))
        with open(os.path.join(self.dir, name), "rb") as fh:
            self.assertEqual(fh.read(), self.files[name])

    def test_an_interrupted_download_resumes_from_its_part_file(self):
        name = "ltx-restore-alpha2-distill2-int8.safetensors.enc"
        with open(os.path.join(self.dir, name + ".part"), "wb") as fh:
            fh.write(self.files[name][:100])
        net = Net(self.files)
        self.ensure(net)
        self.assertIn((ltx_models.SOURCES[0].format(branch="0.13.0") + "/" + name, 100), net.asked)
        with open(os.path.join(self.dir, name), "rb") as fh:
            self.assertEqual(fh.read(), self.files[name])

    def test_a_corrupt_download_never_becomes_the_model_file(self):
        name = "vae.safetensors.enc"
        bad = dict(self.files, **{name: b"?" * len(self.files[name])})
        with self.assertRaises(RuntimeError) as cm:
            self.ensure(Net(bad))
        self.assertIn("checksum", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.dir, name)))
        self.assertFalse(os.path.exists(os.path.join(self.dir, name + ".part")))

    def test_falls_back_to_the_mirror_when_huggingface_is_unreachable(self):
        net = Net(self.files)

        def flaky(url, offset):
            if "huggingface.co" in url:
                raise urllib.error.URLError("unreachable")
            return net(url, offset)

        self.ensure(flaky)
        self.assertTrue(net.asked and all("hf-mirror.com" in u for u, _ in net.asked))

    def test_a_branch_without_the_file_is_reported_before_downloading(self):
        del self.manifest["vae.safetensors.enc"]
        net = Net(self.files)
        with self.assertRaises(RuntimeError) as cm:
            self.ensure(net)
        self.assertIn("vae.safetensors.enc", str(cm.exception))
        self.assertEqual(net.asked, [])

    def test_too_little_disk_space_is_reported_before_downloading(self):
        net = Net(self.files)
        with mock.patch.object(ltx_models.shutil, "disk_usage", return_value=mock.Mock(free=10)):
            with self.assertRaises(RuntimeError) as cm:
                self.ensure(net)
        self.assertIn("disk space", str(cm.exception))
        self.assertEqual(net.asked, [])


class ModelBranchTest(unittest.TestCase):
    """The models of a Jasna release live on the newest branch not newer than it, not one per release."""
    PUBLISHED = ["0.12.1", "0.13.0", "main"]           # Hugging Face refs as of Jasna 0.13.2

    def test_a_release_without_new_models_uses_the_last_model_branch(self):
        self.assertEqual(ltx_models.model_branch((0, 13, 2), self.PUBLISHED), "0.13.0")
        self.assertEqual(ltx_models.model_branch((0, 13, 0), self.PUBLISHED), "0.13.0")
        self.assertEqual(ltx_models.model_branch((0, 12, 4), self.PUBLISHED), "0.12.1")

    def test_a_jasna_older_than_every_model_branch_is_an_error(self):
        with self.assertRaises(RuntimeError):
            ltx_models.model_branch((0, 12, 0), self.PUBLISHED)

    def test_the_mirror_answers_when_hugging_face_does_not(self):
        body = io.BytesIO(json.dumps({"branches": [{"name": n} for n in self.PUBLISHED]}).encode())
        response = mock.MagicMock()
        response.__enter__.return_value = body
        with mock.patch.object(ltx_models.urllib.request, "urlopen",
                               side_effect=[urllib.error.URLError("down"), response]) as urlopen:
            self.assertEqual(ltx_models.model_branch((0, 13, 2)), "0.13.0")
        self.assertIn("hf-mirror.com", urlopen.call_args[0][0].full_url)


class WrapperTest(unittest.TestCase):
    """decensor_cli.main: what it prepares and passes depends on the Jasna version."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="stashify-decensor-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.exe = os.path.join(self.dir, "jasna.exe")
        self.src = os.path.join(self.dir, "in.mp4")
        for path in (self.exe, self.src):
            open(path, "wb").close()

    def run_main(self, version, *extra):
        argv = ["decensor_cli.py", "--input", self.src, "--output-dir", os.path.join(self.dir, "out"),
                "--jasna", self.exe, "--in-place", *extra]
        proc = mock.Mock()
        proc.stdout.read1.return_value = b""
        proc.wait.return_value = 1
        proc.poll.return_value = 1
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(decensor_cli, "jasna_version", return_value=version), \
                mock.patch.object(decensor_cli.ltx_models, "model_branch", side_effect=self.branch), \
                mock.patch.object(decensor_cli.ltx_models, "ensure") as ensure, \
                mock.patch.object(decensor_cli.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(decensor_cli, "log"):
            rc = decensor_cli.main()
        return rc, ensure, (popen.call_args[0][0] if popen.called else None)

    @staticmethod
    def branch(version, resolve=ltx_models.model_branch):   # the real one: the test patches the module's
        return resolve(version, ModelBranchTest.PUBLISHED)

    def test_jasna_0_13_gets_its_ltx_models_prepared_and_keeps_every_frame(self):
        rc, ensure, argv = self.run_main((0, 13, 2), "--restoration-model", "ltx-8step", "--keep-frame-rate")
        directory, model, branch = ensure.call_args[0][:3]
        self.assertEqual((directory, model, branch),
                         (os.path.join(self.dir, "model_weights", "ltx-restore"), "ltx-8step", "0.13.0"))
        self.assertEqual(argv[argv.index("--retarget-high-fps") + 1], "off")
        self.assertEqual(argv[argv.index("--restoration-model-name") + 1], "ltx-8step")

    def test_high_quality_keeps_ltx_on_every_mosaic_and_balanced_keeps_its_split(self):
        # jasna >= 0.13.1 would send mosaics under 9% of the height to BasicVSR++ if the flag were left out
        rc, ensure, high = self.run_main((0, 13, 2), "--restoration-model", "ltx")
        self.assertEqual(high[high.index("--ltx-auto-split") + 1], "0")
        rc, ensure, balanced = self.run_main((0, 13, 2), "--restoration-model", "ltx", "--ltx-auto-split", "12")
        self.assertEqual(balanced[balanced.index("--ltx-auto-split") + 1], "12")
        rc, ensure, basic = self.run_main((0, 13, 2), "--restoration-model", "basicvsrpp")
        self.assertNotIn("--ltx-auto-split", basic)       # jasna rejects it without an LTX model

    def test_a_failed_model_download_stops_before_jasna_starts(self):
        proc = mock.Mock()
        argv = ["decensor_cli.py", "--input", self.src, "--output-dir", self.dir, "--jasna", self.exe,
                "--in-place", "--restoration-model", "ltx"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(decensor_cli, "jasna_version", return_value=(0, 13, 0)), \
                mock.patch.object(decensor_cli.ltx_models, "model_branch", return_value="0.13.0"), \
                mock.patch.object(decensor_cli.ltx_models, "ensure", side_effect=RuntimeError("no space")), \
                mock.patch.object(decensor_cli.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(decensor_cli, "log") as log:
            self.assertEqual(decensor_cli.main(), 1)
        popen.assert_not_called()
        self.assertIn("no space", log.call_args[0][0])

    def test_older_jasna_is_left_alone(self):
        # 0.12 has its own (valid) models and --retarget-high-fps is a bare flag there
        rc, ensure, argv = self.run_main((0, 12, 4), "--restoration-model", "ltx", "--keep-frame-rate")
        ensure.assert_not_called()
        self.assertNotIn("--retarget-high-fps", argv)

    def test_basicvsrpp_needs_neither(self):
        rc, ensure, argv = self.run_main((0, 13, 0))
        ensure.assert_not_called()
        self.assertNotIn("--retarget-high-fps", argv)

    def test_the_version_comes_from_jasna_dash_dash_version(self):
        out = mock.Mock(returncode=0, stdout="0.13.0\n")
        with mock.patch.object(decensor_cli.subprocess, "run", return_value=out) as run:
            self.assertEqual(decensor_cli.jasna_version("jasna.exe"), (0, 13, 0))
        self.assertEqual(run.call_args[0][0], ["jasna.exe", "--version"])
        with mock.patch.object(decensor_cli.subprocess, "run", side_effect=OSError):
            self.assertIsNone(decensor_cli.jasna_version("jasna.exe"))


if __name__ == "__main__":
    unittest.main()
