"""OCI index/manifest fixtures for a captured ID distinct from the image config ID."""
import contextlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from ci import audit_image as audit
from .test_image_audit import REVISION, REPOSITORY, fixture, sources, tar_bytes

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"


def entries_of(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        return {member.name: archive.extractfile(member).read() for member in archive if member.isfile()}


def oci_fixture(kind="index", attestation=True, compressed=False, mutate_layers=None,
                mutate_config=None, statement=None, attestation_settings=None, declared_layer_type=None):
    legacy, _ = fixture(compressed=compressed, mutate_layers=mutate_layers)
    old = entries_of(legacy)
    old_manifest = json.loads(old["manifest.json"])[0]
    config = json.loads(old[old_manifest["Config"]])
    config.update({"architecture": "amd64", "os": "linux"})
    if mutate_config:
        mutate_config(config)
    entries = {}

    def blob(data, media_type):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        ident = "sha256:" + audit.digest(data)
        entries["blobs/sha256/" + ident[7:]] = data
        return {"mediaType": media_type, "digest": ident, "size": len(data)}

    config_desc = blob(config, OCI_CONFIG)
    layer_type = declared_layer_type or "application/vnd.oci.image.layer.v1.tar" + ("+gzip" if compressed else "")
    layers = [blob(old[name], layer_type) for name in old_manifest["Layers"]]
    image = blob({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": config_desc, "layers": layers}, OCI_MANIFEST)
    runnable = {**image, "platform": {"architecture": "amd64", "os": "linux"}}
    descriptors = [runnable]
    if attestation:
        artifact_config = blob({"architecture": "unknown", "os": "unknown", "config": attestation_settings or {},
                                "rootfs": {"type": "layers", "diff_ids": []}}, OCI_CONFIG)
        artifact_layer = blob(statement or {"_type": "synthetic-statement", "predicateType": "synthetic-provenance"},
                              "application/vnd.in-toto+json")
        artifact = blob({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": artifact_config,
                         "layers": [artifact_layer]}, OCI_MANIFEST)
        descriptors.append({**artifact, "platform": {"architecture": "unknown", "os": "unknown"},
                            "annotations": {"vnd.docker.reference.type": "attestation-manifest",
                                            "vnd.docker.reference.digest": image["digest"]}})
    root = blob({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": descriptors}, OCI_INDEX) if kind == "index" else image
    # Docker-save's compatibility manifest selects the runnable config and actual distribution blobs.
    config_path = "blobs/sha256/" + config_desc["digest"][7:]
    layer_paths = ["blobs/sha256/" + layer["digest"][7:] for layer in layers]
    entries["manifest.json"] = json.dumps([{"Config": config_path, "Layers": layer_paths, "RepoTags": None}]).encode()
    entries["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
    entries["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [root]}).encode()
    return entries, root["digest"], {"config": config_desc, "image": image, "layers": layers, "descriptors": descriptors}


class OCIIdentity(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def check(self, entries, ident):
        path = self.root / "image.tar"
        path.write_bytes(tar_bytes(list(entries.items())))
        return audit.audit_image(path, sources(), REVISION, ident)

    @staticmethod
    def update_root(entries, ident, mutate):
        name = "blobs/sha256/" + ident[7:]
        root = json.loads(entries.pop(name))
        mutate(root)
        raw = json.dumps(root).encode()
        ident = "sha256:" + audit.digest(raw)
        entries["blobs/sha256/" + ident[7:]] = raw
        return ident

    def test_distinct_config_manifest_and_index_ids_are_bound_not_equated(self):
        for kind, compressed in (("index", False), ("index", True), ("manifest", False), ("manifest", True)):
            entries, ident, meta = oci_fixture(kind=kind, compressed=compressed)
            self.assertNotEqual(ident, meta["config"]["digest"])
            self.assertEqual(self.check(entries, ident), 3)

    def test_single_manifest_index_without_attestation_is_supported(self):
        entries, ident, _ = oci_fixture(attestation=False)
        self.assertEqual(self.check(entries, ident), 3)

    def test_missing_or_tampered_captured_root_never_falls_back_to_config(self):
        for missing in (False, True):
            entries, ident, _ = oci_fixture()
            name = "blobs/sha256/" + ident[7:]
            if missing:
                entries.pop(name)
            else:
                entries[name] += b" "
            with self.assertRaisesRegex(audit.AuditError, "image_identity"):
                self.check(entries, ident)

    def test_manifest_config_and_project_blob_tampering_fails_closed(self):
        for role in ("image", "config", "layer"):
            entries, ident, meta = oci_fixture()
            descriptor = meta["layers"][2] if role == "layer" else meta[role]
            name = "blobs/sha256/" + descriptor["digest"][7:]
            data = entries[name]
            entries[name] = data[:-1] + bytes([data[-1] ^ 1])
            with self.assertRaisesRegex(audit.AuditError, "descriptor_identity"):
                self.check(entries, ident)

    def test_missing_chain_and_attestation_blobs_are_rejected(self):
        for role in ("image", "artifact", "artifact_config", "artifact_layer"):
            entries, ident, meta = oci_fixture()
            descriptor = meta["image"] if role == "image" else meta["descriptors"][1]
            if role in ("artifact_config", "artifact_layer"):
                artifact = json.loads(entries["blobs/sha256/" + descriptor["digest"][7:]])
                descriptor = artifact["config"] if role == "artifact_config" else artifact["layers"][0]
            entries.pop("blobs/sha256/" + descriptor["digest"][7:])
            with self.assertRaisesRegex(audit.AuditError, "descriptor_missing"):
                self.check(entries, ident)

    def test_wrong_descriptor_size_and_external_urls_are_rejected(self):
        for change in (lambda root: root["manifests"][0].update({"size": 1}),
                       lambda root: root["manifests"][0].update({"urls": ["https://example.invalid/blob"]}),
                       lambda root: root["manifests"][0].update({"data": "unrecognized"})):
            entries, ident, _ = oci_fixture()
            ident = self.update_root(entries, ident, change)
            with self.assertRaises(audit.AuditError):
                self.check(entries, ident)

    def test_multiple_or_mismatched_runnable_platforms_fail_closed(self):
        for change in (lambda root: root["manifests"].append(dict(root["manifests"][0])),
                       lambda root: root["manifests"][0]["platform"].update({"architecture": "arm64"}),
                       lambda root: root["manifests"][0]["platform"].update({"os": "unrecognized"})):
            entries, ident, _ = oci_fixture()
            ident = self.update_root(entries, ident, change)
            with self.assertRaisesRegex(audit.AuditError, "image_platform"):
                self.check(entries, ident)

    def test_unrelated_attestation_cannot_be_skipped(self):
        entries, ident, _ = oci_fixture()
        ident = self.update_root(entries, ident, lambda root: root["manifests"][1]["annotations"].update(
            {"vnd.docker.reference.digest": "sha256:" + "0" * 64}))
        with self.assertRaisesRegex(audit.AuditError, "attestation_reference"):
            self.check(entries, ident)

    def test_attestation_with_runtime_command_is_rejected(self):
        entries, ident, _ = oci_fixture(attestation_settings={"Cmd": ["unrecognized"]})
        with self.assertRaisesRegex(audit.AuditError, "attestation_config"):
            self.check(entries, ident)

    def test_attestation_payload_is_scanned_for_secret_patterns(self):
        candidate = "123456" + ":" + "S" * 30
        entries, ident, _ = oci_fixture(statement={"synthetic": candidate})
        with self.assertRaisesRegex(audit.AuditError, "secret_pattern"):
            self.check(entries, ident)

    def test_oci_proof_does_not_bypass_project_files_or_diff_ids(self):
        changes = [dict(mutate_layers=lambda layers: layers.__setitem__(3, tar_bytes([("app/unexpected", b"synthetic")]))),
                   dict(mutate_config=lambda c: c["rootfs"]["diff_ids"].__setitem__(2, "sha256:" + "0" * 64))]
        for change in changes:
            entries, ident, _ = oci_fixture(**change)
            with self.assertRaises(audit.AuditError):
                self.check(entries, ident)

    def test_declared_compression_must_match_the_verified_blob(self):
        for compressed, declared in ((False, "application/vnd.oci.image.layer.v1.tar+gzip"),
                                     (True, "application/vnd.oci.image.layer.v1.tar")):
            entries, ident, _ = oci_fixture(compressed=compressed, declared_layer_type=declared)
            with self.assertRaisesRegex(audit.AuditError, "layer_encoding"):
                self.check(entries, ident)

    def test_receipt_and_tags_keep_captured_index_id_not_config_id(self):
        entries, ident, meta = oci_fixture()
        archive, context, receipt_path = (self.root / name for name in ("image.tar", "context", "receipt.json"))
        archive.write_bytes(tar_bytes(list(entries.items())))
        audit.prepare_context(sources(), context)
        with patch.object(audit, "committed_sources", return_value=sources()), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["image", "--revision", REVISION, "--context", str(context), "--archive", str(archive),
                                         "--image-id", ident, "--receipt", str(receipt_path)]), 0)
        self.assertEqual(output.getvalue(), "audit_pass code=image_ok\n")
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["image_id"], ident)
        for tag_id in (ident, meta["config"]["digest"]):
            inventory = b"\n".join(json.dumps({"Repository": REPOSITORY, "Tag": tag, "ID": tag_id}).encode()
                                     for tag in ("latest", "sha-" + REVISION[:12]))
            if tag_id == ident:
                audit.verify_tags(inventory, REPOSITORY, REVISION, ident, receipt)
            else:
                with self.assertRaisesRegex(audit.AuditError, "tag_identity"):
                    audit.verify_tags(inventory, REPOSITORY, REVISION, ident, receipt)

    def test_oci_failure_emits_only_fixed_code_and_never_a_receipt(self):
        candidate = "ghp_" + "S" * 36
        entries, ident, _ = oci_fixture(statement={"synthetic": candidate})
        archive, context, receipt_path = (self.root / name for name in ("image.tar", "context", "receipt.json"))
        archive.write_bytes(tar_bytes(list(entries.items())))
        audit.prepare_context(sources(), context)
        with patch.object(audit, "committed_sources", return_value=sources()), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit.main(["image", "--revision", REVISION, "--context", str(context), "--archive", str(archive),
                                         "--image-id", ident, "--receipt", str(receipt_path)]), 1)
        self.assertEqual(output.getvalue(), "audit_failed code=secret_pattern\n")
        self.assertFalse(receipt_path.exists())
        self.assertTrue(candidate not in output.getvalue() and str(archive) not in output.getvalue())
