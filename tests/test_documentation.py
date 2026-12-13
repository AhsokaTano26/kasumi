"""Keep instructions and the original Madoka comparison usable in a source archive."""

import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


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
    for page in [readme, *DOCS.glob("*.md")]:
        for link in re.findall(r"\]\(([^)\n]+)\)", page.read_text()):
            if link.startswith(("https://", "#")):
                continue
            destination = (page.parent / unquote(link.split("#", 1)[0])).resolve()
            assert destination.is_relative_to(ROOT) and destination.is_file(), (page, link)


def test_compose_forwards_qq_and_model_settings_from_example():
    example = (ROOT / ".env.example").read_text()
    template = (ROOT / "compose.yaml").read_text()
    for key in re.findall(r"^(?:# )?((?:QQ|OPENAI)_[A-Z_]+)=", example, re.M):
        default = "true" if key == "QQ_USE_WEBSOCKET" else ""
        assert f"{key}: ${{{key}:-{default}}}" in template
