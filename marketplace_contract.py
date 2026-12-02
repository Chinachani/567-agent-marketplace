"""Publisher boundary shared by package manifests and browse-only discovery records.

The fixture is also validated with the desktop Zod schemas. Rejected fields are
reported by name only: upstream input can contain credentials or terminal codes.
"""
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
STABLE_VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\Z")
PLUGIN_API_VERSION = re.compile(r"\^\d+\.\d+\.\d+\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")


def validate_mcp_install_auth(package, authentication):
    server = package["server"]
    transport = server.get("type", "stdio")
    parameters = package.get("parameters", [])
    if not isinstance(parameters, list):
        raise ValueError("invalid MCP parameters")
    keys = set()
    required_secret = False
    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise ValueError("invalid MCP parameter")
        key = parameter.get("key")
        label = parameter.get("label")
        key_pattern = r"[A-Za-z_][A-Za-z0-9_]*" if transport == "stdio" else r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
        if not isinstance(key, str) or not re.fullmatch(key_pattern, key) or not isinstance(label, str) or not label.strip():
            raise ValueError("invalid MCP parameter key or label")
        canonical = key if transport == "stdio" else key.lower()
        if canonical in keys:
            raise ValueError("duplicate MCP parameter key")
        keys.add(canonical)
        for flag in ("required", "secret"):
            if not isinstance(parameter.get(flag, False), bool):
                raise ValueError("invalid MCP parameter flag")
        template = parameter.get("valueTemplate", "{value}")
        if not isinstance(template, str) or "{value}" not in template:
            raise ValueError("invalid MCP parameter value template")
        required_secret |= parameter.get("required", False) and parameter.get("secret", False)
    browser_auth = transport == "http" and package.get("browserAuth") is True
    if authentication == "api-key" and not required_secret:
        raise ValueError("MCP API-key authentication requires a required secret parameter")
    if authentication == "credentials" and not (required_secret or browser_auth):
        raise ValueError("MCP credential authentication requires a required secret parameter or browser authorization")
    if authentication == "oauth" and not browser_auth:
        raise ValueError("MCP OAuth authentication requires browser authorization")
    if transport in {"http", "sse"} and required_secret:
        url = urlsplit(server.get("url", ""))
        if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None:
            raise ValueError("remote MCP credentials require HTTPS without embedded credentials")


def validate_ability(item):
    if not isinstance(item, dict) or item.get("type") not in {"skill", "mcp", "plugin"}:
        raise ValueError("unsupported ability type")
    for field, pattern in (("slug", SLUG), ("version", VERSION)):
        if not isinstance(item.get(field), str) or not pattern.fullmatch(item[field]):
            raise ValueError(f"invalid {field}")
    limits = {"name": 512, "description": 20000, "license": 256,
              "author": 512, "icon": 2048, "category": 128}
    for field, limit in limits.items():
        value = item.get(field, "")
        if not isinstance(value, str) or len(value) > limit or (field == "name" and not value):
            raise ValueError(f"invalid {field}")
    version = item.get("configVersion", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("invalid configVersion")
    tags = item.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 16 or any(not isinstance(tag, str) or len(tag) > 128 for tag in tags):
        raise ValueError("invalid tags")
    labels = item.get("categoryI18n", {})
    if not isinstance(labels, dict) or any(not isinstance(value, str) for value in labels.values()):
        raise ValueError("invalid categoryI18n")
    source = item.get("source", {})
    path = source.get("path") if isinstance(source, dict) else None
    if not isinstance(path, str) or not path or "\\" in path or "\0" in path or ":" in path or path.startswith("/") or ".." in PurePosixPath(path).parts:
        raise ValueError("invalid source.path")
    if item["type"] == "mcp" and "config" in item:
        raise ValueError("MCP config belongs in mcp.json")
    detail = item.get("detail", {})
    if not isinstance(detail, dict):
        raise ValueError("invalid detail")
    locales = detail.get("i18n", {})
    if not isinstance(locales, dict):
        raise ValueError("invalid detail.i18n")
    for locale in [detail, *locales.values()]:
        if not isinstance(locale, dict):
            raise ValueError("invalid detail locale")
        for field in ("name", "description", "content"):
            if field in locale and not isinstance(locale[field], str):
                raise ValueError(f"invalid detail.{field}")
        meta = locale.get("meta", [])
        if not isinstance(meta, list):
            raise ValueError("invalid detail.meta")
        for link in meta:
            if not isinstance(link, dict) or not isinstance(link.get("value"), str) or not link["value"]:
                raise ValueError("invalid detail.meta entry")
            if "key" in link and link["key"] not in {"homepage", "repository", "docs", "license"}:
                raise ValueError("invalid detail.meta key")
        # Generated records do not emit rich presentation blocks/showcases.
        if locale.get("blocks") or locale.get("showcases"):
            raise ValueError("unsupported generated presentation blocks")
    if item["type"] == "plugin":
        releases = item.get("releases")
        if not isinstance(releases, list) or not releases:
            raise ValueError("invalid plugin releases")
        versions = set()
        for release in releases:
            if not isinstance(release, dict):
                raise ValueError("invalid plugin release")
            release_version = release.get("version")
            min_app_version = release.get("minAppVersion")
            api_version = release.get("pluginApiVersion")
            if (
                not isinstance(release_version, str)
                or not STABLE_VERSION.fullmatch(release_version)
                or release_version in versions
            ):
                raise ValueError("invalid plugin release version")
            if not isinstance(min_app_version, str) or not STABLE_VERSION.fullmatch(min_app_version):
                raise ValueError("invalid plugin minimum app version")
            if not isinstance(api_version, str) or not PLUGIN_API_VERSION.fullmatch(api_version):
                raise ValueError("invalid plugin API version")
            versions.add(release_version)
            for field in ("permissions", "commands"):
                values = release.get(field, [])
                if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                    raise ValueError(f"invalid plugin {field}")
            artifact = release.get("artifact")
            if not isinstance(artifact, dict):
                raise ValueError("invalid plugin artifact")
            url = artifact.get("url")
            digest = artifact.get("sha256")
            if (
                not isinstance(url, str)
                or not url.startswith("https://")
                or not isinstance(digest, str)
                or not SHA256.fullmatch(digest)
            ):
                raise ValueError("invalid plugin artifact")
    return item


def validate_manifest(manifest):
    if manifest.get("schemaVersion") != 3:
        raise ValueError("invalid schemaVersion")
    for field in ("name", "marketplaceVersion", "minAppVersion", "repository"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ValueError(f"invalid manifest {field}")
    if not VERSION.fullmatch(manifest["marketplaceVersion"]) or not SLUG.fullmatch(manifest["name"]):
        raise ValueError("invalid manifest identity")
    if not re.fullmatch(r"\d+\.\d+\.\d+", manifest["minAppVersion"]):
        raise ValueError("invalid minAppVersion")
    if not manifest["repository"].startswith("https://github.com/"):
        raise ValueError("invalid repository")
    seen = set()
    for item in manifest.get("abilities", []):
        validate_ability(item)
        if item["slug"] in seen:
            raise ValueError("duplicate ability slug")
        seen.add(item["slug"])
