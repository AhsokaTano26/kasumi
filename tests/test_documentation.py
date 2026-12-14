"""Keep instructions and the original Madoka comparison usable in a source archive."""

import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def test_current_comparison_distinguishes_new_runtime_from_original_matrix():
    latest = (DOCS / "madoka-current.md").read_text()
    for page in (DOCS / "architecture.md", DOCS / "implementation.md", ROOT / "README.md"):
        assert "madoka-current.md" in page.read_text()
    for script in ("src/runtime/mod.rs", "src/runtime/llm_http.rs", "scripts/core/htmlscope"):
        assert (
            f"https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/{script}"
            in latest
        )
    assert "AgentHarness" in latest and "test_harness_flow.py" in latest
    for label in ("部分实现", "接口受限", "保留差异"):
        count = (DOCS / "implementation.md").read_text().count(f" | {label} | ")
        assert f"{count} 项{label}" in latest


def test_comparison_tracks_each_original_feature_in_order_with_a_consistent_tally():
    baseline = (DOCS / "madoka-comparison.md").read_text()
    progress = (DOCS / "implementation.md").read_text()
    names = re.findall(r"^\| ([^|\n]+?) · (?:缺少|部分|差异)(?: · QQ)? \|", baseline, re.M)
    rows = re.findall(r"^\| (\d+) \| ([^|\n]+) \| ([^|\n]+) \| ([^|\n]+) \|$", progress, re.M)
    assert len(names) == 54
    assert [(int(i), name) for i, name, _, _ in rows] == list(enumerate(names, 1))
    counts = Counter(status for _, _, status, _ in rows)
    assert set(counts) <= {"已实现", "部分实现", "保留差异", "接口受限"}
    for label, count in counts.items():
        assert f"{count} 项{label}" in progress


def test_readme_credits_and_repository_documentation_links():
    readme = ROOT / "README.md"
    body = readme.read_text()
    assert "## 致谢" in body and "https://github.com/majmadoka/madoka" in body
    assert "docs/implementation.md" in body
    pages = {page: page.read_text() for page in [readme, *DOCS.glob("*.md")]}
    # Linked sections use plain headings with Chinese or English words.
    anchors = {
        page: {
            heading.lower().replace(" ", "-")
            for heading in re.findall(r"^#{1,6} (.+)$", content, re.M)
        }
        for page, content in pages.items()
    }
    for page, content in pages.items():
        links = re.findall(r"\]\(([^)\n]+)\)", content)
        links.extend(re.findall(r'<(?:a|img)\b[^>]*\b(?:href|src)="([^"]+)"', content))
        for link in links:
            if link.startswith(("https://", "http://")):
                continue
            path, _, fragment = link.partition("#")
            destination = (page.parent / unquote(path)).resolve() if path else page
            assert destination.is_relative_to(ROOT) and destination.is_file(), (page, link)
            if fragment and destination in pages:
                assert unquote(fragment) in anchors[destination], (page, link)


def test_compose_forwards_qq_and_model_settings_from_example():
    example = (ROOT / ".env.example").read_text()
    template = (ROOT / "compose.yaml").read_text()
    for key in re.findall(r"^(?:# )?((?:QQ|OPENAI)_[A-Z_]+)=", example, re.M):
        default = "true" if key == "QQ_USE_WEBSOCKET" else ""
        assert f"{key}: ${{{key}:-{default}}}" in template


def test_qq_followup_keeps_all_twelve_original_rows_and_pinned_sources():
    progress = (DOCS / "implementation.md").read_text()
    followup = (DOCS / "qq-coverage.md").read_text()
    link = "https://github.com/majmadoka/madoka/blob/824421c6ddeaf4add2796a3d48601aad771991e5/"
    names = dict(re.findall(r"^\| (\d+) \| ([^|\n]+) \|", progress, re.M))
    rows = re.findall(
        r"^\| (\d+) \| ([^|\n]+) \| ([^|\n]+) \| ([^|\n]+) \| ([^|\n]+) \|$", followup, re.M
    )
    assert [int(i) for i, *_ in rows] == [4, 7, 8, 26, 27, 32, 38, 39, 40, 41, 47, 49]
    for i, name, upstream, accepted, remaining in rows:
        assert names[i] == name and link in upstream
        assert re.search(r"\x60[a-f0-9]{7}\x60", accepted)
        assert "../tests/" in accepted and remaining.strip()
    assert (
        "qq-coverage.md" in progress and "docs/qq-coverage.md" in (ROOT / "README.md").read_text()
    )
