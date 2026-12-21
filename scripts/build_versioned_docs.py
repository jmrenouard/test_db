"""Build a multi-version MkDocs Material site bundle for IONOS Apache hosting."""

from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import zipfile

DEFAULT_BASE_URL = "https://test-db.lightpath.fr"
DEFAULT_MAIN_VERSION = "master"
DEFAULT_MIN_TAG = "v1.9.0"

_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")
_PRIVATE_OUTPUT_RE = re.compile(
    r"(?i)(?:(?:^|/)\.env[^/]*$|\.(?:kdbx|keyx|pid|log)$)"
)

BING_SITE_AUTH_TOKEN = "26999CE6D22B64092F4F3CB9159AC386"

ALWAYS_OVERLAY_FILES: tuple[str, ...] = (
    "mkdocs.yml",
    "mkdocs.fr.yml",
    "overrides/main.html",
    "scripts/mkdocs_hooks.py",
    "docs/stylesheets/extra.css",
    "docs/javascripts/katex.js",
)

FALLBACK_OVERLAY_FILES: tuple[str, ...] = (
    "docs/index.md",
    "docs/fr/index.md",
    "docs/assets/logo.svg",
    "docs/assets/header-banner.svg",
)

# Sparse doc allowlist preventing git archive from serializing the 168 MB employees/ directory.
SPARSE_DOC_EXACT_FILES: frozenset[str] = frozenset(
    {
        "README.md",
        "README_fr.md",
        "Changelog",
        "CURRENT_VERSION.txt",
        "PROJECT-CONTEXT.md",
        "sirene/README.md",
        "mkdocs.yml",
        "mkdocs.fr.yml",
        "overrides/main.html",
        "scripts/mkdocs_hooks.py",
    }
)
SPARSE_DOC_PREFIXES: tuple[str, ...] = (
    "docs/",
    "documentation/",
    "doc_employees/",
)


def parse_semver_tag(tag: str) -> tuple[int, int, int] | None:
    """Parse a semantic version Git tag such as `v1.11.0` into `(major, minor, patch)`."""
    match = _SEMVER_TAG_RE.fullmatch(tag.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _sort_tags_descending(tags: list[str]) -> list[str]:
    """Sort unique tags newest-first by numeric semver, placing non-semver tags last."""
    unique_tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))

    def _sort_key(tag: str) -> tuple[int, tuple[int, int, int], str]:
        parsed = parse_semver_tag(tag)
        if parsed is not None:
            return (1, parsed, tag)
        return (0, (0, 0, 0), tag)

    return sorted(unique_tags, key=_sort_key, reverse=True)


def discover_release_tags(
    repo_root: Path,
    min_tag: str | None = DEFAULT_MIN_TAG,
) -> list[str]:
    """Discover semantic-version Git release tags >= `min_tag`, sorted newest-first."""
    min_parsed = parse_semver_tag(min_tag) if min_tag else None
    proc = subprocess.run(  # nosec B603, B607
        ["git", "-C", str(repo_root), "tag", "--list"],
        capture_output=True,
        text=True,
        check=True,
    )
    semver_tags: list[str] = []
    for line in proc.stdout.splitlines():
        tag = line.strip()
        parsed = parse_semver_tag(tag)
        if parsed is None:
            continue
        if min_parsed is not None and parsed < min_parsed:
            continue
        semver_tags.append(tag)
    return _sort_tags_descending(semver_tags)


def build_versions_manifest(
    release_tags: list[str],
    include_main: bool = True,
    main_version: str = DEFAULT_MAIN_VERSION,
) -> list[dict[str, object]]:
    """Build Material (`provider: mike`) `versions.json` entries ordered newest-first."""
    sorted_tags = _sort_tags_descending(release_tags)
    entries: list[dict[str, object]] = []

    for idx, tag in enumerate(sorted_tags):
        aliases = ["latest"] if idx == 0 else []
        entries.append(
            {
                "version": tag,
                "title": tag,
                "aliases": aliases,
            }
        )

    if include_main:
        main_aliases = ["dev"] if sorted_tags else ["latest", "dev"]
        entries.append(
            {
                "version": main_version,
                "title": f"{main_version} (dev)",
                "aliases": main_aliases,
            }
        )

    return entries


def render_redirect_html(
    target_url: str,
    title: str = "test_db Documentation",
) -> str:
    """Render a minimal HTML redirect fallback page for static hosting."""
    escaped_target = html.escape(target_url, quote=True)
    escaped_title = html.escape(title, quote=True)
    js_target = json.dumps(target_url)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        f"  <title>{escaped_title}</title>\n"
        f'  <meta http-equiv="refresh" content="0; url={escaped_target}">\n'
        f'  <link rel="canonical" href="{escaped_target}">\n'
        f"  <script>window.location.replace({js_target});</script>\n"
        "</head>\n"
        "<body>\n"
        f'  <p>Redirecting to <a href="{escaped_target}">{escaped_target}</a>...</p>\n'
        "</body>\n"
        "</html>\n"
    )


def render_robots_txt(base_url: str) -> str:
    """Render root `robots.txt` disallowing dev branches and pointing to root `sitemap.xml`."""
    clean_base = base_url.rstrip("/")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /main/\n"
        "Disallow: /dev/\n"
        "Disallow: /master/\n"
        "\n"
        f"Sitemap: {clean_base}/sitemap.xml\n"
    )


def render_root_sitemap_xml(
    base_url: str,
    latest_version: str,
    include_fr: bool = True,
) -> str:
    """Render root `<sitemapindex>` referencing canonical latest-version EN and FR `sitemap.xml`."""
    clean_base = base_url.rstrip("/")
    clean_latest = latest_version.strip("/")
    locs = [f"{clean_base}/{clean_latest}/sitemap.xml"]
    if include_fr:
        locs.append(f"{clean_base}/{clean_latest}/fr/sitemap.xml")
    entries = "".join(
        f"  <sitemap>\n    <loc>{html.escape(url, quote=False)}</loc>\n  </sitemap>\n"
        for url in locs
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}"
        "</sitemapindex>\n"
    )


def render_bing_site_auth(token: str = BING_SITE_AUTH_TOKEN) -> str:
    """Render `BingSiteAuth.xml` ownership verification file."""
    clean_token = html.escape(token.strip(), quote=False)
    return (
        '<?xml version="1.0"?>\n'
        "<users>\n"
        f"\t<user>{clean_token}</user>\n"
        "</users>\n"
    )


def render_llms_txt(base_url: str, latest_version: str) -> str:
    """Render curated `/llms.txt` documentation guide for AI crawlers and LLMs."""
    clean_base = base_url.rstrip("/")
    clean_latest = latest_version.strip("/")
    root = f"{clean_base}/{clean_latest}"
    return f"""# test_db Documentation

> Multi-engine database test platform (MariaDB, MySQL, Percona, PostgreSQL 18), automated Sysbench benchmarks, and INSEE Sirene 3NF ETL (`sirene/`).

- Canonical Portal (EN): {root}/
- French Portal (FR): {root}/fr/
- Sitemap: {clean_base}/sitemap.xml
- Source Repository: https://github.com/jmrenouard/test_db
- Organization: LightPath SARL (https://www.lightpath.fr)

## Core Documentation Sections
- [Tutorials (EN)]({root}/01-tutorials/) | [Tutoriels (FR)]({root}/fr/01-tutoriels/)
- [How-To Guides (EN)]({root}/02-how-to-guides/) | [Guides pratiques (FR)]({root}/fr/02-guides-pratiques/)
- [Reference (EN)]({root}/03-reference/) | [Référence (FR)]({root}/fr/03-reference/)
- [Explanation (EN)]({root}/04-explanation/) | [Explications (FR)]({root}/fr/04-explications/)
- [Changelog]({root}/CHANGELOG/)
"""


def render_htaccess(
    latest_version: str,
    main_version: str = DEFAULT_MAIN_VERSION,
) -> str:
    """Render Apache `.htaccess` for IONOS with HTTPS enforcement, security headers, noindex on legacy trees, and version redirects."""
    clean_latest = latest_version.strip("/")
    clean_main = main_version.strip("/")
    escaped_latest = re.escape(clean_latest)
    return f"""# test_db Versioned Documentation Apache Configuration (IONOS)
Options -Indexes -MultiViews
DirectoryIndex index.html
ErrorDocument 404 /{clean_latest}/404.html

<IfModule mod_deflate.c>
  AddOutputFilterByType DEFLATE text/html text/plain text/css text/xml
  AddOutputFilterByType DEFLATE application/javascript application/json image/svg+xml
</IfModule>

<IfModule mod_headers.c>
  Header always set X-Content-Type-Options "nosniff"
  Header always set Referrer-Policy "strict-origin-when-cross-origin"
  Header always set Permissions-Policy "geolocation=(), microphone=(), camera=()"
  Header always set X-Frame-Options "SAMEORIGIN"
  <If "%{{REQUEST_URI}} == '/'">
    Header always set Cache-Control "no-cache, no-store, must-revalidate"
  </If>
  <If "%{{REQUEST_URI}} =~ m#^/(?:main|dev|master|v?\\d+\\.\\d+\\.\\d+)(?:/|$)# && %{{REQUEST_URI}} !~ m#^/{escaped_latest}(?:/|$)#">
    Header always set X-Robots-Tag "noindex, follow"
  </If>
  <FilesMatch "versions\\.json$">
    Header set Cache-Control "public, max-age=300, must-revalidate"
  </FilesMatch>
</IfModule>

<IfModule mod_rewrite.c>
  RewriteEngine On
  RewriteBase /

  # Enforce HTTPS
  RewriteCond %{{HTTPS}} !=on
  RewriteCond %{{HTTP:X-Forwarded-Proto}} !https [NC]
  RewriteRule ^ https://%{{HTTP_HOST}}%{{REQUEST_URI}} [R=301,L]

  # Redirect site root to the latest release
  RewriteRule ^$ /{clean_latest}/ [R=302,L]

  # Subpath-preserving version alias redirects
  RewriteRule ^latest(?:/(.*))?$ /{clean_latest}/$1 [R=302,L]
  RewriteRule ^dev(?:/(.*))?$ /{clean_main}/$1 [R=302,L]
  RewriteRule ^main(?:/(.*))?$ /{clean_main}/$1 [R=302,L]
</IfModule>
"""


def _validate_git_ref(git_ref: str) -> str:
    """Validate that a Git ref string cannot be interpreted as a CLI flag."""
    cleaned = git_ref.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_REF_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid git ref: {git_ref!r}")
    return cleaned


def is_sparse_doc_path(rel_path: str) -> bool:
    """Return True if a repository-relative path belongs to the documentation archive subset."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if _PRIVATE_OUTPUT_RE.search(norm):
        return False
    return norm in SPARSE_DOC_EXACT_FILES or norm.startswith(SPARSE_DOC_PREFIXES)


def select_sparse_doc_paths(repo_root: Path, git_ref: str) -> list[str]:
    """Inspect `git ls-tree -r --name-only <ref>` and return only documentation-related paths."""
    validated_ref = _validate_git_ref(git_ref)
    proc = subprocess.run(  # nosec B603, B607
        ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", validated_ref],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if is_sparse_doc_path(line.strip())]


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    """Extract a ZIP archive into `dest_dir` while preventing path traversal."""
    resolved_root = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            member_path = (resolved_root / info.filename).resolve()
            if not member_path.is_relative_to(resolved_root):
                raise ValueError(f"Unsafe archive member path detected: {info.filename!r}")
            if info.is_dir():
                member_path.mkdir(parents=True, exist_ok=True)
                continue
            member_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_file, open(member_path, "wb") as dst_file:
                shutil.copyfileobj(src_file, dst_file)


def _overlay_repo_files(repo_root: Path, snapshot_dir: Path) -> None:
    """Overlay current MkDocs config, hooks, theme assets, and missing fallback files."""
    for rel_path in ALWAYS_OVERLAY_FILES:
        src = repo_root / rel_path
        if src.is_file():
            dst = snapshot_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    for rel_path in FALLBACK_OVERLAY_FILES:
        src = repo_root / rel_path
        dst = snapshot_dir / rel_path
        if src.is_file() and not dst.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def assert_no_private_files(output_dir: Path) -> None:
    """Verify that zero vault, log, PID, or `.env*` files exist in `output_dir`."""
    offenders: list[str] = []
    for path in output_dir.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(output_dir).as_posix()
        if _PRIVATE_OUTPUT_RE.search(rel):
            offenders.append(rel)
    if offenders:
        raise RuntimeError(
            f"Privacy violation in built documentation output ({output_dir}): {offenders}"
        )


def _run_mkdocs_build(
    project_dir: Path,
    site_output_dir: Path,
    git_ref: str,
    version_slug: str,
    base_url: str,
    strict: bool,
    config_filename: str = "mkdocs.yml",
    lang_subpath: str = "",
) -> None:
    """Invoke `python -m mkdocs build` for one version directory."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["TEST_DB_DOCS_REF"] = (
        DEFAULT_MAIN_VERSION
        if git_ref in {"WORKTREE", "origin/master", "master", "HEAD"}
        else git_ref
    )
    clean_lang = lang_subpath.strip("/")
    suffix = f"{version_slug}/{clean_lang}/" if clean_lang else f"{version_slug}/"
    env["TEST_DB_DOCS_SITE_URL"] = f"{base_url.rstrip('/')}/{suffix}"

    cmd = [
        sys.executable,
        "-m",
        "mkdocs",
        "build",
        "-f",
        str(project_dir / config_filename),
        "-d",
        str(site_output_dir),
    ]
    if strict:
        cmd.append("--strict")

    subprocess.run(cmd, cwd=str(project_dir), env=env, check=True)  # nosec B603


def _build_en_and_fr_for_dir(
    project_dir: Path,
    version_output_dir: Path,
    git_ref: str,
    version_slug: str,
    base_url: str,
    strict: bool,
) -> None:
    """Build English site into `<ver>/` and French site into `<ver>/fr/` when configured."""
    _run_mkdocs_build(
        project_dir=project_dir,
        site_output_dir=version_output_dir,
        git_ref=git_ref,
        version_slug=version_slug,
        base_url=base_url,
        strict=strict,
        config_filename="mkdocs.yml",
        lang_subpath="",
    )
    if (project_dir / "mkdocs.fr.yml").is_file():
        _run_mkdocs_build(
            project_dir=project_dir,
            site_output_dir=version_output_dir / "fr",
            git_ref=git_ref,
            version_slug=version_slug,
            base_url=base_url,
            strict=strict,
            config_filename="mkdocs.fr.yml",
            lang_subpath="fr",
        )


def build_single_version(
    repo_root: Path,
    git_ref: str,
    version_slug: str,
    output_dir: Path,
    base_url: str,
    strict: bool = True,
) -> Path:
    """Build a single documentation version (`WORKTREE` or sparse Git archive snapshot)."""
    validated_ref = _validate_git_ref(git_ref)
    version_output_dir = output_dir / version_slug
    version_output_dir.parent.mkdir(parents=True, exist_ok=True)

    if validated_ref == "WORKTREE":
        _build_en_and_fr_for_dir(
            project_dir=repo_root,
            version_output_dir=version_output_dir,
            git_ref=validated_ref,
            version_slug=version_slug,
            base_url=base_url,
            strict=strict,
        )
    else:
        matching_doc_paths = select_sparse_doc_paths(repo_root=repo_root, git_ref=validated_ref)
        with tempfile.TemporaryDirectory(prefix=f"test-db-docs-{version_slug}-") as tmp:
            tmp_path = Path(tmp)
            archive_path = tmp_path / "snapshot.zip"
            snapshot_dir = tmp_path / "src"
            snapshot_dir.mkdir(parents=True, exist_ok=True)

            if matching_doc_paths:
                subprocess.run(  # nosec B603, B607
                    [
                        "git",
                        "-C",
                        str(repo_root),
                        "archive",
                        "--format=zip",
                        "-o",
                        str(archive_path),
                        validated_ref,
                        "--",
                        *matching_doc_paths,
                    ],
                    check=True,
                )
                _safe_extract_zip(archive_path, snapshot_dir)
            _overlay_repo_files(repo_root=repo_root, snapshot_dir=snapshot_dir)
            _build_en_and_fr_for_dir(
                project_dir=snapshot_dir,
                version_output_dir=version_output_dir,
                git_ref=validated_ref,
                version_slug=version_slug,
                base_url=base_url,
                strict=strict,
            )

    assert_no_private_files(version_output_dir)
    return version_output_dir


def build_versioned_site(
    repo_root: Path,
    output_dir: Path,
    base_url: str = DEFAULT_BASE_URL,
    main_ref: str = "WORKTREE",
    main_version: str = DEFAULT_MAIN_VERSION,
    min_tag: str | None = DEFAULT_MIN_TAG,
    tags: list[str] | None = None,
    skip_tags: bool = False,
    strict: bool = True,
) -> dict[str, object]:
    """Build the complete multi-version site bundle with redirects, `.htaccess`, and `versions.json`."""
    resolved_repo = repo_root.resolve()
    resolved_out = output_dir.resolve()
    protected_roots = {
        resolved_repo / name
        for name in (
            ".git",
            ".github",
            ".agent",
            ".agents",
            "docs",
            "documentation",
            "doc_employees",
            "employees",
            "postgresql",
            "sakila",
            "scripts",
            "sirene",
            "tests",
        )
    }
    if (
        resolved_out == resolved_repo
        or resolved_repo.is_relative_to(resolved_out)
        or any(
            resolved_out == protected or resolved_out.is_relative_to(protected)
            for protected in protected_roots
        )
    ):
        raise ValueError(
            f"Output directory must not overwrite repository or protected paths: {resolved_out}"
        )

    if resolved_out.exists():
        shutil.rmtree(resolved_out)
    resolved_out.mkdir(parents=True, exist_ok=True)

    if skip_tags:
        release_tags: list[str] = []
    elif tags is not None:
        release_tags = _sort_tags_descending(tags)
    else:
        release_tags = discover_release_tags(resolved_repo, min_tag=min_tag)

    versions_manifest = build_versions_manifest(
        release_tags,
        include_main=True,
        main_version=main_version,
    )
    (resolved_out / "versions.json").write_text(
        json.dumps(versions_manifest, indent=2) + "\n",
        encoding="utf-8",
    )

    build_single_version(
        repo_root=resolved_repo,
        git_ref=main_ref,
        version_slug=main_version,
        output_dir=resolved_out,
        base_url=base_url,
        strict=strict,
    )

    for tag in release_tags:
        build_single_version(
            repo_root=resolved_repo,
            git_ref=tag,
            version_slug=tag,
            output_dir=resolved_out,
            base_url=base_url,
            strict=strict,
        )

    latest_version = release_tags[0] if release_tags else main_version
    (resolved_out / ".htaccess").write_text(
        render_htaccess(latest_version=latest_version, main_version=main_version),
        encoding="utf-8",
    )
    (resolved_out / "robots.txt").write_text(
        render_robots_txt(base_url=base_url),
        encoding="utf-8",
    )
    has_fr_sitemap = (resolved_out / latest_version / "fr" / "sitemap.xml").is_file()
    (resolved_out / "sitemap.xml").write_text(
        render_root_sitemap_xml(
            base_url=base_url,
            latest_version=latest_version,
            include_fr=has_fr_sitemap,
        ),
        encoding="utf-8",
    )
    (resolved_out / "llms.txt").write_text(
        render_llms_txt(base_url=base_url, latest_version=latest_version),
        encoding="utf-8",
    )
    (resolved_out / "BingSiteAuth.xml").write_text(
        render_bing_site_auth(),
        encoding="utf-8",
    )
    (resolved_out / "index.html").write_text(
        render_redirect_html(f"./{latest_version}/", "test_db Documentation"),
        encoding="utf-8",
    )

    latest_dir = resolved_out / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    (latest_dir / "index.html").write_text(
        render_redirect_html(
            f"../{latest_version}/",
            f"test_db Documentation ({latest_version})",
        ),
        encoding="utf-8",
    )

    dev_dir = resolved_out / "dev"
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / "index.html").write_text(
        render_redirect_html(
            f"../{main_version}/",
            f"test_db Documentation ({main_version} / dev)",
        ),
        encoding="utf-8",
    )

    assert_no_private_files(resolved_out)
    return {
        "output_dir": str(resolved_out),
        "latest_version": latest_version,
        "versions": [entry["version"] for entry in versions_manifest],
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for building the versioned documentation bundle."""
    parser = argparse.ArgumentParser(
        description="Build versioned test_db MkDocs Material documentation for IONOS hosting."
    )
    parser.add_argument(
        "--output",
        default="site_dist",
        help="Target output directory (default: site_dist).",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Base public documentation URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--main-ref",
        default="WORKTREE",
        help="Git ref to build for /master/ (default: WORKTREE; use origin/master on release CI).",
    )
    parser.add_argument(
        "--main-version",
        default=DEFAULT_MAIN_VERSION,
        help=f"Directory slug for the default branch build (default: {DEFAULT_MAIN_VERSION}).",
    )
    parser.add_argument(
        "--min-tag",
        default=DEFAULT_MIN_TAG,
        help=f"Minimum semver Git tag to include when discovering tags (default: {DEFAULT_MIN_TAG}).",
    )
    parser.add_argument(
        "--tags",
        nargs="*",
        default=None,
        help="Explicit release tags to build (space- or comma-separated). Defaults to semver tags >= --min-tag.",
    )
    parser.add_argument(
        "--skip-tags",
        action="store_true",
        help="Skip building historical release tags and only build /master/.",
    )
    parser.add_argument(
        "--no-strict",
        action="store_true",
        help="Disable MkDocs --strict link and navigation validation.",
    )
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="Repository root directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for versioned MkDocs Material site generation."""
    args = _parse_args(argv)
    explicit_tags: list[str] | None = None
    if args.tags is not None:
        explicit_tags = [
            item.strip()
            for raw in args.tags
            for item in raw.split(",")
            if item.strip()
        ]

    min_tag = args.min_tag.strip() or None
    summary = build_versioned_site(
        repo_root=Path(args.repo_root),
        output_dir=Path(args.output),
        base_url=args.base_url,
        main_ref=args.main_ref,
        main_version=args.main_version,
        min_tag=min_tag,
        tags=explicit_tags,
        skip_tags=args.skip_tags,
        strict=not args.no_strict,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
