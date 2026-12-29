"""Tests for scripts/build-index.py with a fake GHCR."""

import base64
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build_index", ROOT / "scripts" / "build-index.py")
build_index = importlib.util.module_from_spec(spec)
with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    spec.loader.exec_module(build_index)
    from eol_rebases import EOL_REBASE
# BuildIndexTest patches fetch_live; the transport tests call the real one.
REAL_FETCH_LIVE = build_index.fetch_live

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def flatpak_labels(app_id, arch="x86_64"):
    return {"org.flatpak.ref": f"app/{app_id}/{arch}/master", "org.flatpak.metadata": "[Application]\n"}


def gvariant_v_string(value):
    """What flatpak build-bundle --oci writes for a string in the commit metadata."""
    return base64.b64encode(value.encode() + b"\0\0s").decode()


def eol_labels(old_id, new_id, arch="x86_64"):
    """The labels of an image that marks old_id end-of-life in favour of new_id."""
    return {**flatpak_labels(old_id, arch),
            EOL_REBASE: gvariant_v_string(f"app/{new_id}/{arch}/master")}


WORKFLOW = ".github/workflows/flatpak.yml"
APP = {"repository": "frostyard/igloo", "workflow": WORKFLOW}


def body(obj):
    return json.dumps(obj, sort_keys=True).encode()


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRegistry:
    """Serves tokens, manifests and config blobs; every body has a matching digest."""

    def __init__(self):
        self.manifests = {}  # (repository, reference) -> (media type, body, header digest or None)
        self.blobs = {}  # (repository, digest) -> body
        self.refused = set()  # repositories whose tokens are refused

    def add_manifest(self, repository, media_type, obj, tags=()):
        data = body(obj)
        digest = digest_of(data)
        for reference in (digest, *tags):
            self.manifests[(repository, reference)] = (media_type, data, digest)
        return digest

    def add_image(self, repository, tag, labels, arch="amd64", annotations=None):
        """Add an image; return its manifest digest."""
        config = {"os": "linux", "architecture": arch}
        if labels is not None:
            config["config"] = {"Labels": labels}
        config_body = body(config)
        config_digest = digest_of(config_body)
        self.blobs[(repository, config_digest)] = config_body
        manifest = {"mediaType": OCI_MANIFEST, "config": {"digest": config_digest}}
        if annotations:
            manifest["annotations"] = annotations
        return self.add_manifest(repository, OCI_MANIFEST, manifest, [tag] if tag else [])

    def add_index(self, repository, tag, children):
        return self.add_manifest(repository, OCI_INDEX, {
            "mediaType": OCI_INDEX, "manifests": [{"digest": d} for d in children]}, [tag])

    def fetch(self, url, token=None, accept=None):
        path = url.removeprefix(build_index.REGISTRY)
        if path.startswith("/token?"):
            repository = path.split("repository%3A", 1)[1].split("%3Apull", 1)[0].replace("%2F", "/")
            if repository in self.refused:
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO())
            return {}, json.dumps({"token": "t"}).encode()
        assert token == "t", "registry requests need the pull token"
        _, rest = path.split("/v2/", 1)
        if "/manifests/" in rest:
            repository, reference = rest.split("/manifests/")
            if (repository, reference) not in self.manifests:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())
            media_type, data, digest = self.manifests[(repository, reference)]
            headers = {"Content-Type": media_type}
            if digest:
                headers["Docker-Content-Digest"] = digest
            return headers, data
        repository, digest = rest.split("/blobs/")
        return {}, self.blobs[(repository, digest)]


class FakeGh:
    """A fake `gh`: attested[(repository, digest)] = (workflow, source ref)."""

    def __init__(self):
        self.attested = {}
        self.calls = []
        self.missing = False

    def attest(self, repository, digest, workflow=WORKFLOW, ref="refs/tags/v1.2.3"):
        self.attested[(repository, digest)] = (workflow, ref)

    def run(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.missing:
            raise FileNotFoundError("gh")
        subject = command[3].removeprefix("oci://ghcr.io/")
        repository, digest = subject.split("@")
        signer = command[command.index("--signer-workflow") + 1]
        attested = self.attested.get((repository, digest))
        if not attested or signer != f"github.com/{repository}/{attested[0]}":
            return subprocess.CompletedProcess(command, 1, "", "line1\nno matching attestations found\n")
        workflow, ref = attested
        certificate = {
            "subjectAlternativeName": f"https://github.com/{repository}/{workflow}@{ref}",
            "buildSignerURI": f"https://github.com/{repository}/{workflow}@{ref}",
            "sourceRepositoryRef": ref,
            "sourceRepositoryURI": f"https://github.com/{repository}",
        }
        out = json.dumps([{"verificationResult": {"signature": {"certificate": certificate}}}])
        return subprocess.CompletedProcess(command, 0, out, "")


class BuildIndexTest(unittest.TestCase):
    def setUp(self):
        self.registry = FakeRegistry()
        self.gh = FakeGh()
        self.live = None  # the live index document, or an Exception to raise; None: HTTP 404
        for patcher in (mock.patch.object(build_index, "fetch", self.registry.fetch),
                        mock.patch.object(build_index, "fetch_live", self.fetch_live),
                        mock.patch.object(build_index.subprocess, "run", self.gh.run)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetch_live(self, url):
        if self.live is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())
        if isinstance(self.live, Exception):
            raise self.live
        if isinstance(self.live, bytes):
            return self.live
        return json.dumps(self.live).encode()

    def set_live(self, *pairs):
        """Serve a live index of (repository, labels) pairs."""
        results = {}
        for repository, labels in pairs:
            results.setdefault(repository, []).append({"Labels": labels})
        self.live = {"Registry": "https://ghcr.io",
                     "Results": [{"Name": r, "Images": i} for r, i in results.items()]}

    def check(self, apps):
        """Build, then run the live check the way main does; return the stderr text."""
        skips = {}
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            index = build_index.build_index({"apps": apps}, skips)
            build_index.check_no_lost_apps({"apps": apps}, index, build_index.live_index(), skips)
        return stderr.getvalue()

    def run_main(self, apps):
        """Run main in a temporary directory; return (exit code or None, site exists, stderr, index text)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "apps.json"
            path.write_text(json.dumps({"apps": apps}))
            (Path(tmp) / "frostyard.flatpakrepo").write_text("[Flatpak Repo]\n")
            site = Path(tmp) / "_site"
            code = None
            with mock.patch("sys.stderr", io.StringIO()) as stderr, mock.patch("sys.stdout", io.StringIO()):
                try:
                    build_index.main(["--apps", str(path), "--site", str(site)])
                except SystemExit as e:
                    code = e.code
            static = site / "index" / "static"
            return code, site.exists(), stderr.getvalue(), static.read_text() if static.exists() else None

    def image(self, repository, tag, labels, attest=True, **kwargs):
        digest = self.registry.add_image(repository, tag, labels, **kwargs)
        if attest:
            self.gh.attest(repository, digest)
        return digest

    def index(self, apps):
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            result = build_index.build_index({"apps": apps})
        return result, stderr.getvalue()

    def test_image(self):
        digest = self.image("frostyard/igloo", "latest", flatpak_labels("io.github.frostyard.Igloo"))
        index, _ = self.index([APP])
        self.assertEqual(index["Registry"], "https://ghcr.io")
        self.assertEqual(index["Results"], [{
            "Name": "frostyard/igloo",
            "Images": [{
                "Digest": digest,
                "MediaType": OCI_MANIFEST,
                "OS": "linux",
                "Architecture": "amd64",
                "Tags": ["latest"],
                "Labels": flatpak_labels("io.github.frostyard.Igloo"),
            }],
        }])

    def test_gh_is_called_with_the_pinned_workflow(self):
        digest = self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.index([APP])
        command, kwargs = self.gh.calls[0]
        self.assertEqual(command, [
            "gh", "attestation", "verify", f"oci://ghcr.io/frostyard/igloo@{digest}",
            "--repo", "frostyard/igloo",
            "--signer-workflow", "github.com/frostyard/igloo/.github/workflows/flatpak.yml",
            "--deny-self-hosted-runners",
            "--format", "json",
        ])
        self.assertEqual(kwargs["timeout"], 120)
        self.assertTrue(kwargs["capture_output"])
        self.assertFalse(kwargs.get("shell"))

    def test_image_index_is_verified_once(self):
        x86 = self.image("frostyard/igloo", None, flatpak_labels("a.B"), attest=False)
        arm = self.image("frostyard/igloo", None, flatpak_labels("a.B", "aarch64"), attest=False, arch="arm64")
        top = self.registry.add_index("frostyard/igloo", "latest", [x86, arm])
        self.gh.attest("frostyard/igloo", top)
        index, _ = self.index([APP])
        images = index["Results"][0]["Images"]
        self.assertEqual([(i["Digest"], i["Architecture"]) for i in images], [(x86, "amd64"), (arm, "arm64")])
        self.assertEqual(len(self.gh.calls), 1)
        self.assertIn(top, self.gh.calls[0][0][3])

    def test_tags_of_one_image_merge(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.registry.manifests[("frostyard/igloo", "stable")] = self.registry.manifests[("frostyard/igloo", "latest")]
        index, _ = self.index([{**APP, "tags": ["latest", "stable"]}])
        self.assertEqual(index["Results"][0]["Images"][0]["Tags"], ["latest", "stable"])

    def test_digest_as_the_tag_lists_that_one_digest(self):
        latest = self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        digest = self.image("frostyard/igloo", "v1.3.0-rc.1", flatpak_labels("a.C"))
        self.assertNotEqual(latest, digest)
        index, _ = self.index([{**APP, "tags": [digest]}])
        images = index["Results"][0]["Images"]
        self.assertEqual([i["Digest"] for i in images], [digest])
        self.assertEqual(images[0]["Tags"], [digest])
        self.assertEqual([call[0][3] for call in self.gh.calls], [f"oci://ghcr.io/frostyard/igloo@{digest}"])

    def test_annotations_are_read_when_the_config_has_no_labels(self):
        self.image("frostyard/igloo", "latest", None, annotations=flatpak_labels("a.B"))
        index, _ = self.index([APP])
        self.assertEqual(index["Results"][0]["Images"][0]["Labels"]["org.flatpak.ref"], "app/a.B/x86_64/master")

    def test_missing_private_and_foreign_images_are_skipped(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        foreign = self.image("frostyard/server", "latest", {"org.opencontainers.image.title": "x"})
        self.registry.refused.add("frostyard/private")
        index, warnings = self.index([
            APP,
            {"repository": "frostyard/server", "workflow": WORKFLOW},
            {"repository": "frostyard/private", "workflow": WORKFLOW},
            {**APP, "tags": ["nope"]},
        ])
        self.assertEqual([r["Name"] for r in index["Results"]], ["frostyard/igloo"])
        self.assertIn(f"frostyard/server:latest ({foreign}) is not a Flatpak image", warnings)
        self.assertIn("no public image for frostyard/private: HTTP 403", warnings)
        self.assertIn("no public image for frostyard/igloo:nope: HTTP 404", warnings)

    def test_foreign_image_without_attestation_fails(self):
        self.image("frostyard/server", "latest", {"org.opencontainers.image.title": "x"}, attest=False)
        with self.assertRaises(build_index.Unverified):
            self.index([{"repository": "frostyard/server", "workflow": WORKFLOW}])

    def test_other_registry_errors_fail(self):
        def broken(url, token=None, accept=None):
            raise urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO())

        with mock.patch.object(build_index, "fetch", broken):
            with self.assertRaises(urllib.error.HTTPError):
                build_index.build_index({"apps": [APP]})

    def test_missing_attestation_fails(self):
        digest = self.image("frostyard/igloo", "latest", flatpak_labels("a.B"), attest=False)
        with self.assertRaises(build_index.Unverified) as caught:
            self.index([APP])
        message = str(caught.exception)
        for part in ("frostyard/igloo", digest, WORKFLOW, "no matching attestations found"):
            self.assertIn(part, message)

    def test_wrong_signer_workflow_fails(self):
        digest = self.registry.add_image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.gh.attest("frostyard/igloo", digest, workflow=".github/workflows/other.yml")
        with self.assertRaises(build_index.Unverified):
            self.index([APP])
        command = self.gh.calls[0][0]
        self.assertEqual(command[command.index("--signer-workflow") + 1],
                         "github.com/frostyard/igloo/.github/workflows/flatpak.yml")

    def test_branch_ref_fails(self):
        digest = self.registry.add_image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.gh.attest("frostyard/igloo", digest, ref="refs/heads/main")
        with self.assertRaises(build_index.Unverified) as caught:
            self.index([APP])
        self.assertIn("v* tag", str(caught.exception))

    def test_tag_ref_must_match_fully(self):
        for ref in ("refs/tags/v1/x", "refs/tags/version", "refs/tags/xv1.0"):
            with self.subTest(ref=ref):
                self.gh = FakeGh()
                digest = self.registry.add_image("frostyard/igloo", "latest", flatpak_labels("a.B"))
                self.gh.attest("frostyard/igloo", digest, ref=ref)
                with mock.patch.object(build_index.subprocess, "run", self.gh.run):
                    with self.assertRaises(build_index.Unverified):
                        self.index([APP])

    def test_release_candidate_tag_verifies(self):
        digest = self.registry.add_image("frostyard/frostmail", "v0.4.0-rc.1", flatpak_labels("org.frostyard.Frostmail"))
        self.gh.attest("frostyard/frostmail", digest, ref="refs/tags/v0.4.0-rc.1")
        index, warnings = self.index(
            [{"repository": "frostyard/frostmail", "workflow": WORKFLOW, "tags": ["v0.4.0-rc.1"]}])
        self.assertEqual(warnings, "")
        self.assertEqual(index["Results"], [{
            "Name": "frostyard/frostmail",
            "Images": [{
                "Digest": digest,
                "MediaType": OCI_MANIFEST,
                "OS": "linux",
                "Architecture": "amd64",
                "Tags": ["v0.4.0-rc.1"],
                "Labels": flatpak_labels("org.frostyard.Frostmail"),
            }],
        }])
        command = self.gh.calls[0][0]
        self.assertIn(digest, command[3])
        self.assertEqual(command[command.index("--signer-workflow") + 1],
                         "github.com/frostyard/frostmail/.github/workflows/flatpak.yml")

    def test_signer_uri_must_match_the_ref(self):
        digest = self.registry.add_image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.gh.attest("frostyard/igloo", digest)
        run = self.gh.run

        def other_tag(command, **kwargs):
            result = run(command, **kwargs)
            items = json.loads(result.stdout)
            items[0]["verificationResult"]["signature"]["certificate"]["buildSignerURI"] += "9"
            return subprocess.CompletedProcess(command, 0, json.dumps(items), "")

        with mock.patch.object(build_index.subprocess, "run", other_tag):
            with self.assertRaises(build_index.Unverified):
                self.index([APP])

    def test_bad_gh_output_fails(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        for out in ("not json", "[]", '[{"verificationResult": {}}]', '{"a": 1}'):
            with self.subTest(out=out):
                done = subprocess.CompletedProcess([], 0, out, "")
                with mock.patch.object(build_index.subprocess, "run", return_value=done):
                    with self.assertRaises(build_index.Unverified):
                        self.index([APP])

    def test_gh_timeout_fails(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        with mock.patch.object(build_index.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 120)):
            with self.assertRaises(build_index.Unverified):
                self.index([APP])

    def test_missing_workflow_key_fails(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        with self.assertRaisesRegex(ValueError, "workflow"):
            self.index([{"repository": "frostyard/igloo"}])
        self.assertEqual(self.gh.calls, [])

    def test_gh_not_installed_fails(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.gh.missing = True
        with self.assertRaises(build_index.Unverified) as caught:
            self.index([APP])
        self.assertIn("not found", str(caught.exception))

    def test_manifest_that_does_not_match_its_digest_fails(self):
        digest = self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        media_type, _, _ = self.registry.manifests[("frostyard/igloo", "latest")]
        # a registry that sends other content under the digest it claims
        self.registry.manifests[("frostyard/igloo", "latest")] = (media_type, body({"config": {"digest": "x"}}), digest)
        with self.assertRaises(build_index.Unverified):
            self.index([APP])
        self.assertEqual(self.gh.calls, [])

    def test_manifest_without_digest_header_uses_the_computed_digest(self):
        digest = self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        media_type, data, _ = self.registry.manifests[("frostyard/igloo", "latest")]
        self.registry.manifests[("frostyard/igloo", "latest")] = (media_type, data, None)
        index, _ = self.index([APP])
        self.assertEqual(index["Results"][0]["Images"][0]["Digest"], digest)
        self.assertIn(digest, self.gh.calls[0][0][3])

    def test_child_manifest_that_does_not_match_its_digest_fails(self):
        child = self.image("frostyard/igloo", None, flatpak_labels("a.B"), attest=False)
        top = self.registry.add_index("frostyard/igloo", "latest", [child])
        self.gh.attest("frostyard/igloo", top)
        media_type, _, _ = self.registry.manifests[("frostyard/igloo", child)]
        self.registry.manifests[("frostyard/igloo", child)] = (media_type, body({"config": {"digest": "x"}}), None)
        with self.assertRaises(build_index.Unverified):
            self.index([APP])

    def test_config_blob_that_does_not_match_its_digest_fails(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        for key in self.registry.blobs:
            self.registry.blobs[key] = body({"config": {"Labels": flatpak_labels("evil.App")}})
        with self.assertRaises(build_index.Unverified):
            self.index([APP])

    def test_one_failing_app_fails_the_run(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.image("frostyard/other", "latest", flatpak_labels("c.D"), attest=False)
        with self.assertRaises(build_index.Unverified):
            self.index([APP, {"repository": "frostyard/other", "workflow": WORKFLOW}])

    def test_main_exits_non_zero_and_writes_no_site(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"), attest=False)
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp) / "apps.json"
            apps.write_text(json.dumps({"apps": [APP]}))
            site = Path(tmp) / "_site"
            with mock.patch("sys.stderr", io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as caught:
                    build_index.main(["--apps", str(apps), "--site", str(site)])
            self.assertEqual(caught.exception.code, 1)
            self.assertFalse(site.exists())
            self.assertIn("frostyard/igloo", stderr.getvalue())

    def test_main_writes_the_site_when_verified(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp) / "apps.json"
            apps.write_text(json.dumps({"apps": [APP]}))
            (Path(tmp) / "frostyard.flatpakrepo").write_text("[Flatpak Repo]\n")
            site = Path(tmp) / "_site"
            with mock.patch("sys.stdout", io.StringIO()):
                build_index.main(["--apps", str(apps), "--site", str(site)])
            self.assertTrue((site / "index" / "static").exists())

    def test_apps_json_names_a_workflow_for_every_app(self):
        for app in json.loads((ROOT / "apps.json").read_text())["apps"]:
            self.assertTrue(app.get("workflow"), app)

    def test_readme_lists_exactly_the_apps_of_apps_json(self):
        # The README's table and install lines tell users what the remote
        # publishes, so they name the same repositories as apps.json: an app
        # that leaves apps.json leaves the README too.
        readme = (ROOT / "README.md").read_text()
        section = readme.split("## What it publishes\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| \[[^\]]+\]\(https://github\.com/([\w.-]+/[\w.-]+)\) \|[^|]*\| `([\w.]+)` \| `frostyard` \|$",
                          section, re.MULTILINE)
        listed = {app["repository"] for app in json.loads((ROOT / "apps.json").read_text())["apps"]}
        self.assertEqual({repository for repository, _ in rows}, listed)
        installs = re.findall(r"^flatpak install --user frostyard (\S+)$", readme, re.MULTILINE)
        self.assertEqual(installs, [app_id for _, app_id in rows])

    def test_apps_json_lists_only_latest_and_old_app_ids(self):
        # The public catalogue never lists a candidate tag or a digest: only
        # latest, then the end-of-life tags of renamed app IDs.
        old_id = re.compile(r"[A-Za-z][\w-]*(\.[A-Za-z][\w-]*){2,}")
        for app in json.loads((ROOT / "apps.json").read_text())["apps"]:
            with self.subTest(repository=app["repository"]):
                tags = app.get("tags", ["latest"])
                self.assertEqual(tags[0], "latest")
                for tag in tags[1:]:
                    self.assertRegex(tag, old_id)
                    self.assertFalse(tag.startswith("v"), tag)

    def test_pocketgo_lists_the_promoted_candidate_from_its_flatpak_workflow(self):
        repository = "frostyard/pocketgo"
        apps = json.loads((ROOT / "apps.json").read_text())["apps"]
        app = next(app for app in apps if app["repository"] == repository)
        self.assertEqual(app["tags"], ["latest"])
        labels = flatpak_labels("org.frostyard.PocketGo")
        digest = self.registry.add_image(repository, "latest", labels)
        self.gh.attest(repository, digest, workflow=WORKFLOW, ref="refs/tags/v0.1.0-rc.1")
        index, warnings = self.index([app])
        self.assertEqual(warnings, "")
        image = index["Results"][0]["Images"][0]
        self.assertEqual(image["Digest"], digest)
        self.assertEqual(image["Labels"]["org.flatpak.ref"], labels["org.flatpak.ref"])

    def test_frostnotes_retirement_keeps_the_other_attested_refs(self):
        apps = json.loads((ROOT / "apps.json").read_text())["apps"]
        igloo = "org.frostyard.Igloo"
        alias = "io.github.frostyard.Igloo"
        pocketgo = flatpak_labels("org.frostyard.PocketGo")
        pocketgo["org.flatpak.ref"] = "app/org.frostyard.PocketGo/x86_64/stable"
        retained = [
            ("frostyard/igloo", "latest", flatpak_labels(igloo)),
            ("frostyard/igloo", alias, eol_labels(alias, igloo)),
            ("frostyard/frostmail", "latest", flatpak_labels("org.frostyard.Frostmail")),
            ("frostyard/pocketgo", "latest", pocketgo),
        ]
        old_notes = ("frostyard/frostnotes", flatpak_labels("org.frostyard.Frostnotes"))
        self.image(old_notes[0], "latest", old_notes[1])
        self.set_live(*((repo, labels) for repo, _, labels in retained), old_notes)

        expected = {}
        for repo, tag, labels in retained:
            digest = self.image(repo, tag, labels)
            if repo == "frostyard/frostmail":
                # Promotion changes latest, not the candidate's signer ref.
                self.gh.attest(repo, digest, ref="refs/tags/v0.14.0-rc.1")
            expected[(repo, labels["org.flatpak.ref"])] = digest

        code, exists, err, index = self.run_main(apps)
        self.assertIsNone(code, err)
        self.assertTrue(exists)
        self.assertEqual(err, "")
        actual = {(result["Name"], image["Labels"]["org.flatpak.ref"]): image["Digest"]
                  for result in json.loads(index)["Results"] for image in result["Images"]}
        self.assertEqual(actual, expected)

    def test_igloo_keeps_its_old_app_id_tag(self):
        # Installed copies of the old ID need the end-of-life image to see the rebase.
        apps = {app["repository"]: app for app in json.loads((ROOT / "apps.json").read_text())["apps"]}
        self.assertEqual(apps["frostyard/igloo"]["tags"], ["latest", "io.github.frostyard.Igloo"])

    def test_old_app_id_tag_that_does_not_exist_yet_is_skipped(self):
        # apps.json can list the end-of-life tag before the app's first release with the new ID.
        self.image("frostyard/igloo", "latest", flatpak_labels("io.github.frostyard.Igloo"))
        index, warnings = self.index([{**APP, "tags": ["latest", "io.github.frostyard.Igloo"]}])
        images = index["Results"][0]["Images"]
        self.assertEqual([i["Labels"]["org.flatpak.ref"] for i in images],
                         ["app/io.github.frostyard.Igloo/x86_64/master"])
        self.assertIn("no public image for frostyard/igloo:io.github.frostyard.Igloo: HTTP 404", warnings)

    def test_end_of_life_image_is_listed_with_its_target(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("org.frostyard.Igloo"))
        eol = self.image("frostyard/igloo", "io.github.frostyard.Igloo",
                         eol_labels("io.github.frostyard.Igloo", "org.frostyard.Igloo"))
        index, warnings = self.index([{**APP, "tags": ["latest", "io.github.frostyard.Igloo"]}])
        images = index["Results"][0]["Images"]
        self.assertEqual([(i["Labels"]["org.flatpak.ref"], i["Tags"]) for i in images], [
            ("app/org.frostyard.Igloo/x86_64/master", ["latest"]),
            ("app/io.github.frostyard.Igloo/x86_64/master", ["io.github.frostyard.Igloo"]),
        ])
        self.assertEqual(images[1]["Digest"], eol)
        self.assertEqual(warnings, "")

    def test_end_of_life_image_without_its_target_is_skipped(self):
        # One run read the old latest, then the new end-of-life tag.
        self.image("frostyard/igloo", "latest", flatpak_labels("io.github.frostyard.Igloo"))
        eol = self.image("frostyard/igloo", "io.github.frostyard.Igloo",
                         eol_labels("io.github.frostyard.Igloo", "org.frostyard.Igloo"))
        index, warnings = self.index([{**APP, "tags": ["latest", "io.github.frostyard.Igloo"]}])
        images = index["Results"][0]["Images"]
        self.assertEqual([i["Tags"] for i in images], [["latest"]])
        self.assertIn(f"frostyard/igloo:io.github.frostyard.Igloo ({eol})", warnings)
        self.assertIn("rebases to app/org.frostyard.Igloo/x86_64/master, which the index does not list; skipped",
                      warnings)

    def test_end_of_life_target_must_match_the_arch(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("org.frostyard.Igloo", "aarch64"), arch="arm64")
        self.image("frostyard/igloo", "old", eol_labels("io.github.frostyard.Igloo", "org.frostyard.Igloo"))
        index, warnings = self.index([{**APP, "tags": ["latest", "old"]}])
        self.assertEqual([i["Tags"] for i in index["Results"][0]["Images"]], [["latest"]])
        self.assertIn("which the index does not list", warnings)

    def test_end_of_life_target_can_be_in_another_repository(self):
        self.image("frostyard/new", "latest", flatpak_labels("org.frostyard.New"))
        self.image("frostyard/old", "latest", eol_labels("org.frostyard.Old", "org.frostyard.New"))
        index, warnings = self.index([{**APP, "repository": "frostyard/old"}, {**APP, "repository": "frostyard/new"}])
        self.assertEqual([r["Name"] for r in index["Results"]], ["frostyard/old", "frostyard/new"])
        self.assertEqual(warnings, "")

    def test_end_of_life_chain_is_skipped_when_its_end_is_missing(self):
        # A rebases to B, B rebases to C, and C is not listed: both go.
        self.image("frostyard/igloo", "a", eol_labels("org.frostyard.A", "org.frostyard.B"))
        self.image("frostyard/igloo", "b", eol_labels("org.frostyard.B", "org.frostyard.C"))
        self.image("frostyard/other", "latest", flatpak_labels("org.frostyard.Other"))
        index, warnings = self.index([{**APP, "tags": ["a", "b"]}, {**APP, "repository": "frostyard/other"}])
        self.assertEqual([r["Name"] for r in index["Results"]], ["frostyard/other"])
        self.assertIn("rebases to app/org.frostyard.C/x86_64/master", warnings)
        self.assertIn("rebases to app/org.frostyard.B/x86_64/master", warnings)

    def test_rebase_cycle_is_skipped_but_a_chain_with_an_end_stays(self):
        self.image("frostyard/igloo", "a", eol_labels("org.frostyard.A", "org.frostyard.B"))
        self.image("frostyard/igloo", "b", eol_labels("org.frostyard.B", "org.frostyard.A"))
        self.image("frostyard/igloo", "c", eol_labels("org.frostyard.C", "org.frostyard.A"))
        terminal = self.image("frostyard/igloo", "latest", flatpak_labels("org.frostyard.F"))
        first = self.image("frostyard/igloo", "d", eol_labels("org.frostyard.D", "org.frostyard.E"))
        second = self.image("frostyard/igloo", "e", eol_labels("org.frostyard.E", "org.frostyard.F"))
        index, warnings = self.index([{**APP, "tags": ["latest", "a", "b", "c", "d", "e"]}])
        self.assertEqual([i["Digest"] for i in index["Results"][0]["Images"]], [terminal, first, second])
        self.assertEqual(warnings.count("; skipped"), 3)

    def test_main_writes_no_site_when_a_cycle_would_drop_a_live_app(self):
        self.set_live(("frostyard/igloo", flatpak_labels("org.frostyard.B")))
        self.image("frostyard/igloo", "latest", eol_labels("org.frostyard.B", "org.frostyard.A"))
        self.image("frostyard/igloo", "org.frostyard.A", eol_labels("org.frostyard.A", "org.frostyard.B"))
        self.image("frostyard/other", "latest", flatpak_labels("org.frostyard.Other"))
        code, exists, stderr, _ = self.run_main([
            {**APP, "tags": ["latest", "org.frostyard.A"]}, {**APP, "repository": "frostyard/other"},
        ])
        self.assertEqual(code, 1, stderr)
        self.assertFalse(exists)
        self.assertIn("the live index lists app/org.frostyard.B/x86_64/master", stderr)

    def test_malformed_rebase_label_is_skipped(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("org.frostyard.Igloo"))
        target = "app/org.frostyard.Igloo/x86_64/master"
        bad = {
            "not base64": "not base64!",
            "not a string variant": base64.b64encode(target.encode() + b"\0\0u").decode(),
            "empty": gvariant_v_string(""),
            "inner NUL": gvariant_v_string("app/a\0b"),
            "null": None,
            "not a string": 5,
        }
        for n, (name, value) in enumerate(bad.items()):
            self.image("frostyard/igloo", f"bad{n}",
                       {**flatpak_labels(f"org.frostyard.Bad{n}"), EOL_REBASE: value})
        index, warnings = self.index([{**APP, "tags": ["latest"] + [f"bad{n}" for n in range(len(bad))]}])
        self.assertEqual([i["Tags"] for i in index["Results"][0]["Images"]], [["latest"]])
        self.assertEqual(warnings.count("; skipped"), len(bad), warnings)

    def test_rebase_target_reads_what_flatpak_writes(self):
        # bytes from GLib: Variant('v', Variant('s', ref)).get_data_as_bytes()
        value = base64.b64encode(b"app/org.frostyard.Igloo/x86_64/master\x00\x00s").decode()
        self.assertEqual(build_index.rebase_target({EOL_REBASE: value}),
                         "app/org.frostyard.Igloo/x86_64/master")
        self.assertIsNone(build_index.rebase_target(flatpak_labels("a.B")))

    def test_site(self):
        self.image("frostyard/igloo", "latest", flatpak_labels("io.github.frostyard.Igloo"))
        index, _ = self.index([APP])
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "_site"
            build_index.write_site(index, site, ROOT)
            self.assertEqual(json.loads((site / "index" / "static").read_text()), index)
            self.assertEqual((site / "frostyard.flatpakrepo").read_text(), (ROOT / "frostyard.flatpakrepo").read_text())
            page = (site / "index.html").read_text()
            self.assertIn("flatpak install --user frostyard io.github.frostyard.Igloo", page)
            self.assertIn("flatpak remote-add --user --if-not-exists frostyard "
                          "https://frostyard.github.io/flatpak-index/frostyard.flatpakrepo", page)
            self.assertNotIn("Snow", page)
            self.assertIn("flatpak remote-add --user --if-not-exists flathub", page)
            self.assertNotIn("flatpak remote-add --if-not-exists", page)

    def test_flatpakrepo_points_at_the_pages_site(self):
        repo = (ROOT / "frostyard.flatpakrepo").read_text()
        self.assertIn("Url=oci+https://frostyard.github.io/flatpak-index\n", repo)
        self.assertIn("AuthenticatorName=org.flatpak.Authenticator.Oci\n", repo)

    # The live-index guard: an installed app must not drop out of the remote by accident.

    def test_live_ref_with_a_missing_image_fails(self):
        # GHCR lost the tag; without the guard the next publish would remove the app.
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        with self.assertRaises(build_index.Lost) as caught:
            self.check([APP])
        for part in ("frostyard/igloo", "app/a.B/x86_64/master", "no public image for frostyard/igloo:latest"):
            self.assertIn(part, str(caught.exception))

    def test_live_ref_with_a_private_image_fails(self):
        # A package turned private answers like a missing one; the app must not vanish quietly.
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.registry.refused.add("frostyard/igloo")
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        with self.assertRaises(build_index.Lost) as caught:
            self.check([APP])
        self.assertIn("no public image for frostyard/igloo: HTTP 403", str(caught.exception))

    def test_live_ref_with_a_non_flatpak_image_fails(self):
        # A tag that now names a foreign image is skipped, which would drop the app.
        self.image("frostyard/igloo", "latest", {"org.opencontainers.image.title": "x"})
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        with self.assertRaises(build_index.Lost) as caught:
            self.check([APP])
        self.assertIn("is not a Flatpak image", str(caught.exception))

    def test_all_apps_present_is_no_error_and_main_writes_the_same_index(self):
        # The live check only reads: the index/static document is the same with or without it.
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        self.check([APP])
        code, exists, _, with_live = self.run_main([APP])
        self.assertIsNone(code)
        self.live = None
        _, _, _, without_live = self.run_main([APP])
        self.assertTrue(exists)
        self.assertEqual(with_live, without_live)

    def test_repository_not_in_apps_json_is_not_compared(self):
        # Removing an app from apps.json by a PR is the way to retire it.
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")), ("frostyard/frostread", flatpak_labels("c.D")))
        self.check([APP])

    def test_new_app_with_no_image_is_only_a_warning(self):
        # A repository that the live index never listed has nothing to lose.
        self.set_live(("frostyard/other", flatpak_labels("c.D")))
        self.assertIn("no public image for frostyard/igloo:latest", self.check([APP]))

    def test_end_of_life_live_ref_with_a_listed_target_is_not_lost(self):
        # The new ID is listed, so users of the old ID move to it by flatpak update.
        self.image("frostyard/other", "latest", flatpak_labels("a.New"))
        self.set_live(("frostyard/igloo", eol_labels("a.Old", "a.New")))
        self.check([APP, {"repository": "frostyard/other", "workflow": WORKFLOW}])

    def test_end_of_life_live_ref_with_a_missing_target_fails(self):
        # With no listed target, the end-of-life ref is a real loss.
        self.set_live(("frostyard/igloo", eol_labels("a.Old", "a.New")))
        with self.assertRaises(build_index.Lost):
            self.check([APP])

    def test_repository_keeping_one_of_two_live_refs_is_not_lost(self):
        # The rule is per repository: an end-of-life image skipped beside a listed one is fine.
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.image("frostyard/igloo", "a.Old", eol_labels("a.Old", "a.Missing"))
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")), ("frostyard/igloo", eol_labels("a.Old", "a.New")))
        self.check([{**APP, "tags": ["latest", "a.Old"]}])

    def test_live_index_404_is_a_warning(self):
        # No site exists before the first publish.
        self.assertIsNone(self.live)
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            self.assertIsNone(build_index.live_index())
        self.assertIn("no live index at " + build_index.LIVE_INDEX, stderr.getvalue())
        self.assertIn("HTTP 404", stderr.getvalue())

    def test_unreadable_live_index_fails_closed(self):
        # A guard that cannot see the live state must not pass.
        url = "https://example.test/index/static"
        cases = [
            urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO()),
            urllib.error.URLError("no route"),
            TimeoutError("timed out"),
            b"<html>not json",
            b'{"Registry": "x"}',
            b'{"Results": {}}',
            b'{"Results": [{"Name": "a/b", "Images": [{"Labels": {}}]}]}',
            b'{"Results": [{"Name": 1, "Images": []}]}',
            b'{"Results": [{"Name": "a/b", "Images": [{"Labels": {"org.flatpak.ref": ""}}]}]}',
        ]
        for case in cases:
            with self.subTest(case=case):
                self.live = case
                with self.assertRaises(build_index.Lost) as caught:
                    build_index.live_index(url)
                self.assertIn(url, str(caught.exception))
                self.assertIn("cannot read the live index", str(caught.exception))

    def test_live_index_is_read_into_refs_by_repository(self):
        # The shape of the result is what check_no_lost_apps relies on.
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        self.assertEqual(build_index.live_index(),
                         {"frostyard/igloo": [("app/a.B/x86_64/master", flatpak_labels("a.B"))]})

    def test_main_exits_1_and_writes_no_site_when_an_app_is_lost(self):
        # Without a site, the deploy job (needs: build) does not run, so the last site stays live.
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        code, exists, stderr, _ = self.run_main([APP])
        self.assertEqual(code, 1)
        self.assertFalse(exists)
        self.assertIn("error:", stderr)
        self.assertIn("frostyard/igloo", stderr)

    def test_main_fails_when_the_live_index_cannot_be_read(self):
        # Guard: main must read the live index and fail closed, not skip the check.
        self.image("frostyard/igloo", "latest", flatpak_labels("a.B"))
        self.live = b"not json"
        code, exists, stderr, _ = self.run_main([APP])
        self.assertEqual(code, 1)
        self.assertFalse(exists)
        self.assertIn("cannot read the live index", stderr)

    def test_same_ref_in_another_repository_does_not_hide_a_loss(self):
        # The rule is per repository: another repository that lists the same
        # ref does not make up for a repository that lost every image.
        self.image("frostyard/other", "latest", flatpak_labels("a.B"))
        self.set_live(("frostyard/igloo", flatpak_labels("a.B")))
        with self.assertRaises(build_index.Lost) as caught:
            self.check([APP, {"repository": "frostyard/other", "workflow": WORKFLOW}])
        self.assertIn("frostyard/igloo: the live index lists app/a.B/x86_64/master", str(caught.exception))

    def test_live_fetch_defeats_the_pages_cache(self):
        # A stale CDN copy from before an app's first listing would let its loss through,
        # so each request carries a new query token, as check-live.py does.
        requests = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout):
            requests.append((request, timeout))
            return Response(b"{}")

        with mock.patch.object(build_index.urllib.request, "urlopen", urlopen):
            self.assertEqual(REAL_FETCH_LIVE(build_index.LIVE_INDEX), b"{}")
            REAL_FETCH_LIVE(build_index.LIVE_INDEX)
        urls = [request.full_url for request, _ in requests]
        for url in urls:
            self.assertRegex(url, "^" + re.escape(build_index.LIVE_INDEX) + r"\?check=\d+$")
        self.assertNotEqual(urls[0], urls[1])
        self.assertEqual(requests[0][0].get_header("Cache-control"), "no-cache")
        self.assertEqual(requests[0][1], 60)

    def test_live_index_is_the_remote_of_the_flatpakrepo(self):
        # check-live.py and the guard must read the same site that users add.
        url = re.search(r"^Url=oci\+(.*)$", (ROOT / "frostyard.flatpakrepo").read_text(), re.M).group(1)
        self.assertEqual(build_index.LIVE_INDEX, url + "/index/static")


if __name__ == "__main__":
    unittest.main()
