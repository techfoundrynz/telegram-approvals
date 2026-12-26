"""Closed build context and Docker-save project-layer verification. Never extracts an image."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import subprocess
import tarfile

APP_NAMES = ("__init__.py", "__main__.py", "bot.py", "http.py", "issue_state.py", "issues.py",
             "recovery.py", "services.py", "state.py")
APP_FILES = frozenset("approvalbot/" + name for name in APP_NAMES)
CONTEXT_FILES = APP_FILES | {"Dockerfile", ".dockerignore"}
IMAGE_FILES = frozenset("app/" + name for name in APP_FILES)
IMAGE_DIRS = frozenset(("app", "app/approvalbot", "app/data"))
DOCKERFILE = b'''FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_ENABLE_NETWORK=0
WORKDIR /app
COPY approvalbot /app/approvalbot
RUN mkdir /app/data && chown 10001:10001 /app/data
USER 10001:10001
CMD ["python", "-m", "approvalbot"]
'''
DOCKERIGNORE = b"*\n!approvalbot/\n!approvalbot/*.py\n!Dockerfile\n"
MAX_FILE = 1_000_000
MAX_JSON = 2_000_000
MAX_LAYER = 16_000_000
INDEX_TYPES = frozenset(("application/vnd.oci.image.index.v1+json",
                         "application/vnd.docker.distribution.manifest.list.v2+json"))
MANIFEST_TYPES = frozenset(("application/vnd.oci.image.manifest.v1+json",
                            "application/vnd.docker.distribution.manifest.v2+json"))
CONFIG_TYPES = frozenset(("application/vnd.oci.image.config.v1+json",
                          "application/vnd.docker.container.image.v1+json"))
LAYER_TYPES = frozenset(("application/vnd.oci.image.layer.v1.tar", "application/vnd.oci.image.layer.v1.tar+gzip",
                         "application/vnd.docker.image.rootfs.diff.tar", "application/vnd.docker.image.rootfs.diff.tar.gzip"))
# The same narrow, explicit pattern families used in the offline review, not an external scanner.
SECRET_PATTERNS = (
    rb"\b[0-9]{6,}:[A-Za-z0-9_-]{20,}\b",
    rb"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})",
    rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    rb"https?://[^\s\"'<>/@]+:[^\s\"'<>/@]+@",
)


class AuditError(Exception):
    """Only fixed developer-authored codes may reach diagnostics."""


def require(condition, code):
    if not condition:
        raise AuditError(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_secrets(data):
    require(not any(re.search(pattern, data) for pattern in SECRET_PATTERNS), "secret_pattern")


def check_sources(sources):
    require(set(sources) == CONTEXT_FILES, "context_allowlist")
    require(sources["Dockerfile"] == DOCKERFILE and sources[".dockerignore"] == DOCKERIGNORE, "unsupported_recipe")
    for data in sources.values():
        require(isinstance(data, bytes) and len(data) <= MAX_FILE, "source_size")
        check_secrets(data)


def git(repo, *args):
    try:
        return subprocess.check_output(["git", "--no-replace-objects", "-C", str(repo), *args], stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        raise AuditError("git_read") from None


def committed_sources(repo, revision):
    require(bool(re.fullmatch(r"[0-9a-f]{40}", revision)), "revision")
    require(git(repo, "rev-parse", "--verify", revision + "^{commit}").strip().decode() == revision, "revision")
    entries = {}
    for raw in git(repo, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if not raw:
            continue
        metadata, name_bytes = raw.split(b"\t", 1)
        name = name_bytes.decode("utf-8")
        if name in CONTEXT_FILES or name.startswith("approvalbot/"):
            mode, kind, ident = metadata.split()
            require(name in CONTEXT_FILES and mode == b"100644" and kind == b"blob", "committed_allowlist")
            entries[name] = ident.decode()
    require(set(entries) == CONTEXT_FILES, "committed_allowlist")
    # No worktree .env, ignored files, credential/config queries or environment reads.
    sources = {name: git(repo, "cat-file", "blob", ident) for name, ident in entries.items()}
    check_sources(sources)
    return sources


def prepare_context(sources, destination):
    check_sources(sources)
    destination = Path(destination)
    require(not destination.exists() and not destination.is_symlink(), "context_exists")
    destination.mkdir()
    destination.chmod(0o755)
    (destination / "approvalbot").mkdir()
    (destination / "approvalbot").chmod(0o755)
    for name in sorted(CONTEXT_FILES):
        (destination / name).write_bytes(sources[name])
        (destination / name).chmod(0o644)
    verify_context(sources, destination)


def verify_context(sources, context):
    check_sources(sources)
    context = Path(context)
    require(context.is_dir() and not context.is_symlink(), "context_directory")
    found = set()
    for path in context.rglob("*"):
        info = path.lstat()
        name = path.relative_to(context).as_posix()
        require(not stat.S_ISLNK(info.st_mode), "context_link")
        if stat.S_ISDIR(info.st_mode):
            require(name == "approvalbot", "context_directory")
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "context_special")
            found.add(name)
    # Refuse unknown files by metadata, without opening potential credential files.
    require(found == CONTEXT_FILES, "context_allowlist")
    for name in sorted(found):
        require((context / name).stat().st_size <= MAX_FILE, "source_size")
        data = (context / name).read_bytes()
        check_secrets(data)
        require(data == sources[name], "context_content")


def safe_name(name):
    require(isinstance(name, str) and bool(name) and "\\" not in name and "\x00" not in name,
            "archive_path")
    require(not name.startswith("/") and ".." not in name.split("/"), "archive_path")
    while name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    require(bool(name) and all(part not in ("", ".", "..") for part in name.split("/")), "archive_path")
    return name


def member_bytes(archive, member, limit):
    require(member.isfile() and not member.issparse() and 0 <= member.size <= limit, "archive_member")
    stream = archive.extractfile(member)
    require(stream is not None, "archive_member")
    with stream:
        data = stream.read(limit + 1)
    require(len(data) == member.size and len(data) <= limit, "archive_size")
    return data


def json_object(data):
    require(len(data) <= MAX_JSON, "json_size")
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise AuditError("json_format") from None


def descriptor_data(descriptor, data, allowed_types):
    require(isinstance(descriptor, dict) and isinstance(descriptor.get("mediaType"), str)
            and descriptor["mediaType"] in allowed_types, "descriptor_type")
    require(type(descriptor.get("size")) is int and descriptor["size"] == len(data), "descriptor_size")
    require(descriptor.get("digest") == "sha256:" + digest(data), "descriptor_identity")
    # No remote descriptor URLs, embedded alternatives or credential/helper lookups.
    require(descriptor.get("urls") in (None, []) and "data" not in descriptor, "external_descriptor")


def descriptor_blob(archive, members, descriptor, allowed_types, limit):
    require(isinstance(descriptor, dict) and isinstance(descriptor.get("mediaType"), str)
            and descriptor["mediaType"] in allowed_types, "descriptor_type")
    ident = descriptor.get("digest")
    require(isinstance(ident, str) and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", ident)), "descriptor_identity")
    name = "blobs/sha256/" + ident.removeprefix("sha256:")
    require(name in members, "descriptor_missing")
    data = member_bytes(archive, members[name], limit)
    descriptor_data(descriptor, data, allowed_types)
    check_secrets(data)
    return data


def image_manifest(data):
    manifest = json_object(data)
    require(isinstance(manifest, dict) and type(manifest.get("schemaVersion")) is int and manifest["schemaVersion"] == 2
            and isinstance(manifest.get("mediaType"), str) and manifest["mediaType"] in MANIFEST_TYPES
            and isinstance(manifest.get("layers"), list),
            "descriptor_manifest")
    return manifest


def verify_attestation(archive, members, descriptor, image_digest):
    annotations = descriptor.get("annotations")
    require(isinstance(annotations, dict)
            and annotations.get("vnd.docker.reference.type") == "attestation-manifest"
            and annotations.get("vnd.docker.reference.digest") == image_digest
            and descriptor.get("platform") == {"architecture": "unknown", "os": "unknown"}, "attestation_reference")
    manifest = image_manifest(descriptor_blob(archive, members, descriptor, MANIFEST_TYPES, MAX_JSON))
    raw_config = descriptor_blob(archive, members, manifest.get("config"), CONFIG_TYPES, MAX_JSON)
    config = json_object(raw_config)
    require(isinstance(config, dict) and config.get("architecture") == "unknown" and config.get("os") == "unknown",
            "attestation_config")
    settings = config.get("config", {})
    require(isinstance(settings, dict) and settings.get("Cmd") in (None, [])
            and settings.get("Entrypoint") in (None, []), "attestation_config")
    require(0 < len(manifest["layers"]) <= 8, "attestation_layers")
    for layer in manifest["layers"]:
        statement = json_object(descriptor_blob(archive, members, layer, {"application/vnd.in-toto+json"}, MAX_JSON))
        require(isinstance(statement, dict), "attestation_format")


def resolve_image_identity(archive, members, image_id, raw_config):
    """Config IDs (classic) or a cryptographically bound OCI manifest/index chain."""
    config_id = "sha256:" + digest(raw_config)
    if image_id == config_id:
        return None  # Existing classic config/diff-ID proof remains unchanged.
    name = "blobs/sha256/" + image_id.removeprefix("sha256:")
    require(name in members, "image_identity")
    data = member_bytes(archive, members[name], MAX_JSON)
    require("sha256:" + digest(data) == image_id, "image_identity")
    check_secrets(data)
    root = json_object(data)
    require(isinstance(root, dict) and type(root.get("schemaVersion")) is int and root["schemaVersion"] == 2,
            "descriptor_manifest")
    platform = None
    require(isinstance(root.get("mediaType"), str), "descriptor_type")
    if root["mediaType"] in INDEX_TYPES:
        descriptors = root.get("manifests")
        require(isinstance(descriptors, list) and 0 < len(descriptors) <= 9
                and all(isinstance(d, dict) for d in descriptors), "descriptor_index")
        runnable, attestations = [], []
        for descriptor in descriptors:
            annotations = descriptor.get("annotations", {})
            require(isinstance(annotations, dict), "descriptor_index")
            (attestations if annotations.get("vnd.docker.reference.type") == "attestation-manifest" else runnable).append(descriptor)
        require(len(runnable) == 1, "image_platform_count")
        descriptor = runnable[0]
        platform = descriptor.get("platform")
        require(isinstance(platform, dict) and platform.get("os") == "linux"
                and platform.get("architecture") in ("amd64", "arm64"), "image_platform")
        manifest = image_manifest(descriptor_blob(archive, members, descriptor, MANIFEST_TYPES, MAX_JSON))
        for attestation in attestations:
            verify_attestation(archive, members, attestation, descriptor["digest"])
    else:
        manifest = image_manifest(data)
    descriptor_data(manifest.get("config"), raw_config, CONFIG_TYPES)
    config = json_object(raw_config)
    require(isinstance(config, dict) and config.get("os") == "linux"
            and config.get("architecture") in ("amd64", "arm64"), "image_platform")
    if platform is not None:
        require(platform["os"] == config["os"] and platform["architecture"] == config["architecture"], "image_platform")
    return manifest["layers"]


def project_boundary(config):
    history = config.get("history")
    rootfs = config.get("rootfs")
    require(isinstance(rootfs, dict) and rootfs.get("type") == "layers", "rootfs_format")
    diffs = rootfs.get("diff_ids")
    require(isinstance(diffs, list) and all(isinstance(d, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", d)
                                          for d in diffs), "diff_ids")
    require(isinstance(history, list) and len(history) > 6 and all(isinstance(h, dict) for h in history), "history_format")
    require(all(type(h.get("empty_layer", False)) is bool for h in history), "history_format")
    require(sum(not h.get("empty_layer", False) for h in history) == len(diffs), "history_layers")
    commands = []
    for entry in history[-6:]:
        text = entry.get("created_by")
        require(isinstance(text, str), "history_format")
        text = text.strip().removesuffix(" # buildkit").removeprefix("/bin/sh -c #(nop) ").strip()
        commands.append(text)
    require(commands[0] == "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_ENABLE_NETWORK=0"
            and commands[1] == "WORKDIR /app"
            and (commands[2] == "COPY approvalbot /app/approvalbot" or
                 re.fullmatch(r"COPY dir:[0-9a-f]{64} in /app/approvalbot", commands[2]))
            and commands[3] in ("RUN /bin/sh -c mkdir /app/data && chown 10001:10001 /app/data",
                                "/bin/sh -c mkdir /app/data && chown 10001:10001 /app/data")
            and commands[4] == "USER 10001:10001"
            and commands[5] in ('CMD ["python" "-m" "approvalbot"]', 'CMD ["python","-m","approvalbot"]',
                                'CMD ["python", "-m", "approvalbot"]'), "unsupported_history")
    suffix = history[-6:]
    require(all(suffix[i].get("empty_layer", False) for i in (0, 4, 5))
            and not suffix[2].get("empty_layer", False) and not suffix[3].get("empty_layer", False), "history_flags")
    return sum(not h.get("empty_layer", False) for h in history[:-6]), diffs


def inspect_layer(data, sources, seen_files, seen_dirs):
    check_secrets(data)
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(MAX_LAYER + 1)
    require(len(data) <= MAX_LAYER, "layer_size")
    check_secrets(data)  # Also covers headers, deleted entries and trailing/padding bytes.
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as layer:
        seen = set()
        for index, member in enumerate(layer):
            require(index < 1000, "layer_members")
            name = safe_name(member.name)
            require(name not in seen, "duplicate_member")
            seen.add(name)
            require(not any(part.startswith(".wh.") for part in name.split("/")), "whiteout")
            require(all(key in ("mtime", "atime", "ctime") and isinstance(value, str)
                        and bool(re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,9})?", value))
                        for key, value in member.pax_headers.items()), "layer_metadata")
            if member.isdir():
                require(name in IMAGE_DIRS and not member.mode & 0o7000, "unexpected_directory")
                seen_dirs.add(name)
            else:
                require(member.isfile() and not member.issparse() and member.mode == 0o644, "layer_special")
                require(name in IMAGE_FILES, "unexpected_file")
                content = member_bytes(layer, member, MAX_FILE)
                check_secrets(content)
                require(content == sources[name.removeprefix("app/")], "image_content")
                seen_files.add(name)
    return data


def audit_image(archive_path, sources, revision, image_id):
    check_sources(sources)
    require(bool(re.fullmatch(r"[0-9a-f]{40}", revision)), "revision")
    require(bool(re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)), "image_id")
    with tarfile.open(archive_path, mode="r:") as archive:
        members = {}
        for index, member in enumerate(archive):
            require(index < 10000, "archive_members")
            name = safe_name(member.name)
            require(name not in members, "duplicate_archive_member")
            members[name] = member
        require("manifest.json" in members, "unsupported_export")
        manifests = json_object(member_bytes(archive, members["manifest.json"], MAX_JSON))
        require(isinstance(manifests, list) and len(manifests) == 1 and isinstance(manifests[0], dict), "manifest_format")
        manifest = manifests[0]
        config_name = safe_name(manifest.get("Config"))
        require(config_name in members, "config_missing")
        raw_config = member_bytes(archive, members[config_name], MAX_JSON)
        check_secrets(raw_config)
        descriptors = resolve_image_identity(archive, members, image_id, raw_config)
        config = json_object(raw_config)
        require(isinstance(config, dict), "config_format")
        settings = config.get("config")
        require(isinstance(settings, dict) and settings.get("User") == "10001:10001"
                and settings.get("WorkingDir") == "/app" and settings.get("Cmd") == ["python", "-m", "approvalbot"]
                and settings.get("Entrypoint") in (None, []), "image_settings")
        labels = settings.get("Labels")
        require(isinstance(labels, dict) and labels.get("org.opencontainers.image.revision") == revision, "image_revision")
        env = settings.get("Env")
        require(isinstance(env, list) and all(isinstance(e, str) for e in env), "image_env")
        for key, value in (("PYTHONDONTWRITEBYTECODE", "1"), ("PYTHONUNBUFFERED", "1"), ("BOT_ENABLE_NETWORK", "0")):
            require([e for e in env if e.split("=", 1)[0] == key] == [key + "=" + value], "image_env")
        boundary, diffs = project_boundary(config)
        layers = manifest.get("Layers")
        require(isinstance(layers, list) and len(layers) == len(diffs), "manifest_layers")
        if descriptors is not None:
            require(len(descriptors) == len(layers), "manifest_layers")
            # All descriptors must be local supported layer types, including the out-of-scope base.
            for descriptor in descriptors:
                require(isinstance(descriptor, dict) and isinstance(descriptor.get("mediaType"), str)
                        and descriptor["mediaType"] in LAYER_TYPES
                        and isinstance(descriptor.get("digest"), str)
                        and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]))
                        and type(descriptor.get("size")) is int and descriptor["size"] >= 0
                        and descriptor.get("urls") in (None, []) and "data" not in descriptor, "descriptor_type")
        seen_files, seen_dirs = set(), set()
        for index in range(boundary, len(layers)):
            name = safe_name(layers[index])
            require(name in members, "layer_missing")
            raw = member_bytes(archive, members[name], MAX_LAYER)
            if descriptors is not None:
                # Bind each project distribution blob to the captured manifest AND its config diff-ID.
                descriptor_data(descriptors[index], raw, LAYER_TYPES)
                compressed = descriptors[index]["mediaType"].endswith(("+gzip", ".gzip"))
                require(compressed == raw.startswith(b"\x1f\x8b"), "layer_encoding")
            uncompressed = inspect_layer(raw, sources, seen_files, seen_dirs)
            require("sha256:" + digest(uncompressed) == diffs[index], "layer_identity")
            # Classic Docker-save exports may include intermediate layer JSON metadata.
            metadata = name.rsplit("/", 1)[0] + "/json"
            if metadata in members:
                check_secrets(member_bytes(archive, members[metadata], MAX_JSON))
        require(seen_files == IMAGE_FILES and "app/data" in seen_dirs, "image_allowlist")
        return len(layers) - boundary


def verify_tags(data, repository, revision, image_id, receipt):
    require(bool(re.fullmatch(r"[0-9a-f]{40}", revision)), "revision")
    require(bool(re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)), "image_id")
    require(receipt == {"version": 1, "revision": revision, "image_id": image_id}, "audit_receipt")
    require(isinstance(repository, str) and bool(re.fullmatch(r"ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+", repository)), "repository")
    require(len(data) <= MAX_JSON, "json_size")
    records = [json_object(line) for line in data.splitlines() if line.strip()]
    require(len(records) == 2 and all(isinstance(row, dict) for row in records), "tag_inventory")
    require(all(isinstance(row.get("Tag"), str) for row in records), "tag_inventory")
    require(all(row.get("Repository") == repository and row.get("ID") == image_id for row in records), "tag_identity")
    require({row.get("Tag") for row in records} == {"latest", "sha-" + revision[:12]}, "tag_inventory")


def verify_runtime_listing(data):
    require(len(data) <= MAX_JSON, "runtime_files")
    lines = data.decode("utf-8").splitlines()
    require(len(lines) == len(IMAGE_FILES) and set(lines) == {"/" + name for name in IMAGE_FILES}, "runtime_files")


class QuietParser(argparse.ArgumentParser):
    def error(self, message):
        raise AuditError("arguments")


def main(argv=None):
    try:
        parser = QuietParser(description=__doc__)
        parser.add_argument("action")
        parser.add_argument("--repo", default=".")
        parser.add_argument("--revision", required=True)
        parser.add_argument("--context")
        parser.add_argument("--archive")
        parser.add_argument("--image-id")
        parser.add_argument("--repository")
        parser.add_argument("--tag-inventory")
        parser.add_argument("--receipt")
        parser.add_argument("--runtime-listing")
        args = parser.parse_args(argv)
        require(args.action in ("prepare", "image", "tags", "runtime"), "arguments")
        if args.action == "runtime":
            require(bool(re.fullmatch(r"[0-9a-f]{40}", args.revision)) and bool(args.runtime_listing), "arguments")
            path = Path(args.runtime_listing)
            require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_JSON, "runtime_files")
            verify_runtime_listing(path.read_bytes())
            print("audit_pass code=runtime_ok")
            return 0
        if args.action == "tags":
            require(bool(args.tag_inventory) and bool(args.repository) and bool(args.image_id) and bool(args.receipt), "arguments")
            path = Path(args.tag_inventory)
            require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_JSON, "tag_inventory")
            receipt_path = Path(args.receipt)
            require(receipt_path.is_file() and not receipt_path.is_symlink() and receipt_path.stat().st_size <= 1000, "audit_receipt")
            verify_tags(path.read_bytes(), args.repository, args.revision, args.image_id, json_object(receipt_path.read_bytes()))
            print("audit_pass code=tags_ok")
            return 0
        require(bool(args.context), "arguments")
        sources = committed_sources(args.repo, args.revision)
        if args.action == "prepare":
            prepare_context(sources, args.context)
            print("audit_pass code=context_ok")
        else:
            require(bool(args.archive) and bool(args.image_id) and bool(args.receipt), "arguments")
            receipt_path = Path(args.receipt)
            require(not receipt_path.exists() and not receipt_path.is_symlink(), "audit_receipt")
            verify_context(sources, args.context)
            audit_image(args.archive, sources, args.revision, args.image_id)
            receipt_path.write_text(json.dumps({"version": 1, "revision": args.revision, "image_id": args.image_id}), encoding="utf-8")
            print("audit_pass code=image_ok")
        return 0
    except AuditError as error:
        print("audit_failed code=" + str(error))
        return 1
    except Exception:
        # Never emit exception text, paths, tar/JSON contents, environment or candidate values.
        print("audit_failed code=invalid_input")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
