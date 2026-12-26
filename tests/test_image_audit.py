"""Synthetic Docker-save fixtures. No Docker, credential files or network are used."""
import contextlib
import copy
import gzip
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from ci import audit_image as audit

REVISION = "a" * 40
REPOSITORY = "ghcr.io/example/project"


def sources():
    return {"Dockerfile": audit.DOCKERFILE, ".dockerignore": audit.DOCKERIGNORE,
            **{name: ("# synthetic " + name + "\nVALUE = 1\n").encode() for name in audit.APP_FILES}}


def tar_bytes(entries):
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, value in entries:
            info = copy.copy(name) if isinstance(name, tarfile.TarInfo) else tarfile.TarInfo(name)
            if value is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(info)
            else:
                info.size, info.mode = len(value), info.mode if info.mode else 0o644
                archive.addfile(info, io.BytesIO(value))
    return target.getvalue()


def fixture(source=None, mutate_layers=None, mutate_config=None, compressed=False, metadata=None):
    source = source or sources()
    layers = [tar_bytes([("usr", None), ("usr/synthetic-base", b"synthetic base")]),
              tar_bytes([("app", None)]),
              tar_bytes([("app/approvalbot", None)] + [("app/" + name, source[name]) for name in sorted(audit.APP_FILES)]),
              tar_bytes([("app/data", None)])]
    if mutate_layers:
        mutate_layers(layers)
    history = [
        {"created_by": "synthetic base"},
        {"created_by": "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_ENABLE_NETWORK=0", "empty_layer": True},
        {"created_by": "WORKDIR /app"},
        {"created_by": "COPY approvalbot /app/approvalbot # buildkit"},
        {"created_by": "RUN /bin/sh -c mkdir /app/data && chown 10001:10001 /app/data # buildkit"},
        {"created_by": "USER 10001:10001", "empty_layer": True},
        {"created_by": 'CMD ["python" "-m" "approvalbot"]', "empty_layer": True}]
    config = {"rootfs": {"type": "layers", "diff_ids": ["sha256:" + audit.digest(data) for data in layers]},
              "history": history,
              "config": {"User": "10001:10001", "WorkingDir": "/app", "Cmd": ["python", "-m", "approvalbot"],
                         "Env": ["PATH=/usr/bin", "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "BOT_ENABLE_NETWORK=0"],
                         "Labels": {"org.opencontainers.image.revision": REVISION}}}
    if mutate_config:
        mutate_config(config)
    raw_config = json.dumps(config).encode()
    config_name = audit.digest(raw_config) + ".json"
    names = [f"layer{index}/layer.tar" for index in range(len(layers))]
    manifest = [{"Config": config_name, "Layers": names, "RepoTags": None}]
    entries = [("manifest.json", json.dumps(manifest).encode()), (config_name, raw_config)]
    entries += [(name, gzip.compress(data) if compressed else data) for name, data in zip(names, layers)]
    if metadata:
        entries += metadata
    return tar_bytes(entries), "sha256:" + audit.digest(raw_config)


class ImageAudit(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def check(self, data, image_id, expected=None):
        path = self.root / "image.tar"
        path.write_bytes(data)
        return audit.audit_image(path, expected or sources(), REVISION, image_id)

    def test_exact_image_and_compressed_project_layers_pass(self):
        for compressed in (False, True):
            data, ident = fixture(compressed=compressed)
            self.assertEqual(self.check(data, ident), 3)

    def test_supported_classic_history_and_empty_workdir_history_pass(self):
        def classic(config):
            history = config["history"]
            history[-6]["created_by"] = "/bin/sh -c #(nop) ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_ENABLE_NETWORK=0"
            history[-5]["created_by"] = "/bin/sh -c #(nop) WORKDIR /app"
            history[-4]["created_by"] = "COPY dir:" + "a" * 64 + " in /app/approvalbot"
            history[-3]["created_by"] = "/bin/sh -c mkdir /app/data && chown 10001:10001 /app/data"
            history[-2]["created_by"] = "/bin/sh -c #(nop) USER 10001:10001"
        data, ident = fixture(mutate_config=classic)
        self.assertEqual(self.check(data, ident), 3)
        data, ident = fixture(mutate_layers=lambda layers: layers.pop(1),
                              mutate_config=lambda c: c["history"][-5].update({"empty_layer": True}))
        self.assertEqual(self.check(data, ident), 2)

    def test_image_id_and_revision_must_match_exactly(self):
        data, ident = fixture()
        with self.assertRaisesRegex(audit.AuditError, "image_identity"):
            self.check(data, "sha256:" + "0" * 64)
        data, ident = fixture(mutate_config=lambda c: c["config"]["Labels"].update({"org.opencontainers.image.revision": "b" * 40}))
        with self.assertRaisesRegex(audit.AuditError, "image_revision"):
            self.check(data, ident)

    def test_exported_layer_digest_is_checked_against_exact_config(self):
        data, ident = fixture(mutate_config=lambda c: c["rootfs"]["diff_ids"].__setitem__(2, "sha256:" + "0" * 64))
        with self.assertRaisesRegex(audit.AuditError, "layer_identity"):
            self.check(data, ident)

    def test_missing_or_changed_source_is_rejected(self):
        def missing(layers):
            layers[2] = tar_bytes([("app/" + name, sources()[name]) for name in sorted(audit.APP_FILES)[:-1]])
        data, ident = fixture(mutate_layers=missing)
        with self.assertRaisesRegex(audit.AuditError, "image_allowlist"):
            self.check(data, ident)

        def changed(layers):
            layers[2] = tar_bytes([("app/approvalbot/bot.py", b"unexpected source")])
        data, ident = fixture(mutate_layers=changed)
        with self.assertRaisesRegex(audit.AuditError, "image_content"):
            self.check(data, ident)

    def test_unknown_file_in_earlier_layer_is_not_hidden_by_later_deletion(self):
        def leaked_then_deleted(layers):
            layers[2] = tar_bytes([("app/private.env", b"synthetic content")])
            layers[3] = tar_bytes([("app/.wh.private.env", b"")])
        data, ident = fixture(mutate_layers=leaked_then_deleted)
        with self.assertRaisesRegex(audit.AuditError, "unexpected_file"):
            self.check(data, ident)

    def test_whiteouts_symlinks_devices_traversal_and_duplicate_members_fail(self):
        symbolic = tarfile.TarInfo("app/approvalbot/bot.py")
        symbolic.type, symbolic.linkname = tarfile.SYMTYPE, "/outside"
        device = tarfile.TarInfo("app/device")
        device.type = tarfile.CHRTYPE
        hardlink = tarfile.TarInfo("app/approvalbot/bot.py")
        hardlink.type, hardlink.linkname = tarfile.LNKTYPE, "outside"
        variants = [tar_bytes([("app/.wh.hidden", b"")]), tar_bytes([(symbolic, b"")]),
                    tar_bytes([(device, b"")]), tar_bytes([(hardlink, b"")]), tar_bytes([("../outside", b"")]),
                    tar_bytes([("app/data", None), ("app/data", None)]), tar_bytes([("etc", None)])]
        for variant in variants:
            data, ident = fixture(mutate_layers=lambda layers, variant=variant: layers.__setitem__(3, variant))
            with self.assertRaises(audit.AuditError):
                self.check(data, ident)

    def test_pax_timestamps_pass_but_unrecognized_metadata_fails(self):
        directory = tarfile.TarInfo("app/data")
        directory.pax_headers = {"mtime": "1.25"}
        data, ident = fixture(mutate_layers=lambda layers: layers.__setitem__(3, tar_bytes([(directory, None)])))
        self.assertEqual(self.check(data, ident), 3)
        directory.pax_headers = {"unrecognized": "synthetic"}
        data, ident = fixture(mutate_layers=lambda layers: layers.__setitem__(3, tar_bytes([(directory, None)])))
        with self.assertRaisesRegex(audit.AuditError, "layer_metadata"):
            self.check(data, ident)

    def test_secret_patterns_in_files_headers_padding_and_config_are_rejected(self):
        candidate = b"123456" + b":" + b"S" * 30
        mutations = [lambda layers: layers.__setitem__(3, tar_bytes([("app/" + candidate.decode(), b"")])),
                     lambda layers: layers.__setitem__(3, layers[3] + candidate),
                     lambda layers: layers.__setitem__(2, tar_bytes([("app/approvalbot/bot.py", candidate)]))]
        for mutate in mutations:
            data, ident = fixture(mutate_layers=mutate)
            with self.assertRaisesRegex(audit.AuditError, "secret_pattern"):
                self.check(data, ident)
        data, ident = fixture(mutate_config=lambda c: c["config"]["Env"].append("EXAMPLE=" + candidate.decode()))
        with self.assertRaisesRegex(audit.AuditError, "secret_pattern"):
            self.check(data, ident)

    def test_project_layer_json_is_scanned_without_reading_base_filesystem(self):
        candidate = b"ghp_" + b"S" * 36
        data, ident = fixture(metadata=[("layer2/json", json.dumps({"synthetic": candidate.decode()}).encode())])
        with self.assertRaisesRegex(audit.AuditError, "secret_pattern"):
            self.check(data, ident)
        data, ident = fixture(mutate_layers=lambda layers: layers.__setitem__(0, tar_bytes([("base-only", candidate)])))
        self.assertEqual(self.check(data, ident), 3)  # Deliberately documented base-filesystem exclusion.

    def test_unrecognized_history_and_changed_runtime_settings_fail_closed(self):
        changes = [lambda c: c["history"][-3].update({"created_by": "RUN unrecognized"}),
                   lambda c: c["history"][-3].update({"empty_layer": True}),
                   lambda c: c["config"].update({"User": "0"}),
                   lambda c: c["config"]["Env"].append("BOT_ENABLE_NETWORK=1"),
                   lambda c: c["rootfs"].update({"type": "unknown"})]
        for change in changes:
            data, ident = fixture(mutate_config=change)
            with self.assertRaises(audit.AuditError):
                self.check(data, ident)

    def test_cli_never_emits_candidate_values_or_paths(self):
        candidate = b"123456" + b":" + b"S" * 30
        data, ident = fixture(mutate_layers=lambda layers: layers.__setitem__(3, tar_bytes([("app/" + candidate.decode(), b"")])))
        archive = self.root / "image.tar"
        archive.write_bytes(data)
        context = self.root / "context"
        audit.prepare_context(sources(), context)
        output = io.StringIO()
        with patch.object(audit, "committed_sources", return_value=sources()), contextlib.redirect_stdout(output):
            self.assertEqual(audit.main(["image", "--revision", REVISION, "--context", str(context),
                                         "--archive", str(archive), "--image-id", ident,
                                         "--receipt", str(self.root / "receipt.json")]), 1)
        self.assertEqual(output.getvalue(), "audit_failed code=secret_pattern\n")
        self.assertFalse((self.root / "receipt.json").exists())
        self.assertTrue(candidate.decode() not in output.getvalue())
        self.assertTrue(str(archive) not in output.getvalue())

    def test_malformed_archives_and_cli_errors_have_fixed_diagnostics(self):
        context = self.root / "context"
        audit.prepare_context(sources(), context)
        archive = self.root / "image.tar"
        archive.write_bytes(b"synthetic invalid archive")
        with patch.object(audit, "committed_sources", return_value=sources()), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["image", "--revision", REVISION, "--context", str(context),
                                         "--archive", str(archive), "--image-id", "sha256:" + "0" * 64,
                                         "--receipt", str(self.root / "receipt.json")]), 1)
        self.assertEqual(output.getvalue(), "audit_failed code=invalid_input\n")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["unknown-private-input"]), 1)
        self.assertEqual(output.getvalue(), "audit_failed code=arguments\n")

    def test_successful_image_audit_receipt_is_required_by_tag_gate(self):
        archive, context, receipt, inventory = (self.root / name for name in ("image.tar", "context", "receipt.json", "tags.jsonl"))
        data, ident = fixture()
        archive.write_bytes(data)
        audit.prepare_context(sources(), context)
        with patch.object(audit, "committed_sources", return_value=sources()), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["image", "--revision", REVISION, "--context", str(context),
                                         "--archive", str(archive), "--image-id", ident, "--receipt", str(receipt)]), 0)
        self.assertEqual(output.getvalue(), "audit_pass code=image_ok\n")
        self.assertEqual(json.loads(receipt.read_text()), {"version": 1, "revision": REVISION, "image_id": ident})
        inventory.write_bytes(b"\n".join(json.dumps({"Repository": REPOSITORY, "Tag": tag, "ID": ident}).encode()
                                         for tag in ("latest", "sha-" + REVISION[:12])))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["tags", "--revision", REVISION, "--image-id", ident, "--repository", REPOSITORY,
                                         "--tag-inventory", str(inventory), "--receipt", str(receipt)]), 0)
        self.assertEqual(output.getvalue(), "audit_pass code=tags_ok\n")
        receipt.unlink()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["tags", "--revision", REVISION, "--image-id", ident, "--repository", REPOSITORY,
                                         "--tag-inventory", str(inventory), "--receipt", str(receipt)]), 1)
        self.assertEqual(output.getvalue(), "audit_failed code=audit_receipt\n")


class ContextAudit(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def test_closed_context_contains_only_approved_committed_bytes(self):
        context = self.root / "context"
        audit.prepare_context(sources(), context)
        audit.verify_context(sources(), context)
        self.assertEqual({p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()}, audit.CONTEXT_FILES)

    def test_extra_file_is_rejected_without_reading_it(self):
        context = self.root / "context"
        audit.prepare_context(sources(), context)
        (context / "private.env").write_bytes(b"synthetic: must not be opened")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("must not read files")):
            with self.assertRaisesRegex(audit.AuditError, "context_allowlist"):
                audit.verify_context(sources(), context)

    def test_extra_committed_source_and_changed_recipe_are_rejected(self):
        for data in ({**sources(), "approvalbot/unrecognized.py": b"synthetic"},
                     {**sources(), "Dockerfile": audit.DOCKERFILE + b"RUN unrecognized\n"},
                     {**sources(), ".dockerignore": b"unrecognized"}):
            with self.assertRaises(audit.AuditError):
                audit.prepare_context(data, self.root / "context")
        self.assertFalse((self.root / "context").exists())

    def test_tampering_or_reusing_context_is_rejected(self):
        context = self.root / "context"
        audit.prepare_context(sources(), context)
        with self.assertRaisesRegex(audit.AuditError, "context_exists"):
            audit.prepare_context(sources(), context)
        (context / "approvalbot/bot.py").write_bytes(b"unrecognized")
        with self.assertRaisesRegex(audit.AuditError, "context_content"):
            audit.verify_context(sources(), context)

    def test_known_secret_pattern_families_are_rejected(self):
        candidates = [b"123456" + b":" + b"S" * 30, b"ghp_" + b"S" * 36,
                      b"github_pat_" + b"S" * 40, b"AKIA" + b"A" * 16,
                      b"-----BEGIN " + b"PRIVATE KEY-----", b"https://" + b"user:synthetic@host.invalid"]
        for candidate in candidates:
            with self.assertRaisesRegex(audit.AuditError, "secret_pattern"):
                audit.check_secrets(candidate)

    def test_committed_source_reader_never_reads_the_worktree_or_environment(self):
        expected = sources()
        ids = {name: f"{index:040x}" for index, name in enumerate(sorted(expected), 1)}
        objects = {ids[name]: data for name, data in expected.items()}
        tree = b"".join(("100644 blob " + ids[name] + "\t" + name + "\0").encode() for name in sorted(expected))

        def git(repo, *args):
            if args[0] == "rev-parse":
                return (REVISION + "\n").encode()
            if args[0] == "ls-tree":
                return tree
            if args[0] == "cat-file":
                return objects[args[2]]
            raise AssertionError("unexpected git call")

        with patch.object(audit, "git", side_effect=git), patch.object(Path, "read_bytes", side_effect=AssertionError()):
            self.assertEqual(audit.committed_sources(self.root, REVISION), expected)


class TagAndWorkflowAudit(unittest.TestCase):
    def inventory(self, ident, extra=None):
        records = [{"Repository": REPOSITORY, "Tag": tag, "ID": ident} for tag in ("latest", "sha-" + REVISION[:12])]
        if extra:
            extra(records)
        return b"\n".join(json.dumps(row).encode() for row in records)

    def test_only_two_expected_tags_of_exact_audited_image_can_publish(self):
        ident = "sha256:" + "1" * 64
        receipt = {"version": 1, "revision": REVISION, "image_id": ident}
        audit.verify_tags(self.inventory(ident), REPOSITORY, REVISION, ident, receipt)
        changes = [lambda r: r.append({"Repository": REPOSITORY, "Tag": "unreviewed", "ID": ident}),
                   lambda r: r[0].update({"ID": "sha256:" + "2" * 64}),
                   lambda r: r[0].update({"Tag": "different"}),
                   lambda r: r[0].update({"Repository": "ghcr.io/other/project"})]
        for change in changes:
            with self.assertRaises(audit.AuditError):
                audit.verify_tags(self.inventory(ident, change), REPOSITORY, REVISION, ident, receipt)

    def test_changed_image_id_or_missing_audit_receipt_cannot_publish(self):
        original, replacement = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        for receipt in (None, {}, {"version": 1, "revision": REVISION, "image_id": original},
                        {"version": 1, "revision": "b" * 40, "image_id": replacement}):
            with self.assertRaisesRegex(audit.AuditError, "audit_receipt"):
                audit.verify_tags(self.inventory(replacement), REPOSITORY, REVISION, replacement, receipt)

    def test_runtime_listing_rejects_unknown_missing_duplicate_and_empty_files(self):
        listing = ("\n".join("/" + name for name in sorted(audit.IMAGE_FILES)) + "\n").encode()
        audit.verify_runtime_listing(listing)
        for invalid in (b"", listing + b"/app/unexpected\n", listing + listing,
                        b"\n".join(listing.splitlines()[:-1])):
            with self.assertRaisesRegex(audit.AuditError, "runtime_files"):
                audit.verify_runtime_listing(invalid)

    def test_workflow_orders_unconditional_audits_before_runtime_and_publish(self):
        text = (Path(__file__).parent.parent / ".github/workflows/image.yml").read_text()
        names = ["Prepare closed context", "name: Build", "Audit the exact image", "Check that it starts", "name: Publish"]
        positions = [text.index(name) for name in names]
        self.assertEqual(positions, sorted(positions))
        for start, stop in zip(positions[:3], positions[1:4]):
            self.assertNotIn("\n        if:", text[start:stop])
        self.assertNotIn("continue-on-error", text)
        self.assertNotIn("|| true", text)
        self.assertEqual(text.count("set -euo pipefail"), 5)
        self.assertIn("branches: [main]", text)
        self.assertIn("pull_request:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("if: github.event_name != 'pull_request'", text)

    def test_build_export_runtime_and_publish_use_the_same_image_identity(self):
        text = (Path(__file__).parent.parent / ".github/workflows/image.yml").read_text()
        self.assertIn('--iidfile "$RUNNER_TEMP/image-id"', text)
        self.assertIn('"$RUNNER_TEMP/approved-context"', text)
        self.assertIn('docker image save "$image_id"', text)
        self.assertIn('--image-id "$image_id"', text)
        runtime = text[text.index("name: Check that it starts"):text.index("name: Publish")]
        self.assertIn('"$image_id"', runtime)
        self.assertNotIn('"$IMAGE:latest"', runtime)
        publish = text[text.index("name: Publish"):]
        self.assertLess(publish.index("ci/audit_image.py tags"), publish.index("docker login"))
        self.assertLess(publish.index("docker login"), publish.index('docker push --all-tags "$IMAGE"'))
        self.assertIn('docker image ls --no-trunc', publish)
        self.assertIn('--receipt "$RUNNER_TEMP/audit-receipt.json"', publish)
        self.assertNotIn("cat output", runtime)
        self.assertNotIn("tee files", runtime)
        self.assertIn("ci/audit_image.py runtime", runtime)
