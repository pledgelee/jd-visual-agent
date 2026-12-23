"""Verify the V1 documentation library offline using Python's standard library."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SPEC = DOCS / "PRD.md"
API = DOCS / "API.md"
DECISIONS = DOCS / "DECISIONS.md"
LEGACY = DOCS / "京东新品视觉智能体-V1开发功能文档.md"
READER = LEGACY.with_suffix(".html")
MAP = DOCS / "京东新品视觉智能体-V1开发功能思维导图.html"
ISSUES = DOCS / "engineering/issues.md"


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.links = []

    def handle_starttag(self, name, attributes):
        attrs = dict(attributes)
        if "id" in attrs:
            assert attrs["id"] not in self.ids, f"Duplicate id {attrs['id']}"
            self.ids.add(attrs["id"])
        if name == "a" and "href" in attrs:
            self.links.append(attrs["href"])


def verify_links():
    files = [ROOT / name for name in ("README.md", "AGENTS.md", "GLOSSARY.md")]
    files.extend((ROOT / "scripts/testing").glob("*.md"))
    files.extend(DOCS.rglob("*.md"))
    files.extend(DOCS.rglob("*.html"))
    targets, links = {}, {}
    for path in files:
        content = path.read_text(encoding="utf-8")
        assert "\ufffd" not in content, path
        if path.suffix == ".html":
            page = PageLinks()
            page.feed(content)
            targets[path] = page.ids
            links[path] = page.links
        else:
            targets[path] = set(re.findall(r'<a id="([^"]+)"', content))
            targets[path].update(re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
                                 for heading in re.findall(r"^#+ (.+)$", content, re.M))
            links[path] = re.findall(r"\]\(([^)]+)\)", content)
    for path, urls in links.items():
        for url in urls:
            parsed = urlsplit(url)
            if parsed.scheme or parsed.netloc:
                continue
            target = (path.parent / unquote(parsed.path)).resolve() if parsed.path else path
            assert target.is_relative_to(ROOT) and target.exists(), (path, url)
            if parsed.fragment:
                assert unquote(parsed.fragment) in targets[target], (path, url)
    return targets


def verify_scope(targets):
    spec = SPEC.read_text(encoding="utf-8")
    numbers = {f"{i:02}" for i in range(1, 33)}
    for marker in ("F", "T"):
        ids = re.findall(rf"^#{{3,4}} {marker}-(\d{{2}}) ", spec, re.M)
        assert len(ids) == len(numbers) and set(ids) == numbers, marker
    cases = set(re.findall(r'^\| <a id="ac-\d\d"></a>(AC-\d\d) \|', spec, re.M))
    assert cases == {f"AC-{i:02}" for i in range(1, 45)}
    assert {key.lower() for key in cases} <= targets[SPEC]
    api_rows = re.findall(r'^\| <a id="api-(\d\d)"></a>T-(\d\d) \|', API.read_text(encoding="utf-8"), re.M)
    assert len(api_rows) == len(numbers) and set(api_rows) == {(n, n) for n in numbers}
    decision_ids = {f"d-{i:02}" for i in range(1, 11)}
    assert decision_ids <= targets[DECISIONS] and decision_ids <= targets[READER]
    html = MAP.read_text(encoding="utf-8")
    features = json.loads(re.search(r"^const features=(.*);$", html, re.M)[1])
    topics = json.loads(re.search(r"^const topics=(.*);$", html, re.M)[1])
    assert len(topics) == 6
    assert sorted(k for topic in topics for k in topic["features"]) == sorted(features)
    assert set(features) == {"F-" + n for n in numbers}
    covered = set()
    step_count = 0
    for n in numbers:
        block = spec.split("### T-" + n + " ", 1)[1].split("\n<a id=", 1)[0]
        assert f"关联 F-{n}" in block
        steps = [int(number) for number in re.findall(r"^(\d+)\. ", block, re.M)]
        assert len(steps) >= 6 and steps == list(range(1, len(steps) + 1)), n
        step_count += len(steps)
        checks = set(re.findall(r"AC-\d\d", block))
        assert checks and checks <= cases, n
        covered.update(checks)
        entry = features["F-" + n]
        assert entry["task"] == "T-" + n, n
        assert checks <= set(re.findall(r"AC-\d\d", " ".join(entry["paragraphs"]))), n
        assert {f"t-{n}", f"f-{n}", f"api-{n}"} <= targets[READER], n
        assert {f"t-{n}", f"f-{n}"} <= targets[SPEC], n
    assert covered == cases, cases - covered
    assert {key.lower() for key in cases} <= targets[READER]
    index = ISSUES.read_text(encoding="utf-8")
    pairs = re.findall(r"^\| M\d \| \[#(\d+)\]\([^)]+\) \| \[T-(\d\d) ", index, re.M)
    assert len(pairs) == len({issue for issue, _ in pairs}) == len(numbers)
    assert {n for _, n in pairs} == numbers
    assert len(list((DOCS / "adr").glob("[0-9][0-9][0-9][0-9]-*.md"))) >= 6
    print(f"OK: {len(features)} tasks, {step_count} steps, {len(cases)} acceptance cases, {len(pairs)} GitHub issues.")


def verify_issue_links(targets):
    legacy = LEGACY.read_text(encoding="utf-8")
    expected = {
        "acceptance": "PRD.md",
        "contracts": "API.md",
        "decisions": "DECISIONS.md",
        **{f"{kind}-{number:02}": "PRD.md" for kind in ("f", "t") for number in range(1, 33)},
    }
    for anchor, filename in expected.items():
        assert anchor in targets[LEGACY], anchor
        assert re.search(rf'<a id="{anchor}"></a>\[[^\]]+\]\({re.escape(filename)}#{anchor}\)', legacy), anchor
    assert len(expected) == 67
    print(f"OK: {len(expected)} legacy GitHub issue anchors.")


if __name__ == "__main__":
    targets = verify_links()
    verify_scope(targets)
    verify_issue_links(targets)
