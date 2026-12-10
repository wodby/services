#!/usr/bin/env python3

import argparse
import base64
import copy
import difflib
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
import yaml
from packaging.version import InvalidVersion, Version
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# The workflow runs this file as a script (scripts/ on the path) and also imports
# it as scripts.service_update_report from the repository root.
try:
    from image_changelog import ChangelogEntry, WodbyImageChangelog, render_changelog_entry
    from image_digests import ImageRegistry, analyze_rebuild, change_lines, render_rebuild_note
except ModuleNotFoundError as error:
    if error.name not in ("image_changelog", "image_digests"):
        raise
    from scripts.image_changelog import ChangelogEntry, WodbyImageChangelog, render_changelog_entry
    from scripts.image_digests import ImageRegistry, analyze_rebuild, change_lines, render_rebuild_note


README_SERVICE_REPO_RE_TEMPLATE = r"https://github\.com/{owner}/(?P<repo>service-[A-Za-z0-9._-]+)(?:/)?(?=[)\s|]|$)"
README_MANAGED_SERVICES_HEADING = "## Managed services"
EXCLUDED_README_REPOS = {"service"}
GITLAB_REPOS = ("service-gitlab", "service-gitlab-runner")
GITLAB_RUNNER_IMAGE = "registry.gitlab.com/gitlab-org/gitlab-runner"
DOCKER_TOKEN_URL = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
GHCR_TOKEN_URL = "https://ghcr.io/token?scope=repository:{repo}:pull"
REGISTRY_TAGS_URL = "https://{registry}/v2/{repo}/tags/list?n=10000"
GITHUB_CONTENTS_URL = "https://api.github.com/repos/{owner}/{repo}/contents/{path}"
GITHUB_REF_URL = "https://api.github.com/repos/{owner}/{repo}/git/ref/{ref_path}"
GITHUB_TAGS_URL = "https://api.github.com/repos/{owner}/{repo}/tags?per_page=100&page={page}"
WODBY_CHART_URL = "https://raw.githubusercontent.com/{owner}/charts/main/{chart}/Chart.yaml"
ARTIFACTHUB_CHANGES_ANNOTATION = "artifacthub.io/changes"
OCI_IMAGE_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
ENDOFLIFE_PRODUCTS_URL = "https://endoflife.date/api/v1/products"
ENDOFLIFE_PRODUCT_URL = "https://endoflife.date/api/v1/products/{product}/"
TAILSCALE_STABLE_URL = "https://pkgs.tailscale.com/stable/"
# Dropped connections, timeouts, rate limits, and server errors are retried with exponential backoff before a
# request fails, so a single transient GitHub, registry, or endoflife.date failure does not abort a whole run.
HTTP_RETRY_ATTEMPTS = 4
HTTP_RETRY_BACKOFF_FACTOR = 2
HTTP_RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
SSH_SIGNATURE_BLOCK_RE = re.compile(
    r"(?ms)^[ \t]*-----BEGIN SSH SIGNATURE-----\r?\n"
    r".*?^[ \t]*-----END SSH SIGNATURE-----[ \t]*(?:\r?\n)?"
)

EOL_PRODUCT_ALIASES = {
    "aspnetcore": "dotnet",
    "cloud-mariadb": "mariadb",
    "cloud-mysql": "mysql",
    "cloud-postgres": "postgresql",
    "httpd": "apache-http-server",
    "java": "eclipse-temurin",
    "nextjs": "nodejs",
    "nginx-proxy": "nginx",
    "node": "nodejs",
    "php-httpd": "apache-http-server",
    "postgis": "postgresql",
    "postgres": "postgresql",
    "spring-boot": "eclipse-temurin",
    "varnish": "vinyl-cache",
    "vinyl": "vinyl-cache",
}

FALLBACK_VERSION_SOURCES: dict[str, dict[str, Any]] = {
    "adminer": {
        "label": "Adminer",
        "source_label": "vrana/adminer GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "vrana",
        "repo": "adminer",
        "current_field": "version",
        "comparison": "major",
    },
    "chatwoot": {
        "label": "Chatwoot",
        "source_label": "chatwoot/chatwoot GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "chatwoot",
        "repo": "chatwoot",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "distribution": {
        "label": "Distribution",
        "source_label": "distribution/distribution GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "distribution",
        "repo": "distribution",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "frps": {
        "label": "FRP",
        "source_label": "fatedier/frp GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "fatedier",
        "repo": "frp",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "ghost": {
        "label": "Ghost",
        "source_label": "TryGhost/Ghost GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "TryGhost",
        "repo": "Ghost",
        "current_field": "version",
        "comparison": "major",
    },
    "mongoku": {
        "label": "Mongoku",
        "source_label": "huggingface/Mongoku GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "huggingface",
        "repo": "Mongoku",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "netbird": {
        "label": "NetBird",
        "source_label": "netbirdio/netbird GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "netbirdio",
        "repo": "netbird",
        "current_field": "version",
        "comparison": "major",
    },
    "rustdesk": {
        "label": "RustDesk Server",
        "source_label": "rustdesk/rustdesk-server GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "rustdesk",
        "repo": "rustdesk-server",
        "current_field": "version",
        "comparison": "major",
    },
    "open-webui": {
        "label": "Open WebUI",
        "source_label": "open-webui/open-webui GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "open-webui",
        "repo": "open-webui",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "t3code": {
        "label": "T3 Code",
        "source_label": "pingdotgg/t3code GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "pingdotgg",
        "repo": "t3code",
        "current_field": "version",
        "comparison": "major",
    },
    "victoria-metrics": {
        "label": "VictoriaMetrics",
        "source_label": "VictoriaMetrics/VictoriaMetrics GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "VictoriaMetrics",
        "repo": "VictoriaMetrics",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "vllm": {
        "label": "vLLM",
        "source_label": "vllm-project/vllm GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "vllm-project",
        "repo": "vllm",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "supabase": {
        "label": "Supabase self-hosted",
        "source_label": "supabase/supabase GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "supabase",
        "repo": "supabase",
        "current_field": "version",
        "comparison": "minor_family",
        "tag_prefix": "self-hosted/v",
    },
    "supabase-postgres": {
        "label": "Supabase PostgreSQL",
        "source_label": "supabase/postgres published image tags",
        "report_only": True,
        "kind": "image_tags",
        "image": "supabase/postgres",
        "current_field": "version",
        "comparison": "major",
    },
    "3xui": {
        "label": "3X UI",
        "source_label": "MHSanaei/3x-ui GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "MHSanaei",
        "repo": "3x-ui",
        "current_field": "tag",
        "comparison": "major",
    },
    "dagster": {
        "label": "Dagster",
        "source_label": "dagster/dagster-celery-k8s image tags",
        "report_only": True,
        "kind": "image_tags",
        "image": "dagster/dagster-celery-k8s",
        "current_field": "tag",
        "comparison": "major",
    },
    "gotenberg": {
        "label": "Gotenberg",
        "source_label": "gotenberg/gotenberg GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "gotenberg",
        "repo": "gotenberg",
        "current_field": "tag",
        "comparison": "major",
    },
    "mailpit": {
        "label": "Mailpit",
        "source_label": "axllent/mailpit GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "axllent",
        "repo": "mailpit",
        "current_field": "tag",
        "comparison": "major",
    },
    "nfs-provisioner": {
        "label": "NFS-Ganesha",
        "source_label": "nfs-ganesha/nfs-ganesha GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "nfs-ganesha",
        "repo": "nfs-ganesha",
        "current_field": "tag",
        "comparison": "major",
    },
    "opensmtpd": {
        "label": "OpenSMTPD Portable",
        "source_label": "OpenSMTPD/OpenSMTPD GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "OpenSMTPD",
        "repo": "OpenSMTPD",
        "current_field": "version",
        "comparison": "major",
    },
    "tailscale": {
        "label": "Tailscale stable",
        "source_label": "Tailscale stable package index",
        "report_only": True,
        "kind": "tailscale_stable",
        "current_field": "version",
        "comparison": "minor_family",
    },
    "aws-lb-controller": {
        "label": "AWS Load Balancer Controller",
        "source_label": "kubernetes-sigs/aws-load-balancer-controller GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "kubernetes-sigs",
        "repo": "aws-load-balancer-controller",
        "current_field": "helm_app_version",
        "comparison": "major",
    },
    "envoy-gateway": {
        "label": "Envoy Gateway",
        "source_label": "envoyproxy/gateway GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "envoyproxy",
        "repo": "gateway",
        "current_field": "helm_version",
        "comparison": "major",
    },
    "external-secrets": {
        "label": "External Secrets Operator",
        "source_label": "external-secrets/external-secrets GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "external-secrets",
        "repo": "external-secrets",
        "current_field": "helm_version",
        "comparison": "minor_family",
    },
    "frpc": {
        "label": "FRP",
        "source_label": "fatedier/frp GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "fatedier",
        "repo": "frp",
        "current_field": "wodby_chart_image_tag",
        "comparison": "minor_family",
    },
    "kube-state-metrics": {
        "label": "Kube State Metrics",
        "source_label": "kubernetes/kube-state-metrics GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "kubernetes",
        "repo": "kube-state-metrics",
        "current_field": "helm_app_version",
        "comparison": "major",
    },
    "metrics-server": {
        "label": "Metrics Server",
        "source_label": "kubernetes-sigs/metrics-server GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "kubernetes-sigs",
        "repo": "metrics-server",
        "current_field": "helm_app_version",
        "comparison": "minor_family",
    },
    "monitoring": {
        "label": "Grafana Alloy",
        "source_label": "grafana/alloy GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "grafana",
        "repo": "alloy",
        "current_field": "helm_app_version",
        "comparison": "major",
    },
    "node-exporter": {
        "label": "Node Exporter",
        "source_label": "prometheus/node_exporter GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "prometheus",
        "repo": "node_exporter",
        "current_field": "helm_app_version",
        "comparison": "major",
    },
    "prometheus": {
        "label": "Prometheus",
        "source_label": "prometheus/prometheus GitHub tags",
        "report_only": True,
        "kind": "github_tags",
        "owner": "prometheus",
        "repo": "prometheus",
        "current_field": "wodby_chart_image_tag",
        "comparison": "minor_family",
    },
}

# Rolling option versions keep a fixed service option name while their Wodby
# revision tag advances across version lines (for example Discourse monthly
# `release` moving 2026.11-r34 -> 2026.12-r35, or OpenClaw `latest` moving
# 2026-r33 -> 2027-r34).
ROLLING_OPTION_VERSIONS = frozenset({"latest", "release"})
# Pinned channel option versions (such as Discourse `esr`) keep a fixed option
# name while advancing revisions within their configured tag's version line
# (2026.7-r34 -> 2026.7-r35) without jumping onto another line (2026.11-r35).
PINNED_CHANNEL_OPTION_VERSIONS = frozenset({"esr"})
NAMED_CHANNEL_OPTION_VERSIONS = ROLLING_OPTION_VERSIONS | PINNED_CHANNEL_OPTION_VERSIONS

WODBY_TAG_RE = re.compile(
    r"^(?P<base>\d+(?:\.\d+)*)"
    r"(?:-(?P<variant>[a-z][a-z0-9]*(?:-[a-z][a-z0-9]*)*?))?"
    r"-(?P<release>r(?:0|[1-9]\d*)|\d+(?:\.\d+)*)$"
)
EXTERNAL_TAG_RE = re.compile(r"^(?P<prefix>v?)(?P<base>\d+(?:\.\d+)*)(?P<variant>-[A-Za-z0-9._-]+)?$")
# MinIO-style release tags, such as Silo's RELEASE.2026-11-12T00-00-00Z: one continuous release line ordered by
# timestamp, with optional variants such as -distroless or -arm64.
RELEASE_TIMESTAMP_TAG_RE = re.compile(
    r"^RELEASE\.(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)(?P<variant>-[A-Za-z0-9._-]+)?$"
)
# Jitsi-style stable build tags, such as stable-11509 and its rebuild stable-11509-1: one release line ordered by
# build number, then rebuild number.
STABLE_BUILD_TAG_RE = re.compile(r"^stable-(?P<build>\d+)(?:-(?P<rebuild>\d+))?$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SEMVER_TAG_RE = re.compile(r"^(?P<prefix>v?)(?P<version>\d+\.\d+\.\d+)$")
CARET_CONSTRAINT_RE = re.compile(r"^\^(?P<version>v?\d+\.\d+(?:\.\d+)?)$")
SOURCE_VERSION_TAG_RE = re.compile(r"^[vV]?(?P<version>\d+(?:\.\d+)*)(?:p(?P<portable>\d+))?$")
TAILSCALE_STABLE_OPTION_RE = re.compile(r'<option value="(?P<version>\d+\.\d+\.\d+)"')
GITHUB_REPO_URL_RE = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
MAJOR_CONSTRAINT_RE = re.compile(r"^\^v?(?P<major>\d+)(?:\.x)?$")

NOTIFICATION_GROUP_ORDER = [
    "major_version",
    "helm_major_version",
    "missing_version_source",
    "missing_eol",
    "stale_eol",
]
NOTIFICATION_GROUP_TITLES = {
    "major_version": "New Major Version Detected",
    "helm_major_version": "New Helm Major Version Detected",
    "missing_version_source": "No Source for Version Checks Found",
    "missing_eol": "No EOL Could Be Found",
    "stale_eol": "EOL Date Needs Review",
}


def empty_notification_groups() -> dict[str, list[str]]:
    return {group: [] for group in NOTIFICATION_GROUP_ORDER}


def compact_notification_groups(groups: dict[str, list[str]]) -> dict[str, list[str]]:
    return {group: messages for group, messages in groups.items() if messages}


def add_grouped_notification(result: dict[str, Any], group: str, message: str) -> None:
    result.setdefault("notifications", []).append(message)
    result.setdefault("notification_groups", {}).setdefault(group, []).append(message)


def merge_notification_groups(target: dict[str, list[str]], source: dict[str, list[str]] | None) -> None:
    for group, messages in (source or {}).items():
        target.setdefault(group, []).extend(messages)


def add_repo_notification(
    notifications: list[str],
    notification_groups: dict[str, list[str]],
    group: str,
    message: str,
) -> None:
    notifications.append(message)
    notification_groups.setdefault(group, []).append(message)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate a service update report.")
    parser.add_argument("--readme", default="README.md", help="Path to the README that lists the service repos.")
    parser.add_argument("--owner", default="wodby", help="GitHub owner/org that owns the service repos.")
    parser.add_argument("--repo-filter", default="", help="Optional regex filter for repo names.")
    parser.add_argument(
        "--build-boilerplate-mode",
        "--build-template-mode",
        dest="build_boilerplate_mode",
        choices=("off", "report"),
        default="report",
        help="Whether service build boilerplate references are checked and included in the report.",
    )
    parser.add_argument(
        "--output-dir",
        default="artifacts/service-update-report",
        help="Directory where markdown and JSON reports will be written.",
    )
    return parser.parse_args()


def development_image_tag(tag: str) -> str | None:
    """Return the development companion of a Wodby image tag, including variants."""
    match = WODBY_TAG_RE.fullmatch(tag)
    if match is None:
        return None
    variant = f"-{match.group('variant')}" if match.group("variant") else ""
    return f"{match.group('base')}{variant}-dev-{match.group('release')}"


def parse_version(value: str | None) -> Version | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("v"):
        text = text[1:]
    try:
        return Version(text)
    except InvalidVersion:
        return None


def parse_source_version(value: Any) -> Version | None:
    text = str(value or "").strip()
    if not text:
        return None

    lowered = text.lower()
    if any(marker in lowered for marker in ("alpha", "beta", "dev", "rc", "snapshot")):
        return None

    match = SOURCE_VERSION_TAG_RE.match(text)
    if not match:
        return None

    version = match.group("version")
    portable = match.group("portable")
    if portable is not None:
        version = f"{version}.post{portable}"

    parsed = parse_version(version)
    if parsed is None or parsed.is_prerelease:
        return None
    return parsed


def latest_source_version(values: list[str] | set[str]) -> tuple[Version, str] | None:
    candidates: list[tuple[Version, str]] = []
    for value in values:
        parsed = parse_source_version(value)
        if parsed is not None:
            candidates.append((parsed, str(value)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0]


def configured_source_versions(options: list[Any], current_field: str) -> list[tuple[Version, str]]:
    candidates: list[tuple[Version, str]] = []
    fallback_fields = ["tag", "version"] if current_field != "tag" else ["version"]
    for option in options:
        if not isinstance(option, dict):
            continue
        value = option.get(current_field)
        if value is None:
            for field in fallback_fields:
                value = option.get(field)
                if value is not None:
                    break
        parsed = parse_source_version(value)
        if parsed is not None:
            candidates.append((parsed, str(value)))
    return candidates


def parse_github_repo_url(value: Any) -> tuple[str, str] | None:
    match = GITHUB_REPO_URL_RE.match(str(value or "").strip())
    if not match:
        return None
    return match.group("owner"), match.group("repo")


def latest_matching_major_tag(tags: set[str], major: int) -> tuple[str, Version] | None:
    candidates: list[tuple[Version, str]] = []
    for tag in tags:
        parsed = parse_source_version(tag)
        if parsed is None or parsed.is_prerelease or parsed.major != major:
            continue
        candidates.append((parsed, tag))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    parsed, tag = candidates[0]
    return tag, parsed


def latest_source_tag(tags: set[str]) -> tuple[str, Version] | None:
    latest = latest_source_version(tags)
    if latest is None:
        return None
    parsed, tag = latest
    return tag, parsed


def manifest_relative_path(manifest_path: str, value: Any) -> str:
    path = str(value or "").strip().strip("/")
    if not path:
        return path
    if "/" not in manifest_path:
        return path
    manifest_dir = manifest_path.rsplit("/", 1)[0]
    return f"{manifest_dir}/{path}"


def version_family_label(version: Version, depth: int = 2) -> str:
    release = version.release
    if len(release) < depth:
        release = release + (0,) * (depth - len(release))
    return ".".join(str(part) for part in release[:depth])


def exact_match(base: str, wanted: str) -> bool:
    return base == wanted


def family_match(base: str, wanted: str) -> bool:
    return base == wanted or base.startswith(f"{wanted}.")


def normalized_manifest_eol(value: str) -> str:
    return f"{value}T00:00:00+00:00"


def release_latest_patch(release: dict[str, Any]) -> tuple[str, str] | None:
    """Return the name and ISO date of an endoflife.date release cycle's latest patch, when both are known."""
    latest = release.get("latest")
    if not isinstance(latest, dict):
        return None
    name = latest.get("name")
    released = latest.get("date")
    if not isinstance(released, str) or not ISO_DATE_RE.match(released):
        return None
    return (str(name or release.get("name") or ""), released)


def eol_date_from_manifest(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if ISO_DATE_RE.match(text):
        return text
    if len(text) >= 10 and ISO_DATE_RE.match(text[:10]):
        return text[:10]
    return None


def major_version(value: str | None) -> int | None:
    parsed = parse_version(value)
    return parsed.major if parsed is not None else None


def is_newer_version(candidate: str, current: str) -> bool:
    """Report whether candidate is a newer version than current; unparsable versions are never newer."""
    parsed_candidate = parse_version(candidate)
    parsed_current = parse_version(current)
    return parsed_candidate is not None and parsed_current is not None and parsed_candidate > parsed_current


def is_major_version_change(current: str, latest: str) -> bool:
    current_major = major_version(current)
    latest_major = major_version(latest)
    return current_major is not None and latest_major is not None and latest_major > current_major


def normalize_service_key(value: str | None) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("service-"):
        text = text[len("service-"):]
    return text.replace("_", "-")


def normalize_change_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def format_diff_value(value: Any) -> str:
    normalized = normalize_change_value(value)
    return normalized if normalized is not None else "null"


def image_has_own_reference(image: str) -> bool:
    """Whether a container image names its own tag or digest instead of taking the option's tag."""
    return "@" in image or ":" in image.rsplit("/", 1)[-1]


def make_planned_change(
    manifest_path: str,
    field_path: str,
    key: str,
    before: Any,
    after: Any,
    description: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    change = {
        "file": manifest_path,
        "path": field_path,
        "key": key,
        "before": normalize_change_value(before),
        "after": normalize_change_value(after),
        "description": description,
    }
    if extra:
        change.update(extra)
    return change


def duplicate_option_versions(options: list[Any]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for option in options:
        if not isinstance(option, dict) or option.get("version") is None:
            continue
        version = str(option["version"])
        if version in seen:
            duplicates.add(version)
        seen.add(version)
    return duplicates


def raw_options_by_version(raw_options: list[Any]) -> dict[str, dict[str, Any]]:
    duplicates = duplicate_option_versions(raw_options)
    return {
        str(option.get("version")): option
        for option in raw_options
        if isinstance(option, dict) and option.get("version") is not None and str(option.get("version")) not in duplicates
    }


def duplicate_crd_chart_names(crd_charts: list[Any]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for chart in crd_charts:
        if not isinstance(chart, dict) or chart.get("name") is None:
            continue
        name = str(chart["name"])
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    return duplicates


def raw_crd_charts_by_name(raw_crd_charts: list[Any]) -> dict[str, dict[str, Any]]:
    duplicates = duplicate_crd_chart_names(raw_crd_charts)
    return {
        str(chart.get("name")): chart
        for chart in raw_crd_charts
        if isinstance(chart, dict) and chart.get("name") is not None and str(chart.get("name")) not in duplicates
    }


def render_planned_diffs(planned_changes: list[dict[str, Any]]) -> list[str]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for change in planned_changes:
        manifest_path = str(change.get("file") or "service.yml")
        grouped.setdefault(manifest_path, []).append(change)

    diffs: list[str] = []
    for manifest_path, changes in grouped.items():
        lines = [
            f"diff --git a/{manifest_path} b/{manifest_path}",
            f"--- a/{manifest_path}",
            f"+++ b/{manifest_path}",
        ]
        for change in changes:
            key = str(change.get("key") or "value")
            path = str(change.get("path") or key)
            diff_before_lines = change.get("diff_before_lines")
            diff_after_lines = change.get("diff_after_lines")
            if isinstance(diff_before_lines, list) or isinstance(diff_after_lines, list):
                unified = list(
                    difflib.unified_diff(
                        diff_before_lines or [],
                        diff_after_lines or [],
                        fromfile=f"a/{manifest_path}",
                        tofile=f"b/{manifest_path}",
                        lineterm="",
                    )
                )
                rendered_lines = unified[2:]
                if not rendered_lines and change.get("before_sha256") != change.get("after_sha256"):
                    rendered_lines = [
                        "@@ exact file content @@",
                        f"-sha256: {change.get('before_sha256') or 'missing'}",
                        f"+sha256: {change.get('after_sha256') or 'missing'}",
                        " content differs only in line endings or a trailing newline",
                    ]
                lines.extend(rendered_lines)
            else:
                lines.append(f"@@ {path} @@")
                lines.append(f"-{key}: {format_diff_value(change.get('before'))}")
                lines.append(f"+{key}: {format_diff_value(change.get('after'))}")
        diffs.append("\n".join(lines))
    return diffs


def latest_stable_semver_tag(tags: set[str]) -> tuple[str, str, Version] | None:
    candidates: list[tuple[Version, str, str]] = []
    for tag in tags:
        match = SEMVER_TAG_RE.match(tag)
        if not match:
            continue
        parsed = parse_version(match.group("version"))
        if parsed is None or parsed.is_prerelease:
            continue
        candidates.append((parsed, tag, match.group("prefix")))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    parsed, tag, prefix = candidates[0]
    return tag, prefix, parsed


def semver_tag_candidates(tags: set[str]) -> list[tuple[Version, str, str]]:
    candidates: list[tuple[Version, str, str]] = []
    for tag in tags:
        match = SEMVER_TAG_RE.match(tag)
        if not match:
            continue
        parsed = parse_version(match.group("version"))
        if parsed is None or parsed.is_prerelease:
            continue
        candidates.append((parsed, tag, match.group("prefix")))
    candidates.sort(reverse=True)
    return candidates


def parse_caret_constraint(value: Any) -> Version | None:
    match = CARET_CONSTRAINT_RE.match(str(value or "").strip())
    if not match:
        return None
    return parse_version(match.group("version"))


def caret_upper_bound(base: Version) -> Version:
    if base.major > 0:
        return Version(f"{base.major + 1}.0.0")
    if base.minor > 0 or len(base.release) == 2:
        return Version(f"0.{base.minor + 1}.0")
    return Version(f"0.0.{base.micro + 1}")


def latest_matching_caret_tag(tags: set[str], base: Version) -> tuple[str, Version] | None:
    upper_bound = caret_upper_bound(base)
    for parsed, tag, _prefix in semver_tag_candidates(tags):
        if base <= parsed < upper_bound:
            return tag, parsed
    return None


def label_prefix(change: dict[str, Any]) -> str:
    label = str(change.get("service_label") or "").strip()
    return f"{label}: " if label else ""


def render_maintenance_summaries(planned_changes: list[dict[str, Any]]) -> list[str]:
    """Summarize manifest-only updates without repeating customer-facing changes."""
    lines: list[str] = []
    image_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for change in planned_changes:
        if change.get("change_type") != "image_tag":
            continue
        key = (
            str(change.get("service_label") or "").strip(),
            str(change.get("image") or "image"),
        )
        image_groups.setdefault(key, []).append(change)
    for (service_label, image), changes in image_groups.items():
        prefix = f"{service_label}: " if service_label else ""
        lines.append(f"{prefix}{summarize_image_tag_changes(image, changes)}")

    digest_groups: dict[tuple[str, str, str], list[str]] = {}
    for change in planned_changes:
        if change.get("change_type") != "image_digest" or change.get("digest_kind") == "tag":
            continue
        key = (
            str(change.get("service_label") or "").strip(),
            str(change.get("image") or "image"),
            str(change.get("digest_kind") or "pin"),
        )
        reference = f"`{change.get('image_tag') or change.get('image_version')}`"
        if reference not in digest_groups.setdefault(key, []):
            digest_groups[key].append(reference)
    for (service_label, image, kind), _references in digest_groups.items():
        prefix = f"{service_label}: " if service_label else ""
        if kind == "rebuild":
            lines.append(f"{prefix}{image} image digest updated to the rebuilt image")
        else:
            lines.append(f"{prefix}{image} image pinned by digest")

    for change in planned_changes:
        change_type = change.get("change_type")
        if change_type in ("image_tag", "image_digest"):
            continue
        after = format_diff_value(change.get("display_after", change.get("after")))
        prefix = label_prefix(change)
        if change_type == "helm_chart":
            chart = str(change.get("helm_chart") or "chart")
            lines.append(f"{prefix}Helm chart `{chart}` updated to `{after}`")
        elif change_type == "container_image":
            lines.append(f"{prefix}Supabase component image updated to `{after}`")
        elif change_type == "bootstrap_image":
            lines.append(f"{prefix}Supabase bootstrap image updated to `{after}`")
        elif change_type == "supabase_bundle":
            lines.append(f"{prefix}Supabase self-hosted bundle updated to `{after}`")
        elif change_type == "application_tag":
            lines.append(f"{prefix}GitLab application updated to `{after}`")
        elif change_type == "crd_helm_chart":
            chart = str(change.get("crd_chart") or change.get("helm_chart") or "CRD chart")
            lines.append(f"{prefix}CRD Helm chart `{chart}` updated to `{after}`")
        elif change_type == "eol":
            product = str(change.get("product_label") or "").strip()
            version = str(change.get("version") or "unknown")
            product_suffix = f" for {product}" if product else ""
            lines.append(f"{prefix}EOL{product_suffix} version `{version}` updated to `{after}`")
        elif change_type == "parent_service_version":
            parent_repo = str(change.get("parent_repo") or "base service")
            lines.append(f"{prefix}Base service `{parent_repo}` updated to `{after}`")
        else:
            field_path = str(change.get("path") or change.get("key") or "value")
            lines.append(f"{prefix}`{field_path}` updated to `{after}`")
    return lines


def join_words(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def image_tag_revision(tag: str) -> str | None:
    """The shared revision (`r18`) of a Wodby image tag, or None for other tags."""
    match = WODBY_TAG_RE.fullmatch(tag or "")
    if not match or not match.group("release").startswith("r"):
        return None
    return match.group("release")


def summarize_image_tag_changes(image: str, changes: list[dict[str, Any]]) -> str:
    """One line for an image's tag updates: the new revision, and only the options it skipped."""
    production = [change for change in changes if not change.get("development")] or changes
    revisions = {image_tag_revision(format_diff_value(change.get("after"))) for change in production}
    if len(revisions) == 1 and None not in revisions:
        revision = next(iter(revisions))
        option_tags = production[0].get("image_option_tags") or {}
        left_behind = [version for version, tag in option_tags.items() if image_tag_revision(tag) != revision]
        updated = [version for version in option_tags if version not in left_behind]
        line = f"{image} image revision updated to {revision}"
        if left_behind and len(left_behind) <= len(updated):
            line += f" except {join_words(left_behind)}"
        elif left_behind:
            line += f" for {join_words(updated)}"
        return line
    if all(revision is not None for revision in revisions):
        by_revision: dict[str, list[str]] = {}
        for change in production:
            revision = image_tag_revision(format_diff_value(change.get("after")))
            version = str(change.get("image_version") or "")
            if version not in by_revision.setdefault(revision, []):
                by_revision[revision].append(version)
        parts = [f"{revision} for {join_words(versions)}" for revision, versions in by_revision.items()]
        return f"{image} image revisions updated: {'; '.join(parts)}"
    targets: list[str] = []
    for change in production:
        target = f"`{format_diff_value(change.get('after'))}`"
        if target not in targets:
            targets.append(target)
    return f"{image} image updated to {join_words(targets)}"


def render_release_description(
    _repo: str,
    _previous_tag: str,
    next_tag: str,
    planned_changes: list[dict[str, Any]],
) -> str:
    lines = [f"Release {next_tag}"]

    chart_note_blocks = render_helm_chart_change_notes(planned_changes)
    if chart_note_blocks:
        lines.append("")
        lines.append("Helm chart changes:")
        lines.extend(chart_note_blocks)
    image_note_blocks = render_image_change_notes(planned_changes) + render_image_rebuild_notes(planned_changes)
    if image_note_blocks:
        lines.append("")
        lines.append("Image changes:")
        lines.extend(image_note_blocks)
    shown = {change_block_identity(block) for block in split_change_blocks(image_note_blocks)}
    base_note_blocks = render_base_service_change_notes(planned_changes, shown)
    if base_note_blocks:
        lines.append("")
        lines.append("Base service changes:")
        lines.extend(base_note_blocks)
    maintenance_summaries = merge_manifest_lines(render_maintenance_summaries(planned_changes), planned_changes)
    if maintenance_summaries:
        lines.append("")
        for summary in maintenance_summaries:
            lines.append(f"({summary})")
    return "\n".join(lines)


def split_change_blocks(lines: list[str]) -> list[list[str]]:
    """Group rendered lines into top-level bullet blocks."""
    blocks: list[list[str]] = []
    for line in lines:
        if line.startswith("- ") or not blocks:
            blocks.append([line])
        else:
            blocks[-1].append(line)
    return blocks


def merge_manifest_lines(lines: list[str], planned_changes: list[dict[str, Any]]) -> list[str]:
    """Write a line that several manifests share once, naming them together."""
    labels = sorted(
        {str(change.get("service_label") or "").strip() for change in planned_changes} - {""},
        key=len,
        reverse=True,
    )
    merged: dict[str, list[str]] = {}
    for line in lines:
        label = next((label for label in labels if line.startswith(f"{label}: ")), "")
        text = line[len(label) + 2:] if label else line
        holders = merged.setdefault(text, [])
        if label not in holders:
            holders.append(label)
    result: list[str] = []
    for text, holders in merged.items():
        named = [holder for holder in holders if holder]
        if "" in holders or not named:
            result.append(text)
        else:
            result.append(f"{join_words(named)}: {text}")
    return result


def render_helm_chart_change_notes(planned_changes: list[dict[str, Any]]) -> list[str]:
    """Render customer-facing chart changes without chart version metadata."""
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for change in planned_changes:
        for note in change.get("chart_change_notes") or []:
            for entry in note.get("changes") or []:
                kind = str(entry.get("kind") or "changed").strip().lower()
                description = str(entry.get("description") or "").strip()
                identity = (kind, description)
                if not description or identity in seen:
                    continue
                seen.add(identity)
                entries.append({"kind": kind, "description": description})

    lines: list[str] = []
    for entry in entries:
        label = entry["kind"].replace("_", " ").capitalize()
        lines.append(f"- {label}: {entry['description']}")
    return lines


def strip_ssh_signature_blocks(message: str) -> str:
    """Remove raw SSH signatures that GitHub includes in annotated tag messages."""
    return SSH_SIGNATURE_BLOCK_RE.sub("", message).strip()


def render_image_change_notes(planned_changes: list[dict[str, Any]]) -> list[str]:
    """Render what image tag updates changed: release notes first, then image comparisons."""
    lines: list[str] = []
    seen: set[str] = set()
    unchanged: dict[str, list[str]] = {}
    compared: list[tuple[str, list[str]]] = []
    for change in planned_changes:
        if change.get("change_type") != "image_tag" or change.get("development"):
            continue
        changelog = change.get("image_changelog") or {}
        for entry in changelog.get("entries") or []:
            entry_lines = render_changelog_entry(ChangelogEntry(**entry))
            identity = "\n".join(entry_lines)
            if identity not in seen:
                seen.add(identity)
                lines.extend(entry_lines)
        fallback = changelog.get("fallback")
        if not fallback:
            continue
        image = str(change.get("image") or "image")
        tag = format_diff_value(change.get("after"))
        if fallback.get("error"):
            compared.append((f"`{image}:{tag}`: its changes could not be determined ({fallback['error']})", []))
        elif fallback.get("lines"):
            compared.append((f"`{image}:{tag}`:", list(fallback["lines"])))
        else:
            unchanged.setdefault(image, []).append(tag)
    for headline, details in compared:
        identity = "\n".join([headline] + details)
        if identity in seen:
            continue
        seen.add(identity)
        lines.append(f"- {headline}")
        lines.extend(f"  - {detail}" for detail in details)
    for image, tags in unchanged.items():
        noun = "tag" if len(tags) == 1 else "tags"
        lines.append(f"- `{image}` {noun} {join_words([f'`{tag}`' for tag in tags])}: rebuilt with no version or OS package changes")
    return lines


def render_image_rebuild_notes(planned_changes: list[dict[str, Any]]) -> list[str]:
    """Render one note per upstream rebuild; options that share an image and tag share the note."""
    lines: list[str] = []
    seen: set[str] = set()
    for change in planned_changes:
        if change.get("change_type") != "image_digest" or change.get("digest_kind") != "rebuild":
            continue
        note = str(change.get("rebuild_note") or "").strip()
        if not note or note in seen:
            continue
        seen.add(note)
        note_lines = note.splitlines()
        lines.append(f"- {note_lines[0]}")
        lines.extend(f"  {line}" if line else "" for line in note_lines[1:])
    return lines


def render_base_service_change_notes(planned_changes: list[dict[str, Any]], shown: set[str]) -> list[str]:
    """Changes inherited from base service releases, once each, skipping those already shown."""
    lines: list[str] = []
    for change in planned_changes:
        if change.get("change_type") != "parent_service_version":
            continue
        for block in change.get("base_change_blocks") or []:
            identity = change_block_identity(block)
            if identity in shown:
                continue
            shown.add(identity)
            lines.extend(block)
    return lines


RELEASE_TITLE_RE = re.compile(r"^Release v?\d+\.\d+\.\d+$")
RELEASE_WRAPPER_RE = re.compile(r"^- Release v?\d+\.\d+\.\d+$")
CHANGE_SOURCE_SUFFIX_RE = re.compile(r" \((?:wodby/[a-z0-9_.-]+ r\d+)(?:, base image of [^)]*)?\)$")


def release_note_changes(message: str) -> list[list[str]]:
    """Split a service release note into its customer-facing change blocks.

    A block is a top-level bullet with its nested lines. Release titles, section
    headings, and the parenthesized tag, digest, and version lines are dropped, and
    bullets nested under older `- Release X` wrappers are lifted to the top level.
    A hand-written release whose first line is not `Release X` becomes one block:
    its title with its bullets.
    """
    lines = [line.rstrip() for line in strip_ssh_signature_blocks(message).splitlines()]
    content = [line for line in lines if line.strip()]
    if not content:
        return []
    title = content[0].strip()
    if not RELEASE_TITLE_RE.match(title):
        if title.startswith("("):
            return []
        bullets = [f"  {line.strip()}" for line in content[1:] if line.strip().startswith(("- ", "* "))]
        return [[f"- {title}"] + bullets]

    blocks: list[list[str]] = []
    block: list[str] | None = None
    block_indent = 0
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        maintenance = stripped.startswith("(") and stripped.endswith(")")
        heading = stripped.endswith(":") and not stripped.startswith(("- ", "* "))
        if block is not None and indent > block_indent:
            if not maintenance and not heading:
                block.append(line[block_indent:])
            continue
        block = None
        if maintenance or heading or RELEASE_WRAPPER_RE.match(stripped) or not stripped.startswith(("- ", "* ")):
            continue
        block = [stripped]
        block_indent = indent
        blocks.append(block)
    return blocks


def change_block_identity(block: list[str]) -> str:
    """Compare change blocks without the image source suffix, so a change reached two ways is listed once."""
    if not block:
        return ""
    first = CHANGE_SOURCE_SUFFIX_RE.sub("", block[0])
    return "\n".join([first] + [line.strip() for line in block[1:]])


def build_planned_release(repo: str, tags: set[str], planned_changes: list[dict[str, Any]]) -> dict[str, Any]:
    latest_tag = latest_stable_semver_tag(tags)
    if latest_tag is None:
        return {
            "status": "blocked",
            "reason": "no existing stable semantic git tag was found; patch tag cannot be calculated",
            "previous_tag": None,
            "tag": None,
            "title": None,
            "description": None,
            "commands": [],
        }

    previous_tag, prefix, previous_version = latest_tag
    next_tag = f"{prefix}{previous_version.major}.{previous_version.minor}.{previous_version.micro + 1}"
    description = render_release_description(repo, previous_tag, next_tag, planned_changes)
    return {
        "status": "planned",
        "reason": None,
        "previous_tag": previous_tag,
        "tag": next_tag,
        "title": next_tag,
        "description": description,
        "commands": [
            f"git tag --no-sign -a {next_tag} -F release-notes.md",
            f"git push origin {next_tag}",
        ],
    }


@dataclass
class RepoResult:
    repo: str
    has_image: bool
    has_helm: bool
    has_options: bool
    expects_image: bool
    expects_helm: bool
    expects_options: bool
    comparable: bool
    external: bool
    service_type: str
    updates: list[str]
    current: list[str]
    warnings: list[str]
    notifications: list[str]
    notification_groups: dict[str, list[str]]
    eol_updates: list[str]
    major_updates: list[str]
    planned_changes: list[dict[str, Any]]
    planned_diffs: list[str]
    dry_run_changes: list[dict[str, Any]]
    dry_run_diffs: list[str]
    updates_without_local_diff: list[str]
    build_boilerplate_current: list[str]
    build_boilerplate_review_items: list[str]
    build_boilerplate_warnings: list[str]
    build_boilerplate_checks: list[dict[str, Any]]
    planned_release: dict[str, Any] | None
    # Helm chart major updates the robot proposes in a pull request instead of releasing them itself.
    planned_major_updates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "has_image": self.has_image,
            "has_helm": self.has_helm,
            "has_options": self.has_options,
            "expects_image": self.expects_image,
            "expects_helm": self.expects_helm,
            "expects_options": self.expects_options,
            "comparable": self.comparable,
            "external": self.external,
            "service_type": self.service_type,
            "updates": self.updates,
            "current": self.current,
            "warnings": self.warnings,
            "notifications": self.notifications,
            "notification_groups": compact_notification_groups(self.notification_groups),
            "eol_updates": self.eol_updates,
            "major_updates": self.major_updates,
            "planned_changes": self.planned_changes,
            "planned_diffs": self.planned_diffs,
            "dry_run_changes": self.dry_run_changes,
            "dry_run_diffs": self.dry_run_diffs,
            "updates_without_local_diff": self.updates_without_local_diff,
            "build_boilerplate_current": self.build_boilerplate_current,
            "build_boilerplate_review_items": self.build_boilerplate_review_items,
            "build_boilerplate_warnings": self.build_boilerplate_warnings,
            "build_boilerplate_checks": self.build_boilerplate_checks,
            "planned_release": self.planned_release,
            "planned_major_updates": self.planned_major_updates,
        }


def create_http_session() -> requests.Session:
    """Return a session that retries transient failures of the read-only GET requests this script makes.

    After the last attempt the final response is returned instead of raising, so callers keep handling status codes
    such as 403 and 404 themselves.
    """
    retry = Retry(
        total=HTTP_RETRY_ATTEMPTS,
        backoff_factor=HTTP_RETRY_BACKOFF_FACTOR,
        status_forcelist=HTTP_RETRY_STATUS_CODES,
        allowed_methods=frozenset({"GET", "HEAD"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class UpdateReportGenerator:
    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.session = create_http_session()
        self.session.headers["Accept"] = "application/vnd.github+json"
        self.github_headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
        token = (
            os.environ.get("WODBOT_GITHUB_PAT")
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
        )
        if token:
            self.github_headers["Authorization"] = f"Bearer {token}"
        self._content_cache: dict[tuple[str, str, str], str | None] = {}
        self._github_file_cache: dict[tuple[str, str, str, str | None], str | None] = {}
        self._github_ref_cache: dict[tuple[str, str, str], bool] = {}
        self._github_tags_cache: dict[tuple[str, str], set[str]] = {}
        self._github_tag_note_cache: dict[tuple[str, str, str], dict[str, Any] | None] = {}
        self._image_changelog_cache: dict[tuple[str, str | None, str], dict[str, Any]] = {}
        self._registry_tags_cache: dict[tuple[str, str], list[str]] = {}
        self._oci_chart_metadata_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._oci_manifest_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._oci_chart_values_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._oci_pull_headers_cache: dict[tuple[str, str], dict[str, str]] = {}
        self._http_cache: dict[tuple[str, tuple[tuple[str, str], ...]], requests.Response] = {}
        self._helm_index_cache: dict[str, dict[str, Any]] = {}
        self._service_data_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        self._wodby_chart_metadata_cache: dict[str, dict[str, Any]] = {}
        self._wodby_chart_values_cache: dict[str, dict[str, Any]] = {}
        self._eol_product_index_cache: dict[str, str] | None = None
        self._eol_product_cache: dict[str, dict[str, Any] | None] = {}
        self._image_registry: ImageRegistry | None = None
        self._image_digest_cache: dict[tuple[str, str], str] = {}
        self._image_rebuild_note_cache: dict[tuple[str, str, str, str, str | None], str] = {}

    def get_public_service_repos(self) -> set[str]:
        """Find active public managed repositories so catalog omissions fail discovery."""
        repos: set[str] = set()
        page = 1
        while True:
            url = f"https://api.github.com/orgs/{self.owner}/repos?type=public&per_page=100&page={page}"
            payload = self.fetch(url, self.github_headers).json()
            if not isinstance(payload, list):
                raise RuntimeError("public repository discovery did not return a list")
            for repo in payload:
                name = str(repo.get("name") or "")
                if name.startswith("service-") and repo.get("visibility") == "public" and not repo.get("archived"):
                    repos.add(name)
            if len(payload) < 100:
                return repos
            page += 1

    def git_ls_remote(self, *args: str) -> str:
        process = subprocess.run(
            ["git", "ls-remote", *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if process.returncode != 0:
            raise RuntimeError(process.stderr.strip() or process.stdout.strip())
        return process.stdout

    def fetch(self, url: str, headers: dict[str, str] | None = None, *, timeout: int = 60) -> requests.Response:
        cache_key = (url, tuple(sorted((headers or {}).items())))
        if cache_key not in self._http_cache:
            response = self.session.get(url, headers=headers, timeout=timeout)
            response.raise_for_status()
            self._http_cache[cache_key] = response
        return self._http_cache[cache_key]

    def get_raw_github_file(self, owner: str, repo: str, path: str, ref: str | None = None) -> str | None:
        refs = [ref] if ref else ["main", "master"]
        for candidate_ref in refs:
            url = (
                f"https://raw.githubusercontent.com/{owner}/{repo}/"
                f"{quote(str(candidate_ref), safe='/')}/{quote(path, safe='/')}"
            )
            response = self.session.get(url, timeout=60)
            if response.status_code == 200:
                return response.text
            if response.status_code not in (404, 403):
                response.raise_for_status()
        return None

    def get_raw_repo_file(self, repo: str, path: str) -> str | None:
        return self.get_raw_github_file(self.owner, repo, path)

    def get_github_file(self, owner: str, repo: str, path: str, ref: str | None = None) -> str | None:
        cache_key = (owner, repo, path, ref)
        if cache_key in self._github_file_cache:
            return self._github_file_cache[cache_key]

        encoded_path = quote(path, safe="/")
        url = GITHUB_CONTENTS_URL.format(owner=owner, repo=repo, path=encoded_path)
        if ref:
            url = f"{url}?ref={quote(ref, safe='')}"
        response = self.session.get(url, headers=self.github_headers, timeout=60)
        if response.status_code in (401, 403, 404):
            content = self.get_raw_github_file(owner, repo, path, ref)
            self._github_file_cache[cache_key] = content
            return content
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("type") == "dir":
            self._github_file_cache[cache_key] = None
            return None
        content = base64.b64decode(payload["content"]).decode("utf-8")
        self._github_file_cache[cache_key] = content
        return content

    def get_repo_file(self, repo: str, path: str) -> str | None:
        cache_key = (self.owner, repo, path)
        if cache_key in self._content_cache:
            return self._content_cache[cache_key]
        content = self.get_github_file(self.owner, repo, path)
        self._content_cache[cache_key] = content
        return content

    def github_ref_exists(self, owner: str, repo: str, ref_path: str) -> bool:
        cache_key = (owner, repo, ref_path)
        if cache_key in self._github_ref_cache:
            return self._github_ref_cache[cache_key]

        url = GITHUB_REF_URL.format(owner=owner, repo=repo, ref_path=quote(ref_path, safe="/"))
        response = self.session.get(url, headers=self.github_headers, timeout=60)
        if response.status_code == 200:
            self._github_ref_cache[cache_key] = True
            return True
        if response.status_code == 404:
            self._github_ref_cache[cache_key] = False
            return False
        if response.status_code in (401, 403):
            output = self.git_ls_remote(f"https://github.com/{owner}/{repo}.git", f"refs/{ref_path}")
            exists = bool(output.strip())
            self._github_ref_cache[cache_key] = exists
            return exists
        response.raise_for_status()
        self._github_ref_cache[cache_key] = False
        return False

    def get_service_data(self, repo: str, manifest_path: str = "service.yml") -> dict[str, Any] | None:
        cache_key = (repo, manifest_path)
        if cache_key in self._service_data_cache:
            return self._service_data_cache[cache_key]

        service_text = self.get_repo_file(repo, manifest_path)
        if service_text is None:
            self._service_data_cache[cache_key] = None
            return None

        service_data = yaml.safe_load(service_text) or {}
        if not isinstance(service_data, dict):
            raise RuntimeError(f"{repo} {manifest_path} did not decode to a mapping")

        self._service_data_cache[cache_key] = service_data
        return service_data

    def get_repo_manifest_paths(self, repo: str) -> list[str]:
        root_manifest = self.get_service_data(repo, "service.yml")
        if root_manifest is not None:
            return ["service.yml"]

        index_text = self.get_repo_file(repo, "index.yml")
        if index_text is None:
            return []

        index_data = yaml.safe_load(index_text) or {}
        if not isinstance(index_data, dict):
            raise RuntimeError(f"{repo} index.yml did not decode to a mapping")

        paths = []
        for service_path in index_data.get("services") or []:
            service_dir = str(service_path).strip().strip("/")
            if not service_dir:
                continue
            paths.append(f"{service_dir}/service.yml")
        return paths

    @staticmethod
    def service_name_to_repo(service_name: str) -> str:
        if service_name.startswith("service-"):
            return service_name
        return f"service-{service_name}"

    def check_build_file_reference(
        self,
        repo: str,
        manifest_path: str,
        key: str,
        value: Any,
        prefix: str,
    ) -> dict[str, Any]:
        path = manifest_relative_path(manifest_path, value)
        message_path = f"`{path}`"
        check = {
            "kind": "build_file",
            "manifest": manifest_path,
            "field": f"build.{key}",
            "file": path,
        }
        if not path:
            message = f"{prefix}`build.{key}` is empty"
            return {**check, "status": "warning", "message": message}

        if self.get_repo_file(repo, path) is None:
            message = f"{prefix}`build.{key}` references missing file {message_path}"
            return {**check, "status": "missing", "message": message}

        message = f"{prefix}`build.{key}` file {message_path} exists"
        return {**check, "status": "current", "message": message}

    def check_build_boilerplate_entry(
        self,
        repo: str,
        boilerplate: dict[str, Any],
        manifest_path: str,
        prefix: str,
    ) -> dict[str, Any]:
        name = str(boilerplate.get("name") or "unnamed").strip() or "unnamed"
        repo_url = str(boilerplate.get("repo") or "").strip()
        title = str(boilerplate.get("title") or name).strip()
        check: dict[str, Any] = {
            "kind": "build_boilerplate",
            "manifest": manifest_path,
            "name": name,
            "title": title,
            "repo": repo_url,
        }

        parsed_repo = parse_github_repo_url(repo_url)
        if parsed_repo is None:
            message = f"{prefix}build boilerplate `{name}` has unsupported repo `{repo_url or 'missing'}`"
            return {**check, "status": "warning", "message": message}

        boilerplate_owner, boilerplate_repo = parsed_repo
        check.update({"owner": boilerplate_owner, "repo_name": boilerplate_repo})
        branch = str(boilerplate.get("branch") or "").strip()
        tag = str(boilerplate.get("tag") or "").strip()
        pipeline = str(boilerplate.get("pipeline") or "").strip()

        if branch and tag:
            message = f"{prefix}build boilerplate `{name}` defines both `branch` and `tag`; manual review required"
            return {**check, "status": "warning", "message": message}

        messages: list[str] = []
        warning_messages: list[str] = []
        status = "current"

        if branch:
            check.update({"ref_type": "branch", "ref": branch})
            if self.github_ref_exists(boilerplate_owner, boilerplate_repo, f"heads/{branch}"):
                messages.append(f"{prefix}build boilerplate `{name}` branch `{branch}` exists in `{repo_url}`")
            else:
                message = f"{prefix}build boilerplate `{name}` branch `{branch}` was not found in `{repo_url}`"
                return {**check, "status": "missing", "message": message}
        elif tag:
            check.update({"ref_type": "tag", "ref": tag})
            tags = self.get_github_tags(boilerplate_owner, boilerplate_repo)
            major_match = MAJOR_CONSTRAINT_RE.match(tag)
            caret_base = parse_caret_constraint(tag)
            latest_overall = latest_source_tag(tags)

            if major_match:
                wanted_major = int(major_match.group("major"))
                latest_major = latest_matching_major_tag(tags, wanted_major)
                if latest_major is None:
                    message = (
                        f"{prefix}build boilerplate `{name}` has tag constraint `{tag}`, "
                        f"but no matching stable tag was found in `{repo_url}`"
                    )
                    return {**check, "status": "missing", "message": message}
                latest_tag, latest_version = latest_major
                messages.append(
                    f"{prefix}build boilerplate `{name}` tag constraint `{tag}` resolves to `{latest_tag}`"
                )
                check.update({"resolved_tag": latest_tag})
                if latest_overall and latest_overall[1].major > latest_version.major:
                    overall_tag, _overall_version = latest_overall
                    messages.append(
                        f"{prefix}new major build boilerplate tag `{overall_tag}` is available for `{name}` "
                        f"outside constraint `{tag}`; manual review required"
                    )
                    status = "update_available"
            elif caret_base is not None:
                latest = latest_matching_caret_tag(tags, caret_base)
                if latest is None:
                    message = (
                        f"{prefix}build boilerplate `{name}` has tag constraint `{tag}`, "
                        f"but no matching stable tag was found in `{repo_url}`"
                    )
                    return {**check, "status": "missing", "message": message}
                latest_tag, latest_version = latest
                messages.append(
                    f"{prefix}build boilerplate `{name}` tag constraint `{tag}` resolves to `{latest_tag}`"
                )
                check.update({"resolved_tag": latest_tag})
                if latest_overall and latest_overall[1] >= caret_upper_bound(caret_base):
                    overall_tag, _overall_version = latest_overall
                    messages.append(
                        f"{prefix}new major build boilerplate tag `{overall_tag}` is available for `{name}` "
                        f"outside constraint `{tag}`; manual review required"
                    )
                    status = "update_available"
            else:
                parsed_current = parse_source_version(tag)
                if tag not in tags:
                    message = f"{prefix}build boilerplate `{name}` tag `{tag}` was not found in `{repo_url}`"
                    return {**check, "status": "missing", "message": message}
                messages.append(f"{prefix}build boilerplate `{name}` tag `{tag}` exists in `{repo_url}`")
                if parsed_current is not None and latest_overall and latest_overall[1] > parsed_current:
                    latest_tag, latest_version = latest_overall
                    if latest_version.major > parsed_current.major:
                        messages.append(
                            f"{prefix}new major build boilerplate tag `{latest_tag}` is available for `{name}` "
                            f"(current: `{tag}`); manual review required"
                        )
                    else:
                        messages.append(
                            f"{prefix}new build boilerplate tag `{latest_tag}` is available for `{name}` "
                            f"(current: `{tag}`); manual review required"
                        )
                    status = "update_available"
        else:
            message = f"{prefix}build boilerplate `{name}` has neither `branch` nor `tag`; ref cannot be evaluated"
            return {**check, "status": "warning", "message": message}

        if pipeline:
            pipeline_path = manifest_relative_path(manifest_path, pipeline)
            check.update({"pipeline": pipeline, "pipeline_file": pipeline_path})
            if self.get_repo_file(repo, pipeline_path) is None:
                message = (
                    f"{prefix}build boilerplate `{name}` pipeline references missing file `{pipeline_path}`"
                )
                messages.append(message)
                warning_messages.append(message)
                status = "warning" if status == "current" else status
            else:
                messages.append(
                    f"{prefix}build boilerplate `{name}` pipeline file `{pipeline_path}` exists"
                )

        return {
            **check,
            "status": status,
            "messages": messages,
            "warning_messages": warning_messages,
            "message": messages[-1] if messages else "",
        }

    def check_build_boilerplates(
        self,
        repo: str,
        manifest_path: str,
        service_data: dict[str, Any],
        prefix: str,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "current": [],
            "updates": [],
            "warnings": [],
            "checks": [],
        }
        build = service_data.get("build")
        if not isinstance(build, dict):
            return result

        for key in ("dockerfile", "dockerignore"):
            if build.get(key) is None:
                continue
            check = self.check_build_file_reference(repo, manifest_path, key, build.get(key), prefix)
            result["checks"].append(check)
            if check["status"] == "current":
                result["current"].append(check["message"])
            else:
                result["warnings"].append(check["message"])

        boilerplates = build.get("boilerplates")
        legacy_templates = build.get("templates")
        if boilerplates is not None and legacy_templates is not None:
            message = (
                f'{prefix}service build cannot define both "boilerplates" '
                'and legacy "templates"'
            )
            result["warnings"].append(message)
            result["checks"].append(
                {
                    "kind": "build_boilerplate",
                    "manifest": manifest_path,
                    "status": "warning",
                    "message": message,
                }
            )
            return result

        field = "boilerplates" if boilerplates is not None else "templates"
        boilerplates = boilerplates if boilerplates is not None else legacy_templates
        boilerplates = boilerplates or []
        if not isinstance(boilerplates, list):
            message = f"{prefix}`build.{field}` is not a list"
            result["warnings"].append(message)
            result["checks"].append(
                {
                    "kind": "build_boilerplate",
                    "manifest": manifest_path,
                    "status": "warning",
                    "message": message,
                }
            )
            return result

        for boilerplate in boilerplates:
            if not isinstance(boilerplate, dict):
                message = f"{prefix}`build.{field}` contains a non-mapping entry"
                result["warnings"].append(message)
                result["checks"].append(
                    {
                        "kind": "build_boilerplate",
                        "manifest": manifest_path,
                        "status": "warning",
                        "message": message,
                    }
                )
                continue
            check = self.check_build_boilerplate_entry(repo, boilerplate, manifest_path, prefix)
            result["checks"].append(check)
            messages = check.get("messages") or [check.get("message")]
            messages = [str(message) for message in messages if message]
            if check["status"] == "current":
                result["current"].extend(messages)
            elif check["status"] == "update_available":
                warning_messages = [str(message) for message in check.get("warning_messages") or []]
                current_messages = [
                    message
                    for message in messages
                    if "manual review required" not in message and message not in warning_messages
                ]
                update_messages = [message for message in messages if "manual review required" in message]
                result["current"].extend(current_messages)
                result["updates"].extend(update_messages or messages)
                result["warnings"].extend(warning_messages)
            elif check.get("warning_messages"):
                warning_messages = [str(message) for message in check["warning_messages"]]
                result["current"].extend(message for message in messages if message not in warning_messages)
                result["warnings"].extend(warning_messages)
            else:
                result["warnings"].extend(messages)

        return result

    def get_github_tags(self, owner: str, repo: str) -> set[str]:
        cache_key = (owner, repo)
        if cache_key in self._github_tags_cache:
            return self._github_tags_cache[cache_key]

        tags: set[str] = set()
        page = 1
        while True:
            url = GITHUB_TAGS_URL.format(owner=owner, repo=repo, page=page)
            response = self.session.get(url, headers=self.github_headers, timeout=60)
            if response.status_code in (401, 403):
                output = self.git_ls_remote("--tags", "--refs", f"https://github.com/{owner}/{repo}.git")
                tags = {
                    line.split("refs/tags/", 1)[1]
                    for line in output.splitlines()
                    if "refs/tags/" in line
                }
                self._github_tags_cache[cache_key] = tags
                return tags
            response.raise_for_status()
            payload = response.json()
            if not payload:
                break
            tags.update(item["name"] for item in payload)
            if len(payload) < 100:
                break
            page += 1

        self._github_tags_cache[cache_key] = tags
        return tags

    def check_parent_service_version(
        self,
        parent_name: str,
        from_version_constraint: Any,
        from_version: Any,
        prefix: str,
        manifest_path: str = "service.yml",
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "updates": [],
            "current": [],
            "warnings": [],
            "notifications": [],
            "notification_groups": empty_notification_groups(),
            "major_updates": [],
            "planned_changes": [],
            "comparable": False,
        }
        parent_repo = self.service_name_to_repo(str(parent_name))
        current_constraint = str(from_version_constraint or "").strip()
        current_version = str(from_version or "").strip()
        if not current_constraint:
            result["warnings"].append(
                f"{prefix}base service `{parent_repo}` is set via `from`, but `fromVersionConstraint` is missing"
            )
            return result
        if not current_version:
            result["warnings"].append(
                f"{prefix}base service `{parent_repo}` is set via `from`, but exact `fromVersion` is missing"
            )
            return result

        base_version = parse_caret_constraint(current_constraint)
        if base_version is None:
            result["warnings"].append(
                f"{prefix}`fromVersionConstraint` `{current_constraint}` is not a supported caret semver constraint"
            )
            return result

        current_parsed = parse_version(current_version)
        if current_parsed is None or current_parsed.is_prerelease:
            result["warnings"].append(
                f"{prefix}`fromVersion` `{current_version}` is not a supported stable semver tag"
            )
            return result
        if not (base_version <= current_parsed < caret_upper_bound(base_version)):
            result["warnings"].append(
                f"{prefix}`fromVersion` `{current_version}` is outside `fromVersionConstraint` `{current_constraint}`"
            )
            return result

        result["comparable"] = True
        tags = self.get_github_tags(self.owner, parent_repo)
        latest = latest_matching_caret_tag(tags, base_version)
        if latest is None:
            result["warnings"].append(
                f"{prefix}no stable `{parent_repo}` git tag matched `fromVersionConstraint` `{current_constraint}`"
            )
            return result

        latest_tag, latest_version = latest
        overall_latest = semver_tag_candidates(tags)
        if overall_latest:
            overall_version, overall_tag, _overall_prefix = overall_latest[0]
            if overall_version >= caret_upper_bound(base_version):
                message = (
                    f"{prefix}new major base service `{parent_repo}` tag `{overall_tag}` is available "
                    f"outside `fromVersionConstraint` `{current_constraint}`; manual review required"
                )
                result["major_updates"].append(message)
                add_grouped_notification(result, "major_version", message)

        if current_version == latest_tag:
            result["current"].append(
                f"{prefix}base service `{parent_repo}` latest compatible tag is current "
                f"(`{current_version}`, constraint: `{current_constraint}`)"
            )
            return result

        message = (
            f"{prefix}updating base service `{parent_repo}` from `{current_version}` to `{latest_tag}` "
            f"(constraint: `{current_constraint}`)"
        )
        try:
            base_change_blocks = self.get_base_service_changes(parent_repo, current_version, latest_tag)
        except Exception as exc:
            base_change_blocks = []
            result["warnings"].append(f"{prefix}base service `{parent_repo}` release notes lookup failed: {exc}")
        result["updates"].append(message)
        result["planned_changes"].append(
            make_planned_change(
                manifest_path,
                "fromVersion",
                "fromVersion",
                current_version,
                latest_tag,
                message,
                {
                    "change_type": "parent_service_version",
                    "parent_repo": parent_repo,
                    "parent_tag": latest_tag,
                    "from_version_constraint": current_constraint,
                    "base_change_blocks": base_change_blocks,
                    "service_label": prefix.strip("[] ") if prefix else "",
                },
            )
        )
        return result

    def get_base_service_changes(self, repo: str, current_tag: str, target_tag: str) -> list[list[str]]:
        """Customer-facing change blocks of every base service release after `current_tag` up to `target_tag`.

        A base release's notes already carry its own base service's changes, so the
        range is read once, without following the chain further.
        """
        current, target = parse_version(current_tag), parse_version(target_tag)
        if current is None or target is None:
            return []
        releases = sorted(
            (version, tag)
            for tag in self.get_github_tags(self.owner, repo)
            if SEMVER_TAG_RE.match(tag)
            and (version := parse_version(tag)) is not None
            and not version.is_prerelease
            and current < version <= target
        )
        blocks: list[list[str]] = []
        seen: set[str] = set()
        for _version, tag in releases:
            note = self.get_github_tag_note(self.owner, repo, tag)
            for block in release_note_changes(str((note or {}).get("message") or "")):
                identity = change_block_identity(block)
                if identity not in seen:
                    seen.add(identity)
                    blocks.append(block)
        return blocks

    def get_github_tag_note(self, owner: str, repo: str, tag: str) -> dict[str, Any] | None:
        cache_key = (owner, repo, tag)
        if cache_key in self._github_tag_note_cache:
            return self._github_tag_note_cache[cache_key]

        encoded_tag = quote(tag, safe="")
        url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/tags/{encoded_tag}"
        response = self.session.get(url, headers=self.github_headers, timeout=60)
        if response.status_code == 404:
            self._github_tag_note_cache[cache_key] = None
            return None
        response.raise_for_status()

        ref_data = response.json()
        ref_object = ref_data.get("object") or {}
        note = {
            "repo": f"{owner}/{repo}",
            "tag": tag,
            "message": "",
            "url": f"https://github.com/{owner}/{repo}/releases/tag/{tag}",
            "base_changes": [],
        }
        if ref_object.get("type") == "tag":
            tag_response = self.session.get(
                f"https://api.github.com/repos/{owner}/{repo}/git/tags/{ref_object['sha']}",
                headers=self.github_headers,
                timeout=60,
            )
            tag_response.raise_for_status()
            tag_data = tag_response.json()
            note["message"] = strip_ssh_signature_blocks(str(tag_data.get("message") or ""))
        else:
            note["message"] = "Tag is lightweight; no tag description was found."

        self._github_tag_note_cache[cache_key] = note
        return note

    def wodby_release_message(self, repo: str, tag: str) -> str | None:
        """The annotated message of a Wodby image tag; None when the tag doesn't exist."""
        note = self.get_github_tag_note(self.owner, repo, tag)
        if note is None:
            return None
        message = str(note.get("message") or "")
        return "" if message.startswith("Tag is lightweight") else message

    def get_image_changelog(self, image: str, previous_tag: str | None, target_tag: str) -> dict[str, Any]:
        """What a Wodby image tag update changed, for release notes.

        Entries come from the image's release notes for every revision in the update,
        following base-image updates recursively. When none of them applies to this
        version, the image contents are compared instead (`fallback`).
        """
        cache_key = (image, previous_tag, target_tag)
        if cache_key in self._image_changelog_cache:
            return copy.deepcopy(self._image_changelog_cache[cache_key])
        result: dict[str, Any] = {"entries": [], "gaps": [], "fallback": None}
        if not self.is_owner_image(image) or not previous_tag:
            self._image_changelog_cache[cache_key] = result
            return copy.deepcopy(result)

        registry, image_repo = self.image_repository(image)
        repo = image_repo.split("/", 1)[1]
        changelog = WodbyImageChangelog(
            self.wodby_release_message,
            lambda base_repo, tag: self.get_github_tag_note(self.owner, base_repo, tag) is not None,
            self.owner,
        )
        try:
            collected = changelog.collect(repo, previous_tag, target_tag)
            result["entries"] = [asdict(entry) for entry in collected.entries]
            result["gaps"] = collected.gaps
        except Exception as exc:
            result["gaps"] = [f"release notes lookup failed: {exc}"]
        if not result["entries"]:
            try:
                before = self.get_image_digest(image, previous_tag)
                after = self.get_image_digest(image, target_tag)
                facts = analyze_rebuild(self.get_image_registry(), image, registry, image_repo, target_tag, before, after)
                result["fallback"] = {"lines": change_lines(facts), "error": facts.error}
            except Exception as exc:
                result["fallback"] = {"lines": [], "error": str(exc) or exc.__class__.__name__}
        self._image_changelog_cache[cache_key] = copy.deepcopy(result)
        return result

    def get_dockerhub_tags(self, repo: str) -> list[str]:
        cache_key = ("dockerhub", repo)
        if cache_key in self._registry_tags_cache:
            return self._registry_tags_cache[cache_key]
        token = self.fetch(DOCKER_TOKEN_URL.format(repo=repo)).json()["token"]
        return self.get_registry_v2_tags(
            "registry-1.docker.io",
            repo,
            headers={"Authorization": f"Bearer {token}"},
            cache_key=cache_key,
        )

    def get_ghcr_tags(self, repo: str) -> list[str]:
        cache_key = ("ghcr", repo)
        if cache_key in self._registry_tags_cache:
            return self._registry_tags_cache[cache_key]
        token = self.fetch(GHCR_TOKEN_URL.format(repo=repo)).json()["token"]
        return self.get_registry_v2_tags(
            "ghcr.io",
            repo,
            headers={"Authorization": f"Bearer {token}"},
            cache_key=cache_key,
        )

    @staticmethod
    def bearer_challenge_params(header: str) -> dict[str, str]:
        if not header.lower().startswith("bearer "):
            return {}
        return {key: value for key, value in re.findall(r'(\w+)="([^"]*)"', header)}

    def registry_bearer_token(self, registry: str, repo: str, challenge: str) -> str | None:
        params = self.bearer_challenge_params(challenge)
        realm = params.get("realm")
        if not realm:
            return None

        token_params = {}
        if params.get("service"):
            token_params["service"] = params["service"]
        token_params["scope"] = params.get("scope") or f"repository:{repo}:pull"
        response = self.session.get(realm, params=token_params, timeout=60)
        response.raise_for_status()
        payload = response.json()
        token = payload.get("token") or payload.get("access_token")
        return str(token) if token else None

    def get_registry_v2_tags(
        self,
        registry: str,
        repo: str,
        *,
        headers: dict[str, str] | None = None,
        cache_key: tuple[str, str] | None = None,
    ) -> list[str]:
        key = cache_key or (registry, repo)
        if key in self._registry_tags_cache:
            return self._registry_tags_cache[key]

        tags: list[str] = []
        url: str | None = REGISTRY_TAGS_URL.format(registry=registry, repo=repo)
        request_headers = dict(headers or {})
        while url:
            response = self.session.get(url, headers=request_headers, timeout=120)
            if response.status_code == 401:
                token = self.registry_bearer_token(registry, repo, response.headers.get("WWW-Authenticate", ""))
                if token:
                    request_headers["Authorization"] = f"Bearer {token}"
                    response = self.session.get(url, headers=request_headers, timeout=120)
            response.raise_for_status()
            tags.extend(str(tag) for tag in (response.json().get("tags") or []))
            next_url = (response.links.get("next") or {}).get("url")
            url = urljoin(url, next_url) if next_url else None

        self._registry_tags_cache[key] = tags
        return tags

    @staticmethod
    def image_repository(image: str) -> tuple[str, str]:
        reference = str(image or "").strip()
        if not reference:
            raise RuntimeError("empty image reference")

        reference = reference.split("@", 1)[0]
        parts = reference.split("/")
        if len(parts) == 1:
            repo = f"library/{parts[0]}"
            registry = "docker.io"
        else:
            first = parts[0]
            if "." in first or ":" in first or first == "localhost":
                registry = first
                repo = "/".join(parts[1:])
            else:
                registry = "docker.io"
                repo = reference

        repo_parts = repo.rsplit("/", 1)
        last_part = repo_parts[-1]
        if ":" in last_part:
            last_part = last_part.split(":", 1)[0]
            repo = "/".join(repo_parts[:-1] + [last_part]) if len(repo_parts) > 1 else last_part
        if not repo:
            raise RuntimeError(f"unable to determine image repository for {image}")
        return registry, repo

    def is_owner_image(self, image: str) -> bool:
        registry, repo = self.image_repository(image)
        return registry in ("docker.io", "registry-1.docker.io", "index.docker.io") and repo.startswith(f"{self.owner}/")

    def get_image_tags(self, image: str) -> list[str]:
        registry, repo = self.image_repository(image)
        if registry in ("docker.io", "registry-1.docker.io", "index.docker.io"):
            return self.get_dockerhub_tags(repo)
        if registry == "ghcr.io":
            return self.get_ghcr_tags(repo)
        return self.get_registry_v2_tags(registry, repo)

    def get_image_registry(self) -> ImageRegistry:
        if self._image_registry is None:
            self._image_registry = ImageRegistry(self.session, self.registry_bearer_token)
        return self._image_registry

    def get_image_digest(self, image: str, tag: str) -> str:
        """Return the digest `image:tag` points to now (the index digest of a multi-platform image)."""
        key = (image, tag)
        if key not in self._image_digest_cache:
            registry, repo = self.image_repository(image)
            self._image_digest_cache[key] = self.get_image_registry().digest(registry, repo, tag)
        return self._image_digest_cache[key]

    def describe_image_rebuild(self, image: str, tag: str, before: str, after: str, product: str | None) -> str:
        """Summarize what an upstream rebuild of `image:tag` changed, for release notes."""
        key = (image, tag, before, after, product)
        if key not in self._image_rebuild_note_cache:
            registry, repo = self.image_repository(image)
            facts = analyze_rebuild(self.get_image_registry(), image, registry, repo, tag, before, after)
            self._image_rebuild_note_cache[key] = render_rebuild_note(facts, product)
        return self._image_rebuild_note_cache[key]

    def plan_option_digests(
        self,
        *,
        image: str,
        images: list[str],
        option: dict[str, Any],
        raw_option: dict[str, Any],
        tag: str | None,
        dev_tag: str | None,
        tag_changed: bool,
        dev_tag_changed: bool,
        manifest_path: str,
        image_prefix: str,
        service_label: str,
        product: str | None,
    ) -> dict[str, list[Any]]:
        """Plan `digest`/`devDigest` updates so each option pins the image its tag selects.

        A missing digest is pinned. A digest that moves with a planned tag change follows the tag.
        A third-party tag that points to a new digest was rebuilt upstream; its release notes describe
        the rebuild. Wodby revision tags are never rebuilt, so a moved digest there is only reported.
        """
        result: dict[str, list[Any]] = {"updates": [], "current": [], "warnings": [], "planned_changes": []}
        wanted = str(option.get("version"))
        option_images = sorted({
            self.image_repository(candidate)
            for candidate in images
            if not image_has_own_reference(candidate)
        })
        if len(option_images) > 1:
            names = ", ".join(f"`{registry}/{repo}`" for registry, repo in option_images)
            result["warnings"].append(
                f"{image_prefix}option digests are not pinned for version `{wanted}`: images {names} "
                "all take the option tag, but one digest can pin only one image"
            )
            return result

        owner = self.is_owner_image(image)
        for key, selected_tag, changed in (("digest", tag, tag_changed), ("devDigest", dev_tag, dev_tag_changed)):
            if not selected_tag:
                continue
            pinned = normalize_change_value(raw_option.get(key))
            reference = f"{image}:{selected_tag}"
            try:
                digest = self.get_image_digest(image, selected_tag)
            except Exception as exc:
                result["warnings"].append(f"{image_prefix}digest lookup failed for `{reference}`: {exc}")
                continue
            if pinned == digest:
                result["current"].append(f"{image_prefix}`{key}` pins `{reference}` for version `{wanted}`")
                continue
            if not pinned:
                kind = "pin"
            elif changed:
                kind = "tag"
            elif owner:
                result["warnings"].append(
                    f"{image_prefix}`{reference}` now points to `{digest}` instead of the pinned `{pinned}`; "
                    "Wodby revision tags are not rebuilt, so this is left for review and not released"
                )
                continue
            else:
                kind = "rebuild"

            if kind == "rebuild":
                message = f"{image_prefix}updating `{key}` for version `{wanted}`: `{reference}` was rebuilt upstream"
            elif kind == "tag":
                message = f"{image_prefix}updating `{key}` for version `{wanted}` to pin `{reference}`"
            else:
                message = f"{image_prefix}pinning `{reference}` by `{key}` for version `{wanted}`"
            extra: dict[str, Any] = {
                "change_type": "image_digest",
                "digest_kind": kind,
                "image": image,
                "image_tag": selected_tag,
                "image_version": wanted,
                "service_label": service_label,
            }
            if kind == "rebuild":
                extra["rebuild_note"] = self.describe_image_rebuild(image, selected_tag, str(pinned), digest, product)
            result["updates"].append(message)
            result["planned_changes"].append(
                make_planned_change(manifest_path, f"options[version={wanted}].{key}", key, pinned, digest, message, extra)
            )
        return result

    def get_tailscale_stable_versions(self) -> list[str]:
        cache_key = ("tailscale-stable", "versions")
        if cache_key in self._registry_tags_cache:
            return self._registry_tags_cache[cache_key]

        text = self.fetch(TAILSCALE_STABLE_URL).text
        versions = sorted({match.group("version") for match in TAILSCALE_STABLE_OPTION_RE.finditer(text)})
        self._registry_tags_cache[cache_key] = versions
        return versions

    @staticmethod
    def resolve_fallback_version_source(repo: str, service_name: str) -> dict[str, Any] | None:
        return (
            FALLBACK_VERSION_SOURCES.get(normalize_service_key(service_name))
            or FALLBACK_VERSION_SOURCES.get(normalize_service_key(repo))
        )

    def get_fallback_version_source_values(self, source: dict[str, Any]) -> list[str] | set[str]:
        kind = str(source.get("kind") or "")
        if kind == "github_tags":
            tags = self.get_github_tags(str(source["owner"]), str(source["repo"]))
            prefix = str(source.get("tag_prefix") or "")
            if prefix:
                return {tag[len(prefix):] for tag in tags if tag.startswith(prefix)}
            return tags
        if kind == "image_tags":
            return self.get_image_tags(str(source["image"]))
        if kind == "tailscale_stable":
            return self.get_tailscale_stable_versions()
        raise RuntimeError(f"unsupported fallback version source kind {kind!r}")

    def get_helm_entries(self, source: str, chart: str) -> list[dict[str, Any]]:
        """Read chart versions and their application versions from one cached index."""
        if source not in self._helm_index_cache:
            payload = yaml.safe_load(self.fetch(f"{source.rstrip('/')}/index.yaml").text)
            if not isinstance(payload, dict):
                raise RuntimeError(f"{source} chart index did not decode to a mapping")
            self._helm_index_cache[source] = payload
        return self._helm_index_cache[source].get("entries", {}).get(chart.rsplit("/", 1)[-1], [])

    def check_gitlab_batch(self) -> dict[str, Any]:
        """Plan GitLab and Runner together, keeping automatic upgrades on one minor line."""
        batch: dict[str, Any] = {
            "repos": list(GITLAB_REPOS), "status": "blocked", "reason": "",
            "manifests": {}, "per_repo": {},
        }
        try:
            manifests = {}
            candidates = {}
            current_apps = {}
            for repo in GITLAB_REPOS:
                text = self.get_repo_file(repo, "service.yml")
                data = self.get_service_data(repo)
                if text is None or not data or data.get("external") or data.get("from"):
                    raise RuntimeError(f"{repo} needs a readable standalone service.yml")
                batch["manifests"][repo] = hashlib.sha256(text.encode()).hexdigest()
                manifests[repo] = data
                options = data.get("options") or []
                if len(options) != 1 or not isinstance(options[0], dict):
                    raise RuntimeError(f"{repo} must have exactly one application version option")
                helm = data.get("helm") or {}
                expected_chart = "gitlab" if repo == GITLAB_REPOS[0] else "gitlab-runner"
                if (
                    helm.get("source") != "https://charts.gitlab.io"
                    or str(helm.get("chart", "")).rsplit("/", 1)[-1] != expected_chart
                ):
                    raise RuntimeError(f"{repo} must use the official {expected_chart} chart")
                entries = self.get_helm_entries(helm["source"], helm["chart"])
                current_chart = parse_version(str(helm.get("version")))
                current_entry = next(
                    (entry for entry in entries if str(entry.get("version")) == str(helm.get("version"))),
                    None,
                )
                app = parse_version(str((current_entry or {}).get("appVersion")))
                if current_chart is None or app is None or app.is_prerelease or app.is_devrelease:
                    raise RuntimeError(f"{repo} current chart/application version is missing or unstable")
                option = options[0]
                if str(option.get("version")) != str(app.major):
                    raise RuntimeError(f"{repo} option version does not match its chart application major")
                current_apps[repo] = app
                by_app = {}
                for entry in entries:
                    chart_version = parse_version(str(entry.get("version")))
                    app_version = parse_version(str(entry.get("appVersion")))
                    if (
                        chart_version is None or app_version is None
                        or any(v.is_prerelease or v.is_devrelease for v in (chart_version, app_version))
                    ):
                        continue
                    if chart_version < current_chart or app_version < app:
                        continue
                    # Minor transitions can require upgrade stops and completed migrations.
                    if app_version.release[:2] != app.release[:2]:
                        batch.setdefault("review_versions", {}).setdefault(repo, []).append(app_version)
                        continue
                    if chart_version.major != current_chart.major:
                        continue
                    if app_version not in by_app or chart_version > parse_version(str(by_app[app_version]["version"])):
                        by_app[app_version] = entry
                candidates[repo] = by_app
            if len({app.release[:2] for app in current_apps.values()}) != 1:
                raise RuntimeError("GitLab and Runner currently use different major/minor release lines; "
                    "manual alignment required")
            if self.get_service_images(manifests[GITLAB_REPOS[0]]):
                raise RuntimeError("GitLab server images must be managed by the official chart")
            runner = manifests[GITLAB_REPOS[1]]
            if self.get_service_images(runner) != [GITLAB_RUNNER_IMAGE]:
                raise RuntimeError("Runner must use the expected GitLab Runner image")
            tags = set(self.get_image_tags(GITLAB_RUNNER_IMAGE))
            candidates[GITLAB_REPOS[1]] = {
                app: entry for app, entry in candidates[GITLAB_REPOS[1]].items()
                if f"alpine-v{app}" in tags
            }
            if any(not entries for entries in candidates.values()):
                raise RuntimeError("no compatible GitLab/Runner charts with a published Alpine Runner image were found")
            batch["app_version"] = version_family_label(current_apps[GITLAB_REPOS[0]])
            batch["application_versions"] = {}
            for repo in GITLAB_REPOS:
                target = max(candidates[repo])
                batch["application_versions"][repo] = str(target)
                data = manifests[repo]
                helm = data["helm"]
                option = data["options"][0]
                # A manifest override must not silently roll back a newer application image.
                configured = str(option.get("tag") or "")
                prefix = "alpine-v" if repo == GITLAB_REPOS[1] else ""
                if prefix and not configured.startswith(prefix):
                    raise RuntimeError(f"{repo} must keep the Alpine Runner image variant")
                configured_version = parse_version(configured.removeprefix(prefix))
                if (
                    configured_version is None or configured_version > target
                    or configured_version.release[:2] != target.release[:2]
                ):
                    raise RuntimeError(f"{repo} configured application tag cannot safely advance to {target}")
                entry = candidates[repo][target]
                changes = []
                if str(helm["version"]) != str(entry["version"]):
                    notes = self.get_helm_chart_change_notes(
                        helm["source"], helm["chart"], str(helm["version"]), str(entry["version"]),
                    )
                    changes.append(make_planned_change(
                        "service.yml", "helm.version", "version", helm["version"], entry["version"],
                        f"Update {repo} chart to {entry['version']} for application {target}",
                        {"change_type": "helm_chart", "helm_chart": helm["chart"], "chart_change_notes": notes},
                    ))
                tag = f"{prefix}{target}"
                if configured != tag:
                    extra = {"change_type": "application_tag"}
                    if prefix:
                        extra = {
                            "change_type": "image_tag", "image": GITLAB_RUNNER_IMAGE,
                            "image_version": str(option["version"]),
                        }
                    changes.append(make_planned_change(
                        "service.yml", f"options[version={option['version']}].tag", "tag", configured, tag,
                        f"Update {repo} application tag to {tag}", extra,
                    ))
                batch["per_repo"][repo] = changes
            batch["status"] = "ready"
        except Exception as exc:
            batch["reason"] = str(exc)
            batch["per_repo"] = {}
        batch["review"] = [
            f"{repo}: application {max(versions)} requires upgrade-path review before changing the major/minor release line"
            for repo, versions in sorted(batch.pop("review_versions", {}).items())
        ]
        return batch

    def get_helm_app_version(self, source: str | None, chart: str | None, version: str | None) -> str | None:
        if not source or not chart or not version or source.startswith("oci://"):
            return None

        if source not in self._helm_index_cache:
            index_url = f"{source.rstrip('/')}/index.yaml"
            payload = yaml.safe_load(self.fetch(index_url).content.decode("utf-8", "ignore"))
            self._helm_index_cache[source] = payload

        chart_name = chart.split("/", 1)[1] if "/" in chart else chart
        entries = self._helm_index_cache[source].get("entries", {}).get(chart_name, [])
        for entry in entries:
            if str(entry.get("version")) == version and entry.get("appVersion") is not None:
                return str(entry["appVersion"])
        return None

    def get_wodby_chart_values(self, chart_name: str) -> dict[str, Any]:
        if chart_name not in self._wodby_chart_values_cache:
            url = f"https://raw.githubusercontent.com/{self.owner}/charts/main/{chart_name}/values.yaml"
            payload = yaml.safe_load(self.fetch(url).text) or {}
            if not isinstance(payload, dict):
                raise RuntimeError(f"{chart_name} values.yaml did not decode to a mapping")
            self._wodby_chart_values_cache[chart_name] = payload
        return self._wodby_chart_values_cache[chart_name]

    def get_wodby_chart_metadata(self, chart_name: str) -> dict[str, Any]:
        if chart_name not in self._wodby_chart_metadata_cache:
            url = WODBY_CHART_URL.format(owner=self.owner, chart=chart_name)
            payload = yaml.safe_load(self.fetch(url).text) or {}
            if not isinstance(payload, dict):
                raise RuntimeError(f"{chart_name} Chart.yaml did not decode to a mapping")
            self._wodby_chart_metadata_cache[chart_name] = payload
        return self._wodby_chart_metadata_cache[chart_name]

    def wodby_chart_name(self, source: str | None, chart: str | None) -> str | None:
        for reference in (chart, source):
            parsed = urlparse(str(reference or ""))
            repo = parsed.path.lstrip("/")
            if (
                parsed.scheme == "oci"
                and parsed.netloc in ("docker.io", "registry-1.docker.io", "index.docker.io")
                and repo.startswith(f"{self.owner}/")
            ):
                return repo.split("/", 1)[1]
        return None

    @staticmethod
    def artifacthub_chart_changes(metadata: dict[str, Any]) -> list[dict[str, str]]:
        """Normalize Artifact Hub's plain and structured chart change formats."""
        annotations = metadata.get("annotations")
        if not isinstance(annotations, dict):
            return []
        raw_changes = annotations.get(ARTIFACTHUB_CHANGES_ANNOTATION)
        if raw_changes is None or raw_changes == "":
            return []
        changes = yaml.safe_load(raw_changes) if isinstance(raw_changes, str) else raw_changes
        if changes is None:
            return []
        if not isinstance(changes, list):
            raise RuntimeError(f"{ARTIFACTHUB_CHANGES_ANNOTATION} did not decode to a list")

        normalized: list[dict[str, str]] = []
        for index, change in enumerate(changes, start=1):
            if isinstance(change, str):
                kind = "changed"
                description = change.strip()
            elif isinstance(change, dict):
                kind = str(change.get("kind") or "changed").strip().lower()
                description = str(change.get("description") or "").strip()
            else:
                raise RuntimeError(
                    f"{ARTIFACTHUB_CHANGES_ANNOTATION} entry {index} must be a string or mapping"
                )
            if not description:
                raise RuntimeError(
                    f"{ARTIFACTHUB_CHANGES_ANNOTATION} entry {index} has no description"
                )
            normalized.append({"kind": kind, "description": description})
        return normalized

    @staticmethod
    def oci_chart_reference(source: str | None, chart: str | None) -> str | None:
        for reference in (chart, source):
            if str(reference or "").startswith("oci://"):
                return str(reference)
        return None

    def get_oci_chart_metadata(self, reference: str, version: str) -> dict[str, Any]:
        """Load the packaged Chart.yaml metadata from an exact OCI chart release."""
        cache_key = (reference, version)
        if cache_key in self._oci_chart_metadata_cache:
            return self._oci_chart_metadata_cache[cache_key]

        parsed = urlparse(reference)
        if parsed.scheme != "oci":
            raise RuntimeError(f"unsupported OCI chart reference {reference}")
        registry = parsed.netloc
        repo = parsed.path.lstrip("/")
        if not registry or not repo:
            raise RuntimeError(f"unable to determine OCI chart repository for {reference}")
        request_registry = (
            "registry-1.docker.io"
            if registry in ("docker.io", "registry-1.docker.io", "index.docker.io")
            else registry
        )
        auth_key = (request_registry, repo)
        request_headers = dict(self._oci_pull_headers_cache.get(auth_key) or {})
        request_headers["Accept"] = OCI_IMAGE_MANIFEST_MEDIA_TYPE
        manifest_url = (
            f"https://{request_registry}/v2/{repo}/manifests/{quote(version, safe='')}"
        )
        response = self.session.get(manifest_url, headers=request_headers, timeout=60)
        if response.status_code == 401:
            token = self.registry_bearer_token(
                request_registry,
                repo,
                response.headers.get("WWW-Authenticate", ""),
            )
            if token:
                auth_headers = {"Authorization": f"Bearer {token}"}
                self._oci_pull_headers_cache[auth_key] = auth_headers
                request_headers.update(auth_headers)
                response = self.session.get(manifest_url, headers=request_headers, timeout=60)
        response.raise_for_status()
        manifest = response.json()
        self._oci_manifest_cache[cache_key] = manifest
        config = manifest.get("config") or {}
        digest = str(config.get("digest") or "")
        if not digest:
            raise RuntimeError(f"OCI chart {reference}:{version} manifest has no config digest")

        config_url = f"https://{request_registry}/v2/{repo}/blobs/{quote(digest, safe=':')}"
        config_response = self.session.get(
            config_url,
            headers=self._oci_pull_headers_cache.get(auth_key) or {},
            timeout=60,
        )
        config_response.raise_for_status()
        metadata = config_response.json()
        if not isinstance(metadata, dict):
            raise RuntimeError(f"OCI chart {reference}:{version} config did not decode to a mapping")
        self._oci_chart_metadata_cache[cache_key] = metadata
        return metadata

    def get_oci_chart_values(self, reference: str, version: str) -> dict[str, Any]:
        """Read values from the exact published chart layer without extracting its archive."""
        cache_key = (reference, version)
        if cache_key in self._oci_chart_values_cache:
            return self._oci_chart_values_cache[cache_key]
        metadata = self.get_oci_chart_metadata(reference, version)
        manifest = self._oci_manifest_cache[cache_key]
        layers = [
            layer for layer in manifest.get("layers") or []
            if layer.get("mediaType") == "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
        ]
        if len(layers) != 1:
            raise RuntimeError("OCI chart must have exactly one Helm content layer")
        digest = str(layers[0].get("digest") or "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise RuntimeError("OCI chart content layer has no valid SHA-256 digest")
        parsed = urlparse(reference)
        registry, repo = parsed.netloc, parsed.path.lstrip("/")
        if registry in ("docker.io", "index.docker.io"):
            registry = "registry-1.docker.io"
        response = self.fetch(
            f"https://{registry}/v2/{repo}/blobs/{digest}",
            self._oci_pull_headers_cache.get((registry, repo)) or {},
        )
        if hashlib.sha256(response.content).hexdigest() != digest.removeprefix("sha256:"):
            raise RuntimeError("OCI chart content digest verification failed")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            decoded = {}
            for filename in ("Chart.yaml", "values.yaml"):
                name = f"{metadata['name']}/{filename}"
                members = [member for member in archive.getmembers() if member.name == name]
                if len(members) != 1 or not members[0].isfile():
                    raise RuntimeError(f"OCI chart must contain exactly one regular {filename}")
                member = archive.extractfile(members[0])
                decoded[filename] = yaml.safe_load(member.read())
                if not isinstance(decoded[filename], dict):
                    raise RuntimeError(f"OCI chart {filename} must be a mapping")
        for key in ("name", "version", "appVersion"):
            if str(decoded["Chart.yaml"].get(key)) != str(metadata.get(key)):
                raise RuntimeError(f"OCI chart archive/config disagree on {key}")
        self._oci_chart_values_cache[cache_key] = decoded["values.yaml"]
        return decoded["values.yaml"]

    def check_supabase_updates(self, data: dict[str, Any], manifest_path: str, prefix: str) -> dict[str, Any]:
        """Use a complete published chart bundle for Supabase's independently pinned images."""
        from supabase_updates import check_updates

        return check_updates(self, data, manifest_path, prefix, make_planned_change)

    def get_helm_chart_change_notes(
        self,
        source: str | None,
        chart: str | None,
        previous_version: str,
        target_version: str,
    ) -> list[dict[str, Any]]:
        """Collect Wodby chart notes for every released version in an update range."""
        chart_name = self.wodby_chart_name(source, chart)
        if chart_name is None:
            return []
        reference = self.oci_chart_reference(source, chart)
        if reference is None:
            return []

        previous = parse_version(previous_version)
        target = parse_version(target_version)
        versions: list[tuple[Version, str]] = []
        if previous is not None and target is not None:
            for published_version in self.get_oci_tags(reference):
                parsed_version = parse_version(published_version)
                if (
                    parsed_version is not None
                    and not parsed_version.is_prerelease
                    and previous < parsed_version <= target
                ):
                    versions.append((parsed_version, published_version))
        if not any(raw == target_version for _parsed, raw in versions):
            versions.append((target or Version("0"), target_version))
        versions.sort()

        notes: list[dict[str, Any]] = []
        for _parsed, version in versions:
            metadata = self.get_oci_chart_metadata(reference, version)
            metadata_version = str(metadata.get("version") or "")
            if metadata_version != version:
                raise RuntimeError(
                    f"wodby/charts `{chart_name}` OCI metadata is version `{metadata_version}`, "
                    f"expected `{version}`"
                )
            changes = self.artifacthub_chart_changes(metadata)
            if changes:
                notes.append({"chart": chart_name, "version": version, "changes": changes})
        return notes

    def get_wodby_chart_image_tag(self, chart: str | None) -> str | None:
        if not chart:
            return None
        chart_name = chart.rsplit("/", 1)[-1]
        values = self.get_wodby_chart_values(chart_name)
        image = values.get("image") if isinstance(values, dict) else None
        if isinstance(image, dict) and image.get("tag") is not None:
            return str(image["tag"])
        return None

    def configured_fallback_source_versions(
        self,
        source: dict[str, Any],
        options: list[Any],
        helm_source: str | None,
        helm_chart: str | None,
        helm_version: str | None,
    ) -> list[tuple[Version, str]]:
        current_field = str(source.get("current_field") or "tag")
        if current_field in ("tag", "version") and options:
            return configured_source_versions(options, current_field)

        current_value = None
        if current_field == "helm_version":
            current_value = helm_version
        elif current_field == "helm_app_version":
            current_value = self.get_helm_app_version(helm_source, helm_chart, helm_version)
        elif current_field == "wodby_chart_image_tag":
            current_value = self.get_wodby_chart_image_tag(helm_chart)

        parsed = parse_source_version(current_value)
        if parsed is None and current_field == "wodby_chart_image_tag":
            match = WODBY_TAG_RE.fullmatch(str(current_value or ""))
            if match:
                parsed = parse_source_version(match.group("base"))
        if parsed is None:
            return []
        return [(parsed, str(current_value))]

    def check_fallback_version_source(
        self,
        source: dict[str, Any],
        options: list[Any],
        prefix: str,
        helm_source: str | None = None,
        helm_chart: str | None = None,
        helm_version: str | None = None,
    ) -> dict[str, Any]:
        result = {
            "current": [],
            "major_updates": [],
            "notifications": [],
            "notification_groups": empty_notification_groups(),
            "warnings": [],
        }
        source_label = str(source.get("label") or "fallback source")
        source_name = str(source.get("source_label") or source_label)
        report_only_suffix = "; report only, no manifest update will be planned" if source.get("report_only") else ""
        latest = latest_source_version(self.get_fallback_version_source_values(source))
        if latest is None:
            result["warnings"].append(f"{prefix}no stable {source_label} versions were found in the fallback source")
            return result

        configured = self.configured_fallback_source_versions(
            source, options, helm_source, helm_chart, helm_version
        )
        if not configured:
            result["warnings"].append(f"{prefix}no configured versions could be parsed for {source_label}")
            return result

        latest_version, latest_raw = latest
        configured.sort(key=lambda item: item[0], reverse=True)
        highest_configured, highest_configured_raw = configured[0]
        comparison = str(source.get("comparison") or "major")

        if comparison == "minor_family":
            latest_family = latest_version.release[:2]
            configured_family = highest_configured.release[:2]
            if latest_family > configured_family:
                message = (
                    f"{prefix}new {source_label} version family `{latest_raw}` is available "
                    f"from {source_name} "
                    f"(highest configured family: `{version_family_label(highest_configured)}`); "
                    f"manual review required{report_only_suffix}"
                )
                add_grouped_notification(result, "major_version", message)
            else:
                result["current"].append(
                    f"{prefix}{source_label} latest version family from {source_name} is current "
                    f"(`{latest_raw}`, configured: `{highest_configured_raw}`)"
                )
            return result

        if latest_version.major > highest_configured.major:
            message = (
                f"{prefix}new {source_label} major version `{latest_raw}` is available "
                f"from {source_name} "
                f"(highest configured major: `{highest_configured.major}`); "
                f"manual review required{report_only_suffix}"
            )
            result["major_updates"].append(message)
            add_grouped_notification(result, "major_version", message)
        else:
            result["current"].append(
                f"{prefix}{source_label} latest major version from {source_name} is current "
                f"(`{latest_raw}`, configured: `{highest_configured_raw}`)"
            )

        return result

    def get_oci_tags(self, reference: str) -> list[str]:
        parsed = urlparse(reference)
        if parsed.scheme != "oci":
            raise RuntimeError(f"unsupported OCI reference {reference}")

        registry = parsed.netloc
        repo = parsed.path.lstrip("/")
        if not repo:
            raise RuntimeError(f"unable to determine OCI repository for {reference}")

        if registry in ("docker.io", "registry-1.docker.io", "index.docker.io"):
            return self.get_dockerhub_tags(repo)
        if registry == "ghcr.io":
            return self.get_ghcr_tags(repo)
        return self.get_registry_v2_tags(registry, repo)

    def latest_stable_version_tag(self, published_tags: list[str]) -> str | None:
        candidates: list[tuple[Version, str]] = []
        for tag in published_tags:
            parsed = parse_version(tag)
            if parsed is None or parsed.is_prerelease:
                continue
            candidates.append((parsed, tag))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def get_helm_latest(self, source: str, chart: str) -> str | None:
        chart_name = self.wodby_chart_name(source, chart)
        if chart_name is not None:
            return str(self.get_wodby_chart_metadata(chart_name)["version"])

        if source.startswith("oci://"):
            reference = chart if chart.startswith("oci://") else source
            return self.latest_stable_version_tag(self.get_oci_tags(reference))

        if source not in self._helm_index_cache:
            index_url = f"{source.rstrip('/')}/index.yaml"
            payload = yaml.safe_load(self.fetch(index_url).content.decode("utf-8", "ignore"))
            self._helm_index_cache[source] = payload

        index = self._helm_index_cache[source]
        chart_name = chart.split("/", 1)[1] if "/" in chart else chart
        entries = index.get("entries", {}).get(chart_name, [])
        best_version: Version | None = None
        best_raw: str | None = None
        for entry in entries:
            raw = str(entry["version"])
            parsed = parse_version(raw)
            if parsed is None or parsed.is_prerelease:
                continue
            if best_version is None or parsed > best_version:
                best_version = parsed
                best_raw = raw
        return best_raw

    def get_helm_latest_in_major(self, source: str, chart: str, major: int) -> str | None:
        """Return the newest stable chart version with the given major version, or None when none is known."""
        chart_name = self.wodby_chart_name(source, chart)
        if chart_name is not None:
            # Wodby's own charts publish only their latest version's metadata.
            latest = str(self.get_wodby_chart_metadata(chart_name)["version"])
            return latest if major_version(latest) == major else None

        if source.startswith("oci://"):
            reference = chart if chart.startswith("oci://") else source
            matched = latest_matching_major_tag(set(self.get_oci_tags(reference)), major)
            return matched[0] if matched else None

        if source not in self._helm_index_cache:
            index_url = f"{source.rstrip('/')}/index.yaml"
            payload = yaml.safe_load(self.fetch(index_url).content.decode("utf-8", "ignore"))
            self._helm_index_cache[source] = payload

        index = self._helm_index_cache[source]
        chart_name = chart.split("/", 1)[1] if "/" in chart else chart
        best_version: Version | None = None
        best_raw: str | None = None
        for entry in index.get("entries", {}).get(chart_name, []):
            raw = str(entry["version"])
            parsed = parse_version(raw)
            if parsed is None or parsed.is_prerelease or parsed.major != major:
                continue
            if best_version is None or parsed > best_version:
                best_version = parsed
                best_raw = raw
        return best_raw

    def helm_version_exists(self, source: str, chart: str, version: str) -> bool:
        if source.startswith("oci://"):
            reference = chart if chart.startswith("oci://") else source
            return version in self.get_oci_tags(reference)

        if source not in self._helm_index_cache:
            index_url = f"{source.rstrip('/')}/index.yaml"
            payload = yaml.safe_load(self.fetch(index_url).content.decode("utf-8", "ignore"))
            self._helm_index_cache[source] = payload

        index = self._helm_index_cache[source]
        chart_name = chart.split("/", 1)[1] if "/" in chart else chart
        entries = index.get("entries", {}).get(chart_name, [])
        return any(str(entry.get("version")) == version for entry in entries)

    def check_crd_chart_updates(
        self,
        crd_charts: Any,
        raw_crd_charts: Any,
        target_version: str,
        prefix: str,
        manifest_path: str,
        service_label: str,
    ) -> dict[str, Any]:
        result = {
            "updates": [],
            "current": [],
            "warnings": [],
            "planned_changes": [],
            "updates_without_local_diff": [],
            "ready": True,
        }
        if not crd_charts:
            return result
        if not isinstance(crd_charts, list):
            result["warnings"].append(f"{prefix}`crdCharts` is not a list and cannot be compared automatically")
            result["ready"] = False
            return result
        if not isinstance(raw_crd_charts, list):
            raw_crd_charts = []

        duplicate_names = duplicate_crd_chart_names(raw_crd_charts)
        if duplicate_names:
            names = ", ".join(f"`{name}`" for name in sorted(duplicate_names))
            result["warnings"].append(
                f"{prefix}duplicate `crdCharts` name entries found for {names}; "
                "automated CRD chart updates for those names are disabled"
            )
            result["ready"] = False
        raw_crd_chart_index = raw_crd_charts_by_name(raw_crd_charts)

        for crd_chart in crd_charts:
            if not isinstance(crd_chart, dict):
                result["warnings"].append(f"{prefix}`crdCharts` contains a non-mapping entry")
                result["ready"] = False
                continue

            name = str(crd_chart.get("name") or "").strip()
            chart_source = crd_chart.get("source")
            chart = crd_chart.get("chart") or chart_source
            current_version = crd_chart.get("version")
            display = name or str(chart or "unnamed CRD chart")

            if not name:
                result["warnings"].append(
                    f"{prefix}CRD Helm chart `{display}` has no `name`; automated updates are disabled"
                )
                result["ready"] = False
                continue
            if not chart_source or not chart or current_version is None:
                result["warnings"].append(
                    f"{prefix}CRD Helm chart `{display}` is incomplete and cannot be compared automatically"
                )
                result["ready"] = False
                continue

            current_version = str(current_version)
            if current_version == target_version:
                result["current"].append(
                    f"{prefix}CRD Helm chart `{display}` already matches main Helm chart target `{target_version}`"
                )
                continue

            if not self.helm_version_exists(str(chart_source), str(chart), target_version):
                result["warnings"].append(
                    f"{prefix}CRD Helm chart `{display}` does not publish version `{target_version}`; "
                    f"leaving current version `{current_version}`"
                )
                result["ready"] = False
                continue

            message = (
                f"{prefix}updating CRD chart `{display}` to `{target_version}` "
                f"(current: `{current_version}`)"
            )
            chart_change_notes: list[dict[str, Any]] = []
            try:
                chart_change_notes = self.get_helm_chart_change_notes(
                    str(chart_source), str(chart), current_version, target_version
                )
            except Exception as exc:
                result["warnings"].append(
                    f"{prefix}CRD Helm chart change notes lookup failed for `{display}` "
                    f"version `{target_version}`: {exc}"
                )
            result["updates"].append(message)
            raw_crd_chart = raw_crd_chart_index.get(name)
            if raw_crd_chart is not None and raw_crd_chart.get("version") is not None:
                result["planned_changes"].append(
                    make_planned_change(
                        manifest_path,
                        f"helm.crdCharts[name={name}].version",
                        "version",
                        raw_crd_chart.get("version"),
                        target_version,
                        message,
                        {
                            "change_type": "crd_helm_chart",
                            "helm_chart": chart,
                            "crd_chart": display,
                            "chart_change_notes": chart_change_notes,
                            "service_label": service_label,
                        },
                    )
                )
            else:
                result["updates_without_local_diff"].append(
                    f"{message}; no unique local `helm.crdCharts` entry with a `version` field in `{manifest_path}`"
                )
                result["ready"] = False

        return result

    def latest_wodby_tag(
        self, wanted: str, published_tags: list[str], git_tags: set[str], configured: str | None = None,
        require_development: bool = False,
    ) -> str | None:
        """Prefer published revision aliases, preserving image variants and legacy pins."""
        current = WODBY_TAG_RE.fullmatch(configured or "")
        variant = current.group("variant") if current else None
        published = set(published_tags)
        rolling = wanted in ROLLING_OPTION_VERSIONS
        pinned_channel = wanted in PINNED_CHANNEL_OPTION_VERSIONS
        if pinned_channel:
            if current is None or not current.group("release").startswith("r"):
                return None
            wanted = current.group("base")
        current_depth = len(current.group("base").split(".")) if current else None
        current_base = parse_version(current.group("base")) if current else None
        current_rev = (
            int(current.group("release")[1:])
            if current and current.group("release").startswith("r")
            else None
        )

        def pick(exact_only: bool, revisions: bool) -> str | None:
            if rolling and (not revisions or current is None or current_base is None):
                return None
            candidates: list[tuple[Version, Version, str]] = []
            for tag in published_tags:
                match = WODBY_TAG_RE.fullmatch(tag)
                if not match:
                    continue
                base = match.group("base")
                release = match.group("release")
                if match.group("variant") != variant or release.startswith("r") != revisions:
                    continue
                # Revision Docker tags have matching annotated Git aliases. Legacy
                # image tags refer to the repository's semantic-version release.
                if (tag if revisions else release) not in git_tags:
                    continue
                if require_development and development_image_tag(tag) not in published:
                    continue
                if rolling:
                    if len(base.split(".")) != current_depth:
                        continue
                elif exact_only:
                    if not exact_match(base, wanted):
                        continue
                elif not family_match(base, wanted):
                    continue
                parsed_base = parse_version(base)
                parsed_release = parse_version(release[1:] if revisions else release)
                if parsed_base is None or parsed_release is None:
                    continue
                if rolling:
                    if parsed_base < current_base:
                        continue
                    if parsed_base == current_base and current_rev is not None and int(release[1:]) < current_rev:
                        continue
                candidates.append((parsed_base, parsed_release, tag))
            if not candidates:
                return None
            candidates.sort(reverse=True)
            return candidates[0][2]

        revision = pick(True, True) if (rolling or pinned_channel) else (pick(True, True) or pick(False, True))
        if revision and current and current.group("release").startswith("r"):
            selected = WODBY_TAG_RE.fullmatch(revision)
            if (selected.group("base") == current.group("base")
                    and int(selected.group("release")[1:]) < int(current.group("release")[1:])):
                return None
        if revision or rolling or (current and current.group("release").startswith("r")):
            return revision
        return pick(True, False) or pick(False, False)

    def latest_external_tag(self, wanted: str, published_tags: list[str], configured: str | None) -> str | None:
        """Advance an external image without changing its configured variant or rolling back."""
        release = RELEASE_TIMESTAMP_TAG_RE.fullmatch(configured or "")
        if release:
            return self.latest_release_timestamp_tag(published_tags, release)
        stable = STABLE_BUILD_TAG_RE.fullmatch(configured or "")
        if stable:
            return self.latest_stable_build_tag(published_tags, stable)
        candidates: list[tuple[Version | None, int, str]] = []
        current = EXTERNAL_TAG_RE.fullmatch(configured or "")
        if configured and current is None:
            return None
        variant = current.group("variant") if current else None
        current_version = parse_version(current.group("base")) if current else None
        prefer_v = configured.startswith("v") if configured else None
        for tag in published_tags:
            match = EXTERNAL_TAG_RE.match(tag)
            if not match:
                continue
            base = match.group("base")
            parsed = parse_version(base)
            if match.group("variant") != variant or not family_match(base, wanted):
                continue
            if parsed is None or (current_version is not None and parsed < current_version):
                continue
            candidates.append((parsed, 1 if match.group("prefix") == "v" else 0, tag))
        if not candidates:
            return None

        candidates.sort(reverse=True)
        top_version = candidates[0][0]
        tied = [candidate for candidate in candidates if candidate[0] == top_version]
        if prefer_v is True:
            tied.sort(key=lambda item: (item[1] == 1, item[2]), reverse=True)
        elif prefer_v is False:
            tied.sort(key=lambda item: (item[1] == 0, item[2]), reverse=True)
        else:
            tied.sort(key=lambda item: (item[1], item[2]), reverse=True)
        return tied[0][2]

    @staticmethod
    def latest_stable_build_tag(published_tags: list[str], current: re.Match[str]) -> str | None:
        """The newest stable-<build>[-<rebuild>] tag. These tags form one release line, so the option version does not
        narrow them; the build and rebuild numbers never move back."""

        def key(match: re.Match[str]) -> tuple[int, int]:
            return int(match.group("build")), int(match.group("rebuild") or 0)

        newest, target = key(current), current.group(0)
        for tag in published_tags:
            match = STABLE_BUILD_TAG_RE.fullmatch(tag)
            if match and key(match) > newest:
                newest, target = key(match), tag
        return target

    @staticmethod
    def latest_release_timestamp_tag(published_tags: list[str], current: re.Match[str]) -> str | None:
        """The newest RELEASE.<timestamp> tag with the configured variant. These tags form one release line, so
        the option version does not narrow them; the timestamp never moves back."""
        variant = current.group("variant")
        newest = current.group("stamp")
        target = current.group(0)
        for tag in published_tags:
            match = RELEASE_TIMESTAMP_TAG_RE.fullmatch(tag)
            # The fixed-width timestamp sorts as text.
            if match and match.group("variant") == variant and match.group("stamp") > newest:
                newest, target = match.group("stamp"), tag
        return target

    def get_eol_product_index(self) -> dict[str, str]:
        if self._eol_product_index_cache is not None:
            return self._eol_product_index_cache

        payload = self.fetch(ENDOFLIFE_PRODUCTS_URL).json()
        index: dict[str, str] = {}
        for product in payload.get("result") or []:
            if not isinstance(product, dict) or not product.get("name"):
                continue
            name = normalize_service_key(str(product["name"]))
            index[name] = str(product["name"])
            for alias in product.get("aliases") or []:
                index[normalize_service_key(str(alias))] = str(product["name"])

        self._eol_product_index_cache = index
        return index

    def resolve_eol_product_name(self, repo: str, service_name: str) -> str | None:
        keys = [normalize_service_key(service_name), normalize_service_key(repo)]
        candidates: list[str] = []
        for key in keys:
            if not key:
                continue
            if key in EOL_PRODUCT_ALIASES:
                candidates.append(EOL_PRODUCT_ALIASES[key])
            if key.endswith("-php"):
                candidates.append("php")
            if key.endswith("-nginx"):
                candidates.append("nginx")
            if key.endswith("-httpd"):
                candidates.append("apache-http-server")
            if key.endswith("-varnish") or key.endswith("-vinyl"):
                candidates.append("vinyl-cache")
            candidates.append(key)

        product_index = self.get_eol_product_index()
        for candidate in candidates:
            product = product_index.get(normalize_service_key(candidate))
            if product:
                return product
        return None

    def get_eol_product_data(self, product_name: str) -> dict[str, Any] | None:
        if product_name in self._eol_product_cache:
            return self._eol_product_cache[product_name]

        response = self.session.get(ENDOFLIFE_PRODUCT_URL.format(product=product_name), timeout=60)
        if response.status_code == 404:
            self._eol_product_cache[product_name] = None
            return None
        response.raise_for_status()
        payload = response.json().get("result")
        if not isinstance(payload, dict):
            payload = None
        self._eol_product_cache[product_name] = payload
        return payload

    @staticmethod
    def best_eol_release(product_data: dict[str, Any], version: str) -> dict[str, Any] | None:
        releases = [release for release in product_data.get("releases") or [] if isinstance(release, dict)]
        for release in releases:
            if str(release.get("name")) == version:
                return release

        version_parts = version.split(".")
        if len(version_parts) != 1:
            return None

        candidates: list[tuple[Version | None, dict[str, Any]]] = []
        for release in releases:
            name = str(release.get("name") or "")
            if family_match(name, version):
                candidates.append((parse_version(name), release))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0] is not None, item[0] or Version("0")), reverse=True)
        return candidates[0][1]

    @staticmethod
    def latest_non_eol_release(product_data: dict[str, Any]) -> dict[str, Any] | None:
        candidates: list[tuple[Version | None, dict[str, Any]]] = []
        for release in product_data.get("releases") or []:
            if not isinstance(release, dict) or release.get("isEol") is True:
                continue
            parsed = parse_version(str(release.get("name") or ""))
            if parsed is None:
                continue
            candidates.append((parsed, release))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def check_eol_options(
        self,
        repo: str,
        service_name: str,
        service_type: str,
        options: list[Any],
        raw_options: list[Any],
        prefix: str,
        manifest_path: str,
    ) -> dict[str, Any]:
        result = {
            "updates": [],
            "current": [],
            "major_updates": [],
            "notifications": [],
            "notification_groups": empty_notification_groups(),
            "warnings": [],
            "planned_changes": [],
        }
        if not options:
            return result

        configured_versions = [
            str(option.get("version"))
            for option in options
            if isinstance(option, dict)
            and option.get("version") is not None
            and str(option.get("version")) not in NAMED_CHANNEL_OPTION_VERSIONS
        ]
        if not configured_versions:
            return result

        should_notify_missing_eol_support = service_type != "infrastructure"
        fallback_source = self.resolve_fallback_version_source(repo, service_name)

        def add_missing_version_source_notification() -> None:
            if not should_notify_missing_eol_support or fallback_source is not None:
                return
            versions = ", ".join(f"`{version}`" for version in configured_versions)
            add_grouped_notification(
                result,
                "missing_version_source",
                f"{prefix}no custom version-check source is configured for `{service_name}`; "
                f"manually review new major versions for configured versions: {versions}",
            )

        def add_missing_eol_support_notification(message: str) -> None:
            if not should_notify_missing_eol_support:
                return
            versions = ", ".join(f"`{version}`" for version in configured_versions)
            add_grouped_notification(
                result,
                "missing_eol",
                f"{prefix}{message}; manually review EOL dates for configured versions: {versions}",
            )

        product_name = self.resolve_eol_product_name(repo, service_name)
        if product_name is None:
            add_missing_version_source_notification()
            add_missing_eol_support_notification(
                f"no endoflife.date product support was found for `{service_name}`"
            )
            return result

        product_data = self.get_eol_product_data(product_name)
        if product_data is None:
            add_missing_eol_support_notification(
                f"endoflife.date product data could not be loaded for `{product_name}`"
            )
            return result

        product_label = str(product_data.get("label") or product_name)
        updateable_options = raw_options_by_version(raw_options)

        for option in options:
            if not isinstance(option, dict) or option.get("version") is None:
                continue
            version = str(option.get("version"))
            if version in NAMED_CHANNEL_OPTION_VERSIONS:
                continue
            release = self.best_eol_release(product_data, version)
            if release is None:
                message = (
                    f"no endoflife.date release cycle was found for {product_label} version `{version}`"
                )
                if should_notify_missing_eol_support:
                    add_grouped_notification(result, "missing_eol", f"{prefix}{message}; manually review EOL status")
                else:
                    result["warnings"].append(f"{prefix}{message}")
                continue

            eol_from = release.get("eolFrom")
            if isinstance(eol_from, str) and ISO_DATE_RE.match(eol_from):
                # A patch released after the listed EOL date means the date is stale, usually because the
                # vendor's next release slipped (Mautic 7.2 kept getting patches after its planned EOL). Leave
                # the manifest's `eol` as it is and ask for a manual review instead of marking a supported
                # version as end-of-life.
                latest_patch = release_latest_patch(release)
                if latest_patch is not None and latest_patch[1] > eol_from:
                    message = (
                        f"{prefix}{product_label} `{release.get('name')}` got a patch (`{latest_patch[0]}` on "
                        f"`{latest_patch[1]}`) after its listed EOL `{eol_from}`; manually review the `eol` "
                        f"date for version `{version}`"
                    )
                    if should_notify_missing_eol_support:
                        add_grouped_notification(result, "stale_eol", message)
                    else:
                        result["warnings"].append(message)
                    continue

                raw_option = updateable_options.get(version)
                current_manifest_eol = raw_option.get("eol") if raw_option is not None else None
                current_eol = eol_date_from_manifest(current_manifest_eol) if raw_option is not None else None
                target_eol = normalized_manifest_eol(eol_from)
                if raw_option is not None and current_eol != eol_from:
                    message = f"{prefix}updating `eol` to `{target_eol}` for {product_label} version `{version}`"
                    result["updates"].append(message)
                    result["planned_changes"].append(
                        make_planned_change(
                            manifest_path,
                            f"options[version={version}].eol",
                            "eol",
                            current_manifest_eol,
                            target_eol,
                            message,
                            {
                                "change_type": "eol",
                                "product_label": product_label,
                                "version": version,
                                "service_label": prefix.strip("[] ") if prefix else "",
                            },
                        )
                    )

        configured_majors = [major_version(version) for version in configured_versions]
        configured_majors = [value for value in configured_majors if value is not None]
        latest_release = self.latest_non_eol_release(product_data)
        latest_name = str(latest_release.get("name")) if latest_release else None
        latest_major = major_version(latest_name)
        if configured_majors and latest_name and latest_major is not None and latest_major > max(configured_majors):
            message = (
                f"{prefix}new {product_label} major version `{latest_name}` is available "
                f"(highest configured major: `{max(configured_majors)}`)"
            )
            result["major_updates"].append(message)
            add_grouped_notification(result, "major_version", message)

        return result

    @staticmethod
    def get_service_images(service_data: dict[str, Any]) -> list[str]:
        primary_images: list[str] = []
        all_images: list[str] = []

        for workload in service_data.get("workloads") or []:
            if not isinstance(workload, dict):
                continue
            workload_images = [
                container["image"]
                for container in workload.get("containers") or []
                if isinstance(container, dict) and container.get("image")
            ]
            if workload.get("primary"):
                primary_images.extend(workload_images)
            all_images.extend(workload_images)

        ordered = primary_images + all_images
        unique_images: list[str] = []
        seen: set[str] = set()
        for image in ordered:
            if image in seen:
                continue
            seen.add(image)
            unique_images.append(image)
        return unique_images


def readme_managed_services_table_text(readme_text: str) -> str:
    lines = readme_text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().lower() == README_MANAGED_SERVICES_HEADING.lower():
            start = index + 1
            break
    if start is None:
        return ""

    section_lines = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        if line.lstrip().startswith("|"):
            section_lines.append(line)
    return "\n".join(section_lines)


def load_service_repos(readme_path: Path, owner: str, repo_filter: str) -> list[str]:
    readme_text = readme_path.read_text()
    repo_source_text = readme_managed_services_table_text(readme_text) or readme_text
    pattern = re.compile(README_SERVICE_REPO_RE_TEMPLATE.format(owner=re.escape(owner)), re.IGNORECASE)
    repos = sorted(set(pattern.findall(repo_source_text)) - EXCLUDED_README_REPOS)
    selected = repos if not repo_filter else [repo for repo in repos if re.search(repo_filter, repo)]
    if set(selected) & set(GITLAB_REPOS):
        if not set(GITLAB_REPOS) <= set(repos):
            raise RuntimeError("GitLab update batch requires both GitLab repositories in the catalog")
        selected = sorted(set(selected) | set(GITLAB_REPOS))
    return selected


def generate_report(args: argparse.Namespace) -> dict[str, Any]:
    readme_path = Path(args.readme).resolve()
    repos = load_service_repos(readme_path, args.owner, args.repo_filter)
    generator = UpdateReportGenerator(args.owner)
    gitlab_batch = generator.check_gitlab_batch() if set(repos) & set(GITLAB_REPOS) else None

    results: list[RepoResult] = []
    missing_service_yml: list[str] = []
    external_service_repos: list[str] = []
    no_image: list[str] = []
    no_helm: list[str] = []
    no_options: list[str] = []

    for repo in repos:
        manifest_paths = generator.get_repo_manifest_paths(repo)
        if not manifest_paths:
            missing_service_yml.append(repo)
            continue

        updates: list[str] = []
        current: list[str] = []
        warnings: list[str] = []
        notifications: list[str] = []
        notification_groups: dict[str, list[str]] = empty_notification_groups()
        eol_updates: list[str] = []
        major_updates: list[str] = []
        planned_major_updates: list[dict[str, Any]] = []
        planned_changes: list[dict[str, Any]] = []
        dry_run_changes: list[dict[str, Any]] = []
        updates_without_local_diff: list[str] = []
        build_boilerplate_current: list[str] = []
        build_boilerplate_review_items: list[str] = []
        build_boilerplate_warnings: list[str] = []
        build_boilerplate_checks: list[dict[str, Any]] = []
        repo_expects_image = False
        repo_expects_helm = False
        repo_expects_options = False
        repo_missing_expected_image = False
        repo_missing_expected_helm = False
        repo_missing_expected_options = False
        repo_comparable = True
        repo_external = True
        repo_service_types: set[str] = set()
        repo_has_reportable_manifest = False

        multiple_manifests = len(manifest_paths) > 1

        for manifest_path in manifest_paths:
            raw_service_data = generator.get_service_data(repo, manifest_path)
            if raw_service_data is None:
                warnings.append(f"[{manifest_path}] manifest listed by index.yml could not be read")
                repo_comparable = False
                continue

            service_data = raw_service_data
            if not service_data:
                warnings.append(f"[{manifest_path}] service manifest is empty")
                repo_comparable = False
                continue

            service_type = str(raw_service_data.get("type") or "")
            external = bool(service_data.get("external"))
            label = str(raw_service_data.get("name") or manifest_path.rsplit("/", 1)[0])
            prefix = f"[{label}] " if multiple_manifests else ""
            if external:
                continue

            repo_has_reportable_manifest = True
            if args.build_boilerplate_mode == "report":
                try:
                    build_boilerplate_result = generator.check_build_boilerplates(repo, manifest_path, raw_service_data, prefix)
                    build_boilerplate_current.extend(build_boilerplate_result["current"])
                    build_boilerplate_review_items.extend(build_boilerplate_result["updates"])
                    build_boilerplate_warnings.extend(build_boilerplate_result["warnings"])
                    build_boilerplate_checks.extend(build_boilerplate_result["checks"])
                except Exception as exc:
                    build_boilerplate_warnings.append(f"{prefix}build boilerplate evaluation failed: {exc}")

            parent_name = raw_service_data.get("from")
            from_version_constraint = raw_service_data.get("fromVersionConstraint")
            from_version = raw_service_data.get("fromVersion")
            images = generator.get_service_images(service_data)
            primary_image = images[0] if images else None
            options = service_data.get("options") or []
            raw_options = raw_service_data.get("options") or []
            duplicate_versions = duplicate_option_versions(raw_options)
            if duplicate_versions:
                versions = ", ".join(f"`{version}`" for version in sorted(duplicate_versions))
                warnings.append(
                    f"{prefix}duplicate `options` version entries found for {versions}; "
                    "automated updates for those versions are disabled"
                )
            raw_option_index = raw_options_by_version(raw_options)
            helm = service_data.get("helm") or None
            raw_helm = raw_service_data.get("helm") or None
            helm_source = helm.get("source") if helm else None
            helm_chart = (helm.get("chart") or helm_source) if helm else None
            helm_version = str(helm.get("version")) if helm and helm.get("version") is not None else None
            crd_charts = helm.get("crdCharts") if helm else None
            raw_crd_charts = raw_helm.get("crdCharts") if isinstance(raw_helm, dict) else None
            expects_image = not external and not parent_name and service_type != "infrastructure" and repo not in GITLAB_REPOS
            expects_helm = not external and not parent_name
            expects_options = not external and not parent_name and service_type != "infrastructure"
            comparable = False

            repo_service_types.add(service_type)
            repo_external = repo_external and external
            repo_expects_image = repo_expects_image or expects_image
            repo_expects_helm = repo_expects_helm or expects_helm
            repo_expects_options = repo_expects_options or expects_options
            repo_missing_expected_image = repo_missing_expected_image or (expects_image and not primary_image)
            repo_missing_expected_helm = repo_missing_expected_helm or (expects_helm and not helm)
            repo_missing_expected_options = repo_missing_expected_options or (expects_options and not options)

            if repo in GITLAB_REPOS:
                if gitlab_batch["status"] == "ready":
                    changes = gitlab_batch["per_repo"][repo]
                    planned_changes.extend(changes)
                    updates.extend(change["description"] for change in changes)
                    current.append(f"GitLab batch validated for application {gitlab_batch['app_version']}")
                    comparable = True
                else:
                    warnings.append(f"GitLab batch blocked: {gitlab_batch['reason']}")
                    repo_comparable = False
                notifications.extend(gitlab_batch.get("review", []))
                continue

            if parent_name:
                try:
                    parent_result = generator.check_parent_service_version(
                        str(parent_name), from_version_constraint, from_version, prefix, manifest_path
                    )
                    updates.extend(parent_result["updates"])
                    current.extend(parent_result["current"])
                    warnings.extend(parent_result["warnings"])
                    notifications.extend(parent_result["notifications"])
                    merge_notification_groups(notification_groups, parent_result.get("notification_groups"))
                    major_updates.extend(parent_result["major_updates"])
                    planned_changes.extend(parent_result["planned_changes"])
                    comparable = comparable or bool(parent_result["comparable"])
                except Exception as exc:
                    warnings.append(f"{prefix}parent service version lookup failed for `{parent_name}`: {exc}")

            if not parent_name:
                try:
                    eol_result = generator.check_eol_options(
                        repo, label, service_type, options, raw_options, prefix, manifest_path
                    )
                    updates.extend(eol_result["updates"])
                    current.extend(eol_result["current"])
                    eol_updates.extend(eol_result["updates"])
                    major_updates.extend(eol_result["major_updates"])
                    notifications.extend(eol_result["notifications"])
                    merge_notification_groups(notification_groups, eol_result.get("notification_groups"))
                    warnings.extend(eol_result["warnings"])
                    planned_changes.extend(eol_result["planned_changes"])
                except Exception as exc:
                    warnings.append(f"{prefix}endoflife.date lookup failed: {exc}")

            fallback_source = generator.resolve_fallback_version_source(repo, label)
            if fallback_source is not None:
                try:
                    source_result = generator.check_fallback_version_source(
                        fallback_source,
                        options,
                        prefix,
                        helm_source,
                        helm_chart,
                        helm_version,
                    )
                    current.extend(source_result["current"])
                    major_updates.extend(source_result["major_updates"])
                    notifications.extend(source_result["notifications"])
                    merge_notification_groups(notification_groups, source_result.get("notification_groups"))
                    warnings.extend(source_result["warnings"])
                    comparable = comparable or bool(
                        source_result["current"]
                        or source_result["major_updates"]
                        or source_result["notifications"]
                    )
                except Exception as exc:
                    warnings.append(
                        f"{prefix}{fallback_source.get('label', 'fallback source')} version source lookup failed: {exc}"
                    )

            if repo == "service-supabase":
                bundle_result = generator.check_supabase_updates(raw_service_data, manifest_path, prefix)
                updates.extend(bundle_result["updates"])
                current.extend(bundle_result["current"])
                notifications.extend(bundle_result["notifications"])
                warnings.extend(bundle_result["warnings"])
                planned_changes.extend(bundle_result["planned_changes"])
                dry_run_changes.extend(bundle_result["dry_run_changes"])
                repo_comparable = repo_comparable and not bool(bundle_result["warnings"])
                continue

            if len(images) > 1:
                warnings.append(
                    f"{prefix}multiple explicit container images were found in workloads; "
                    f"manifest tag updates will only be planned from the primary image `{primary_image}`"
                )

            if images and options:
                comparable = True
                for image_index, image in enumerate(images):
                    can_plan_image_changes = image_index == 0
                    image_prefix = prefix if len(images) == 1 else f"{prefix}[image {image}] "
                    try:
                        published_tags = generator.get_image_tags(image)
                        image_git_tags = None
                        if generator.is_owner_image(image):
                            _registry, image_repo = generator.image_repository(image)
                            image_git_tags = generator.get_github_tags(args.owner, image_repo.split("/", 1)[1])
                    except Exception as exc:
                        warnings.append(f"{image_prefix}image lookup failed for `{image}`: {exc}")
                        published_tags = None
                        image_git_tags = None

                    if published_tags is None:
                        continue

                    # Final production tag per option, filled below; release notes name the options left behind.
                    image_option_tags: dict[str, str] = {}
                    for option in options:
                        wanted = str(option.get("version"))
                        configured = option.get("tag") or wanted
                        configured_exists = configured in published_tags if configured else False
                        paired = generator.is_owner_image(image) and bool(option.get("devTag"))
                        if generator.is_owner_image(image):
                            target = generator.latest_wodby_tag(
                                wanted, published_tags, image_git_tags or set(), configured,
                                require_development=paired,
                            )
                        else:
                            target = generator.latest_external_tag(wanted, published_tags, configured)

                        image_option_tags[wanted] = target or configured
                        if target is None:
                            if paired:
                                warnings.append(
                                    f"{image_prefix}no published production/development image pair found for "
                                    f"version `{wanted}` without rolling back `{configured}`; leaving both tags unchanged"
                                )
                            elif configured and configured_exists:
                                current.append(
                                    f"{image_prefix}no newer published image tag family was found for version `{wanted}`; current tag `{configured}` exists"
                                )
                            else:
                                warnings.append(
                                    f"{image_prefix}no published image tag found for version `{wanted}` (current: `{configured}`)"
                                )
                        elif configured == target:
                            current.append(f"{image_prefix}tag `{configured}` is the latest published tag for version `{wanted}`")
                        else:
                            message = (
                                f"{image_prefix}updating tag to `{target}` for version `{wanted}` (current: `{configured}`)"
                            )
                            updates.append(message)
                            raw_option = raw_option_index.get(wanted)
                            if raw_option is not None and can_plan_image_changes:
                                planned_changes.append(
                                    make_planned_change(
                                        manifest_path,
                                        f"options[version={wanted}].tag",
                                        "tag",
                                        raw_option.get("tag"),
                                        target,
                                        message,
                                        {
                                            "change_type": "image_tag",
                                            "image": image,
                                            "image_version": wanted,
                                            "service_label": label if multiple_manifests else "",
                                            "display_before": configured,
                                            "image_option_tags": image_option_tags,
                                            "image_changelog": generator.get_image_changelog(
                                                image,
                                                str(raw_option.get("tag") or configured) if configured else None,
                                                target,
                                            ),
                                        },
                                    )
                                )
                            elif raw_option is None:
                                updates_without_local_diff.append(
                                    f"{message}; no unique local `options` entry for version `{wanted}` in `{manifest_path}`"
                                )
                            else:
                                updates_without_local_diff.append(
                                    f"{message}; additional image comparison is report only"
                                )

                        raw_digest_option = raw_option_index.get(wanted)
                        if can_plan_image_changes and raw_digest_option is not None:
                            final_tag = target if target is not None else (configured if configured_exists else None)
                            final_dev_tag = (
                                development_image_tag(target) if paired and target is not None else option.get("devTag")
                            )
                            digest_result = generator.plan_option_digests(
                                image=image,
                                images=images,
                                option=option,
                                raw_option=raw_digest_option,
                                tag=final_tag,
                                dev_tag=final_dev_tag,
                                tag_changed=target is not None and target != configured,
                                dev_tag_changed=bool(final_dev_tag) and final_dev_tag != option.get("devTag"),
                                manifest_path=manifest_path,
                                image_prefix=image_prefix,
                                service_label=label if multiple_manifests else "",
                                product=str(raw_service_data.get("title") or "") or None,
                            )
                            updates.extend(digest_result["updates"])
                            current.extend(digest_result["current"])
                            warnings.extend(digest_result["warnings"])
                            planned_changes.extend(digest_result["planned_changes"])

                        # Repair a stale devTag even when production is already current.
                        if paired and target is not None:
                            dev_target = development_image_tag(target)
                            if option.get("devTag") == dev_target:
                                continue
                            message = (
                                f"{image_prefix}updating devTag to `{dev_target}` for version `{wanted}` "
                                f"(current: `{option.get('devTag')}`)"
                            )
                            updates.append(message)
                            raw_option = raw_option_index.get(wanted)
                            if raw_option is not None and can_plan_image_changes:
                                planned_changes.append(
                                    make_planned_change(
                                        manifest_path,
                                        f"options[version={wanted}].devTag",
                                        "devTag",
                                        raw_option.get("devTag"),
                                        dev_target,
                                        message,
                                        {
                                            "change_type": "image_tag",
                                            "image": image,
                                            "image_version": wanted,
                                            "image_option_tags": image_option_tags,
                                            "development": True,
                                            "service_label": label if multiple_manifests else "",
                                        },
                                    )
                                )
                            else:
                                updates_without_local_diff.append(f"{message}; no updateable primary image option")

            elif images and not options:
                if expects_options:
                    warnings.append(
                        f"{prefix}explicit images are defined, but there are no local `options` entries to compare against published tags"
                    )
            elif options and expects_image:
                warnings.append(f"{prefix}service options are defined, but no explicit container image was found in local workloads")

            if helm and helm_source and helm_chart and helm_version:
                comparable = True
                planned_helm_target: str | None = None
                planned_helm_change: dict[str, Any] | None = None
                target_chart: str | None = None
                try:
                    latest_chart = generator.get_helm_latest(helm_source, helm_chart)
                    if latest_chart is None:
                        warnings.append(
                            f"{prefix}could not resolve latest Helm chart version for `{helm_chart}` from `{helm_source}`"
                        )
                    elif latest_chart == helm_version:
                        current.append(f"{prefix}helm chart latest version is current (`{helm_version}`)")
                    else:
                        target_chart = latest_chart
                        if is_major_version_change(helm_version, latest_chart):
                            major_message = (
                                f"{prefix}new major Helm chart version `{latest_chart}` is available "
                                f"for `{helm_chart}` (current: `{helm_version}`); a pull request proposes it for review"
                            )
                            major_updates.append(major_message)
                            add_repo_notification(notifications, notification_groups, "helm_major_version", major_message)
                            if isinstance(raw_helm, dict) and raw_helm.get("version") is not None:
                                planned_major_updates.append(
                                    {
                                        "manifest_path": manifest_path,
                                        "helm_source": helm_source,
                                        "helm_chart": helm_chart,
                                        "current": helm_version,
                                        "target": latest_chart,
                                        "service_label": label if multiple_manifests else "",
                                        "message": major_message,
                                    }
                                )
                            # Until the major is reviewed, keep the service on the newest chart of its current major.
                            target_chart = generator.get_helm_latest_in_major(
                                helm_source, helm_chart, major_version(helm_version)
                            )
                            if target_chart is None or target_chart == helm_version or not is_newer_version(
                                target_chart, helm_version
                            ):
                                current.append(
                                    f"{prefix}helm chart is the latest of its major version (`{helm_version}`)"
                                )
                                target_chart = None
                    if target_chart is not None:
                        latest_chart = target_chart
                        message = (
                            f"{prefix}a new chart version is available `{latest_chart}` (current: `{helm_version}`)"
                        )
                        updates.append(message)
                        if isinstance(raw_helm, dict) and raw_helm.get("version") is not None:
                            chart_change_notes: list[dict[str, Any]] = []
                            try:
                                chart_change_notes = generator.get_helm_chart_change_notes(
                                    helm_source, helm_chart, helm_version, latest_chart
                                )
                            except Exception as exc:
                                warnings.append(
                                    f"{prefix}Helm chart change notes lookup failed for `{helm_chart}` "
                                    f"version `{latest_chart}`: {exc}"
                                )
                            planned_helm_change = make_planned_change(
                                manifest_path,
                                "helm.version",
                                "version",
                                raw_helm.get("version"),
                                latest_chart,
                                message,
                                {
                                    "change_type": "helm_chart",
                                    "helm_chart": helm_chart,
                                    "chart_change_notes": chart_change_notes,
                                    "service_label": label if multiple_manifests else "",
                                },
                            )
                            planned_helm_target = latest_chart
                        else:
                            updates_without_local_diff.append(
                                f"{message}; no local `helm.version` field in `{manifest_path}`"
                            )
                except Exception as exc:
                    warnings.append(f"{prefix}helm version lookup failed for `{helm_chart}` from `{helm_source}`: {exc}")

                if planned_helm_target is not None and planned_helm_change is not None:
                    crd_ready = False
                    try:
                        crd_result = generator.check_crd_chart_updates(
                            crd_charts,
                            raw_crd_charts,
                            planned_helm_target,
                            prefix,
                            manifest_path,
                            label if multiple_manifests else "",
                        )
                        updates.extend(crd_result["updates"])
                        current.extend(crd_result["current"])
                        warnings.extend(crd_result["warnings"])
                        updates_without_local_diff.extend(crd_result["updates_without_local_diff"])
                        crd_ready = bool(crd_result["ready"])
                        if crd_ready:
                            planned_changes.append(planned_helm_change)
                            planned_changes.extend(crd_result["planned_changes"])
                    except Exception as exc:
                        warnings.append(f"{prefix}CRD Helm chart lookup failed for target `{planned_helm_target}`: {exc}")
                    if not crd_ready:
                        warnings.append(
                            f"{prefix}deferring Helm chart update to `{planned_helm_target}` until every "
                            "CRD Helm chart can be updated to the same version"
                        )
            elif expects_helm:
                if not helm:
                    warnings.append(f"{prefix}no local `helm` section was found for this non-external service")
                else:
                    warnings.append(f"{prefix}local `helm` section is incomplete and cannot be compared automatically")

            if not comparable and not external:
                repo_comparable = False
                if not expects_helm and not expects_options and not expects_image:
                    current.append(f"{prefix}no automated version comparison target is defined in the service manifest")
            else:
                repo_comparable = repo_comparable and comparable

        if not repo_has_reportable_manifest:
            external_service_repos.append(repo)
            continue

        if repo_expects_image and repo_missing_expected_image:
            no_image.append(repo)
        if repo_expects_helm and repo_missing_expected_helm:
            no_helm.append(repo)
        if repo_expects_options and repo_missing_expected_options:
            no_options.append(repo)

        planned_release = None
        if planned_changes:
            try:
                planned_release = build_planned_release(repo, generator.get_github_tags(args.owner, repo), planned_changes)
            except Exception as exc:
                planned_release = {
                    "status": "blocked",
                    "reason": f"git tag lookup failed: {exc}",
                    "previous_tag": None,
                    "tag": None,
                    "title": None,
                    "description": None,
                    "commands": [],
                }

        results.append(
            RepoResult(
                repo=repo,
                has_image=not repo_missing_expected_image,
                has_helm=not repo_missing_expected_helm,
                has_options=not repo_missing_expected_options,
                expects_image=repo_expects_image,
                expects_helm=repo_expects_helm,
                expects_options=repo_expects_options,
                comparable=repo_comparable,
                external=repo_external,
                service_type="mixed" if len(repo_service_types) > 1 else (next(iter(repo_service_types)) if repo_service_types else ""),
                updates=updates,
                current=current,
                warnings=warnings,
                notifications=notifications,
                notification_groups=notification_groups,
                eol_updates=eol_updates,
                major_updates=major_updates,
                planned_changes=planned_changes,
                planned_diffs=render_planned_diffs(planned_changes),
                dry_run_changes=dry_run_changes,
                dry_run_diffs=render_planned_diffs(dry_run_changes),
                updates_without_local_diff=updates_without_local_diff,
                build_boilerplate_current=build_boilerplate_current,
                build_boilerplate_review_items=build_boilerplate_review_items,
                build_boilerplate_warnings=build_boilerplate_warnings,
                build_boilerplate_checks=build_boilerplate_checks,
                planned_release=planned_release,
                planned_major_updates=planned_major_updates,
            )
        )

    updates_section = [result for result in results if result.updates]
    no_changes_section = [
        result
        for result in results
        if not result.updates
        and not result.warnings
        and not result.notifications
        and not result.build_boilerplate_review_items
        and not result.build_boilerplate_warnings
        and result.current
        and result.comparable
    ]
    comparable_no_updates = {result.repo for result in updates_section + no_changes_section}
    special_section = [result for result in results if result.repo not in comparable_no_updates]
    notification_group_totals = {
        group: sum(1 for result in results if result.notification_groups.get(group))
        for group in NOTIFICATION_GROUP_ORDER
    }

    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return {
        "generated_at": generated_at,
        "owner": args.owner,
        "readme": str(readme_path),
        "repo_filter": args.repo_filter,
        "totals": {
            "repos_in_readme": len(repos),
            "repos_reported": len(results),
            "external_excluded": len(external_service_repos),
            "updates": len(updates_section),
            "no_changes": len(no_changes_section),
            "special": len(special_section) + len(missing_service_yml),
            "notifications": sum(1 for result in results if result.notifications),
            "major_version_notifications": notification_group_totals["major_version"],
            "helm_major_version_notifications": notification_group_totals["helm_major_version"],
            "missing_version_source_notifications": notification_group_totals["missing_version_source"],
            "missing_eol_notifications": notification_group_totals["missing_eol"],
            "stale_eol_notifications": notification_group_totals["stale_eol"],
            "eol_updates": sum(1 for result in results if result.eol_updates),
            "major_updates": sum(1 for result in results if result.major_updates),
            "planned_releases": sum(
                1
                for result in results
                if result.planned_release and result.planned_release.get("status") == "planned"
            ),
            "dry_run_updates": sum(1 for result in results if result.dry_run_diffs),
            "release_blockers": sum(
                1
                for result in results
                if result.planned_release and result.planned_release.get("status") == "blocked"
            ),
            "build_boilerplate_review_items": sum(1 for result in results if result.build_boilerplate_review_items),
            "build_boilerplate_warnings": sum(1 for result in results if result.build_boilerplate_warnings),
        },
        "updates": {result.repo: result.updates for result in updates_section},
        "no_changes": {result.repo: result.current for result in no_changes_section},
        "special": {result.repo: result.to_dict() for result in special_section},
        "missing_service_yml": missing_service_yml,
        "external_services": external_service_repos,
        "category_lists": {
            "no_image": no_image,
            "no_helm": no_helm,
            "no_options": no_options,
        },
        "per_repo": [result.to_dict() for result in results],
        "update_batches": {"gitlab": gitlab_batch} if gitlab_batch else {},
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Service Update Report")
    lines.append("")
    lines.append(f"Report date: {report['generated_at']}")
    lines.append("")
    lines.append(f"- Repos in README: {report['totals']['repos_in_readme']}")
    lines.append(f"- Repos reported: {report['totals']['repos_reported']}")
    lines.append(f"- External repos excluded: {report['totals']['external_excluded']}")
    lines.append(f"- Repos needing updates: {report['totals']['updates']}")
    lines.append(f"- Fully comparable repos with no changes: {report['totals']['no_changes']}")
    lines.append(f"- Special-case repos: {report['totals']['special']}")
    lines.append(f"- Repos with manual-review notifications: {report['totals']['notifications']}")
    lines.append(f"- Repos with new major-version notifications: {report['totals'].get('major_version_notifications', 0)}")
    lines.append(
        f"- Repos with new Helm major-version notifications: "
        f"{report['totals'].get('helm_major_version_notifications', 0)}"
    )
    lines.append(
        f"- Repos without version-check sources: "
        f"{report['totals'].get('missing_version_source_notifications', 0)}"
    )
    lines.append(f"- Repos without EOL data: {report['totals'].get('missing_eol_notifications', 0)}")
    lines.append(f"- Repos with EOL dates to review: {report['totals'].get('stale_eol_notifications', 0)}")
    lines.append(f"- Repos with planned git tag releases: {report['totals'].get('planned_releases', 0)}")
    lines.append(f"- Repos with manual-review dry-run diffs: {report['totals'].get('dry_run_updates', 0)}")
    lines.append(f"- Repos with git tag release blockers: {report['totals'].get('release_blockers', 0)}")
    lines.append(f"- Repos with build-boilerplate review items: {report['totals'].get('build_boilerplate_review_items', 0)}")
    lines.append(f"- Repos with build-boilerplate warnings: {report['totals'].get('build_boilerplate_warnings', 0)}")
    if "applied_updates" in report["totals"]:
        lines.append(f"- Repos updated by workflow: {report['totals'].get('applied_updates', 0)}")
    if "apply_failures" in report["totals"]:
        lines.append(f"- Repos with update apply failures: {report['totals'].get('apply_failures', 0)}")
    lines.append("")

    for name, batch in report.get("update_batches", {}).items():
        lines.extend([f"## Update Batch: {name}", "", f"- Status: {batch['status']}"])
        lines.append(f"- Members: {', '.join(batch['repos'])}")
        if batch.get("application_versions"):
            for repo, version in batch["application_versions"].items():
                lines.append(f"- {repo} application version: `{version}`")
        if batch.get("reason"):
            lines.append(f"- Blocked: {batch['reason']}")
        lines.append("")

    planned_change_items = [
        item
        for item in sorted(report["per_repo"], key=lambda value: value["repo"])
        if item.get("planned_diffs") or (item.get("planned_release") or {}).get("status") == "planned"
    ]
    if planned_change_items:
        lines.append("## Service Changes and Git Tags")
        lines.append("")
        lines.append("The workflow applies these service changes and releases these git tags when the apply step succeeds.")
        lines.append("")
        for item in planned_change_items:
            release = item.get("planned_release") or {}
            lines.append(f"### {item['repo']}")
            if release.get("status") == "planned":
                lines.append(f"- Git tag: `{release['tag']}`")
                lines.append(f"- Previous tag: `{release['previous_tag']}`")
                lines.append("")
                lines.append("Tag description:")
                lines.extend(str(release.get("description") or "").splitlines())
                lines.append("")
            if item.get("planned_diffs"):
                lines.append("Planned diff:")
                lines.append("")
                for planned_diff in item["planned_diffs"]:
                    lines.append("```diff")
                    lines.extend(str(planned_diff).splitlines())
                    lines.append("```")
                    lines.append("")
            lines.append("")

    dry_run_items = [
        item
        for item in sorted(report["per_repo"], key=lambda value: value["repo"])
        if item.get("dry_run_diffs")
    ]
    if dry_run_items:
        lines.append("## Manual Review Dry Run Diffs")
        lines.append("")
        lines.append("These diffs are generated for manual review only. The workflow does not apply them.")
        lines.append("")
        for item in dry_run_items:
            lines.append(f"### {item['repo']}")
            for dry_run_diff in item["dry_run_diffs"]:
                lines.append("```diff")
                lines.extend(str(dry_run_diff).splitlines())
                lines.append("```")
                lines.append("")
            lines.append("")

    build_boilerplate_items = [
        item
        for item in sorted(report["per_repo"], key=lambda value: value["repo"])
        if item.get("build_boilerplate_review_items") or item.get("build_boilerplate_warnings")
    ]
    if build_boilerplate_items:
        lines.append("## Build Boilerplate Review")
        lines.append("")
        lines.append("These checks are report only. The workflow does not apply build boilerplate changes.")
        lines.append("")
        for item in build_boilerplate_items:
            lines.append(f"### {item['repo']}")
            if item.get("build_boilerplate_review_items"):
                lines.append("Review items:")
                for message in item["build_boilerplate_review_items"]:
                    lines.append(f"- {message}")
                lines.append("")
            if item.get("build_boilerplate_warnings"):
                lines.append("Warnings:")
                for message in item["build_boilerplate_warnings"]:
                    lines.append(f"- {message}")
                lines.append("")
            lines.append("")

    apply_result_items = [
        item for item in sorted(report["per_repo"], key=lambda value: value["repo"]) if item.get("apply_result")
    ]
    if apply_result_items:
        lines.append("## Apply Results")
        lines.append("")
        for item in apply_result_items:
            result = item["apply_result"]
            lines.append(f"### {item['repo']}")
            lines.append(f"- Status: `{result.get('status', 'unknown')}`")
            if result.get("message"):
                lines.append(f"- Message: {result['message']}")
            if result.get("branch"):
                lines.append(f"- Branch: `{result['branch']}`")
            if result.get("commit"):
                lines.append(f"- Commit: `{result['commit']}`")
            if result.get("tag"):
                lines.append(f"- Tag: `{result['tag']}`")
            changed_files = result.get("changed_files") or []
            if changed_files:
                lines.append(f"- Changed files: {', '.join(f'`{path}`' for path in changed_files)}")
            lines.append("")

    blocked_release_items = [
        item
        for item in sorted(report["per_repo"], key=lambda value: value["repo"])
        if (item.get("planned_release") or {}).get("status") == "blocked"
    ]
    if blocked_release_items:
        lines.append("## Git Tag Release Blockers")
        lines.append("")
        for item in blocked_release_items:
            release = item["planned_release"]
            lines.append(f"### {item['repo']}")
            lines.append(f"- {release.get('reason') or 'release tag could not be calculated'}")
            lines.append("")

    no_local_diff_items = [
        item
        for item in sorted(report["per_repo"], key=lambda value: value["repo"])
        if item.get("updates_without_local_diff")
    ]
    if no_local_diff_items:
        lines.append("## Updates Without Local Manifest Diff")
        lines.append("")
        for item in no_local_diff_items:
            lines.append(f"### {item['repo']}")
            for message in item["updates_without_local_diff"]:
                lines.append(f"- {message}")
            lines.append("")

    for group in NOTIFICATION_GROUP_ORDER:
        grouped_items = [
            (item, (item.get("notification_groups") or {}).get(group) or [])
            for item in sorted(report["per_repo"], key=lambda value: value["repo"])
            if (item.get("notification_groups") or {}).get(group)
        ]
        if grouped_items:
            lines.append(f"## {NOTIFICATION_GROUP_TITLES[group]}")
            lines.append("")
            for item, messages in grouped_items:
                lines.append(f"### {item['repo']}")
                for message in messages:
                    lines.append(f"- {message}")
                lines.append("")

    other_notification_items = []
    for item in sorted(report["per_repo"], key=lambda value: value["repo"]):
        grouped_messages = {
            message
            for messages in (item.get("notification_groups") or {}).values()
            for message in messages
        }
        other_messages = [message for message in item.get("notifications") or [] if message not in grouped_messages]
        if other_messages:
            other_notification_items.append((item, other_messages))

    if other_notification_items:
        lines.append("## Other Manual Review Notifications")
        lines.append("")
        for item, messages in other_notification_items:
            lines.append(f"### {item['repo']}")
            for message in messages:
                lines.append(f"- {message}")
            lines.append("")

    warning_items = [
        item for item in sorted(report["per_repo"], key=lambda value: value["repo"]) if item.get("warnings")
    ]
    if warning_items:
        lines.append("## Warnings")
        lines.append("")
        for item in warning_items:
            lines.append(f"### {item['repo']}")
            for message in item["warnings"]:
                lines.append(f"- {message}")
            lines.append("")

    lines.append("## No Changes")
    lines.append("")
    for repo in sorted(report["no_changes"]):
        lines.append(f"### {repo}")
        for message in report["no_changes"][repo]:
            lines.append(f"- {message}")
        lines.append("")

    lines.append("## Special Cases")
    lines.append("")
    lines.append("### Missing or Unreadable `service.yml`")
    for repo in report["missing_service_yml"]:
        lines.append(f"- {repo}")
    lines.append("")

    lines.append("### Repos Requiring Manual Review")
    for repo in sorted(report["special"]):
        details = report["special"][repo]
        flags: list[str] = []
        if details.get("expects_image") and not details["has_image"]:
            flags.append("no explicit image comparison target")
        if details.get("expects_helm") and not details["has_helm"]:
            flags.append("no local helm configuration")
        if details.get("expects_options") and not details["has_options"]:
            flags.append("no local options")
        if details.get("build_boilerplate_review_items"):
            flags.append("build-boilerplate review items")
        if details.get("build_boilerplate_warnings"):
            flags.append("build-boilerplate warnings")
        if flags:
            lines.append(f"- {repo}: {', '.join(flags)}")
        else:
            lines.append(f"- {repo}")
        for message in details["current"]:
            lines.append(f"  current: {message}")
        for message in details["warnings"]:
            lines.append(f"  warning: {message}")
    lines.append("")

    lines.append("### Category Lists")
    lines.append(
        "- `Missing or unreadable service.yml` can mean the file does not exist in the repo or the workflow token does not have enough read access."
    )
    category_lists = report["category_lists"]
    lines.append(
        f"- No explicit image comparison target: {', '.join(category_lists['no_image']) if category_lists['no_image'] else 'none'}"
    )
    lines.append(
        f"- No local `helm`: {', '.join(category_lists['no_helm']) if category_lists['no_helm'] else 'none'}"
    )
    lines.append(
        f"- No local `options`: {', '.join(category_lists['no_options']) if category_lists['no_options'] else 'none'}"
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    report = generate_report(args)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = output_dir / "service-update-report.md"
    json_path = output_dir / "service-update-report.json"

    markdown_path.write_text(render_markdown(report))
    json_path.write_text(json.dumps(report, indent=2))

    print(f"Wrote {markdown_path}")
    print(f"Wrote {json_path}")
    print(
        "Summary: "
        f"{report['totals']['updates']} repos need updates, "
        f"{report['totals']['no_changes']} fully comparable repos have no changes, "
        f"{report['totals']['special']} repos are special cases, "
        f"{report['totals']['notifications']} repos have manual-review notifications, "
        f"{report['totals'].get('planned_releases', 0)} repos have planned git tag releases, "
        f"{report['totals'].get('dry_run_updates', 0)} repos have manual-review dry-run diffs, "
        f"{report['totals'].get('release_blockers', 0)} repos have git tag release blockers, "
        f"{report['totals'].get('build_boilerplate_review_items', 0)} repos have build-boilerplate review items, "
        f"{report['totals'].get('build_boilerplate_warnings', 0)} repos have build-boilerplate warnings, "
        f"{report['totals']['external_excluded']} external repos were excluded."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
