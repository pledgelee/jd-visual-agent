"""Verify the V1 documentation library offline using Python's standard library."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SPEC = DOCS / "京东新品视觉智能体-V1开发功能文档.md"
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
    return targets[SPEC.with_suffix(".html")]


def verify_scope(reader_ids):
    spec = SPEC.read_text(encoding="utf-8")
    numbers = {f"{i:02}" for i in range(1, 33)}
    for marker in ("F", "T"):
        ids = re.findall(rf"^#{{3,4}} {marker}-(\d{{2}}) ", spec, re.M)
        assert len(ids) == len(numbers) and set(ids) == numbers, marker
    cases = set(re.findall(r"^\| (AC-\d\d) \|", spec, re.M))
    assert cases == {f"AC-{i:02}" for i in range(1, 45)}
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
        assert {f"t-{n}", f"f-{n}", f"api-{n}"} <= reader_ids, n
    assert covered == cases, cases - covered
    assert {key.lower() for key in cases} <= reader_ids
    index = ISSUES.read_text(encoding="utf-8")
    pairs = re.findall(r"^\| M\d \| \[#(\d+)\]\([^)]+\) \| \[T-(\d\d) ", index, re.M)
    assert len(pairs) == len({issue for issue, _ in pairs}) == len(numbers)
    assert {n for _, n in pairs} == numbers
    assert len(list((DOCS / "adr").glob("[0-9][0-9][0-9][0-9]-*.md"))) >= 6
    print(f"OK: {len(features)} tasks, {step_count} steps, {len(cases)} acceptance cases, {len(pairs)} GitHub issues.")


if __name__ == "__main__":
    verify_scope(verify_links())
