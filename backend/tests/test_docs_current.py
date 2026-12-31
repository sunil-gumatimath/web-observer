"""Docs must not drift from code: migration head, mode count, internal links,
and infra facts (runtime-base workflow, Dramatiq Prometheus ports)."""

from __future__ import annotations

import re
from pathlib import Path

from app.models.entities import MonitorMode

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _alembic_head() -> str:
    revisions: set[str] = set()
    down_revisions: set[str] = set()
    for path in (REPO_ROOT / "backend" / "alembic" / "versions").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        rev = re.search(r'^revision(?:\s*:\s*str)?\s*=\s*"([^"]+)"', text, re.M)
        down = re.search(r'^down_revision[^=]*=\s*"?([A-Za-z0-9_]+)', text, re.M)
        if rev:
            revisions.add(rev.group(1))
        if down and down.group(1) != "None":
            down_revisions.add(down.group(1))
    heads = revisions - down_revisions
    assert len(heads) == 1, f"expected exactly one Alembic head, got {heads}"
    return heads.pop()


def test_docs_name_current_alembic_head() -> None:
    head = _alembic_head()
    assert head in _read("README.md")
    assert head in _read("docs/local-dev.md")


def test_docs_mode_count_matches_code() -> None:
    claim = f"{len(MonitorMode)} monitoring modes"
    assert claim in _read("docs/guides/monitoring-modes.md")
    assert claim in _read("README.md")


def test_markdown_relative_links_resolve() -> None:
    broken: list[str] = []
    for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
        # Strip inline code so examples like `[text](href)` are not links.
        text = re.sub(r"`[^`]*`", "", md.read_text(encoding="utf-8"))
        for target in re.findall(r"\]\((<[^>]+>|[^)\s]+)\)", text):
            target = target.strip("<>").split("#")[0]
            if not target or target.startswith(("http", "mailto:")):
                continue
            if not (md.parent / target).exists():
                broken.append(f"{md.relative_to(REPO_ROOT)} -> {target}")
    assert broken == []


def test_docs_cover_runtime_base_and_worker_metrics_ports() -> None:
    if (REPO_ROOT / ".github" / "workflows" / "runtime-base.yml").exists():
        assert "runtime-base" in _read("README.md")
    ports = set(re.findall(r'dramatiq_prom_port="(\d+)"', _read("docker/supervisord.conf")))
    assert ports, "expected dramatiq_prom_port settings in supervisord.conf"
    local_dev = _read("docs/local-dev.md")
    for port in ports:
        assert port in local_dev


def test_local_dev_describes_batch_object_delete() -> None:
    assert "delete_objects" in _read("docs/local-dev.md")


def test_docs_match_typesafe_and_ask_ai_visual_exclusion() -> None:
    if (REPO_ROOT / "backend" / "app" / "services" / "typesafe_decisions.py").exists():
        assert "typesafe_decisions.py" in _read("docs/architecture.md")
        for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
            assert not re.search(r"\bsubq\b", md.read_text(encoding="utf-8"), re.I), md
    if "not available for visual screenshot monitors" in _read(
        "backend/app/routers/monitors_history.py"
    ):
        assert re.search(r"ask-ai.*visual", _read("docs/local-dev.md"), re.I)


def _github_slug(heading: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return slug.replace(" ", "-")


def _heading_slugs(text: str) -> set[str]:
    slugs: dict[str, int] = {}
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^#{1,6}\s+(.*)$", line)
        if m:
            slug = _github_slug(m.group(1))
            count = slugs.get(slug, 0)
            slugs[slug] = count + 1
            slugs[f"{slug}-{count}" if count else slug] = count + 1
    return set(slugs)


def test_markdown_anchors_resolve() -> None:
    broken: list[str] = []
    slug_cache: dict[Path, set[str]] = {}
    for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
        text = re.sub(r"`[^`]*`", "", md.read_text(encoding="utf-8"))
        for target in re.findall(r"\]\((<[^>]+>|[^)\s]+)\)", text):
            target = target.strip("<>")
            if target.startswith(("http", "mailto:")) or "#" not in target:
                continue
            path_part, _, anchor = target.partition("#")
            dest = md if not path_part else (md.parent / path_part)
            if dest not in slug_cache:
                slug_cache[dest] = _heading_slugs(dest.read_text(encoding="utf-8"))
            if anchor not in slug_cache[dest]:
                broken.append(f"{md.relative_to(REPO_ROOT)} -> {target}")
    assert broken == []


def test_no_file_line_references_in_docs() -> None:
    offenders: list[str] = []
    for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
        for m in re.finditer(r"\b[\w./-]+\.(?:py|tsx|ts|js|svg):\d+(?:-\d+)?\b", md.read_text()):
            offenders.append(f"{md.relative_to(REPO_ROOT)}: {m.group(0)}")
    assert offenders == []


def test_env_blocks_only_document_real_vars() -> None:
    known: set[str] = set()
    for rel in (".env.example", "frontend/.env.example"):
        known |= set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", _read(rel), re.M))
    unknown: list[str] = []
    for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
        for block in re.findall(r"```env\n(.*?)```", md.read_text(encoding="utf-8"), re.S):
            for var in re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", block, re.M):
                if var not in known:
                    unknown.append(f"{md.relative_to(REPO_ROOT)}: {var}")
    assert unknown == []


def test_docs_match_model_catalog_provider() -> None:
    from app.services.model_catalog import PROVIDERS

    local_dev = _read("docs/local-dev.md")
    for provider in PROVIDERS:
        assert provider.base in local_dev
        for model in provider.models:
            if model.recommended:
                assert model.value in local_dev
    for md in [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]:
        assert not re.search(r"\bkilo\b", md.read_text(encoding="utf-8"), re.I), md
