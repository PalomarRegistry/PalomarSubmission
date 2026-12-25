import argparse
import hashlib
import html
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

from scripts import verso_toolchains
from scripts.render_challenge import (
    BUILD_TIMEOUT_SECONDS,
    MATHLIB_CACHE_BASE_URLS,
    RUNTIME_SANITIZER,
    VERSO_RUNTIME,
    PreparedMathlibCacheTool,
    SubmitterRenderError,
    artifact_manifest,
    challenge_only_manifest,
    compatible_verso_toolchain,
    contained_manifest_paths,
    core_notation_audit_lean_path,
    download_mathlib_cache,
    execute,
    extract_module_doc,
    hydrate_mathlib_cache,
    legacy_mathlib_leantar_version,
    merge_renderer_manifest,
    outside_window_verso_failure,
    parsed_challenge_metadata,
    parser,
    prepare,
    prepare_build_metadata_files,
    prepare_legacy_mathlib_cache_tool,
    prepare_workspace,
    proofwidgets_source_layout,
    render_failure_diagnostic,
    sanitize_bundle,
    stage_legacy_proofwidgets_release,
    static_html_sanitize,
    toolchain_verso_commit,
    trusted_lakefile,
    validated_audit_declarations,
    verify_sandbox_confinement,
    verso_repository,
    write_core_notation_audit_handoff,
)
from scripts.render_report import AcceptedRenderPaths, PreparedRenderReport, RenderSource
from scripts.render_styles import RENDER_STYLES, SURFACE_STYLES
from scripts.verification_errors import VerificationError

# Inline style values and whether the sanitizers are meant to keep them. Both
# sanitizers see the same list, because a page is only as sanitized as the
# weaker of the two passes: the static pass writes the file, the browser pass
# reruns over it and over everything the page renders from Markdown later.
INLINE_STYLE_CASES = (
    ("--indent: 4", True),
    ("--indent:12;", True),
    ("\t--indent: 0 ;\n", True),
    ("position: fixed; inset: 0; background: #fff", False),
    ("--indent: 4; position: fixed", False),
    ("--indent: 100", False),
    ("--indent: 12345", False),
    # `\s` covers U+FEFF in JavaScript and U+0085 and U+001C-1F in Python, so a
    # pattern written with it lets the two passes disagree about these.
    ("\ufeff--indent: 4", False),
    ("\x85--indent: 4", False),
    ("\x1c--indent: 4", False),
    # A CSS escape the browser reads as `--indent`, and the property name in a
    # case the custom property does not answer to.
    ("--\\69 ndent: 4", False),
    ("--INDENT: 4", False),
    ("", False),
)

# Element tag names as the DOM reports them, and whether the browser sanitizer
# is meant to remove the element. SVG and MathML keep the case they were
# written in rather than being folded to upper case like HTML.
RUNTIME_SANITIZER_ELEMENT_CASES = (
    ("STYLE", True),
    ("LINK", True),
    ("svg", True),
    ("math", True),
    ("DIALOG", True),
    ("SCRIPT", True),
    ("IFRAME", True),
    ("DIV", False),
)

# Element, attribute, value, and whether the sanitizers are meant to keep it.
# Verso emits `open` on `<details>` in both the forms it writes, valueless in
# the module tree and `open="open"` on an expanded trace, and none of the rest.
PRESENTATION_ATTRIBUTE_CASES = (
    ("details", "open", "", True),
    ("details", "open", "open", True),
    ("div", "open", "", False),
    ("div", "hidden", "", False),
    ("div", "popover", "manual", False),
    ("button", "popovertarget", "cover", False),
    ("button", "popovertargetaction", "show", False),
    ("table", "background", "cover.png", False),
    ("table", "bgcolor", "#ffffff", False),
    ("table", "text", "#ffffff", False),
    ("table", "link", "#ffffff", False),
    ("table", "vlink", "#ffffff", False),
    ("table", "alink", "#ffffff", False),
    ("img", "width", "9999", False),
    ("img", "height", "9999", False),
    ("div", "width", "9999", False),
    ("div", "class", "md-text", True),
)

# Enough of a document for the shipped browser sanitizer to walk: it asks a root
# for its elements, and each element for its tag name and its attributes. The
# probe reports which inline styles, elements and attributes survived. `styles`,
# `tags` and `attributes` are supplied by the test, so both sanitizers face the
# same cases.
RUNTIME_SANITIZER_PROBE = r"""
const element = (tagName, attrs) => ({
  tagName,
  removed: false,
  attrs: attrs.map(([name, value]) => ({name, value})),
  get attributes() { return this.attrs; },
  removeAttribute(name) {
    this.attrs = this.attrs.filter(
      (entry) => entry.name.toLowerCase() !== name.toLowerCase()
    );
  },
  remove() { this.removed = true; },
});
// Half the cases spell the attribute name in upper case: an attribute name is
// not case sensitive, and the sanitizer has to fold it before matching.
const styled = styles.map((value, index) =>
  element("DIV", [["class", "md-text"], [index % 2 ? "STYLE" : "style", value]]));
const tagged = tags.map((tagName) => element(tagName, [["class", "md-text"]]));
const attributed = attributes.map(([tagName, name, value], index) =>
  element(tagName.toUpperCase(), [[index % 2 ? name.toUpperCase() : name, value]]));
const elements = styled.concat(tagged, attributed);
window.palomarSanitize({querySelectorAll: () => elements});
console.log(JSON.stringify({
  styles: styled.map((subject) =>
    subject.attrs.some((entry) => entry.name.toLowerCase() === "style")),
  removed: tagged.map((subject) => subject.removed),
  attributes: attributed.map((subject) => subject.attrs.length === 1),
}));
"""


class RenderChallengeTests(unittest.TestCase):
    def test_build_timeout_matches_the_github_hosted_job_maximum(self):
        self.assertEqual(BUILD_TIMEOUT_SECONDS, 6 * 60 * 60)

    def test_missing_mathlib_cache_is_an_optimization_miss(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            environment = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp")}
            with mock.patch(
                "scripts.render_challenge.sandboxed_run",
                return_value=subprocess.CompletedProcess([], 22, "", "404"),
            ):
                downloaded, size = download_mathlib_cache(
                    {"0123456789abcdef"},
                    cache,
                    trusted_work=root,
                    environment=environment,
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    executable_paths=[],
                    tools={},
                )
        self.assertEqual((downloaded, size), (0, 0))

    def test_mathlib_cache_download_policy_exposes_only_the_cache_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            (root / "source").mkdir()
            (root / "source" / "Challenge.lean").write_text("theorem probe : True := trivial\n")
            calls = []

            def record(command, **kwargs):
                calls.append(kwargs)
                return subprocess.CompletedProcess(command, 22, "", "404")

            with mock.patch("scripts.render_challenge.sandboxed_run", side_effect=record):
                download_mathlib_cache(
                    {"0123456789abcdef"}, cache, trusted_work=root,
                    environment={"HOME": str(root / "home"), "TMPDIR": str(root / "tmp")},
                    curl=Path("/usr/bin/curl"), env_tool=Path("/usr/bin/env"),
                    executable_paths=[Path("/usr")], tools={},
                )
        self.assertTrue(calls)
        for kwargs in calls:
            self.assertEqual(kwargs["cwd"], root / "mathlib-cache-download")
            self.assertEqual(kwargs["writable_directories"], [cache])
            self.assertTrue(kwargs["unrestricted_network"])
            for path in kwargs["readable_paths"]:
                self.assertFalse(path.is_relative_to(root), path)

    def test_partial_mathlib_cache_is_used_and_the_build_may_fill_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            environment = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp")}

            def download(*_args, **_kwargs):
                (cache / "0123456789abcdef.ltar").write_bytes(b"archive")
                return subprocess.CompletedProcess([], 22, "", "one archive was missing")

            with mock.patch(
                "scripts.render_challenge.sandboxed_run", side_effect=download
            ):
                downloaded, size = download_mathlib_cache(
                    {"0123456789abcdef", "fedcba9876543210"},
                    cache,
                    trusted_work=root,
                    environment=environment,
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    executable_paths=[],
                    tools={},
                )
        self.assertEqual((downloaded, size), (1, len(b"archive")))

    def test_mathlib_cache_reads_only_the_official_master_and_legacy_containers(self):
        # Current Mathlib reads the canonical repository's archives only from
        # the master container on cache.mathlib.org; the frozen Azure master
        # and legacy containers keep older revisions reachable. Fork
        # containers are never trusted.
        self.assertEqual(
            MATHLIB_CACHE_BASE_URLS,
            (
                "https://cache.mathlib.org/mathlib4-master",
                "https://lakecache.blob.core.windows.net/mathlib4-master",
                "https://lakecache.blob.core.windows.net/mathlib4",
            ),
        )
        for base_url in MATHLIB_CACHE_BASE_URLS:
            self.assertNotIn("forks", base_url)

    def test_mathlib_cache_tries_each_container_in_order_for_only_the_misses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            environment = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp")}
            current = "0123456789abcdef"
            frozen = "fedcba9876543210"
            legacy = "00112233445566ff"
            hits = {
                "https://cache.mathlib.org/mathlib4-master": current,
                "https://lakecache.blob.core.windows.net/mathlib4-master": frozen,
                "https://lakecache.blob.core.windows.net/mathlib4": legacy,
            }
            configurations = []

            def download(*_args, **_kwargs):
                configuration = (root / "mathlib-cache-download" / "download.conf").read_text()
                configurations.append(configuration)
                urls = [
                    json.loads(line.removeprefix("url = "))
                    for line in configuration.splitlines()
                    if line.startswith("url = ")
                ]
                for base_url, digest in hits.items():
                    if f"{base_url}/f/{digest}.ltar" in urls:
                        (cache / f"{digest}.ltar").write_bytes(digest.encode())
                return subprocess.CompletedProcess([], 22, "", "some archives were missing")

            with mock.patch(
                "scripts.render_challenge.sandboxed_run", side_effect=download
            ):
                downloaded, size = download_mathlib_cache(
                    {current, frozen, legacy},
                    cache,
                    trusted_work=root,
                    environment=environment,
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    executable_paths=[],
                    tools={},
                )

        self.assertEqual(downloaded, 3)
        self.assertEqual(size, len(current) + len(frozen) + len(legacy))
        self.assertEqual(len(configurations), 3)
        current_master, frozen_master, frozen_legacy = configurations
        for digest in (current, frozen, legacy):
            self.assertIn(f"https://cache.mathlib.org/mathlib4-master/f/{digest}.ltar", current_master)
        self.assertNotIn(current, frozen_master)
        self.assertIn(
            f"https://lakecache.blob.core.windows.net/mathlib4-master/f/{frozen}.ltar", frozen_master
        )
        self.assertIn(
            f"https://lakecache.blob.core.windows.net/mathlib4-master/f/{legacy}.ltar", frozen_master
        )
        self.assertNotIn(current, frozen_legacy)
        self.assertNotIn(frozen, frozen_legacy)
        self.assertIn(f"https://lakecache.blob.core.windows.net/mathlib4/f/{legacy}.ltar", frozen_legacy)

    def test_mathlib_cache_stops_after_the_current_host_supplies_every_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            environment = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp")}
            digests = {"0123456789abcdef", "fedcba9876543210"}
            configurations = []

            def download(*_args, **_kwargs):
                configurations.append((root / "mathlib-cache-download" / "download.conf").read_text())
                for digest in digests:
                    (cache / f"{digest}.ltar").write_bytes(b"archive")
                return subprocess.CompletedProcess([], 0, "", "")

            with mock.patch(
                "scripts.render_challenge.sandboxed_run", side_effect=download
            ):
                downloaded, _size = download_mathlib_cache(
                    digests,
                    cache,
                    trusted_work=root,
                    environment=environment,
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    executable_paths=[],
                    tools={},
                )

        self.assertEqual(downloaded, 2)
        self.assertEqual(len(configurations), 1)
        self.assertNotIn("lakecache.blob.core.windows.net", configurations[0])

    def test_zero_cache_downloads_skip_unpack_and_leave_source_build_to_follow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lake-manifest.json").write_text(
                json.dumps(
                    {
                        "version": "1.2.0",
                        "packages": [
                            {
                                "name": "mathlib",
                                "type": "git",
                                "url": "https://github.com/leanprover-community/mathlib4",
                                "rev": "0" * 40,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cache = root / ".lake" / "config" / "mathlib-cache"
            cache.mkdir(parents=True)
            with (
                mock.patch(
                    "scripts.render_challenge.discover_mathlib_cache_hashes",
                    return_value=({"0123456789abcdef"}, cache),
                ),
                mock.patch(
                    "scripts.render_challenge.download_mathlib_cache",
                    return_value=(0, 0),
                ),
                mock.patch(
                    "scripts.render_challenge.prepare_legacy_mathlib_cache_tool",
                    return_value=None,
                ),
                mock.patch("scripts.render_challenge.sandboxed_run") as sandbox,
            ):
                result = hydrate_mathlib_cache(
                    root,
                    checkout=root,
                    trusted_work=root,
                    environment={"HOME": str(root), "TMPDIR": str(root)},
                    lake=Path("/tools/lake"),
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    git=Path("/usr/bin/git"),
                    writable_directories=[],
                    readable_paths=[],
                    executable_paths=[],
                    tools={},
                )
        self.assertEqual(result, {"requested": 1, "downloaded": 0, "bytes": 0})
        sandbox.assert_not_called()

    def test_a_project_without_mathlib_skips_cache_hydration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lake-manifest.json").write_text(
                json.dumps(
                    {
                        "version": "1.2.0",
                        "packages": [
                            {
                                "name": "verso",
                                "type": "git",
                                "url": "https://github.com/leanprover/verso",
                                "rev": "0" * 40,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch(
                "scripts.render_challenge.discover_mathlib_cache_hashes"
            ) as discover:
                result = hydrate_mathlib_cache(
                    root,
                    checkout=root,
                    trusted_work=root,
                    environment={"HOME": str(root), "TMPDIR": str(root)},
                    lake=Path("/tools/lake"),
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    git=Path("/usr/bin/git"),
                    writable_directories=[],
                    readable_paths=[],
                    executable_paths=[],
                    tools={},
                )

        self.assertEqual(result, {"requested": 0, "downloaded": 0, "bytes": 0})
        discover.assert_not_called()

    def test_legacy_mathlib_cache_tool_version_comes_from_its_source(self):
        with tempfile.TemporaryDirectory() as directory:
            mathlib = Path(directory)
            source = mathlib / "Cache" / "IO.lean"
            source.parent.mkdir()
            source.write_text(
                '''def LEANTARVERSION :=
  "0.1.17"
def LEANTARBIN :=
  IO.CACHEDIR / s!"leantar-{LEANTARVERSION}{EXE}"
def install := s!"https://github.com/digama0/leangz/releases/download/v{LEANTARVERSION}/leantar-v{LEANTARVERSION}-{target}.{ext}"
''',
                encoding="utf-8",
            )

            self.assertEqual(legacy_mathlib_leantar_version(mathlib), "0.1.17")

            source.write_text(
                source.read_text(encoding="utf-8").replace("digama0/leangz", "attacker/tool"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(VerificationError, "unsupported legacy"):
                legacy_mathlib_leantar_version(mathlib)

    def test_legacy_mathlib_cache_tool_is_bounded_extracted_and_confined(self):
        revision = "2" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            workspace = checkout / "project"
            mathlib = workspace / ".lake/packages/mathlib"
            cache = workspace / ".lake/config/mathlib-cache"
            trusted_work = root / "trusted"
            (mathlib / "Cache").mkdir(parents=True)
            cache.mkdir(parents=True)
            trusted_work.mkdir()
            self.write_manifest(
                workspace,
                [
                    {
                        "name": "mathlib",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/mathlib4",
                        "rev": revision,
                    }
                ],
            )
            (mathlib / "Cache/IO.lean").write_text(
                '''def LEANTARVERSION :=
  "0.1.16"
def LEANTARBIN :=
  IO.CACHEDIR / s!"leantar-{LEANTARVERSION}{EXE}"
def install := s!"https://github.com/digama0/leangz/releases/download/v{LEANTARVERSION}/leantar-v{LEANTARVERSION}-{target}.{ext}"
''',
                encoding="utf-8",
            )

            fixture = root / "leantar-fixture.tar.gz"
            target = "leantar-v0.1.16-x86_64-unknown-linux-musl"
            content = b"trusted leantar fixture"
            with tarfile.open(fixture, mode="w:gz") as bundle:
                directory_info = tarfile.TarInfo(target)
                directory_info.type = tarfile.DIRTYPE
                bundle.addfile(directory_info)
                binary_info = tarfile.TarInfo(f"{target}/leantar")
                binary_info.size = len(content)
                binary_info.mode = 0o755
                bundle.addfile(binary_info, io.BytesIO(content))
            fixture_digest = hashlib.sha256(fixture.read_bytes()).hexdigest()

            download_policies = []

            def download(command, **kwargs):
                archive = Path(command[command.index("--output") + 1])
                download_policies.append((archive, kwargs))
                shutil.copyfile(fixture, archive)
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                mock.patch("scripts.render_challenge.validate_materialized_git_package"),
                mock.patch.dict(
                    "scripts.render_challenge.LEGACY_MATHLIB_CACHE_TOOL_ARCHIVE_SHA256",
                    {"0.1.16": fixture_digest},
                    clear=True,
                ),
                mock.patch(
                    "scripts.render_challenge.sandboxed_run",
                    side_effect=lambda command, **kwargs: (
                        download(command, **kwargs)
                        if "--output" in command
                        else subprocess.CompletedProcess([], 0, "leantar 0.1.16\n", "")
                    ),
                ) as sandbox,
            ):
                prepared = prepare_legacy_mathlib_cache_tool(
                    workspace,
                    cache,
                    checkout=checkout,
                    trusted_work=trusted_work,
                    environment={"HOME": str(root), "TMPDIR": str(root)},
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    git=Path("/usr/bin/git"),
                    executable_paths=[],
                    tools={},
                )

            self.assertIsNotNone(prepared)
            assert prepared is not None
            # The archive download can write its own fresh directory and nothing else.
            (archive, policy), = download_policies
            self.assertEqual(archive.parent, trusted_work / "mathlib-cache-tool-download")
            self.assertEqual(policy["writable_directories"], [archive.parent])
            self.assertEqual(policy["cwd"], archive.parent)
            self.assertEqual(prepared.path.read_bytes(), b"trusted leantar fixture")
            self.assertEqual(prepared.sha256, hashlib.sha256(prepared.path.read_bytes()).hexdigest())
            self.assertEqual(
                sandbox.call_args.args[0],
                [str(prepared.path), "--version"],
            )
            self.assertEqual(sandbox.call_args.kwargs["cwd"], cache)
            self.assertEqual(sandbox.call_args.kwargs["readable_paths"], [])
            self.assertFalse(sandbox.call_args.kwargs.get("unrestricted_network", False))

    def test_mathlib_cache_download_preserves_the_validated_legacy_tool(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            cache.mkdir()
            tool = cache / "leantar-0.1.16"
            tool.write_bytes(b"validated tool")
            prepared = PreparedMathlibCacheTool(tool.resolve(), hashlib.sha256(tool.read_bytes()).hexdigest())
            digest = "0123456789abcdef"

            def download(*_args, **_kwargs):
                (cache / f"{digest}.ltar").write_bytes(b"archive")
                return subprocess.CompletedProcess([], 0, "", "")

            with mock.patch("scripts.render_challenge.sandboxed_run", side_effect=download):
                downloaded, size = download_mathlib_cache(
                    {digest},
                    cache,
                    trusted_work=root,
                    environment={"HOME": str(root), "TMPDIR": str(root)},
                    curl=Path("/usr/bin/curl"),
                    env_tool=Path("/usr/bin/env"),
                    executable_paths=[],
                    tools={},
                    preserved_tool=prepared,
                )

            self.assertEqual((downloaded, size), (1, len(b"archive")))
            self.assertEqual((cache / "leantar-0.1.16").read_bytes(), b"validated tool")

    def write_manifest(self, root: Path, packages: list[dict[str, object]]) -> None:
        (root / "lake-manifest.json").write_text(
            json.dumps({"version": "1.2.0", "packages": packages}),
            encoding="utf-8",
        )

    def initialize_proofwidgets_source(
        self, root: Path, lakefile: str, *, tracked_widgets: bool
    ) -> Path:
        package = root / "proofwidgets"
        package.mkdir()
        (package / "lakefile.lean").write_text(lakefile, encoding="utf-8")
        if tracked_widgets:
            widgets = package / "widget" / "js"
            widgets.mkdir(parents=True)
            (widgets / "index.js").write_text("export const proofwidgets = true;\n")
        subprocess.run(["git", "init", "--quiet", str(package)], check=True)
        subprocess.run(["git", "-C", str(package), "add", "--all"], check=True)
        return package

    def test_proofwidgets_layout_recognizes_the_legacy_release_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = self.initialize_proofwidgets_source(
                root,
                '''import Lake
package proofwidgets where
  preferReleaseBuild := true
  buildArchive? := "ProofWidgets4.tar.gz"
  releaseRepo := "https://github.com/leanprover-community/ProofWidgets4"
''',
                tracked_widgets=False,
            )

            self.assertEqual(
                proofwidgets_source_layout(
                    package,
                    git=Path(shutil.which("git") or "git"),
                    environment=os.environ.copy(),
                ),
                "legacy",
            )

    def test_proofwidgets_layout_recognizes_tracked_modern_widgets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = self.initialize_proofwidgets_source(
                root,
                "import Lake\npackage proofwidgets where\n",
                tracked_widgets=True,
            )

            self.assertEqual(
                proofwidgets_source_layout(
                    package,
                    git=Path(shutil.which("git") or "git"),
                    environment=os.environ.copy(),
                ),
                "modern",
            )

    def test_proofwidgets_layout_rejects_a_mixed_release_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = self.initialize_proofwidgets_source(
                root,
                '''import Lake
package proofwidgets where
  preferReleaseBuild := true
  buildArchive? := "ProofWidgets4.tar.gz"
''',
                tracked_widgets=False,
            )

            with self.assertRaisesRegex(VerificationError, "incomplete legacy"):
                proofwidgets_source_layout(
                    package,
                    git=Path(shutil.which("git") or "git"),
                    environment=os.environ.copy(),
                )

    def test_legacy_proofwidgets_release_is_staged_from_mathlibs_exact_pin(self):
        revision = "1" * 40
        mathlib_revision = "2" * 40
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            workspace = checkout / "project"
            package_root = workspace / ".lake" / "packages"
            proofwidgets = package_root / "proofwidgets"
            mathlib = package_root / "mathlib"
            proofwidgets.mkdir(parents=True)
            mathlib.mkdir()
            self.write_manifest(
                workspace,
                [
                    {
                        "name": "mathlib",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/mathlib4",
                        "rev": mathlib_revision,
                    },
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": revision,
                    },
                ],
            )
            self.write_manifest(
                mathlib,
                [
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": revision,
                    }
                ],
            )

            def stage(*_args, **kwargs):
                source = kwargs["destination"]
                root_package = source / ".lake" / "packages" / "proofwidgets"
                lake_root = root_package / ".lake"
                (lake_root / "config").mkdir(parents=True)
                (lake_root / "build" / "js").mkdir(parents=True)
                return types.SimpleNamespace(
                    source=source,
                    root_package=root_package,
                    lake_roots=(lake_root,),
                    source_snapshots=(),
                )

            def promotions(_workspace, staged, **_kwargs):
                staged_build = staged / ".lake/packages/proofwidgets/.lake/build"
                canonical_build = proofwidgets / ".lake/build"
                return (
                    types.SimpleNamespace(
                        name="proofwidgets",
                        staged_build=staged_build,
                        canonical_build=canonical_build,
                        metadata=(
                            (
                                staged_build.parent / "ProofWidgets4.tar.gz",
                                canonical_build.parent / "ProofWidgets4.tar.gz",
                            ),
                            (
                                staged_build.parent / "ProofWidgets4.tar.gz.trace",
                                canonical_build.parent / "ProofWidgets4.tar.gz.trace",
                            ),
                        ),
                    ),
                )

            with (
                mock.patch(
                    "scripts.render_challenge.validate_materialized_git_package"
                ) as validate_checkout,
                mock.patch(
                    "scripts.render_challenge.proofwidgets_source_layout",
                    return_value="legacy",
                ),
                mock.patch("scripts.render_challenge.reset_trusted_lake_state") as reset,
                mock.patch(
                    "scripts.render_challenge.system_readable_paths",
                    return_value=[Path("/system/certificates")],
                ),
                mock.patch(
                    "scripts.render_challenge.stage_trusted_closure", side_effect=stage
                ) as stage_closure,
                mock.patch("scripts.render_challenge.sandboxed_run") as sandbox,
                mock.patch(
                    "scripts.render_challenge.validate_trusted_source_snapshots"
                ) as validate_sources,
                mock.patch(
                    "scripts.render_challenge.validate_staged_lake_promotions",
                    side_effect=promotions,
                ),
                mock.patch("scripts.render_challenge.promote_staged_lake_state") as promote,
            ):
                layout = stage_legacy_proofwidgets_release(
                    workspace,
                    checkout=checkout,
                    environment={"HOME": str(workspace), "TMPDIR": str(workspace)},
                    lake=Path("/tools/lake"),
                    git=Path("/tools/git"),
                    executable_paths=[],
                    tools={},
                )

        self.assertEqual(layout, "legacy")
        self.assertEqual(validate_checkout.call_count, 2)
        reset.assert_called_once()
        self.assertEqual(stage_closure.call_args.kwargs["closure"], {"proofwidgets"})
        self.assertEqual(stage_closure.call_args.kwargs["root_name"], "proofwidgets")
        self.assertEqual(
            sandbox.call_args.args[0],
            ["/tools/lake", "build", "proofwidgets:release"],
        )
        self.assertTrue(sandbox.call_args.kwargs["unrestricted_network"])
        self.assertIn(
            Path("/system/certificates"), sandbox.call_args.kwargs["readable_paths"]
        )
        validate_sources.assert_called_once_with(())
        promote.assert_called_once()

    def test_legacy_proofwidgets_must_match_mathlibs_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            workspace = checkout / "project"
            package_root = workspace / ".lake" / "packages"
            proofwidgets = package_root / "proofwidgets"
            mathlib = package_root / "mathlib"
            proofwidgets.mkdir(parents=True)
            mathlib.mkdir()
            self.write_manifest(
                workspace,
                [
                    {
                        "name": "mathlib",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/mathlib4",
                        "rev": "2" * 40,
                    },
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": "1" * 40,
                    },
                ],
            )
            self.write_manifest(
                mathlib,
                [
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": "3" * 40,
                    }
                ],
            )
            with (
                mock.patch("scripts.render_challenge.validate_materialized_git_package"),
                mock.patch(
                    "scripts.render_challenge.proofwidgets_source_layout",
                    return_value="legacy",
                ),
                mock.patch("scripts.render_challenge.sandboxed_run") as sandbox,
            ):
                with self.assertRaisesRegex(VerificationError, "authenticated Mathlib"):
                    stage_legacy_proofwidgets_release(
                        workspace,
                        checkout=checkout,
                        environment={},
                        lake=Path("/tools/lake"),
                        git=Path("/tools/git"),
                        executable_paths=[],
                        tools={},
                    )
        sandbox.assert_not_called()

    def test_a_project_without_proofwidgets_grants_no_build_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(root, [])

            self.assertEqual(prepare_build_metadata_files(root), ())

    def test_proofwidgets_build_sidecars_are_created_and_granted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(
                root,
                [
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": "0" * 40,
                    }
                ],
            )
            package = root / ".lake" / "packages" / "proofwidgets" / "widget" / "js"
            package.mkdir(parents=True)

            granted = prepare_build_metadata_files(root)

            self.assertEqual(
                granted,
                (
                    (root / ".lake/packages/proofwidgets/widget/package-lock.json.hash").resolve(),
                    (root / ".lake/packages/proofwidgets/widget/js/lake.trace.hash").resolve(),
                ),
            )
            for path in granted:
                self.assertEqual(path.read_bytes(), b"")

    def test_legacy_proofwidgets_grants_only_the_lockfile_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(
                root,
                [
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/leanprover-community/ProofWidgets4",
                        "rev": "0" * 40,
                    }
                ],
            )
            (root / ".lake/packages/proofwidgets/widget").mkdir(parents=True)

            granted = prepare_build_metadata_files(root, "legacy")

            self.assertEqual(
                granted,
                (
                    (
                        root
                        / ".lake/packages/proofwidgets/widget/package-lock.json.hash"
                    ).resolve(),
                ),
            )

    def test_an_impostor_proofwidgets_package_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(
                root,
                [
                    {
                        "name": "proofwidgets",
                        "type": "git",
                        "url": "https://github.com/attacker/ProofWidgets4",
                        "rev": "0" * 40,
                    }
                ],
            )

            with self.assertRaises(VerificationError) as raised:
                prepare_build_metadata_files(root)

        self.assertIn("canonical pinned ProofWidgets", str(raised.exception))

    def renderer_probe_paths(self, root: Path) -> dict[str, Path]:
        """Lay out the probe set the renderer's confinement call owns."""
        writable = root / "writable"
        writable.mkdir()
        workspace = root / "workspace"
        workspace.mkdir()
        challenge = workspace / "Challenge.lean"
        challenge.write_text("theorem probe : True := by trivial\n")
        return {
            "writable": writable,
            "readable": workspace,
            "positive_read": challenge,
            "write_denied": root / "render-write-denial-probe",
            "read_denied": root / "render-read-denial-probe",
            "allowed": writable / ".palomar-write-probe",
        }

    def run_renderer_confinement(self, paths: dict[str, Path]) -> None:
        verify_sandbox_confinement(
            paths["write_denied"],
            paths["read_denied"],
            positive_read=paths["positive_read"],
            python=Path(sys.executable),
            touch=Path("/usr/bin/touch"),
            cwd=paths["readable"],
            environment={},
            writable_directories=[paths["writable"]],
            readable_paths=[paths["readable"]],
            executable_paths=[],
            tools={},
        )

    def test_renderer_confinement_cleans_probe_artifacts_on_runner_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.renderer_probe_paths(Path(directory))

            def fail_after_creation(command, **_kwargs):
                path = Path(command[-1])
                path.touch()
                if path == paths["allowed"]:
                    return subprocess.CompletedProcess(command, 0, "", "")
                raise VerificationError("renderer probe runner failed")

            with (
                mock.patch(
                    "scripts.verify_submission.sandboxed_run",
                    side_effect=fail_after_creation,
                ),
                self.assertRaisesRegex(
                    VerificationError, "renderer probe runner failed"
                ),
            ):
                self.run_renderer_confinement(paths)

            for name in ("allowed", "write_denied", "read_denied"):
                self.assertFalse(paths[name].exists(), name)

    def test_renderer_confinement_rejects_a_created_denied_write(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.renderer_probe_paths(Path(directory))

            def escape_write(command, **_kwargs):
                path = Path(command[-1])
                path.touch()
                return subprocess.CompletedProcess(
                    command,
                    0 if path == paths["allowed"] or "palomar-host-canary" in path.name else 1,
                    "",
                    "",
                )

            with (
                mock.patch(
                    "scripts.verify_submission.sandboxed_run",
                    side_effect=escape_write,
                ),
                self.assertRaisesRegex(
                    VerificationError,
                    "outer sandbox write policy was not enforced",
                ),
            ):
                self.run_renderer_confinement(paths)

            for name in ("allowed", "write_denied", "read_denied"):
                self.assertFalse(paths[name].exists(), name)

    def test_renderer_confinement_rejects_a_readable_denial_probe(self):
        # The control the render path did not have: a boundary that permits
        # every write it should and still reads outside its allowlist.
        with tempfile.TemporaryDirectory() as directory:
            paths = self.renderer_probe_paths(Path(directory))

            def permit_every_read(command, **_kwargs):
                path = Path(command[-1])
                if path == paths["allowed"] or "palomar-host-canary" in path.name:
                    path.touch()
                    return subprocess.CompletedProcess(command, 0, "", "")
                if path == paths["write_denied"]:
                    return subprocess.CompletedProcess(command, 1, "", "denied")
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                mock.patch(
                    "scripts.verify_submission.sandboxed_run",
                    side_effect=permit_every_read,
                ),
                self.assertRaisesRegex(
                    VerificationError, "outer sandbox read policy was not enforced"
                ),
            ):
                self.run_renderer_confinement(paths)

            for name in ("allowed", "write_denied", "read_denied"):
                self.assertFalse(paths[name].exists(), name)

    def test_renderer_confinement_rejects_reachable_outbound_network(self):
        # The renderer's confined phases are all network-disabled: only
        # trusted curl runs with egress, under the network-enabled policy.
        with tempfile.TemporaryDirectory() as directory:
            paths = self.renderer_probe_paths(Path(directory))

            def permit_network(command, **_kwargs):
                path = Path(command[-1])
                if path == paths["allowed"] or "palomar-host-canary" in path.name:
                    path.touch()
                    return subprocess.CompletedProcess(command, 0, "", "")
                if path in {paths["write_denied"], paths["read_denied"]} or str(
                    path
                ).startswith("/proc/"):
                    return subprocess.CompletedProcess(command, 1, "", "denied")
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                mock.patch(
                    "scripts.verify_submission.sandboxed_run",
                    side_effect=permit_network,
                ),
                self.assertRaisesRegex(
                    VerificationError,
                    "normal sandbox phase unexpectedly reached the network",
                ),
            ):
                self.run_renderer_confinement(paths)

            for name in ("allowed", "write_denied", "read_denied"):
                self.assertFalse(paths[name].exists(), name)

    def test_renderer_confinement_rejects_a_sibling_process_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.renderer_probe_paths(Path(directory))

            def permit_proc(command, **_kwargs):
                path = Path(command[-1])
                if path == paths["allowed"] or "palomar-host-canary" in path.name:
                    path.touch()
                    return subprocess.CompletedProcess(command, 0, "", "")
                if path in {paths["write_denied"], paths["read_denied"]}:
                    return subprocess.CompletedProcess(command, 1, "", "denied")
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                mock.patch(
                    "scripts.verify_submission.sandboxed_run",
                    side_effect=permit_proc,
                ),
                self.assertRaisesRegex(
                    VerificationError,
                    "outer sandbox exposed another process environment",
                ),
            ):
                self.run_renderer_confinement(paths)

            for name in ("allowed", "write_denied", "read_denied"):
                self.assertFalse(paths[name].exists(), name)

    def test_workspace_uses_accepted_paths_without_touching_fixed_name_decoys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            project = source / "project"
            accepted = project / "accepted"
            accepted.mkdir(parents=True)
            challenge = accepted / "Task.lean"
            solution = accepted / "Answer.lean"
            comparator = accepted / "settings.json"
            challenge.write_bytes(b"accepted challenge")
            solution.write_bytes(b"accepted solution")
            comparator.write_text(
                json.dumps(
                    {
                        "challenge_module": "accepted.Task",
                        "solution_module": "accepted.Answer",
                        "theorem_names": ["accepted.headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                )
            )
            (source / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
            (source / "lean/bridge").mkdir(parents=True)
            (project / "lake-manifest.json").write_text(json.dumps({
                "version": "1.2.0", "packages": [{
                    "name": "Bridge", "type": "path", "dir": "../lean/bridge",
                    "inherited": False,
                }],
            }))

            external = root / "external"
            external.write_bytes(b"do not replace")
            (project / "Challenge.lean").symlink_to(external)
            external_comparator = root / "external-comparator"
            external_comparator.write_bytes(b"also do not replace")
            (project / "comparator.json").symlink_to(external_comparator)
            hostile_solution = project / "Solution.lean"
            hostile_solution.mkdir()
            (hostile_solution / "payload").write_bytes(b"hostile directory")

            work = root / "work"
            work.mkdir()
            workspace = root / "workspace"
            accepted_paths = AcceptedRenderPaths(
                project_path="project",
                challenge_path="project/accepted/Task.lean",
                solution_path="project/accepted/Answer.lean",
                comparator_config_path="project/accepted/settings.json",
                lakefile_path="project/lakefile.toml",
                lean_toolchain_path="lean-toolchain",
            )

            def clone_verso(_url, _commit, destination):
                destination.mkdir()
                (destination / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.35.0-rc2\n"
                )
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"version": "1.2.0", "packages": []})
                )

            with mock.patch("scripts.render_challenge.clone_commit", side_effect=clone_verso):
                render_workspace = prepare_workspace(
                    source, workspace, "3" * 40, work, accepted_paths
                )

            self.assertEqual(external.read_bytes(), b"do not replace")
            self.assertEqual(external_comparator.read_bytes(), b"also do not replace")
            self.assertTrue((render_workspace.project / "Challenge.lean").is_symlink())
            self.assertTrue((render_workspace.project / "comparator.json").is_symlink())
            self.assertTrue((render_workspace.project / "Solution.lean").is_dir())
            self.assertEqual(
                render_workspace.challenge.read_bytes(), b"accepted challenge"
            )
            self.assertEqual(render_workspace.solution.read_bytes(), b"accepted solution")
            self.assertEqual(render_workspace.comparator.read_bytes(), comparator.read_bytes())
            self.assertEqual(render_workspace.challenge_module, "accepted.Task")
            merged = json.loads((render_workspace.project / "lake-manifest.json").read_text())
            local = next(p for p in merged["packages"] if p["name"] == "Bridge")
            self.assertEqual(local["dir"], "../lean/bridge")
            self.assertTrue((render_workspace.project / local["dir"]).is_dir())
            self.assertIn('path = "../lean/bridge"',
                          (render_workspace.project / "lakefile.toml").read_text())

    def test_workspace_preserves_nested_module_identity_and_private_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            project = source / "project"
            module_dir = project / "src" / "Audit"
            module_dir.mkdir(parents=True)
            challenge = module_dir / "Task.lean"
            challenge.write_text(
                """namespace Audit.Task
private theorem modulePrivate : True := by trivial
theorem headline : True := modulePrivate
end Audit.Task
""",
                encoding="utf-8",
            )
            solution = module_dir / "Answer.lean"
            solution.write_text(
                "namespace Audit.Task\ntheorem headline : True := by trivial\nend Audit.Task\n",
                encoding="utf-8",
            )
            comparator = project / "settings.json"
            comparator.write_text(
                json.dumps(
                    {
                        "challenge_module": "Audit.Task",
                        "solution_module": "Audit.Answer",
                        "theorem_names": ["Audit.Task.headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                ),
                encoding="utf-8",
            )
            (project / "lake-manifest.json").write_text(
                json.dumps({"version": "1.2.0", "packages": []})
            )
            (source / "lean-toolchain").write_text(
                "leanprover/lean4:v4.35.0-rc2\n"
            )
            work = root / "work"
            work.mkdir()

            def clone_verso(_url, _commit, destination):
                destination.mkdir()
                (destination / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.35.0-rc2\n"
                )
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"version": "1.2.0", "packages": []})
                )

            with mock.patch(
                "scripts.render_challenge.clone_commit", side_effect=clone_verso
            ):
                render_workspace = prepare_workspace(
                    source,
                    root / "workspace",
                    "3" * 40,
                    work,
                    AcceptedRenderPaths(
                        project_path="project",
                        challenge_path="project/src/Audit/Task.lean",
                        solution_path="project/src/Audit/Answer.lean",
                        comparator_config_path="project/settings.json",
                        lakefile_path="project/lakefile.toml",
                        lean_toolchain_path="lean-toolchain",
                    ),
                )

            self.assertEqual(render_workspace.challenge_module, "Audit.Task")
            self.assertEqual(
                render_workspace.challenge.relative_to(render_workspace.project).as_posix(),
                "src/Audit/Task.lean",
            )
            self.assertIn("private theorem modulePrivate", render_workspace.challenge.read_text())
            self.assertFalse((render_workspace.project / "Challenge.lean").exists())
            lakefile = (render_workspace.project / "lakefile.toml").read_text()
            self.assertIn('srcDir = "src"', lakefile)
            self.assertIn('roots = ["Audit.Task"]', lakefile)

    def test_workspace_revalidates_source_project_symlink_components(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            real_project = source / "real" / "project"
            real_project.mkdir(parents=True)
            (source / "linked").symlink_to(source / "real", target_is_directory=True)
            work = root / "work"
            work.mkdir()

            with self.assertRaisesRegex(
                VerificationError, "render project_path contains a symlinked path component"
            ):
                prepare_workspace(
                    source,
                    root / "workspace",
                    "3" * 40,
                    work,
                    AcceptedRenderPaths(
                        project_path="linked/project",
                        challenge_path="linked/project/Challenge.lean",
                        solution_path="linked/project/Solution.lean",
                        comparator_config_path="linked/project/comparator.json",
                        lakefile_path="linked/project/lakefile.toml",
                        lean_toolchain_path="lean-toolchain",
                    ),
                )

    def test_workspace_revalidates_project_components_after_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            project = source / "nested" / "project"
            project.mkdir(parents=True)
            (project / "Challenge.lean").write_text("theorem challenge : True := by trivial\n")
            (project / "Solution.lean").write_text("theorem challenge : True := by trivial\n")
            (project / "comparator.json").write_text(
                json.dumps(
                    {
                        "challenge_module": "Challenge",
                        "solution_module": "Solution",
                        "theorem_names": ["challenge"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                )
            )
            (project / "lake-manifest.json").write_text(
                json.dumps({"version": "1.2.0", "packages": []})
            )
            (source / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
            work = root / "work"
            work.mkdir()
            workspace = root / "workspace"
            accepted_paths = AcceptedRenderPaths(
                project_path="nested/project",
                challenge_path="nested/project/Challenge.lean",
                solution_path="nested/project/Solution.lean",
                comparator_config_path="nested/project/comparator.json",
                lakefile_path="nested/project/lakefile.toml",
                lean_toolchain_path="lean-toolchain",
            )

            def clone_verso(_url, _commit, destination):
                destination.mkdir()
                (destination / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.35.0-rc2\n"
                )
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"version": "1.2.0", "packages": []})
                )

            real_copytree = shutil.copytree

            def copy_with_workspace_symlink(*args, **kwargs):
                # Restore the real module attribute during recursion: patching the
                # renderer's imported module also patches shutil.copytree itself.
                with mock.patch("shutil.copytree", real_copytree):
                    result = real_copytree(*args, **kwargs)
                nested = workspace / "nested"
                relocated = workspace / "relocated"
                nested.rename(relocated)
                nested.symlink_to(relocated.name, target_is_directory=True)
                return result

            with (
                mock.patch(
                    "scripts.render_challenge.clone_commit", side_effect=clone_verso
                ),
                mock.patch(
                    "scripts.render_challenge.shutil.copytree",
                    side_effect=copy_with_workspace_symlink,
                ),
                self.assertRaisesRegex(
                    VerificationError,
                    "render workspace project_path contains a symlinked path component",
                ),
            ):
                prepare_workspace(source, workspace, "3" * 40, work, accepted_paths)

    def test_prepare_binds_a_nested_project_and_configured_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "template"
            project = template / "examples" / "headline"
            sources = project / "Audit"
            sources.mkdir(parents=True)
            challenge = sources / "Task.lean"
            challenge.write_text("theorem headline : True := by trivial\n", encoding="utf-8")
            (sources / "Answer.lean").write_text(
                "theorem headline : True := by trivial\n", encoding="utf-8"
            )
            (project / "settings.json").write_text(
                json.dumps(
                    {
                        "challenge_module": "Audit.Task",
                        "solution_module": "Audit.Answer",
                        "theorem_names": ["headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                ),
                encoding="utf-8",
            )
            (project / "lakefile.toml").write_text(
                'name = "headline"\n[[lean_lib]]\nname = "Audit"\n', encoding="utf-8"
            )
            (template / "lean-toolchain").write_text(
                "leanprover/lean4:v4.35.0-rc2\n", encoding="utf-8"
            )
            output = root / "report.json"
            args = argparse.Namespace(
                repository="example/project",
                commit="1" * 40,
                challenge_sha256=hashlib.sha256(challenge.read_bytes()).hexdigest(),
                project_path="examples/headline",
                challenge_path="examples/headline/Audit/Task.lean",
                solution_path="examples/headline/Audit/Answer.lean",
                comparator_config_path="examples/headline/settings.json",
                lakefile_path="examples/headline/lakefile.toml",
                lean_toolchain_path="lean-toolchain",
                work_dir=str(root / "work"),
                output=str(output),
            )

            with mock.patch(
                "scripts.render_challenge.clone_commit",
                side_effect=lambda _url, _commit, destination: shutil.copytree(
                    template, destination
                ),
            ):
                self.assertEqual(prepare(args), 0)

            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["schema_version"], 3)
            self.assertEqual(report["status"], "pending")
            self.assertEqual(
                report["source"],
                {
                    "repository": "example/project",
                    "repository_url": "https://github.com/example/project",
                    "commit": "1" * 40,
                    "challenge_sha256": args.challenge_sha256,
                    "project_path": "examples/headline",
                    "challenge_path": "examples/headline/Audit/Task.lean",
                    "solution_path": "examples/headline/Audit/Answer.lean",
                    "comparator_config_path": "examples/headline/settings.json",
                    "lakefile_path": "examples/headline/lakefile.toml",
                    "lean_toolchain_path": "lean-toolchain",
                },
            )

    def test_prepare_refuses_an_incomplete_accepted_path_set_before_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            args = argparse.Namespace(
                repository="example/project",
                commit="1" * 40,
                challenge_sha256="2" * 64,
                project_path="",
                challenge_path="",
                solution_path="Solution.lean",
                comparator_config_path="comparator.json",
                lakefile_path="lakefile.toml",
                lean_toolchain_path="lean-toolchain",
                work_dir=str(root / "work"),
                output=str(output),
            )

            with mock.patch("scripts.render_challenge.clone_commit") as clone:
                self.assertEqual(prepare(args), 0)

            clone.assert_not_called()
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["schema_version"], 3)
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["stage"], "intake")
            self.assertIn(
                "render report source.challenge_path must be a nonempty string",
                report["errors"],
            )

    def test_prepare_preserves_an_explicit_root_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "template"
            template.mkdir()
            challenge = template / "Challenge.lean"
            challenge.write_text("theorem headline : True := by trivial\n", encoding="utf-8")
            (template / "Solution.lean").write_text(
                "theorem headline : True := by trivial\n", encoding="utf-8"
            )
            (template / "comparator.json").write_text(
                json.dumps(
                    {
                        "challenge_module": "Challenge",
                        "solution_module": "Solution",
                        "theorem_names": ["headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                ),
                encoding="utf-8",
            )
            (template / "lakefile.toml").write_text(
                'name = "headline"\n[[lean_lib]]\nname = "Headline"\n', encoding="utf-8"
            )
            (template / "lean-toolchain").write_text(
                "leanprover/lean4:v4.35.0-rc2\n", encoding="utf-8"
            )
            output = root / "report.json"
            args = argparse.Namespace(
                repository="example/project",
                commit="1" * 40,
                challenge_sha256=hashlib.sha256(challenge.read_bytes()).hexdigest(),
                project_path="",
                challenge_path="Challenge.lean",
                solution_path="Solution.lean",
                comparator_config_path="comparator.json",
                lakefile_path="lakefile.toml",
                lean_toolchain_path="lean-toolchain",
                work_dir=str(root / "work"),
                output=str(output),
            )

            with (
                mock.patch(
                    "scripts.render_challenge.clone_commit",
                    side_effect=lambda _url, _commit, destination: shutil.copytree(
                        template, destination
                    ),
                ),
                mock.patch(
                    "scripts.render_challenge.toolchain_verso_commit",
                    return_value="3" * 40,
                ),
            ):
                self.assertEqual(prepare(args), 0)

            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "pending")
            self.assertIn("project_path", report["source"])
            self.assertEqual(report["source"]["project_path"], "")

    def test_prepare_parser_requires_the_complete_path_set(self):
        command = next(
            action
            for action in parser()._actions
            if isinstance(action, argparse._SubParsersAction)
        ).choices["prepare"]
        required = {action.dest for action in command._actions if action.required}
        self.assertTrue(
            {
                "project_path",
                "challenge_path",
                "solution_path",
                "comparator_config_path",
                "lakefile_path",
                "lean_toolchain_path",
            }.issubset(required)
        )

        sanitize = next(
            action
            for action in parser()._actions
            if isinstance(action, argparse._SubParsersAction)
        ).choices["sanitize"]
        required = {action.dest for action in sanitize._actions if action.required}
        self.assertIn("challenge_module", required)
        # The header is read by the compiler, so sanitize needs the toolchain.
        self.assertIn("lean", required)

    def test_execute_marks_a_legacy_report_as_a_contract_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            output.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "pending",
                        "stage": "prepared",
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )

            result = execute(
                argparse.Namespace(work_dir=str(root / "work"), output=str(output))
            )

            self.assertEqual(result, 1)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["schema_version"], 3)
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["stage"], "contract")
            self.assertEqual(
                set(report),
                {"schema_version", "status", "stage", "errors", "prepared_at"},
            )
            self.assertIn("schema_version 3", report["errors"][0])

    def test_runtime_script_digests_match_database_contract(self):
        self.assertEqual(
            hashlib.sha256(RUNTIME_SANITIZER.encode()).hexdigest(),
            "37003e46e52ea8ca4ab4dc59e99a5fa35c4db8e029abddd7c4996df8b94815f6",
        )
        self.assertEqual(
            hashlib.sha256(VERSO_RUNTIME.encode()).hexdigest(),
            "332773edafa3ac712ec3fba31d4c6ece2339693958873a9020a9be1bddb22538",
        )
        self.assertEqual(
            hashlib.sha256(RENDER_STYLES.encode()).hexdigest(),
            "f16b4aa1e470cb136215b68cf37d60122ed4cfb3daf1ff3d761f87867a24f8d7",
        )
        self.assertEqual(
            hashlib.sha256(_injected_surface_style().encode()).hexdigest(),
            "d8ec37ef050d7574db046aa9c8ea8a7d551e85b3d074d86c0d2d55f66530f285",
        )
        page = static_html_sanitize(
            '<html><head><base href="../"></head><body></body></html>',
            "../palomar-sanitize.js", "../palomar-verso.js",
        )
        head = re.search(r"<head>.*?</head>", page, re.DOTALL)[0]
        self.assertEqual(
            hashlib.sha256(head.encode()).hexdigest(),
            "f2e330b784bd915146b05201140bd2ea9b4dae32a938a90e10c158c81d1665a1",
        )

    def test_the_renderer_prefers_the_toolchains_exact_release(self):
        """No table to keep current: first try the toolchain's own version."""
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit",
            side_effect=lambda repo, tag: f"{repo}@{tag}",
        ) as resolve:
            self.assertEqual(
                toolchain_verso_commit("leanprover/lean4:v4.35.0-rc2"),
                "leanprover/verso@v4.35.0-rc2",
            )
        self.assertEqual(resolve.call_args.args, ("leanprover/verso", "v4.35.0-rc2"))

    def test_a_stable_patch_release_falls_back_to_patch_zero(self):
        missing = VerificationError(
            "leanprover/verso has published no v4.34.2 release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
        )
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit",
            side_effect=[missing, "3" * 40],
        ) as resolve:
            self.assertEqual(
                toolchain_verso_commit("leanprover/lean4:v4.34.2"),
                "3" * 40,
            )
        self.assertEqual(
            resolve.call_args_list,
            [
                mock.call("leanprover/verso", "v4.34.2"),
                mock.call("leanprover/verso", "v4.34.0"),
            ],
        )

    def test_release_candidates_do_not_fall_back(self):
        missing = VerificationError(
            "leanprover/verso has published no v4.36.0-rc3 release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
        )
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit",
            side_effect=missing,
        ) as resolve:
            with self.assertRaises(VerificationError) as raised:
                toolchain_verso_commit("leanprover/lean4:v4.36.0-rc3")
        self.assertIs(raised.exception, missing)
        resolve.assert_called_once_with("leanprover/verso", "v4.36.0-rc3")

    def test_missing_exact_and_patch_zero_tags_report_the_release_line(self):
        exact_missing = VerificationError(
            "leanprover/verso has published no v4.34.2 release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
        )
        base_missing = VerificationError(
            "leanprover/verso has published no v4.34.0 release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
        )
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit",
            side_effect=[exact_missing, base_missing],
        ):
            with self.assertRaises(VerificationError) as raised:
                toolchain_verso_commit("leanprover/lean4:v4.34.2")
        self.assertEqual(raised.exception.code, "palomar.toolchain_release_missing")
        self.assertEqual(raised.exception.owner, "palomar")
        self.assertIn("neither v4.34.2 nor v4.34.0", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_provider_lookup_failures_do_not_trigger_a_fallback(self):
        unavailable = VerificationError(
            "could not read leanprover/verso releases",
            code="provider.release_lookup_failed",
            owner="provider",
            retryable=True,
        )
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit",
            side_effect=unavailable,
        ) as resolve:
            with self.assertRaises(VerificationError) as raised:
                toolchain_verso_commit("leanprover/lean4:v4.36.2")
        self.assertIs(raised.exception, unavailable)
        resolve.assert_called_once_with("leanprover/verso", "v4.36.2")

    def test_a_listed_toolchain_renders_with_its_pinned_fork_commit(self):
        manifest = verso_toolchains.load_manifest()
        with mock.patch("scripts.render_challenge.resolve_release_commit") as resolve:
            for tag, entry in manifest["toolchains"].items():
                with self.subTest(tag=tag):
                    commit = toolchain_verso_commit(f"leanprover/lean4:{tag}")
                    self.assertEqual(commit, entry["commit"])
                    self.assertEqual(verso_repository(commit), "PalomarRegistry/verso")
        resolve.assert_not_called()

    def test_the_releases_palomar_once_patched_have_fork_branches(self):
        """v4.35.0-rc4, v4.35.0 and v4.36.0-rc1 keep every fix they were patched with."""
        manifest = verso_toolchains.load_manifest()
        required = [fix["commit"] for fix in manifest["required_fixes"]]
        for tag in ("v4.35.0-rc4", "v4.35.0", "v4.36.0-rc1"):
            with self.subTest(tag=tag):
                self.assertEqual(manifest["toolchains"][tag]["fixes"], required)

    def test_an_unlisted_toolchain_renders_with_upstream_verso(self):
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit", return_value="3" * 40
        ) as resolve:
            self.assertEqual(toolchain_verso_commit("leanprover/lean4:v4.35.0-rc2"), "3" * 40)
        resolve.assert_called_once_with("leanprover/verso", "v4.35.0-rc2")
        self.assertEqual(verso_repository("3" * 40), "leanprover/verso")

    def test_a_patch_release_falls_back_to_its_release_lines_fork_branch(self):
        missing = VerificationError(
            "leanprover/verso has published no v4.35.1 release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
        )
        pinned = verso_toolchains.load_manifest()["toolchains"]["v4.35.0"]["commit"]
        with mock.patch(
            "scripts.render_challenge.resolve_release_commit", side_effect=[missing]
        ) as resolve:
            self.assertEqual(toolchain_verso_commit("leanprover/lean4:v4.35.1"), pinned)
        resolve.assert_called_once_with("leanprover/verso", "v4.35.1")

    def test_an_invalid_manifest_is_palomars_to_repair(self):
        with mock.patch(
            "scripts.verso_toolchains.load_manifest",
            side_effect=verso_toolchains.ManifestError("verso-toolchains.json is unreadable"),
        ):
            with self.assertRaises(VerificationError) as raised:
                toolchain_verso_commit("leanprover/lean4:v4.36.0")
        self.assertEqual(raised.exception.code, "palomar.verso_manifest_invalid")
        self.assertEqual(raised.exception.owner, "palomar")

    def test_a_known_verso_bug_outside_the_window_is_the_submitters(self):
        window = verso_toolchains.window_tags(verso_toolchains.load_manifest())
        outputs = (
            "error: missing data file for module Challenge.Basic",
            "uncaught exception: Duplicate document ID: \"Challenge.square\"",
        )
        # Plain upstream Verso, and a kept fork branch outside the window.
        for toolchain in ("leanprover/lean4:v4.35.0-rc2", "leanprover/lean4:v4.35.0-rc4"):
            for output in outputs:
                with self.subTest(toolchain=toolchain, output=output):
                    error = outside_window_verso_failure(toolchain, f"build log\n{output}\n")
                    self.assertIsInstance(error, SubmitterRenderError)
                    self.assertEqual(error.code, "toolchain.render_unsupported")
                    self.assertEqual(error.owner, "submitter")
                    self.assertFalse(error.retryable)
                    self.assertIn(f"Use a supported Lean version: {', '.join(window)}", str(error))
                    self.assertIn(", ".join(window), error.next_action)
                    diagnostic = render_failure_diagnostic(error, "verso-html")
                    self.assertEqual(diagnostic["owner"], "submitter")
        # Any other failure, and every failure in the window, keeps its owner.
        self.assertIsNone(outside_window_verso_failure("leanprover/lean4:v4.35.0-rc2", "error: oops"))
        for tag in window:
            with self.subTest(tag=tag):
                self.assertIsNone(
                    outside_window_verso_failure(f"leanprover/lean4:{tag}", outputs[1])
                )

    def test_execute_refuses_a_verso_commit_that_the_manifest_does_not_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            prepared = PreparedRenderReport(
                source=RenderSource(
                    repository="example/project",
                    repository_url="https://github.com/example/project",
                    commit="1" * 40,
                    challenge_sha256="2" * 64,
                    paths=AcceptedRenderPaths(
                        project_path="",
                        challenge_path="Challenge.lean",
                        solution_path="Solution.lean",
                        comparator_config_path="comparator.json",
                        lakefile_path="lakefile.toml",
                        lean_toolchain_path="lean-toolchain",
                    ),
                ),
                lean_toolchain="leanprover/lean4:v4.36.0",
                verso_commit="3" * 40,
                prepared_at="2026-12-05T00:00:00Z",
            )
            output.write_text(json.dumps(prepared.as_dict()), encoding="utf-8")
            with (
                mock.patch("scripts.render_challenge.checked_run_repository"),
                mock.patch(
                    "scripts.render_challenge.bwrap_source_tag_from_installer",
                    return_value="v0.12.0",
                ),
                mock.patch("scripts.render_challenge.prepare_workspace") as workspace,
            ):
                execute(
                    argparse.Namespace(
                        work_dir=str(root / "work"),
                        output=str(output),
                        bwrap=str(root / "bwrap"),
                        renderer_commit="4" * 40,
                        bwrap_source_tag="v0.12.0",
                        run_repository="PalomarRegistry/PalomarSubmission",
                        workflow_url="https://github.com/PalomarRegistry/PalomarSubmission/actions/runs/1",
                    )
                )
            workspace.assert_not_called()
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "error")
            self.assertIn("verso-toolchains.json pins", json.dumps(report))

    def test_verso_patch_zero_is_compatible_with_a_stable_patch_release(self):
        self.assertTrue(
            compatible_verso_toolchain(
                "leanprover/lean4:v4.36.2",
                "leanprover/lean4:v4.36.0",
            )
        )
        self.assertTrue(
            compatible_verso_toolchain(
                "leanprover/lean4:v4.36.2",
                "leanprover/lean4:v4.36.2",
            )
        )
        self.assertTrue(
            compatible_verso_toolchain(
                "leanprover/lean4:v4.36.0-rc2",
                "leanprover/lean4:v4.36.0-rc2",
            )
        )
        for verso in (
            "leanprover/lean4:v4.35.0",
            "leanprover/lean4:v4.36.1",
            "leanprover/lean4:v4.36.0-rc2",
            "leanprover/lean4:v4.37.0",
            "nightly-2026-08-01",
            "",
        ):
            with self.subTest(verso=verso):
                self.assertFalse(
                    compatible_verso_toolchain("leanprover/lean4:v4.36.2", verso)
                )

    def test_workspace_enforces_the_stable_patch_verso_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "Challenge.lean").write_text(
                "theorem headline : True := by trivial\n", encoding="utf-8"
            )
            (source / "Solution.lean").write_text(
                "theorem headline : True := by trivial\n", encoding="utf-8"
            )
            (source / "comparator.json").write_text(
                json.dumps(
                    {
                        "challenge_module": "Challenge",
                        "solution_module": "Solution",
                        "theorem_names": ["headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                ),
                encoding="utf-8",
            )
            (source / "lakefile.toml").write_text('name = "example"\n', encoding="utf-8")
            (source / "lake-manifest.json").write_text(
                json.dumps({"version": "1.2.0", "packages": []}), encoding="utf-8"
            )
            (source / "lean-toolchain").write_text(
                "leanprover/lean4:v4.36.2\n", encoding="utf-8"
            )
            work = root / "work"
            work.mkdir()

            def clone_verso(_url, _commit, destination):
                destination.mkdir()
                (destination / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.36.0\n", encoding="utf-8"
                )
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"version": "1.2.0", "packages": []}), encoding="utf-8"
                )

            with mock.patch(
                "scripts.render_challenge.clone_commit", side_effect=clone_verso
            ):
                workspace = root / "workspace"
                prepared = prepare_workspace(
                    source,
                    workspace,
                    "3" * 40,
                    work,
                    AcceptedRenderPaths(
                        project_path="",
                        challenge_path="Challenge.lean",
                        solution_path="Solution.lean",
                        comparator_config_path="comparator.json",
                        lakefile_path="lakefile.toml",
                        lean_toolchain_path="lean-toolchain",
                    ),
                )

            self.assertEqual(
                (workspace / "lean-toolchain").read_text(encoding="utf-8").strip(),
                "leanprover/lean4:v4.36.2",
            )
            manifest = json.loads((workspace / "lake-manifest.json").read_text(encoding="utf-8"))
            verso = next(package for package in manifest["packages"] if package["name"] == "verso")
            self.assertEqual(verso["rev"], "3" * 40)
            self.assertEqual(prepared.project, workspace.resolve())

            incompatible_work = root / "incompatible-work"
            incompatible_work.mkdir()

            def clone_incompatible_verso(_url, _commit, destination):
                destination.mkdir()
                (destination / "lean-toolchain").write_text(
                    "leanprover/lean4:v4.35.0\n", encoding="utf-8"
                )
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"version": "1.2.0", "packages": []}), encoding="utf-8"
                )

            with (
                mock.patch(
                    "scripts.render_challenge.clone_commit",
                    side_effect=clone_incompatible_verso,
                ),
                self.assertRaises(VerificationError) as raised,
            ):
                prepare_workspace(
                    source,
                    root / "incompatible-workspace",
                    "4" * 40,
                    incompatible_work,
                    AcceptedRenderPaths(
                        project_path="",
                        challenge_path="Challenge.lean",
                        solution_path="Solution.lean",
                        comparator_config_path="comparator.json",
                        lakefile_path="lakefile.toml",
                        lean_toolchain_path="lean-toolchain",
                    ),
                )
            self.assertEqual(raised.exception.code, "palomar.renderer_toolchain_mismatch")
            self.assertEqual(raised.exception.owner, "palomar")

    def test_a_toolchain_below_the_minimum_is_refused(self):
        with self.assertRaisesRegex(VerificationError, "older than the minimum"):
            toolchain_verso_commit("leanprover/lean4:v4.20.0")

    def test_historical_rendering_does_not_lower_the_new_submission_floor(self):
        from scripts.verify_submission import supported_toolchain

        for toolchain in ("leanprover/lean4:v4.28.0", "leanprover/lean4:v4.29.0", "leanprover/lean4:v4.30.0"):
            with self.subTest(toolchain=toolchain):
                with self.assertRaisesRegex(VerificationError, "older than the minimum"):
                    supported_toolchain(toolchain)
                with mock.patch("scripts.render_challenge.resolve_release_commit", return_value="1" * 40):
                    self.assertEqual(toolchain_verso_commit(toolchain), "1" * 40)

    def test_a_toolchain_that_is_not_a_lean_release_is_refused(self):
        for value in ("leanprover/lean4:nightly-2026-08-01", "v4.36.0", "leanprover/lean4:v4"):
            with self.subTest(value):
                with self.assertRaisesRegex(VerificationError, "unsupported Lean toolchain"):
                    toolchain_verso_commit(value)

    def test_manifest_merge_reuses_identical_dependency(self):
        shared = {
            "name": "plausible",
            "type": "git",
            "url": "https://github.com/leanprover-community/plausible",
            "rev": "1" * 40,
            "inherited": True,
        }
        merged = merge_renderer_manifest(
            {"version": "1.2.0", "packages": [shared]},
            {"version": "1.2.0", "packages": [shared]},
            "2" * 40,
        )
        names = [package["name"] for package in merged["packages"]]
        self.assertEqual(names.count("plausible"), 1)
        self.assertIn("verso", names)

    def test_manifest_merge_rejects_dependency_substitution(self):
        source = {
            "packages": [
                {
                    "name": "shared",
                    "type": "git",
                    "url": "https://github.com/example/shared",
                    "rev": "1" * 40,
                }
            ]
        }
        verso = {
            "packages": [
                {
                    "name": "shared",
                    "type": "git",
                    "url": "https://github.com/example/shared",
                    "rev": "2" * 40,
                }
            ]
        }
        with self.assertRaisesRegex(VerificationError, "conflicts"):
            merge_renderer_manifest(source, verso, "3" * 40)

    def test_nested_repository_path_packages_survive_renderer_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "hunts/ainta_seven_point/lean-four-point"
            project.mkdir(parents=True)
            packages = []
            for name, target in [("Zeta23Bridge", "lean/bridge"), ("Zeta23", "lean/vendor/zeta23")]:
                (root / target).mkdir(parents=True)
                packages.append({"name": name, "type": "path", "dir": "../../../" + target,
                                 "inherited": name == "Zeta23"})
            source = {"packages": packages}
            merged = merge_renderer_manifest(source, {"packages": []}, "3" * 40,
                                             source_project=project, source_repository=root)
            local = [p for p in merged["packages"] if p["type"] == "path"]
            self.assertEqual({p["dir"] for p in local}, {p["dir"] for p in packages})
            copied = root.parent / (root.name + "-copy")
            try:
                shutil.copytree(root, copied)
                copied_project = copied / project.relative_to(root)
                for package in local:
                    self.assertTrue((copied_project / package["dir"]).resolve().is_relative_to(copied))
                    self.assertTrue((copied_project / package["dir"]).is_dir())
            finally:
                shutil.rmtree(copied, ignore_errors=True)

    def test_renderer_path_packages_reject_repository_and_symlink_escapes(self):
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory).resolve()
            root = outer / "repo"
            project = root / "project"
            project.mkdir(parents=True)
            outside = outer / "outside"
            outside.mkdir()
            (project / "escape").symlink_to(outside, target_is_directory=True)
            for path in ["../../outside", "escape", str(outside), "missing"]:
                with self.subTest(path=path), self.assertRaises(VerificationError):
                    merge_renderer_manifest({"packages": [{"name": "bad", "type": "path", "dir": path}]},
                                            {"packages": []}, "3" * 40,
                                            source_project=project, source_repository=root)

    def test_renderer_rebases_contained_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            target = root / "library"
            target.mkdir()
            (project / "alias").symlink_to(target, target_is_directory=True)
            manifest = {"packages": [{"name": "local", "type": "path", "dir": "alias"}]}
            normalized = contained_manifest_paths(manifest, project, root)
            self.assertEqual(normalized["packages"][0]["dir"], "../library")
            self.assertEqual(manifest["packages"][0]["dir"], "alias")

    def test_manifest_merge_preserves_submitted_source_identical_plausible_pin(self):
        shared = {
            "name": "plausible",
            "type": "git",
            "url": "https://github.com/leanprover-community/plausible",
            "rev": "afc2695efcb6855264d85a45632db1ddc56c8774",
            "inputRev": "main",
            "subDir": None,
            "configFile": "lakefile.toml",
            "manifestFile": "lake-manifest.json",
            "inherited": True,
        }
        revisions = [
            "afc2695efcb6855264d85a45632db1ddc56c8774",
            "fb13df72ecefd8ddbf9291021d7f33a8673eb57b",
            "b7fb2b866d25bd937a2069931f9733197521cb27",
        ]
        for source_revision in revisions:
            for renderer_revision in revisions:
                with self.subTest(source=source_revision, renderer=renderer_revision):
                    submitted = {**shared, "rev": source_revision}
                    alternative = {**shared, "rev": renderer_revision}
                    merged = merge_renderer_manifest(
                        {"packages": [submitted]}, {"packages": [alternative]}, "3" * 40
                    )
                    actual = next(p for p in merged["packages"] if p["name"] == "plausible")
                    self.assertEqual(actual, submitted)

    def test_manifest_merge_plausible_exception_rejects_other_identity_or_layout(self):
        shared = {
            "name": "plausible",
            "type": "git",
            "url": "https://github.com/leanprover-community/plausible",
            "rev": "afc2695efcb6855264d85a45632db1ddc56c8774",
            "subDir": None,
            "configFile": "lakefile.toml",
            "manifestFile": "lake-manifest.json",
        }
        alternative = {**shared, "rev": "fb13df72ecefd8ddbf9291021d7f33a8673eb57b"}
        for field, value in (
            ("rev", "1" * 40),
            ("url", "https://github.com/example/plausible"),
            ("subDir", "other"),
            ("configFile", "other.toml"),
            ("manifestFile", "other.json"),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(VerificationError, "conflicts"):
                    merge_renderer_manifest(
                        {"packages": [shared]}, {"packages": [{**alternative, field: value}]}, "3" * 40
                    )
        with self.assertRaisesRegex(VerificationError, "conflicts"):
            merge_renderer_manifest(
                {"packages": [{**shared, "name": "other"}]},
                {"packages": [{**alternative, "name": "other"}]},
                "3" * 40,
            )

    def test_manifest_merge_plausible_exception_requires_standard_source_layout(self):
        shared = {
            "name": "plausible",
            "type": "git",
            "url": "https://github.com/leanprover-community/plausible",
            "rev": "afc2695efcb6855264d85a45632db1ddc56c8774",
            "subDir": "custom",
            "configFile": "lakefile.toml",
            "manifestFile": "lake-manifest.json",
        }
        alternative = {
            **shared,
            "rev": "fb13df72ecefd8ddbf9291021d7f33a8673eb57b",
            "subDir": None,
        }
        with self.assertRaisesRegex(VerificationError, "conflicts"):
            merge_renderer_manifest({"packages": [shared]}, {"packages": [alternative]}, "3" * 40)

    def test_challenge_manifest_excludes_proof_only_forks_without_changing_trusted_pins(self):
        def package(name, repository, rev, **extra):
            return {"name": name, "type": "git", "url": f"https://github.com/{repository}",
                    "rev": rev * 40, "subDir": None, "configFile": "lakefile.toml",
                    "manifestFile": "lake-manifest.json", "inherited": True, **extra}

        root = package("mathlib", "leanprover-community/mathlib4", "1")
        dependency = package("batteries", "leanprover-community/batteries", "2")
        fork = package("subverso", "candidate/subverso", "3", inherited=False)
        official = package("subverso", "leanprover/subverso", "4")
        source = {"packages": [root, dependency, fork]}

        def canonical_manifest(url, revision, destination):
            self.assertEqual(url, "https://github.com/leanprover-community/mathlib4")
            self.assertEqual(revision, "1" * 40)
            destination.mkdir(parents=True)
            (destination / "lake-manifest.json").write_text(json.dumps({"packages": [dependency]}))

        with tempfile.TemporaryDirectory() as raw, mock.patch(
            "scripts.render_challenge.clone_commit", side_effect=canonical_manifest
        ):
            reduced, excluded = challenge_only_manifest(source, Path(raw))
            self.assertEqual(excluded, ("subverso",))
            by_name = {entry["name"]: entry for entry in reduced["packages"]}
            self.assertEqual(by_name["batteries"], dependency)
            self.assertEqual(by_name["mathlib"], {**root, "inherited": False})
            merged = merge_renderer_manifest(reduced, {"packages": [official]}, "5" * 40)
            self.assertEqual(next(p for p in merged["packages"] if p["name"] == "subverso"), official)
            self.assertEqual(source["packages"], [root, dependency, fork])
            # A renderer conflict in the Challenge closure still blocks.
            conflicting = {**dependency, "rev": "6" * 40}
            with self.assertRaisesRegex(VerificationError, "conflicts") as error:
                merge_renderer_manifest(reduced, {"packages": [conflicting]}, "5" * 40)
            self.assertEqual(error.exception.code, "palomar.renderer_dependency_conflict")
            self.assertEqual(error.exception.owner, "palomar")
            self.assertFalse(error.exception.retryable)
            for bad in ([], [{**dependency, "rev": "6" * 40}]):
                with self.subTest(bad=bad), self.assertRaisesRegex(VerificationError, "substitutes"):
                    challenge_only_manifest({"packages": [root, fork, *bad]}, Path(raw))

    @staticmethod
    def _git_package(name, repository, rev, **extra):
        return {"name": name, "type": "git", "url": f"https://github.com/{repository}",
                "rev": rev * 40, "subDir": None, "configFile": "lakefile.toml",
                "manifestFile": "lake-manifest.json", "inherited": True, **extra}

    def test_untagged_challenge_roots_names_only_tag_refusals(self):
        from scripts import render_challenge, verify_submission

        mathlib = self._git_package("mathlib", "leanprover-community/mathlib4", "1")
        tauceti = self._git_package("TauCeti", "FormalFrontier/TauCeti", "7")
        listing = f"{'8' * 40}\trefs/tags/v4.38.0\n"
        with mock.patch(
            "scripts.verify_submission.run",
            return_value=subprocess.CompletedProcess(["git"], 0, listing, ""),
        ) as run_mock:
            self.assertEqual(
                render_challenge.untagged_challenge_roots([mathlib, tauceti]),
                frozenset({"TauCeti"}),
            )
        # One tag listing of the canonical repository, outside any checkout.
        (command,), _kwargs = run_mock.call_args
        self.assertIn("ls-remote", command)
        self.assertEqual(command[-1], "https://github.com/TauCetiProject/TauCeti")
        self.assertNotIn("-C", command)
        with mock.patch(
            "scripts.verify_submission.run",
            return_value=subprocess.CompletedProcess(["git"], 0, f"{'7' * 40}\trefs/tags/v4.38.0\n", ""),
        ):
            self.assertEqual(render_challenge.untagged_challenge_roots([mathlib, tauceti]), frozenset())
        with mock.patch("scripts.render_challenge.verify_tagged_revision") as lookup:
            self.assertEqual(render_challenge.untagged_challenge_roots([mathlib]), frozenset())
        lookup.assert_not_called()
        with (
            mock.patch(
                "scripts.render_challenge.verify_tagged_revision",
                side_effect=VerificationError("network", code="provider.github_fetch_failed"),
            ),
            self.assertRaises(VerificationError) as caught,
        ):
            render_challenge.untagged_challenge_roots([mathlib, tauceti])
        self.assertEqual(caught.exception.code, "provider.renderer_dependency_lookup_failed")
        self.assertTrue(caught.exception.retryable)
        self.assertIsInstance(verify_submission.UntaggedRevision("x"), VerificationError)

    def test_challenge_only_manifest_drops_an_untagged_root_and_its_own_closure(self):
        mathlib = self._git_package("mathlib", "leanprover-community/mathlib4", "1")
        batteries = self._git_package("batteries", "leanprover-community/batteries", "2")
        extra = self._git_package("extra", "example/extra", "3")
        tauceti = self._git_package("TauCeti", "TauCetiProject/TauCeti", "7")
        source = {"packages": [tauceti, mathlib, batteries, extra]}

        def canonical_manifest(url, _revision, destination):
            # Untagged Tau Ceti's own pins are never read.
            self.assertEqual(url, "https://github.com/leanprover-community/mathlib4")
            destination.mkdir(parents=True)
            (destination / "lake-manifest.json").write_text(json.dumps({"packages": [batteries]}))

        with tempfile.TemporaryDirectory() as raw, mock.patch(
            "scripts.render_challenge.clone_commit", side_effect=canonical_manifest
        ):
            reduced, excluded = challenge_only_manifest(
                source, Path(raw), untagged_roots=frozenset({"TauCeti"})
            )
            self.assertEqual(excluded, ("TauCeti", "extra"))
            self.assertEqual(
                [package["name"] for package in reduced["packages"]], ["batteries", "mathlib"]
            )

            def pins_tauceti(_url, _revision, destination):
                destination.mkdir(parents=True)
                (destination / "lake-manifest.json").write_text(
                    json.dumps({"packages": [batteries, tauceti]})
                )

            with (
                mock.patch("scripts.render_challenge.clone_commit", side_effect=pins_tauceti),
                self.assertRaisesRegex(VerificationError, "pins the untagged root 'TauCeti'"),
            ):
                challenge_only_manifest(source, Path(raw), untagged_roots=frozenset({"TauCeti"}))

    def test_all_inherited_manifest_does_not_require_an_untagged_root(self):
        mathlib = self._git_package("mathlib", "leanprover-community/mathlib4", "1")
        tauceti = self._git_package("TauCeti", "TauCetiProject/TauCeti", "7")
        manifest = {"packages": [mathlib, tauceti]}
        untagged = frozenset({"TauCeti"})
        lakefile = trusted_lakefile(
            manifest, "3" * 40, challenge_module="Challenge",
            challenge_source_root=PurePosixPath("."), untagged_roots=untagged,
        )
        self.assertIn('name = "mathlib"', lakefile)
        self.assertNotIn('name = "TauCeti"', lakefile)
        merged = merge_renderer_manifest(
            manifest, {"packages": []}, "3" * 40, untagged_roots=untagged
        )
        by_name = {package["name"]: package for package in merged["packages"]}
        self.assertFalse(by_name["mathlib"]["inherited"])
        self.assertTrue(by_name["TauCeti"]["inherited"])
        # A tagged Tau Ceti is still a Challenge root there.
        lakefile = trusted_lakefile(
            manifest, "3" * 40, challenge_module="Challenge",
            challenge_source_root=PurePosixPath("."),
        )
        self.assertIn('name = "TauCeti"', lakefile)

    def test_workspace_excludes_an_untagged_root_from_the_challenge_libraries(self):
        from scripts.verify_submission import UntaggedRevision

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source"
            work = root / "work"
            source.mkdir()
            work.mkdir()
            (source / "Challenge.lean").write_bytes(b"accepted Challenge bytes")
            (source / "Solution.lean").write_bytes(b"accepted Solution bytes")
            config = {"challenge_module": "Challenge", "solution_module": "Solution",
                      "theorem_names": ["headline"], "definition_names": [], "permitted_axioms": []}
            (source / "comparator.json").write_text(json.dumps(config))
            (source / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
            mathlib = self._git_package("mathlib", "leanprover-community/mathlib4", "1")
            tauceti = self._git_package("TauCeti", "TauCetiProject/TauCeti", "7")
            (source / "lake-manifest.json").write_text(json.dumps({"packages": [mathlib, tauceti]}))

            def clone(url, _revision, destination):
                destination.mkdir(parents=True)
                (destination / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
                (destination / "lake-manifest.json").write_text(json.dumps({"packages": []}))

            with (
                mock.patch("scripts.render_challenge.clone_commit", side_effect=clone),
                mock.patch(
                    "scripts.render_challenge.verify_tagged_revision",
                    side_effect=UntaggedRevision("untagged"),
                ) as lookup,
            ):
                result = prepare_workspace(
                    source, root / "workspace", "4" * 40, work,
                    AcceptedRenderPaths("", "Challenge.lean", "Solution.lean", "comparator.json",
                                        "lakefile.toml", "lean-toolchain"),
                )
            lookup.assert_called_once()
            self.assertEqual(lookup.call_args.kwargs["revision"], "7" * 40)
            lakefile = (result.project / "lakefile.toml").read_text()
            self.assertIn('name = "mathlib"', lakefile)
            self.assertNotIn('name = "TauCeti"', lakefile)

    def test_workspace_isolates_conflicting_proof_packages_and_promotes_the_challenge_root(self):
        for has_library in (True, False):
            with self.subTest(has_library=has_library), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                source = root / "source"
                work = root / "work"
                source.mkdir()
                work.mkdir()
                (source / "Challenge.lean").write_bytes(b"accepted Challenge bytes")
                (source / "Solution.lean").write_bytes(b"accepted Solution bytes")
                config = {"challenge_module": "Challenge", "solution_module": "Solution",
                          "theorem_names": ["headline"], "definition_names": [], "permitted_axioms": []}
                (source / "comparator.json").write_text(json.dumps(config))
                (source / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
                library = {"name": "mathlib", "type": "git", "rev": "1" * 40, "inherited": True,
                           "url": "https://github.com/leanprover-community/mathlib4"}
                fork = {"name": "subverso", "type": "git", "rev": "2" * 40, "inherited": False,
                        "url": "https://github.com/candidate/subverso"}
                renderer_package = {**fork, "url": "https://github.com/leanprover/subverso", "rev": "3" * 40}
                manifest = {"packages": [library, fork] if has_library else [fork]}
                original = json.dumps(manifest).encode()
                (source / "lake-manifest.json").write_bytes(original)

                def clone(url, _revision, destination, package=renderer_package):
                    destination.mkdir(parents=True)
                    (destination / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc2\n")
                    (destination / "lake-manifest.json").write_text(json.dumps({
                        "packages": [package] if url.endswith("/verso") else []
                    }))

                with mock.patch("scripts.render_challenge.clone_commit", side_effect=clone):
                    result = prepare_workspace(
                        source, root / "workspace", "4" * 40, work,
                        AcceptedRenderPaths("", "Challenge.lean", "Solution.lean", "comparator.json",
                                            "lakefile.toml", "lean-toolchain"),
                    )
                self.assertEqual(result.excluded_proof_packages, ("subverso",))
                for filename in ("Challenge.lean", "Solution.lean", "comparator.json"):
                    self.assertEqual(
                        (result.project / filename).read_bytes(), (source / filename).read_bytes()
                    )
                self.assertEqual((source / "lake-manifest.json").read_bytes(), original)
                lakefile = (result.project / "lakefile.toml").read_text()
                self.assertNotIn("candidate/subverso", lakefile)
                self.assertEqual('name = "mathlib"' in lakefile, has_library)

    def test_trusted_lakefile_uses_only_direct_exact_dependencies(self):
        manifest = {
            "packages": [
                {
                    "name": "direct",
                    "type": "git",
                    "url": "https://github.com/example/direct",
                    "rev": "1" * 40,
                    "inherited": False,
                },
                {
                    "name": "transitive",
                    "type": "git",
                    "url": "https://github.com/example/transitive",
                    "rev": "2" * 40,
                    "inherited": True,
                },
            ]
        }
        lakefile = trusted_lakefile(
            manifest,
            "3" * 40,
            challenge_module="Audit.Task",
            challenge_source_root=PurePosixPath("src"),
        )
        self.assertIn('name = "direct"', lakefile)
        self.assertNotIn('name = "transitive"', lakefile)
        self.assertIn('name = "verso"', lakefile)
        self.assertIn('name = "Challenge"', lakefile)
        self.assertIn('srcDir = "src"', lakefile)
        self.assertIn('roots = ["Audit.Task"]', lakefile)

    def test_all_inherited_manifest_still_requires_its_challenge_roots(self):
        # A manifest copied from a dependency marks Mathlib inherited although
        # the submitted lakefile requires it; the render must still require it.
        mathlib = {
            "name": "mathlib",
            "type": "git",
            "url": "https://github.com/leanprover-community/mathlib4",
            "rev": "1" * 40,
            "inherited": True,
        }
        transitive = {
            "name": "transitive",
            "type": "git",
            "url": "https://github.com/example/transitive",
            "rev": "2" * 40,
            "inherited": True,
        }
        manifest = {"packages": [mathlib, transitive]}
        lakefile = trusted_lakefile(
            manifest,
            "3" * 40,
            challenge_module="Challenge",
            challenge_source_root=PurePosixPath("."),
        )
        self.assertIn('name = "mathlib"', lakefile)
        self.assertNotIn('name = "transitive"', lakefile)
        merged = merge_renderer_manifest(manifest, {"packages": []}, "3" * 40)
        by_name = {package["name"]: package for package in merged["packages"]}
        self.assertFalse(by_name["mathlib"]["inherited"])
        self.assertTrue(by_name["transitive"]["inherited"])

    def test_lake_escaped_package_names_are_accepted(self):
        escaped = "\u00abmy-package\u00bb"
        source = {
            "packages": [
                {
                    "name": escaped,
                    "type": "git",
                    "url": "https://github.com/example/my-package",
                    "rev": "1" * 40,
                    "inherited": False,
                }
            ]
        }
        lakefile = trusted_lakefile(
            source,
            "3" * 40,
            challenge_module="Audit.Task",
            challenge_source_root=PurePosixPath("src"),
        )
        self.assertIn(f'name = "{escaped}"', lakefile)

        merged = merge_renderer_manifest(source, {"packages": []}, "3" * 40)
        names = [package["name"] for package in merged["packages"]]
        # Lake rejects the unescaped spelling, so the merged manifest keeps it.
        self.assertIn(escaped, names)

        literal_dotted = {**source["packages"][0], "name": "\u00aba.b\u00bb"}
        dotted_lakefile = trusted_lakefile(
            {"packages": [literal_dotted]},
            "3" * 40,
            challenge_module="Audit.Task",
            challenge_source_root=PurePosixPath("src"),
        )
        self.assertIn('name = "\u00aba.b\u00bb"', dotted_lakefile)

    def test_static_html_gets_csp_and_runtime_sanitizer(self):
        html = """<!doctype html><html><head><base href="../">
<meta http-equiv="refresh" content="0;url=https://attacker.example/refresh">
<script src="marked.js"></script><script>window.safe = true;</script>
</head><body><a href="https://attacker.example/">leave</a><a href="data:text/html,bad">data</a>
<img src="javascript:bad" onerror="steal()"></body></html>"""
        sanitized = static_html_sanitize(
            html, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        self.assertIn("Content-Security-Policy", sanitized)
        self.assertIn("../palomar-sanitize.js", sanitized)
        self.assertIn("../palomar-verso.js", sanitized)
        self.assertNotIn("window.safe", sanitized)
        self.assertNotIn("marked.js", sanitized)
        self.assertNotIn("onerror", sanitized)
        self.assertNotIn("javascript:bad", sanitized)
        self.assertNotIn("attacker.example", sanitized)
        self.assertNotIn("http-equiv=\"refresh\"", sanitized.lower())
        self.assertNotIn("data:text/html", sanitized)

    def test_static_html_strips_slash_separated_handlers_and_rejects_unclosed_scripts(self):
        html = """<html><head><base href="../"></head><body>
<a href="#"/onclick="alert(1)">safe</a>
</body></html>"""
        sanitized = static_html_sanitize(
            html, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        self.assertNotIn("onclick", sanitized.lower())
        self.assertEqual(sanitized.lower().count("<script"), 2)
        with self.assertRaisesRegex(VerificationError, "incomplete markup"):
            static_html_sanitize(
                """<html><head><base href="../"></head><body>
<script src="https://attacker.invalid/payload.js">
</body></html>""",
                "../palomar-sanitize.js",
                "../palomar-verso.js",
            )

    def test_static_html_rewrites_unquoted_urls(self):
        html = """<html><head><base href="../"></head><body>
<a href=javascript:alert(1)>bad</a><img src=asset.png>
</body></html>"""
        sanitized = static_html_sanitize(
            html, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        self.assertIn('href="#"', sanitized)
        self.assertIn('src="../asset.png"', sanitized)
        self.assertNotIn("javascript:", sanitized)

    def test_static_html_rewrites_namespaced_urls_and_rejects_incomplete_markup(self):
        html_text = (
            '<html><head><base href="../"></head><body>'
            '<a xlink:href="javascript:bad">bad</a></body></html>'
        )
        sanitized = static_html_sanitize(
            html_text, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        self.assertIn('xlink:href="#"', sanitized)
        self.assertNotIn("javascript:bad", sanitized)
        with self.assertRaisesRegex(VerificationError, "incomplete markup"):
            static_html_sanitize(
                '<html><head><base href="../"></head><body><',
                "../palomar-sanitize.js",
                "../palomar-verso.js",
            )

    def test_static_html_places_csp_before_scripts(self):
        html = '<html><head><base href="../"></head><body></body></html>'
        sanitized = static_html_sanitize(
            html, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        head = sanitized[sanitized.index("<head>") : sanitized.index("</head>")]
        self.assertLess(head.index("Content-Security-Policy"), head.index("<script"))

    def test_static_html_does_not_strip_words_that_resemble_attribute_names(self):
        html = (
            '<html><head><base href="../"></head><body>'
            '<p>one only once target action ping</p></body></html>'
        )
        sanitized = static_html_sanitize(
            html, "../palomar-sanitize.js", "../palomar-verso.js"
        )
        self.assertIn("one only once target action ping", sanitized)

    def test_static_html_keeps_only_the_verso_indent_inline_style(self):
        body = "".join(
            f'<div data-case="{index}" style="{html.escape(value, quote=True)}">x</div>'
            for index, (value, _keep) in enumerate(INLINE_STYLE_CASES)
        )
        sanitized = static_html_sanitize(
            f'<html><head><base href="../"></head><body>{body}'
            '<div id="bare" style>x</div>'
            '<div id="shouted" STYLE="position: fixed">x</div>'
            "</body></html>",
            "../palomar-sanitize.js",
            "../palomar-verso.js",
        )
        for index, (value, keep) in enumerate(INLINE_STYLE_CASES):
            element = re.search(rf'<div data-case="{index}"([^>]*)>', sanitized)
            self.assertIsNotNone(element, f"case {index} lost its element")
            attributes = element.group(1)
            self.assertEqual("style=" in attributes, keep, f"case {index}: {value!r}")
            if keep:
                self.assertIn(f'style="{html.escape(value, quote=True)}"', attributes)
        self.assertIn('<div id="bare">', sanitized)
        self.assertIn('<div id="shouted">', sanitized)
        self.assertNotIn("position", sanitized)

    def _sanitize_body(self, body: str) -> str:
        sanitized = static_html_sanitize(
            f'<html><head><base href="../"></head><body>{body}</body></html>',
            "../palomar-sanitize.js",
            "../palomar-verso.js",
        )
        # The renderer's own stylesheet mentions several of the words these
        # tests look for, so read only the part the submission wrote.
        return sanitized[sanitized.index("<body") :]

    def test_static_html_drops_drawing_subtrees(self):
        body = self._sanitize_body(
            '<svg width="1" height="1" overflow="visible">'
            '<rect x="-10000" y="-10000" width="20000" height="20000" fill="white"'
            ' pointer-events="all"/></svg>'
            '<svg><svg></svg><circle r="9999"/></svg>'
            "<math><mtext>covered</mtext></math>"
            '<dialog open><p>sign in</p></dialog>'
            "<p>kept</p>"
        )
        self.assertIn("<p>kept</p>", body)
        for leaked in (
            "svg",
            "rect",
            "circle",
            "math",
            "mtext",
            "pointer-events",
            "dialog",
            "sign in",
        ):
            self.assertNotIn(leaked, body, f"{leaked} survived sanitizing")

    def test_static_html_refuses_unbalanced_dropped_subtrees(self):
        for name, body in (
            ("unclosed", "<svg>"),
            ("wrong closer", "<svg></math><dialog open>cover</dialog></svg>"),
            ("crossed", "<svg><math></svg></math>"),
            ("unopened", "</svg>"),
            ("unclosed around markup", "<svg><p>x</p>"),
        ):
            with self.subTest(name), self.assertRaises(VerificationError):
                self._sanitize_body(body)

    def test_static_html_drops_html_inside_a_dropped_subtree(self):
        """Conservative where the two parsers disagree.

        A browser breaks out of foreign content when it meets an HTML element
        such as `<p>`, so it would place this paragraph beside the SVG rather
        than inside it. Serializing it away is the safe side of that
        disagreement: what is not in the file cannot be broken back out of.
        """
        body = self._sanitize_body("<svg><p>covered</p></svg><p>kept</p>")
        self.assertIn("<p>kept</p>", body)
        self.assertNotIn("covered", body)

    def test_static_html_strips_presentational_and_state_attributes(self):
        markup = "".join(
            f'<{tag} data-case="{index}" {name}="{html.escape(value, quote=True)}">x</{tag}>'
            for index, (tag, name, value, _keep) in enumerate(
                PRESENTATION_ATTRIBUTE_CASES
            )
        )
        body = self._sanitize_body(markup)
        for index, (tag, name, _value, keep) in enumerate(PRESENTATION_ATTRIBUTE_CASES):
            element = re.search(rf'<{tag} data-case="{index}"([^>]*)>', body)
            self.assertIsNotNone(element, f"case {index} lost its element")
            self.assertEqual(
                f"{name}=" in element.group(1), keep, f"case {index}: {tag} {name}"
            )

    def test_static_html_requires_exactly_one_body_and_head(self):
        for name, document in (
            ("two bodies", '<html><head><base href="../"></head><body><body></body></html>'),
            (
                "two heads",
                '<html><head><base href="../"></head><head></head><body></body></html>',
            ),
            ("no closing head", '<html><head><base href="../"><body></body></html>'),
        ):
            with self.subTest(name), self.assertRaises(VerificationError):
                static_html_sanitize(
                    document, "../palomar-sanitize.js", "../palomar-verso.js"
                )

    def test_runtime_sanitizer_matches_the_static_element_and_attribute_rules(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is needed to run the browser sanitizer")
        attributes = [[tag, name, value] for tag, name, value, _ in PRESENTATION_ATTRIBUTE_CASES]
        harness = "\n".join(
            [
                "globalThis.window = {};",
                "globalThis.document = {addEventListener() {}};",
                RUNTIME_SANITIZER,
                f"const styles = {json.dumps([value for value, _ in INLINE_STYLE_CASES])};",
                f"const tags = {json.dumps([tag for tag, _ in RUNTIME_SANITIZER_ELEMENT_CASES])};",
                f"const attributes = {json.dumps(attributes)};",
                RUNTIME_SANITIZER_PROBE,
            ]
        )
        result = subprocess.run(
            [node, "-e", harness], capture_output=True, text=True, check=True
        )
        self.assertEqual(
            json.loads(result.stdout),
            {
                "styles": [keep for _value, keep in INLINE_STYLE_CASES],
                "removed": [drop for _tag, drop in RUNTIME_SANITIZER_ELEMENT_CASES],
                "attributes": [keep for *_case, keep in PRESENTATION_ATTRIBUTE_CASES],
            },
        )

    def test_stylesheets_are_renderer_owned_in_static_and_dynamic_content(self):
        source = '''<html><head><base href="../">
<style id="palomar-declaration-style">body { display:none }</style>
<LINK REL="stylesheet" href="evil.css"><link rel="preload" as="style" href="evil.css">
</head><body><style>* { opacity:0 }</style><p>Visible</p></body></html>'''
        sanitized = static_html_sanitize(source, "../palomar-sanitize.js", "../palomar-verso.js")
        self.assertNotIn("display:none", sanitized)
        self.assertNotIn("opacity:0", sanitized)
        self.assertNotIn("evil.css", sanitized)
        self.assertEqual(sanitized.count('<style id="palomar-declaration-style">'), 1)
        self.assertIn('<link rel="stylesheet" href="../palomar-render.css">', sanitized)
        self.assertIn("<p>Visible</p>", sanitized)

        node = shutil.which("node")
        if node is None:
            self.skipTest("node is needed to run the browser sanitizer")
        harness = r'''
globalThis.window = {};
function element(tagName) {
  return {tagName, attributes: [], removed: false, remove() {this.removed = true;},
    getAttribute(name) {return this.attributes.find(a => a.name === name)?.value ?? null;}};
}
const ownedStyle = element("STYLE"), ownedLink = element("LINK");
ownedStyle.attributes = [{name:"id", value:"palomar-declaration-style"}];
ownedStyle.textContent = SURFACE_STYLE;
ownedLink.attributes = [{name:"rel", value:"stylesheet"}, {name:"href", value:"palomar-render.css"}];
ownedLink.removeAttribute = () => {throw new Error("trusted stylesheet URL was rewritten");};
const forgedHeadStyle = element("STYLE");
forgedHeadStyle.attributes = [{name:"id", value:"palomar-declaration-style"}];
forgedHeadStyle.textContent = "body {display:none}";
globalThis.document = {
  currentScript: {src:"https://render.example/bundle/palomar-sanitize.js"},
  baseURI: "https://render.example/bundle/index.html",
  head: {querySelectorAll() {return [ownedStyle, ownedLink, forgedHeadStyle];}},
  addEventListener() {}
};
''' + RUNTIME_SANITIZER + r'''
const lookalikeStyle = element("STYLE"), lookalikeLink = element("LINK");
lookalikeStyle.attributes = [{name:"id", value:"palomar-declaration-style"}];
lookalikeLink.attributes = [{name:"href", value:"../palomar-render.css"}];
const nodes = [ownedStyle, ownedLink, lookalikeStyle, lookalikeLink, forgedHeadStyle];
window.palomarSanitize({querySelectorAll() {return nodes;}});
console.log(JSON.stringify(nodes.map(node => node.removed)));
'''
        harness = "const SURFACE_STYLE = " + json.dumps(SURFACE_STYLES) + ";\n" + harness
        result = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), [False, False, True, True, True])

    def test_the_head_is_fixed_and_ambiguous_input_markup_is_not_round_tripped(self):
        def sanitize(head, body=""):
            return static_html_sanitize(
                f'<html><head><base href="../">{head}</head><body>{body}</body></html>',
                "../palomar-sanitize.js", "../palomar-verso.js",
            )
        canonical = sanitize("")
        self.assertEqual(canonical, sanitize('<title>candidate title</title><!-- harmless -->'))
        mismatch = '<!-- hidden --!><style>body{display:none}</style>-->'
        self.assertNotIn("display:none", sanitize("", mismatch))
        for markup in ["<![CDATA[<style>body{display:none}</style>]]>", "<?probe?>"]:
            with self.subTest(markup=markup), self.assertRaises(VerificationError):
                sanitize("", markup)
        with self.assertRaises(VerificationError):
            static_html_sanitize(
                '<html><textarea><head><base href="../"></head></textarea><body></body></html>',
                "../palomar-sanitize.js", "../palomar-verso.js",
            )

    def test_module_doc_and_surface_metadata_are_parsed_from_lean(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            challenge = root / "Challenge.lean"
            solution = root / "Solution.lean"
            comparator = root / "comparator.json"
            challenge.write_text(
                """-- /-! not a module doc -/
import Mathlib
import Batteries

/-!
# Module title

Metadata body.
-/
namespace Example
/-- Headline. -/
theorem headline : True := trivial
end Example
""",
                encoding="utf-8",
            )
            solution.write_text("import ErdosUnitDistance\n", encoding="utf-8")
            comparator.write_text(
                json.dumps(
                    {
                        "challenge_module": "Challenge",
                        "solution_module": "Solution",
                        "theorem_names": ["Example.headline"],
                        "definition_names": [],
                        "permitted_axioms": [],
                        "enable_nanoda": True,
                    }
                ),
                encoding="utf-8",
            )
            headers = {
                challenge.name: ["Init", "Init", "Mathlib", "Batteries"],
                solution.name: ["Init", "Init", "ErdosUnitDistance"],
            }

            def deps_json(command, **_kwargs):
                modules = headers[Path(command[2]).name]
                payload = {
                    "imports": [
                        {
                            "errors": [],
                            "result": {
                                "isModule": False,
                                "imports": [{"module": name} for name in modules],
                            },
                        }
                    ]
                }
                return mock.Mock(stdout=json.dumps(payload), stderr="", returncode=0)

            with mock.patch("scripts.render_challenge.run", side_effect=deps_json):
                metadata = parsed_challenge_metadata(
                    challenge,
                    solution,
                    comparator,
                    challenge_module="Challenge",
                    lean=Path("/tools/lean"),
                    environment={},
                    audit_declarations=[
                        {
                            "name": "Example.headline",
                            "declaration": "theorem Example.headline : True",
                        }
                    ],
                )
            self.assertEqual(metadata["schema_version"], 3)
            self.assertEqual(metadata["imports"], ["Batteries", "Mathlib"])
            self.assertEqual(metadata["module_doc"], "# Module title\n\nMetadata body.")
            self.assertEqual(metadata["declarations"], ["Example.headline"])
            self.assertEqual(
                metadata["audit_declarations"],
                [
                    {
                        "name": "Example.headline",
                        "declaration": "theorem Example.headline : True",
                    }
                ],
            )
            self.assertEqual(metadata["solution_imports"], ["ErdosUnitDistance"])

    def test_audit_declarations_are_an_exact_bounded_correspondence(self):
        declarations = ["Example.first", "Example.second"]
        rows = [
            {"name": "Example.first", "declaration": "theorem Example.first : True"},
            {"name": "Example.second", "declaration": "def Example.second : Nat"},
        ]
        self.assertEqual(validated_audit_declarations(rows, declarations), rows)

        invalid = [
            rows[:1],
            [rows[1], rows[0]],
            [{**rows[0], "source": "submitted"}, rows[1]],
            [{"name": "Example.first", "declaration": " \n"}, rows[1]],
            [
                {"name": "Example.first", "declaration": "x" * (512 * 1024)},
                rows[1],
            ],
        ]
        for value in invalid:
            with self.subTest(value=value[0] if value else value):
                with self.assertRaises(VerificationError):
                    validated_audit_declarations(value, declarations)

    def test_audit_lean_path_pins_the_root_module_and_rejects_toolchain_shadows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            root_lib = workspace / ".lake" / "build" / "lib" / "lean"
            dependency_lib = workspace / ".lake" / "packages" / "dep" / ".lake" / "build" / "lib" / "lean"
            toolchain = root / "toolchain"
            toolchain_lib = toolchain / "lib" / "lean"
            for path in (root_lib, dependency_lib, toolchain_lib):
                path.mkdir(parents=True)
            (root_lib / "Challenge.olean").write_bytes(b"challenge")
            lake_path = os.pathsep.join((str(dependency_lib), str(root_lib), str(toolchain_lib)))

            protected = core_notation_audit_lean_path(
                lake_path,
                workspace=workspace,
                challenge_module="Challenge",
                lean_prefix=toolchain,
            )
            self.assertEqual(Path(protected.split(os.pathsep)[0]), root_lib)

            (dependency_lib / "Lean").mkdir()
            with self.assertRaisesRegex(VerificationError, "shadows trusted Lean"):
                core_notation_audit_lean_path(
                    lake_path,
                    workspace=workspace,
                    challenge_module="Challenge",
                    lean_prefix=toolchain,
                )

    def test_audit_lean_path_rejects_a_toolchain_namespace_as_the_challenge(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(VerificationError, "trusted toolchain namespace"):
                core_notation_audit_lean_path(
                    str(root),
                    workspace=root,
                    challenge_module="Lean.Challenge",
                    lean_prefix=root / "toolchain",
                )

    def test_audit_handoff_is_outside_every_candidate_writable_directory(self):
        rows = [{"name": "Example.headline", "declaration": "theorem Example.headline : True"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            writable = root / "workspace" / ".lake" / "build"
            work.mkdir()
            writable.mkdir(parents=True)
            handoff = write_core_notation_audit_handoff(work, rows, [writable])
            self.assertEqual(handoff.parent, work)
            self.assertEqual(json.loads(handoff.read_text(encoding="utf-8")), rows)

            hostile_work = writable / "handoff"
            hostile_work.mkdir()
            with self.assertRaisesRegex(VerificationError, "sandbox-writable"):
                write_core_notation_audit_handoff(hostile_work, rows, [writable])

    def test_module_doc_parser_skips_strings_and_nested_regular_comments(self):
        source = '''def fake := "/-! nope -/"\n/- outer /-! nested -/ -/\n/-! real doc -/'''
        self.assertEqual(extract_module_doc(source), "real doc")

    def test_static_html_binds_the_compared_declaration_and_scroll_surface(self):
        html_text = '''<!doctype html><html><head><base href="../"></head><body>
<section class="code-content"><div class="md-text"><p>Headline.</p></div>
<code class="hl lean block"><span class="const token"
data-binding="const-Example.headline" id="Example___headline">headline</span></code>
</section></body></html>'''
        sanitized = static_html_sanitize(
            html_text,
            "../palomar-sanitize.js",
            "../palomar-verso.js",
            ["Example.headline"],
        )
        self.assertIn("data-palomar-declarations=\"[&quot;Example.headline&quot;]\"", sanitized)
        self.assertIn("html { height: auto !important", sanitized)
        self.assertIn("overflow: visible !important", sanitized)
        self.assertIn("white-space: nowrap", sanitized)
        self.assertIn("background: var(--palomar-panel) !important", sanitized)
        self.assertIn("palomar-declaration-style", sanitized)

    def test_declaration_metadata_is_injected_after_url_rewriting(self):
        declaration = "Example.«one href=x onload=y»"
        html_text = f'''<!doctype html><html><head><base href="../"></head><body>
<span data-binding="const-{declaration}" id="decl">headline</span>
</body></html>'''
        sanitized = static_html_sanitize(
            html_text,
            "../palomar-sanitize.js",
            "../palomar-verso.js",
            [declaration],
        )
        encoded = html.escape(
            json.dumps([declaration], ensure_ascii=False, separators=(",", ":")),
            quote=True,
        )
        self.assertIn(f'data-palomar-declarations="{encoded}"', sanitized)

    def test_static_html_rejects_a_missing_compared_declaration(self):
        html_text = "<!doctype html><html><head><base href=\"../\"></head><body></body></html>"
        with self.assertRaisesRegex(
            VerificationError, "compared declaration has no rendered anchor"
        ) as raised:
            static_html_sanitize(
                html_text,
                "../palomar-sanitize.js",
                "../palomar-verso.js",
                ["Example.missing"],
            )
        diagnostic = raised.exception.diagnostic("sanitize")
        self.assertEqual(diagnostic["code"], "challenge.declaration_not_rendered")
        self.assertEqual(diagnostic["owner"], "submitter")
        self.assertFalse(diagnostic["retryable"])
        self.assertIn("explicit source-level name", diagnostic["next_action"])

    def test_static_html_reports_every_missing_compared_declaration(self):
        html_text = """<!doctype html><html><head><base href="../"></head><body>
<span data-binding="const-Example.present" id="present">present</span>
</body></html>"""
        with self.assertRaises(VerificationError) as raised:
            static_html_sanitize(
                html_text,
                "../palomar-sanitize.js",
                "../palomar-verso.js",
                ["Example.present", "Example.first", "Example.second"],
            )
        self.assertEqual(
            raised.exception.declarations, ("Example.first", "Example.second")
        )
        self.assertEqual(raised.exception.total, 2)

    def test_sanitizer_accepts_an_explicitly_named_instance_anchor(self):
        declaration = "Example.instPartialOrderElement"
        html_text = f'''<!doctype html><html><head><base href="../"></head><body>
<span data-binding="const-{declaration}" id="Example___instPartialOrderElement">
instPartialOrderElement</span></body></html>'''
        sanitized = static_html_sanitize(
            html_text,
            "../palomar-sanitize.js",
            "../palomar-verso.js",
            [declaration],
        )
        self.assertIn("Example___instPartialOrderElement", sanitized)

    def test_sanitizer_channel_keeps_its_submitter_diagnostic(self):
        from scripts.render_challenge import (
            ComparedDeclarationsNotRendered,
            read_sanitize_diagnostic,
            render_failure_diagnostic,
            sanitize_diagnostic_document,
        )

        error = ComparedDeclarationsNotRendered(["Example.generated"])
        with tempfile.TemporaryDirectory() as directory:
            channel = Path(directory) / "diagnostic.json"
            channel.write_text(json.dumps(sanitize_diagnostic_document(error)))
            recovered = read_sanitize_diagnostic(channel)
        diagnostic = render_failure_diagnostic(recovered, "sanitize")
        self.assertEqual(diagnostic["code"], "challenge.declaration_not_rendered")
        self.assertEqual(diagnostic["owner"], "submitter")
        self.assertIn("Example.generated", diagnostic["summary"])

    def test_sanitize_command_uses_dedicated_exit_and_json_channel(self):
        from scripts.render_challenge import (
            MISSING_DECLARATION_EXIT,
            ComparedDeclarationsNotRendered,
            sanitize_command,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            channel = root / "diagnostic.json"
            audit_declarations = root / "audit-declarations.json"
            audit_declarations.write_text("[]", encoding="utf-8")
            args = argparse.Namespace(
                challenge=str(root / "Challenge.lean"),
                solution=str(root / "Solution.lean"),
                comparator=str(root / "comparator.json"),
                challenge_module="Challenge",
                lean=sys.executable,
                input_dir=str(root / "raw"),
                output_dir=str(root / "clean"),
                diagnostic_out=str(channel),
                audit_declarations=str(audit_declarations),
            )
            with (
                mock.patch(
                    "scripts.render_challenge.parsed_challenge_metadata",
                    return_value={"declarations": ["Example.generated"]},
                ),
                mock.patch(
                    "scripts.render_challenge.sanitize_bundle",
                    side_effect=ComparedDeclarationsNotRendered(["Example.generated"]),
                ),
            ):
                self.assertEqual(sanitize_command(args), MISSING_DECLARATION_EXIT)
            document = json.loads(channel.read_text())
        self.assertEqual(document["code"], "challenge.declaration_not_rendered")
        self.assertEqual(document["declarations"], ["Example.generated"])

    def test_sanitizer_channel_rejects_every_untrusted_shape(self):
        from scripts.render_challenge import (
            MISSING_DECLARATION_CODE,
            read_sanitize_diagnostic,
        )

        valid = {
            "schema_version": 1,
            "code": MISSING_DECLARATION_CODE,
            "declarations": ["Example.generated"],
            "total": 1,
        }
        malformed = (
            {**valid, "extra": True},
            {key: value for key, value in valid.items() if key != "code"},
            {**valid, "schema_version": 2},
            {**valid, "code": "challenge.other"},
            {**valid, "declarations": []},
            {**valid, "declarations": ["x" * 401]},
            {**valid, "total": True},
            {**valid, "total": 2},
        )
        with tempfile.TemporaryDirectory() as directory:
            channel = Path(directory) / "diagnostic.json"
            for document in malformed:
                with self.subTest(document=document):
                    channel.write_text(json.dumps(document))
                    with self.assertRaises(VerificationError):
                        read_sanitize_diagnostic(channel)

            channel.unlink()
            channel.symlink_to(Path(directory) / "missing")
            with self.assertRaisesRegex(VerificationError, "missing or invalid"):
                read_sanitize_diagnostic(channel)

    def test_sanitizer_channel_accepts_maximal_unicode_payload(self):
        from scripts.render_challenge import (
            MAX_REPORTED_DECLARATION_LENGTH,
            MAX_REPORTED_DECLARATIONS,
            ComparedDeclarationsNotRendered,
            read_sanitize_diagnostic,
            sanitize_diagnostic_document,
        )

        declarations = [
            f"Example.«{'𝔘' * (MAX_REPORTED_DECLARATION_LENGTH - 10)}{index:02d}»"
            for index in range(MAX_REPORTED_DECLARATIONS)
        ]
        error = ComparedDeclarationsNotRendered(declarations)
        with tempfile.TemporaryDirectory() as directory:
            channel = Path(directory) / "diagnostic.json"
            channel.write_text(json.dumps(sanitize_diagnostic_document(error), indent=2))
            recovered = read_sanitize_diagnostic(channel)
        self.assertEqual(recovered.total, MAX_REPORTED_DECLARATIONS)

    def test_payload_text_cannot_forge_a_submitter_renderability_failure(self):
        from scripts.render_challenge import render_failure_diagnostic

        forged = VerificationError(
            "lake build failed: challenge.declaration_not_rendered Example.generated"
        )
        diagnostic = render_failure_diagnostic(forged, "literate")
        self.assertEqual(diagnostic["code"], "palomar.render_failed")
        self.assertEqual(diagnostic["owner"], "palomar")

    def test_submitter_renderability_failure_sets_the_report_status_to_fail(self):
        from scripts.render_challenge import (
            ComparedDeclarationsNotRendered,
            append_render_failure,
        )

        report = {"status": "error", "stage": "sanitize", "errors": []}
        append_render_failure(report, ComparedDeclarationsNotRendered(["Example.generated"]))
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["diagnostics"][0]["owner"], "submitter")

    def test_raw_svg_is_not_an_accepted_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attack.svg").write_text("<svg><script>attack()</script></svg>")
            with self.assertRaisesRegex(VerificationError, "unexpected file type"):
                artifact_manifest(root)

    def test_katex_fonts_in_every_emitted_format_are_kept_byte_for_byte(self):
        # Verso v4.36.0 writes KaTeX's fonts to katex/fonts/ as .ttf, .woff and
        # .woff2 (PalomarSubmission issue 203).
        fonts = {
            "katex/fonts/KaTeX_AMS-Regular.ttf": b"\x00\x01\x00\x00ttf",
            "katex/fonts/KaTeX_AMS-Regular.woff": b"wOFFwoff",
            "katex/fonts/KaTeX_AMS-Regular.woff2": b"wOF2woff2",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            output = root / "output"
            (raw / "Challenge").mkdir(parents=True)
            output.mkdir()
            (raw / "Challenge" / "index.html").write_text(
                '<!doctype html><html><head><base href="../"></head><body><p>Challenge</p></body></html>',
                encoding="utf-8",
            )
            for relative, contents in fonts.items():
                (raw / relative).parent.mkdir(parents=True, exist_ok=True)
                (raw / relative).write_bytes(contents)
            sanitize_bundle(raw, output, challenge_module="Challenge")
            manifest = json.loads((output / "artifact-manifest.json").read_text())
            listed = {item["path"] for item in manifest["files"]}
            for relative, contents in fonts.items():
                self.assertIn(relative, listed)
                self.assertEqual((output / relative).read_bytes(), contents)

    def test_bundle_is_bounded_sanitized_and_content_addressed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            output = root / "output"
            (raw / "Challenge").mkdir(parents=True)
            output.mkdir()
            (raw / "Challenge" / "index.html").write_text(
                """<!doctype html><html><head><base href="../"><script src="marked.js"></script>
<script>window.safe = true;</script></head><body><p>Challenge</p></body></html>""",
                encoding="utf-8",
            )
            (raw / "marked.js").write_text("window.marked = {parse: x => x};", encoding="utf-8")
            (raw / "code.css").write_text("code { color: black; }", encoding="utf-8")
            (raw / "palomar-render.css").write_text("body { display:none }", encoding="utf-8")
            tree_hash = sanitize_bundle(raw, output, challenge_module="Challenge")
            manifest = json.loads((output / "artifact-manifest.json").read_text())
            self.assertEqual(manifest["artifact_tree_sha256"], tree_hash)
            self.assertEqual(artifact_manifest(output)[1], tree_hash)
            self.assertEqual(len(tree_hash), 64)
            self.assertEqual((output / "palomar-sanitize.js").read_text(), RUNTIME_SANITIZER)
            self.assertEqual((output / "palomar-verso.js").read_text(), VERSO_RUNTIME)
            metadata = json.loads((output / "challenge-metadata.json").read_text())
            self.assertEqual(metadata["declarations"], [])
            self.assertFalse((output / "marked.js").exists())
            self.assertFalse((output / "code.css").exists())
            self.assertEqual((output / "palomar-render.css").read_text(), RENDER_STYLES)
            self.assertNotIn("display:none", RENDER_STYLES)

    def test_bundle_maps_the_original_nested_module_to_the_stable_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            output = root / "output"
            module_output = raw / "Audit" / "Task"
            module_output.mkdir(parents=True)
            output.mkdir()
            (module_output / "index.html").write_text(
                '''<!doctype html><html><head><base href="../../"></head><body>
<span data-binding="const-Audit.Task.headline" id="headline">headline</span>
<a href="code.css">style</a><code>private theorem modulePrivate</code></body></html>''',
                encoding="utf-8",
            )
            (raw / "code.css").write_text("code {}", encoding="utf-8")

            sanitize_bundle(
                raw,
                output,
                challenge_module="Audit.Task",
                metadata={
                    "schema_version": 2,
                    "imports": [],
                    "module_doc": None,
                    "declarations": ["Audit.Task.headline"],
                    "solution_imports": [],
                },
            )

            entrypoint = output / "Challenge" / "index.html"
            self.assertTrue(entrypoint.is_file())
            rendered = entrypoint.read_text()
            self.assertIn("Audit.Task.headline", rendered)
            self.assertIn("private theorem modulePrivate", rendered)
            self.assertIn('href="../code.css"', rendered)
            self.assertFalse((output / "Audit" / "Task" / "index.html").exists())

    def test_bundle_does_not_broaden_the_auxiliary_page_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            output = root / "output"
            module_output = raw / "Audit" / "Task"
            nested = module_output / "notes"
            nested.mkdir(parents=True)
            output.mkdir()
            (module_output / "index.html").write_text(
                '<html><head><base href="../../"></head><body>Task</body></html>',
                encoding="utf-8",
            )
            (nested / "index.html").write_text(
                '<html><head><base href="../../../"></head><body>Notes</body></html>',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(VerificationError, "unexpected base URL"):
                sanitize_bundle(raw, output, challenge_module="Audit.Task")

    def test_artifact_manifest_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.js"
            target.write_text("safe", encoding="utf-8")
            (root / "linked.js").symlink_to(target)
            with self.assertRaisesRegex(VerificationError, "symbolic link"):
                artifact_manifest(root)

    def test_only_root_artifact_manifest_is_excluded_from_content_address(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "artifact-manifest.json").write_text("root")
            nested = root / "nested" / "artifact-manifest.json"
            nested.parent.mkdir()
            nested.write_text("nested")
            files, _tree_hash = artifact_manifest(root)
            self.assertEqual([item["path"] for item in files], ["nested/artifact-manifest.json"])


class LiterateFailureTests(unittest.TestCase):
    def test_the_published_diagnostic_keeps_the_underlying_error(self):
        from scripts.render_challenge import literate_failure, render_failure_diagnostic

        proc = subprocess.CompletedProcess(
            ["lake"], 1,
            "error finding highlighted code: missing data file for module Mathlib\n", "",
        )
        diagnostic = render_failure_diagnostic(literate_failure(proc), "literate")
        self.assertEqual(diagnostic["owner"], "palomar")
        self.assertIn("missing data file for module Mathlib", diagnostic["explanation"])

    def test_the_line_that_says_why_survives_a_long_search_path_dump(self):
        import subprocess as sp

        from scripts.render_challenge import literate_failure

        roots = ", ".join(f"/work/.lake/packages/dep{n}" for n in range(300))
        proc = sp.CompletedProcess(
            ["lake"], 1,
            "info: stderr:\nerror finding highlighted code: Failed to load comparators.X from ["
            + roots + "]\nerror: external command 'verso-literate' exited with code 2\n",
            "warning: manifest out of date\nerror: build failed\n",
        )
        error = literate_failure(proc)
        self.assertIn("Failed to load comparators.X", error.detail)
        self.assertIn("exited with code 2", error.detail)
        self.assertLess(len(error.detail), 5_000)


class CallSignatureTests(unittest.TestCase):
    """Every helper the render path calls, called the way it calls it.

    Registration failed on its first real use because `execute` passed
    `readable_paths=` to a function that did not take it. Nothing caught it:
    the render path runs only when a submission is being registered, which had
    never happened, and a TypeError raised there is indistinguishable in the
    workflow log from any other failed render.
    """

    def test_the_render_path_calls_its_helpers_with_arguments_they_accept(self):
        import ast
        import inspect

        from scripts import render_challenge, verify_submission

        def resolved(node):
            """The verify_submission callable a call node names, or None.

            Resolved through render_challenge's own namespace, so an alias is
            followed and a same-named local is not mistaken for an import:
            render_challenge has its own `parser` and `main`.
            """
            if isinstance(node.func, ast.Name):
                target = getattr(render_challenge, node.func.id, None)
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                module = getattr(render_challenge, node.func.value.id, None)
                target = getattr(module, node.func.attr, None) if module is not None else None
            else:
                return None
            if not callable(target) or inspect.isclass(target):
                return None
            return target if inspect.getmodule(target) is verify_submission else None

        source = Path(inspect.getfile(render_challenge)).read_text()
        checked = 0
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            target = resolved(node)
            if target is None:
                continue
            # A splat says nothing checkable, so it is outside the guarantee.
            if any(kw.arg is None for kw in node.keywords) or any(
                isinstance(arg, ast.Starred) for arg in node.args
            ):
                continue
            names = [kw.arg for kw in node.keywords]
            try:
                # bind, not bind_partial: a required argument left out is the
                # same TypeError at the same place as one that does not exist.
                inspect.signature(target).bind(
                    *[mock.ANY] * len(node.args), **{name: mock.ANY for name in names}
                )
            except TypeError as error:
                self.fail(
                    f"render_challenge line {node.lineno} calls "
                    f"{target.__name__}() with arguments it does not accept: {error}"
                )
            checked += 1
        self.assertGreater(checked, 10, "no cross-module calls were checked")


def _injected_surface_style() -> str:
    """The stylesheet Palomar adds to a rendered Challenge, as it is shipped."""
    sanitized = static_html_sanitize(
        '<!doctype html><html><head><base href="../"></head><body></body></html>',
        "../palomar-sanitize.js",
        "../palomar-verso.js",
    )
    match = re.search(
        r'<style id="palomar-declaration-style">(.*?)</style>', sanitized, re.DOTALL
    )
    if match is None:
        raise AssertionError("the sanitized page carries no declaration stylesheet")
    return match.group(1)


def _blocks(css: str) -> list[str]:
    """The bodies of the innermost braced blocks, comments already gone."""
    return re.findall(r"\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))


def _declarations(body: str) -> list[tuple[str, str]]:
    pairs = []
    for chunk in body.split(";"):
        name, separator, value = chunk.partition(":")
        if separator:
            pairs.append((name.strip().lower(), value.strip()))
    return pairs


def _is_palette(body: str) -> bool:
    """A block that only binds tokens, plus the `color-scheme` that opens the light one."""
    pairs = _declarations(body)
    return bool(pairs) and all(
        name.startswith("--") or name == "color-scheme" for name, _ in pairs
    )


def _palettes(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """The light palette, and the dark block that overrides it. Tokens only."""
    blocks = [
        {name: value for name, value in _declarations(body) if name.startswith("--palomar-")}
        for body in _blocks(css)
        if _is_palette(body) and any(
            name.startswith("--palomar-") for name, _ in _declarations(body)
        )
    ]
    if len(blocks) != 2:
        raise AssertionError(f"expected a light and a dark palette, found {len(blocks)}")
    return blocks[0], blocks[1]


_COLOUR_KEYWORDS = (
    "black|white|red|blue|green|gray|grey|silver|maroon|navy|orange|purple|yellow"
)
_NAMES_A_COLOUR = re.compile(
    rf"#[0-9a-fA-F]{{3,8}}\b|\b(?:{_COLOUR_KEYWORDS})\b|\b(?:rgba?|hsla?)\("
)
_PAINTS = re.compile(
    r"^(?:background|background-color|color|border|border-[a-z-]+|box-shadow|outline"
    r"|outline-color|text-decoration-color|fill|stroke)$"
)


def _painting_selectors(css: str, bound_variables: set[str] = frozenset()) -> set[str]:
    """Every single selector in `css` that gives some element a literal colour.

    Comma groups are split, because a group is answered one selector at a time.
    """
    found: set[str] = set()
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    for block in re.finditer(r"([^{}]*)\{([^{}]*)\}", stripped):
        group = " ".join(block.group(1).split())
        if not group or group.startswith("@"):
            continue
        for name, separator, value in (
            chunk.partition(":") for chunk in block.group(2).split(";")
        ):
            if not separator or not _PAINTS.match(name.strip().lower()):
                continue
            # A bound variable's literal fallback is unreachable. Strip inner
            # calls first so nested fallback expressions are handled as well.
            previous = None
            while value != previous:
                previous = value
                value = re.sub(
                    r"var\((--[\w-]+)(?:,[^()]*)?\)",
                    lambda match: "" if match[1] in bound_variables else match[0],
                    value,
                )
            if _NAMES_A_COLOUR.search(value):
                found.update(part.strip() for part in group.split(",") if part.strip())
                break
    return found


def _answered_selectors(css: str) -> set[str]:
    """Every single selector the injected stylesheet writes a rule for."""
    answered: set[str] = set()
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    for block in re.finditer(r"([^{}]*)\{([^{}]*)\}", stripped):
        group = " ".join(block.group(1).split())
        if not group or group.startswith("@"):
            continue
        answered.update(part.strip() for part in group.split(",") if part.strip())
    return answered


def _luminance(colour: str) -> float:
    raw = colour.lstrip("#")
    if len(raw) == 3:
        raw = "".join(channel * 2 for channel in raw)
    channels = [int(raw[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(one: str, other: str) -> float:
    high, low = sorted((_luminance(one), _luminance(other)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class RenderSurfaceAppearanceTests(unittest.TestCase):
    """The framed render follows the browser's light and dark preference.

    The frame is a separate document on a separate origin, so nothing hands it
    a theme: it answers `prefers-color-scheme` itself, exactly as the page
    around it does. What is checkable here is that the stylesheet Palomar
    injects is in a position to answer, that no rule in it quietly names a
    light colour instead of spending a palette token, and that both answers are
    readable. A published bundle is immutable, so a palette that goes out wrong
    stays wrong for that record.
    """

    # Text, and the surfaces it is set on. WCAG AA for body text.
    READABLE = (
        ("--palomar-ink", "--palomar-paper"),
        ("--palomar-ink", "--palomar-panel"),
        ("--palomar-ink", "--palomar-raise"),
        ("--palomar-ink", "--palomar-alarm-paper"),
        ("--palomar-ink", "--palomar-warning-paper"),
        ("--palomar-ink", "--palomar-info-paper"),
        ("--palomar-link", "--palomar-paper"),
        # The selected node in Verso's module tree reverses the two.
        ("--palomar-paper", "--palomar-link"),
        ("--palomar-alarm", "--palomar-paper"),
    )
    # Indicators, and what they are drawn on. WCAG AA for non-text.
    #
    # `--palomar-mark` and `--palomar-mark-on` are absent on purpose: they are
    # the tactic-toggle pill, which Verso draws at 1.94:1 in light because a
    # disclosure affordance that shouts drowns the code it sits in.
    VISIBLE = (
        ("--palomar-edge", "--palomar-paper"),
        ("--palomar-edge", "--palomar-panel"),
        ("--palomar-info", "--palomar-paper"),
        ("--palomar-ink", "--palomar-info-paper"),
    )
    # Properties that put a colour on the page. `border` and `box-shadow` are
    # shorthands that carry one.
    COLOUR_PROPERTIES = frozenset(
        {
            "background",
            "background-color",
            "border",
            "border-color",
            "border-left-color",
            "border-top-color",
            "box-shadow",
            "color",
            "text-decoration-color",
        }
    )
    # A colour property may decline to name a colour at all.
    DEFERRED = frozenset({"inherit", "currentcolor", "transparent", "none", "unset"})

    def test_the_surface_style_answers_the_browser_colour_preference(self):
        style = _injected_surface_style()
        self.assertIn("color-scheme: light dark", style)
        self.assertIn("@media (prefers-color-scheme: dark)", style)
        light, override = _palettes(style)
        # A token bound in light and left out of dark is the whole bug this
        # change fixes, one declaration at a time.
        self.assertEqual(
            sorted(light),
            sorted(override),
            "the dark palette must answer every token the light one binds",
        )
        self.assertEqual(
            [],
            [name for name, value in override.items() if light[name] == value],
            "a dark token that repeats its light value says nothing",
        )

    def test_every_surface_colour_is_a_palette_token(self):
        style = _injected_surface_style()
        rules = [body for body in _blocks(style) if not _is_palette(body)]
        for body in rules:
            for name, value in _declarations(body):
                if name.startswith("--") or name not in self.COLOUR_PROPERTIES:
                    continue
                cleaned = value.replace("!important", "").strip().lower()
                self.assertTrue(
                    "var(--palomar-" in cleaned or cleaned in self.DEFERRED,
                    f"{name}: {value} names a colour instead of spending a token",
                )
        outside = "".join(rules)
        self.assertNotRegex(outside, r"#[0-9a-fA-F]{3,8}\b")
        self.assertNotRegex(outside, r"\b(?:rgba?|hsla?)\(")

    # Verso selectors that name a colour and are deliberately left as they are.
    # Everything else it paints must be answered, or the frame keeps a light
    # patch in dark mode that no palette test can see.
    LEFT_TO_VERSO = {
        # Tippy's script is dropped by `sanitize_bundle`, so nothing in a
        # published bundle ever carries `data-theme`, and the popup a reader
        # actually sees is Palomar's own `.palomar-hover`.
        "tippy": "the Tippy runtime is not shipped, so no element matches",
        # A half-opaque black scrim over the narrow-screen menu. Black at half
        # opacity darkens either paper, which is what a scrim is for.
        ".menu-toggle:checked + .hamburger + .layout::after": "a scrim reads on both",
    }

    def test_every_verso_colour_selector_is_answered_or_left_alone(self):
        """Read Verso's stylesheets, not just ours.

        A palette can be complete, internally consistent and still leave the
        frame half light, because the rule that paints the light patch lives
        upstream and no test that reads only Palomar's own block can see it.
        This is the test that would have caught the tactic-label hover.
        """
        fixtures = pathlib.Path(__file__).parent / "fixtures" / "verso-render-css"
        answered = _answered_selectors(_injected_surface_style())
        aliases = self._verso_colour_aliases()
        unanswered = []
        stylesheets = [(p.name, p.read_text()) for p in sorted(fixtures.glob("*.css"))]
        stylesheets.append(("RENDER_STYLES", RENDER_STYLES))
        for name, css in stylesheets:
            for selector in _painting_selectors(css, set(aliases)):
                if selector in answered or selector in self.LEFT_TO_VERSO:
                    continue
                if "tippy" in selector and "tippy" in self.LEFT_TO_VERSO:
                    continue
                unanswered.append(f"{name}: {selector}")
        self.assertEqual(
            [],
            sorted(unanswered),
            "Verso paints these and the injected stylesheet does not answer them; "
            "either answer them or record why they are left alone",
        )

    @staticmethod
    def _verso_colour_aliases():
        return {
            name: value
            for body in _blocks(_injected_surface_style())
            for name, value in _declarations(body)
            if name.startswith("--verso-") and "color" in name
        }

    def test_every_shipped_verso_colour_variable_uses_the_surface_palette(self):
        variables = {
            name
            for body in re.findall(
                r":root\s*\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", RENDER_STYLES, flags=re.DOTALL)
            )
            for name, _ in _declarations(body)
            if name.startswith("--verso-") and "color" in name
        }
        aliases = self._verso_colour_aliases()
        self.assertTrue(variables)
        self.assertEqual(variables, set(aliases))
        for value in aliases.values():
            self.assertTrue(value.startswith("var(--palomar-") or value == "transparent", value)

    def test_both_palettes_are_readable(self):
        light, override = _palettes(_injected_surface_style())
        for mode, palette in (("light", light), ("dark", {**light, **override})):
            for ink, paper in self.READABLE:
                ratio = _contrast(palette[ink], palette[paper])
                self.assertGreaterEqual(
                    ratio, 4.5, f"{mode}: {ink} on {paper} is only {ratio:.2f}:1"
                )
            for edge, paper in self.VISIBLE:
                ratio = _contrast(palette[edge], palette[paper])
                self.assertGreaterEqual(
                    ratio, 3.0, f"{mode}: {edge} on {paper} is only {ratio:.2f}:1"
                )


if __name__ == "__main__":
    unittest.main()


class SubmitterRenderFailureTests(unittest.TestCase):
    """Deterministic render failures the submitted source causes settle as the submitter's."""

    RENDERER = "a" * 40
    WORKFLOW = "https://github.com/PalomarRegistry/PalomarSubmission/actions/runs/1"

    def prepare_args(self, root: Path, **extra) -> argparse.Namespace:
        values = dict(
            repository="example/project", commit="1" * 40, challenge_sha256="2" * 64,
            project_path="", challenge_path="Challenge.lean",
            solution_path=".lake/packages/MeanResidue/Solution.lean",
            comparator_config_path="comparator.json", lakefile_path="lakefile.toml",
            lean_toolchain_path="lean-toolchain", work_dir=str(root / "work"),
            output=str(root / "report.json"), source_url="", source_sha256="", tombstone_url="",
            renderer_commit=self.RENDERER, workflow_url=self.WORKFLOW,
        )
        values.update(extra)
        return argparse.Namespace(**values)

    def run_prepare(self, root: Path, **extra) -> dict:
        from scripts import render_challenge

        def clone(_url, _commit, destination):
            destination.mkdir(parents=True)

        with mock.patch.object(render_challenge, "clone_commit", side_effect=clone):
            self.assertEqual(render_challenge.prepare(self.prepare_args(root, **extra)), 0)
        return json.loads((root / "report.json").read_text())

    def test_a_dependency_solution_path_settles_as_the_submitters(self):
        with tempfile.TemporaryDirectory() as raw:
            report = self.run_prepare(Path(raw))
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["renderer_commit"], self.RENDERER)
        self.assertEqual(report["workflow_url"], self.WORKFLOW)
        self.assertEqual(report["source"]["solution_path"], ".lake/packages/MeanResidue/Solution.lean")
        self.assertEqual(report["source"]["repository_url"], "https://github.com/example/project")
        self.assertEqual(report["diagnostics_schema_version"], 1)
        [diagnostic] = report["diagnostics"]
        self.assertEqual(diagnostic["code"], "solution.unsafe_render_path")
        self.assertEqual(diagnostic["owner"], "submitter")
        self.assertFalse(diagnostic["retryable"])
        self.assertEqual(diagnostic["field"], "comparator.solution_module")
        self.assertIn("a dependency defines a module with the same name", diagnostic["summary"])
        self.assertIn("Rename the Solution module", diagnostic["next_action"])

    def test_an_unsafe_challenge_path_names_the_challenge(self):
        with tempfile.TemporaryDirectory() as raw:
            report = self.run_prepare(
                Path(raw), challenge_path="../Challenge.lean", solution_path="Solution.lean"
            )
        [diagnostic] = report["diagnostics"]
        self.assertEqual(diagnostic["code"], "challenge.unsafe_render_path")
        self.assertIn("Rename the Challenge module", diagnostic["next_action"])

    def test_an_unbound_preparation_failure_keeps_only_its_errors(self):
        # Without the run identity the reviewer cannot trust the diagnosis, so
        # it stays a failure the reviewer retries, as before.
        with tempfile.TemporaryDirectory() as raw:
            report = self.run_prepare(Path(raw), renderer_commit="", workflow_url="")
        self.assertEqual(report["status"], "error")
        self.assertNotIn("diagnostics", report)
        self.assertNotIn("source", report)
        self.assertEqual(len(report["errors"]), 1)

    def test_a_palomar_preparation_failure_is_not_the_submitters(self):
        from scripts import render_challenge

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            with mock.patch.object(
                render_challenge, "clone_commit", side_effect=VerificationError("clone failed")
            ):
                render_challenge.prepare(self.prepare_args(root, solution_path="Solution.lean"))
            report = json.loads((root / "report.json").read_text())
        self.assertEqual(report["status"], "error")
        self.assertNotIn("diagnostics", report)

    def test_the_prepare_cli_accepts_the_run_identity(self):
        from scripts import render_challenge

        parsed = render_challenge.parser().parse_args([
            "prepare", "--repository", "a/b", "--commit", "1" * 40, "--challenge-sha256", "2" * 64,
            "--challenge-path", "C.lean", "--solution-path", "S.lean", "--comparator-config-path", "c.json",
            "--lakefile-path", "lakefile.toml", "--lean-toolchain-path", "lean-toolchain",
            "--project-path", "", "--work-dir", "w", "--output", "o",
            "--renderer-commit", self.RENDERER, "--workflow-url", self.WORKFLOW,
        ])
        self.assertEqual((parsed.renderer_commit, parsed.workflow_url), (self.RENDERER, self.WORKFLOW))

    def oversized(self, root: Path, relative: str = "PalomarChallenge/index.html") -> Path:
        from scripts.render_challenge import MAX_RENDER_FILE_BYTES

        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.truncate(MAX_RENDER_FILE_BYTES + 1)
        return path

    def test_an_oversized_page_is_the_submitters_with_a_next_step(self):
        from scripts.render_challenge import (
            RENDER_TOO_LARGE_CODE,
            RenderOutputFileTooLarge,
            render_failure_diagnostic,
            validate_output_file,
        )

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = self.oversized(root)
            with self.assertRaises(RenderOutputFileTooLarge) as caught:
                validate_output_file(path, root)
        diagnostic = render_failure_diagnostic(caught.exception, "sanitize")
        self.assertEqual(diagnostic["code"], RENDER_TOO_LARGE_CODE)
        self.assertEqual(diagnostic["owner"], "submitter")
        self.assertFalse(diagnostic["retryable"])
        self.assertIn("rendered Challenge page is too large", diagnostic["summary"])
        self.assertIn("PalomarChallenge/index.html", diagnostic["summary"])
        self.assertIn("8 MiB", diagnostic["summary"])
        self.assertIn("Split or trim the Challenge", diagnostic["next_action"])

    def test_the_sanitizer_reports_an_oversized_page_on_its_channel(self):
        from scripts.render_challenge import (
            RENDER_TOO_LARGE_EXIT,
            RenderOutputFileTooLarge,
            read_render_too_large_diagnostic,
            sanitize_command,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_output = root / "raw"
            clean_output = root / "clean"
            clean_output.mkdir()
            self.oversized(raw_output)
            channel = root / "diagnostic.json"
            audit_declarations = root / "audit-declarations.json"
            audit_declarations.write_text("[]", encoding="utf-8")
            args = argparse.Namespace(
                challenge=str(root / "Challenge.lean"), solution=str(root / "Solution.lean"),
                comparator=str(root / "comparator.json"), challenge_module="PalomarChallenge",
                lean=sys.executable, input_dir=str(raw_output), output_dir=str(clean_output),
                diagnostic_out=str(channel), audit_declarations=str(audit_declarations),
            )
            with mock.patch(
                "scripts.render_challenge.parsed_challenge_metadata",
                return_value={"schema_version": 1, "declarations": []},
            ):
                self.assertEqual(sanitize_command(args), RENDER_TOO_LARGE_EXIT)
            error = read_render_too_large_diagnostic(channel, (raw_output, clean_output))
        self.assertIsInstance(error, RenderOutputFileTooLarge)
        self.assertEqual(error.relative, "PalomarChallenge/index.html")

    def test_an_oversize_claim_is_measured_before_it_is_believed(self):
        from scripts.render_challenge import (
            RENDER_TOO_LARGE_CODE,
            RenderOutputFileTooLarge,
            read_render_too_large_diagnostic,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out"
            (output / "Challenge").mkdir(parents=True)
            (output / "Challenge" / "index.html").write_text("<html></html>")
            channel = root / "diagnostic.json"
            valid = {
                "schema_version": 1, "code": RENDER_TOO_LARGE_CODE,
                "path": "Challenge/index.html", "bytes": 1,
            }
            for document in (
                valid,
                {**valid, "path": "../outside.html"},
                {**valid, "path": "Missing/index.html"},
                {**valid, "extra": True},
                {**valid, "code": "challenge.other"},
            ):
                with self.subTest(document=document):
                    channel.write_text(json.dumps(document))
                    with self.assertRaises(VerificationError) as caught:
                        read_render_too_large_diagnostic(channel, (output,))
                    self.assertNotIsInstance(caught.exception, RenderOutputFileTooLarge)

    def test_a_shadowed_challenge_found_at_render_is_the_submitters(self):
        from scripts.render_challenge import (
            SubmitterRenderError,
            module_root_shadowed,
            render_failure_diagnostic,
        )

        error = SubmitterRenderError.adopt(module_root_shadowed("Challenge", "CKN"))
        diagnostic = render_failure_diagnostic(error, "literate")
        self.assertEqual(diagnostic["code"], "challenge.module_root_shadowed")
        self.assertEqual(diagnostic["owner"], "submitter")
        self.assertFalse(diagnostic["retryable"])

    def test_transient_and_untyped_failures_stay_palomars_and_retryable(self):
        from scripts.render_challenge import render_failure_diagnostic

        for error in (
            VerificationError("render output file exceeds the per-file cap: Challenge/index.html"),
            subprocess.TimeoutExpired(["lake"], 1),
            RuntimeError("network unreachable"),
        ):
            with self.subTest(error=type(error).__name__):
                diagnostic = render_failure_diagnostic(error, "literate")
                self.assertNotEqual(diagnostic["owner"], "submitter")
                self.assertTrue(diagnostic["retryable"])
