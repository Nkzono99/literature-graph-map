"""Build the public HTML site from the canonical literature data."""

import html
import os
import re
import shutil
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, unquote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from .models import (
    PAPER_CITATION,
    TOPIC_CITATION,
    Entry,
    Evidence,
    Reading,
    ReviewFigure,
    Topic,
    Work,
    reading,
)
from .storage import MapError, Snapshot, inside, write_files

DISCLAIMER = (
    "この文献マップには誤りや抜けが含まれる可能性があります。"
    "要点と概説の文章は生成AIを使って作成しており、"
    "「本文確認」「要旨確認」などの確認状況もAIによる読み取りの範囲を示します。"
    "気づいた点をご指摘いただければ、その都度修正します。"
)
README_MARKERS = re.compile(
    r"(<!-- lgm:topics (?P<base>\S+) -->\n)(?P<body>.*?)(<!-- /lgm:topics -->)", re.S
)
KIND_LABELS = {
    "published": "出版版",
    "accepted": "著者最終稿",
    "submitted": "プレプリント",
    "unknown": "版未確認",
}
SUMMARY_LABELS = {"question": "問い", "method": "方法", "contribution": "判明点"}
WEB = Path(__file__).with_name("web")
TEMPLATES = Environment(
    loader=FileSystemLoader(WEB),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def link(label: object, url: str) -> Markup:
    return Markup('<a href="{}">{}</a>').format(url, label)


def relative_url(source: Path, target: Path) -> str:
    return quote(Path(os.path.relpath(target, source)).as_posix(), safe="/.-_")


def access_cell(work: Work) -> Markup | str:
    locations = sorted(
        (
            (version, location)
            for version in work.versions
            for location in version.locations
            if location.access_status == "free"
        ),
        key=lambda pair: (list(KIND_LABELS).index(pair[0].kind), pair[1].url),
    )
    if locations:
        version, location = locations[0]
        if version.kind == "published":
            label = (
                "出版版OA"
                if location.license_id and location.license_url
                else "出版版無料・ライセンス未確認"
            )
        else:
            label = {
                "accepted": "著者最終稿公開",
                "submitted": "プレプリントのみ確認",
                "unknown": "公開版あり・版未確認",
            }[version.kind]
        return link(label, location.url)
    return {
        "not_found": "無料版未検出",
        "limited_not_found": "調査範囲で無料版未検出",
        "failed": "確認失敗",
    }.get(work.access_check, "未確認")


def preprint_cell(work: Work) -> Markup | str:
    if work.preprint_check == "not_applicable":
        return "対象外"
    if work.preprint_check == "uncertain":
        return "版・対応未確定"
    records = [
        (version, location)
        for version in work.versions
        for location in version.locations
        if version.repository_id and version.kind in {"submitted", "accepted"}
    ]
    if records:
        version, location = sorted(
            records, key=lambda pair: (pair[0].kind != "submitted", pair[1].url)
        )[0]
        label = (
            "あり（プレプリント）" if version.kind == "submitted" else "公開記録あり（著者最終稿）"
        )
        return link(label, location.url)
    return {
        "not_found": "未検出",
        "limited_not_found": "調査範囲で未検出",
        "failed": "確認失敗",
    }.get(work.preprint_check, "未確認")


def inspection_label(shown: Reading, work: Work) -> str:
    inspection = shown.inspection
    if inspection.level == "metadata_only":
        refs = shown.evidence_by_item
        status = (
            "他文献による紹介（原著の要旨・本文は未確認）"
            if any(
                ref.paper_id != work.paper_id
                for items in (refs.question, refs.method, refs.contribution)
                for ref in items
            )
            else "書誌情報のみ確認（要旨・本文は未確認）"
        )
    elif inspection.version_id is None:
        status = {
            "abstract": "要旨確認",
            "preprint": "プレプリント参照",
            "full_text": "本文確認",
        }[inspection.level] + "（参照版未記録）"
    else:
        kind = work.version(inspection.version_id).kind
        if inspection.level == "abstract":
            status = f"要旨確認（{KIND_LABELS[kind]}）"
        elif kind == "submitted":
            status = "プレプリント参照"
        else:
            status = f"本文確認（{KIND_LABELS[kind]}）"
    if status and inspection.recheck:
        status += "・旧版に基づく記述"
    return status


def evidence_context(ref: Evidence, works: dict[str, Work], citations: dict[str, str]) -> dict:
    work = works[ref.paper_id]
    version = work.version(ref.version_id)
    destination = next(
        (
            v
            for v in work.versions
            if any(location.url == ref.url for location in v.locations)
            or (v.doi and unquote(ref.url).lower() == f"https://doi.org/{v.doi}")
        ),
        None,
    )
    return {
        "ref": ref,
        "citation": citations[work.paper_id],
        "version": KIND_LABELS[version.kind],
        "version_url": version.locations[0].url if version.locations else None,
        "same_version": destination == version,
        "link_label": (
            f"{KIND_LABELS[destination.kind]}の書誌・公開先へ"
            if destination
            else "参考資料へ（リンク先の版未確認）"
        ),
    }


def summary_block(entry: Entry, work: Work, works: dict[str, Work]) -> Markup:
    citations = citation_labels(works)
    shown = reading(entry, work)
    return Markup(
        TEMPLATES.get_template("summary.html").render(
            paper_id=work.paper_id,
            summary=shown.summary,
            status=inspection_label(shown, work),
            labels=SUMMARY_LABELS,
            refs={
                key: [
                    evidence_context(ref, works, citations)
                    for ref in getattr(shown.evidence_by_item, key)
                ]
                for key in SUMMARY_LABELS
            },
        )
    )


def paper_groups(topic: Topic, works: dict[str, Work]) -> list[dict]:
    groups = []
    for group in topic.groups:
        entries = sorted(
            (e for e in topic.entries if e.group == group.id),
            key=lambda e: (
                works[e.paper_id].version().year or 9999,
                (works[e.paper_id].authors or [""])[0],
                e.paper_id,
            ),
        )
        if entries:
            groups.append({"id": group.id, "title": group.title, "entries": entries})
    return groups


def authors_label(work: Work) -> str:
    return (
        "、".join(work.authors) if len(work.authors) <= 3 else f"{work.authors[0]} et al."
    ) or "未確認"


def title_url(work: Work) -> str:
    return (
        f"https://doi.org/{quote(work.version().doi, safe='/')}"
        if work.version().doi
        else work.record_url
    )


def citation_name(work: Work) -> str:
    author = (work.authors or ["著者未確認"])[0]
    return work.citation_author or (
        author.split(",", 1)[0].strip() if "," in author else author.split()[-1]
    )


def citation_labels(works: dict[str, Work]) -> dict[str, str]:
    """Use the same author/year labels across all themes in the library."""
    groups = defaultdict(list)
    for paper_id, work in sorted(works.items()):
        groups[f"{citation_name(work)} {work.version().year or '年未確認'}"].append(paper_id)
    return {
        paper_id: f"{label}-{index}" if len(papers) > 1 else label
        for label, papers in groups.items()
        for index, paper_id in enumerate(papers, 1)
    }


def review_paragraph(text: str, citations: dict[str, str]) -> Markup:
    return Markup("").join(
        link(citations[part], f"#{part}") if index % 2 else part
        for index, part in enumerate(PAPER_CITATION.split(text))
    )


SVG_ID = re.compile(r'\bid="([^"]+)"')


def review_figure(figure: ReviewFigure, svg: str, citations: dict[str, str], key: str) -> Markup:
    """Inline a schematic SVG; ids get a per-figure prefix so several figures share a page."""
    for name in SVG_ID.findall(svg):
        svg = svg.replace(f'"#{name}"', f'"#{key}-{name}"')
        svg = svg.replace(f"url(#{name})", f"url(#{key}-{name})")
    svg = SVG_ID.sub(lambda match: f'id="{key}-{match[1]}"', svg)
    svg = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", svg).strip()
    if "role=" not in svg.partition(">")[0]:
        label = PAPER_CITATION.sub(lambda match: citations[match[1]], figure.caption)
        svg = svg.replace("<svg", f'<svg role="img" aria-label="{html.escape(label)}"', 1)
    return Markup('<figure class="review-figure">{}<figcaption>{}</figcaption></figure>').format(
        Markup(svg), review_paragraph(figure.caption, citations)
    )


def overview_paragraph(text: str, topics: dict[str, dict]) -> Markup:
    return Markup("").join(
        link(topics[part]["title"], topics[part]["url"]) if index % 2 else part
        for index, part in enumerate(TOPIC_CITATION.split(text))
    )


def topic_link(snapshot: Snapshot, key: str, path: Path) -> dict:
    topic = snapshot.topics[key]
    child_count = sum(t.public and t.navigation.parent == key for t in snapshot.topics.values())
    is_collection = not topic.entries and child_count > 0
    return {
        "id": key,
        "title": topic.title,
        "url": relative_url(path, snapshot.paths[key] / "index.html"),
        "count": child_count if is_collection else len(topic.entries),
        "is_collection": is_collection,
        "question": topic.question,
    }


def page_context(snapshot: Snapshot, path: Path) -> dict:
    topics = {
        key: {
            **topic_link(snapshot, key, path),
            "children": [],
        }
        for key, topic in sorted(snapshot.topics.items())
        if topic.public
    }
    roots = []
    for key, item in topics.items():
        parent = snapshot.topics[key].navigation.parent
        siblings = topics[parent]["children"] if parent in topics else roots
        siblings.append(item)
    return {
        "home_url": relative_url(path, Path("index.html")),
        "works_url": relative_url(path, Path("works/index.html")),
        "asset_url": relative_url(path, Path("assets")),
        "copyright_url": relative_url(path, Path("copyright.html")),
        "disclaimer": DISCLAIMER,
        "topic_links": roots,
        "topic_count": sum(not item["is_collection"] for item in topics.values()),
    }


def works_index(snapshot: Snapshot) -> list[dict]:
    """Every work listed in a public topic, in author/year order, with its topic pages."""
    path = Path("works")
    citations = citation_labels(snapshot.works)
    topics_by_paper = defaultdict(list)
    for key, topic in sorted(snapshot.topics.items()):
        if topic.public:
            for entry in topic.entries:
                topics_by_paper[entry.paper_id].append(
                    {
                        "title": topic.title,
                        "url": relative_url(path, snapshot.paths[key] / "index.html")
                        + f"#{entry.paper_id}",
                    }
                )
    items = [
        {
            "work": snapshot.works[paper_id],
            "citation": citations[paper_id],
            "year": snapshot.works[paper_id].version().year,
            "topics": topics,
        }
        for paper_id, topics in topics_by_paper.items()
    ]
    items.sort(
        key=lambda item: (
            citation_name(item["work"]).casefold(),
            item["year"] or 9999,
            item["work"].paper_id,
        )
    )
    return items


def works_page(snapshot: Snapshot) -> str:
    return TEMPLATES.get_template("works.html").render(
        **page_context(snapshot, Path("works")),
        title="全文献索引",
        items=works_index(snapshot),
    )


def readme_topics(snapshot: Snapshot, base_url: str) -> str:
    """A nested Markdown list of public topics with absolute site URLs."""
    base = base_url.rstrip("/") + "/"
    lines = []

    def walk(items: list[dict], depth: int) -> None:
        for item in items:
            url = base + item["url"].removesuffix("index.html")
            lines.append(f"{'  ' * depth}- [{item['title']}]({url})")
            walk(item["children"], depth + 1)

    walk(page_context(snapshot, Path("."))["topic_links"], 0)
    return "\n".join(lines) + "\n"


def readme_text(text: str, snapshot: Snapshot) -> str:
    """Replace the topic list between the README markers; the markers carry the site URL."""
    match = README_MARKERS.search(text)
    if match is None:
        raise MapError(
            "README.md needs <!-- lgm:topics https://site/ --> and <!-- /lgm:topics --> markers"
        )
    generated = readme_topics(snapshot, match["base"])
    return text[: match.start("body")] + generated + text[match.end("body") :]


def topic_page(topic: Topic, snapshot: Snapshot) -> str:
    path = snapshot.paths[topic.topic_id]
    citations = citation_labels(snapshot.works)
    nav = topic.navigation
    ancestors = []
    parent = nav.parent
    while parent:
        ancestors.append(parent)
        parent = snapshot.topics[parent].navigation.parent
    navigation = {}
    for label, keys in (
        ("ancestors", reversed(ancestors)),
        (
            "children",
            sorted(k for k, t in snapshot.topics.items() if t.navigation.parent == topic.topic_id),
        ),
        ("related", nav.related),
    ):
        navigation[label] = []
        for key in keys:
            if snapshot.topics[key].public:
                navigation[label].append(topic_link(snapshot, key, path))
    subtree_papers = set()
    pending = [topic.topic_id]
    while pending:
        key = pending.pop()
        subtree_papers.update(e.paper_id for e in snapshot.topics[key].entries)
        pending.extend(
            k for k, t in snapshot.topics.items() if t.public and t.navigation.parent == key
        )
    paper_topics = defaultdict(list)
    for key, other in sorted(snapshot.topics.items()):
        if other.public and key != topic.topic_id:
            for entry in other.entries:
                paper_topics[entry.paper_id].append(
                    {
                        "title": other.title,
                        "url": relative_url(path, snapshot.paths[key] / "index.html")
                        + f"#{entry.paper_id}",
                    }
                )
    return TEMPLATES.get_template("topic.html").render(
        **page_context(snapshot, path),
        title=topic.title,
        topic=topic,
        groups=paper_groups(topic, snapshot.works),
        works=snapshot.works,
        citations=citations,
        milestones={step.paper_id for track in topic.lineage for step in track.steps},
        is_collection=not topic.entries and bool(navigation["children"]),
        navigation=navigation,
        subtree_count=len(subtree_papers),
        paper_topics=paper_topics,
        figures={figure: snapshot.figures[path / figure] for figure in _figure_files(topic)},
    )


def _figure_files(topic: Topic) -> set[str]:
    return {figure.file for section in topic.review for figure in section.figures or []}


def index_page(snapshot: Snapshot) -> str:
    return TEMPLATES.get_template("index.html").render(
        **page_context(snapshot, Path(".")),
        title="テーマ別文献マップ",
        overview=snapshot.overview.review if snapshot.overview is not None else [],
        overview_topics={
            key: topic_link(snapshot, key, Path("."))
            for key, topic in snapshot.topics.items()
            if topic.public
        },
    )


COPYRIGHT = """# 原著と公開コンテンツの権利境界

このリポジトリには、書誌情報、原著へのリンク、独自の概説・要点・比較・分類を掲載します。参照先論文、Abstract、本文、図表、PDFの権利は各権利者に帰属します。

LICENSEは管理者が自ら許諾できる自作部分にのみ適用され、参照先の論文や第三者素材には適用されません。無料で読めることと、再配布・改変の許諾は別です。
"""


TEMPLATES.globals.update(
    access=access_cell,
    preprint=preprint_cell,
    summary=summary_block,
    authors=authors_label,
    title_url=title_url,
    review_paragraph=review_paragraph,
    review_figure=review_figure,
    overview_paragraph=overview_paragraph,
)


def copyright_text(repo: Path) -> str:
    path = inside(repo, repo / "COPYRIGHT.md")
    return path.read_text(encoding="utf-8-sig") if path.is_file() else COPYRIGHT


def rendered_files(
    repo: Path, snapshot: Snapshot, *, destination: Path | None = None
) -> dict[Path, str]:
    snapshot.validate()
    output_root = destination or repo
    output = inside(output_root, output_root / "_site")
    license_path = inside(repo, repo / "LICENSE")
    license_text = license_path.read_text(encoding="utf-8-sig") if license_path.is_file() else None
    notice = copyright_text(repo).strip()
    if notice.startswith("# "):
        notice = notice.partition("\n")[2]
    files = {
        output / "index.html": index_page(snapshot),
        output / "works" / "index.html": works_page(snapshot),
        output / "copyright.html": TEMPLATES.get_template("copyright.html").render(
            **page_context(snapshot, Path(".")),
            title="著作権について",
            paragraphs=notice.strip().split("\n\n"),
            license_url="LICENSE" if license_text is not None else None,
        ),
        **{
            output / snapshot.paths[key] / "index.html": topic_page(topic, snapshot)
            for key, topic in sorted(snapshot.topics.items())
            if topic.public
        },
        **{
            output / "assets" / name: (WEB / name).read_text(encoding="utf-8")
            for name in ("site.css", "site.js")
        },
        output / ".nojekyll": "",
    }
    if license_text is not None:
        files[output / "LICENSE"] = license_text
    for path in files:
        inside(output, path)
    return files


def render(repo: Path, snapshot: Snapshot) -> None:
    files = rendered_files(repo, snapshot)
    # _site is exclusively generated output; remove pages of deleted/moved topics too.
    output = inside(repo, repo / "_site")
    if output.exists():
        shutil.rmtree(output)
    write_files(repo, files)
