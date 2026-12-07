from pathlib import Path

import pytest
from pydantic import ValidationError

from literature_graph_map.models import Overview, ReviewFigure, ReviewSection
from literature_graph_map.render import rendered_files
from literature_graph_map.storage import MapError, load, publication_files, svg_issues, write_files

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
    '<defs><marker id="arrow"><path d="M0,0 L1,1"/></marker></defs>'
    '<line x1="0" y1="0" x2="5" y2="5" marker-end="url(#arrow)"/><use href="#arrow"/></svg>\n'
)


def with_figure(snapshot, svg=SVG, after=1):
    topic = snapshot.topics["demo"]
    topic.review = [
        ReviewSection(
            heading="論点",
            paragraphs=["一段落目 [@P000001]。", "二段落目。"],
            figures=[
                ReviewFigure(file="figures/cycle.svg", caption="図の説明 [@P000002]。", after=after)
            ],
        )
    ]
    snapshot.figures[snapshot.paths["demo"] / "figures/cycle.svg"] = svg
    return snapshot


def test_figures_load_render_inline_and_follow_their_paragraph(tmp_path, snapshot):
    write_files(tmp_path, with_figure(snapshot).source_files(tmp_path))
    assert (tmp_path / "topics/demo/figures/cycle.svg").read_text(encoding="utf-8") == SVG
    assert publication_files(tmp_path) == []
    loaded = load(tmp_path)
    page = rendered_files(tmp_path, loaded)[tmp_path / "_site/topics/demo/index.html"]
    assert page.index("一段落目") < page.index('<figure class="review-figure">')
    assert page.index("</figure>") < page.index("二段落目")
    assert 'id="fig-1-1-arrow"' in page and "url(#fig-1-1-arrow)" in page
    assert 'href="#fig-1-1-arrow"' in page
    assert 'role="img" aria-label="図の説明 2 2002。"' in page
    assert '<a href="#P000002">2 2002</a>' in page.split("<figcaption>")[1]


def test_figure_without_position_follows_the_last_paragraph(tmp_path, snapshot):
    write_files(tmp_path, with_figure(snapshot, after=None).source_files(tmp_path))
    page = rendered_files(tmp_path, load(tmp_path))[tmp_path / "_site/topics/demo/index.html"]
    assert page.index("二段落目") < page.index('<figure class="review-figure">')


@pytest.mark.parametrize(
    ("svg", "problem"),
    [
        ("<svg><script>alert(1)</script></svg>", "script"),
        ('<svg><rect onclick="x()"/></svg>', "event handler"),
        ('<svg><image href="https://example.com/a.png"/></svg>', "external content"),
        ('<svg><use href="other.svg#a"/></svg>', "link outside the figure"),
        ('<svg><rect style="fill:url(https://x)"/></svg>', "external url()"),
        ("<svg><style>rect{}</style></svg>", "style element"),
        ("<div></div>", "must start with <svg>"),
    ],
)
def test_unsafe_svg_is_rejected(tmp_path, snapshot, svg, problem):
    assert problem in svg_issues(svg)
    write_files(tmp_path, with_figure(snapshot, svg=svg).source_files(tmp_path))
    with pytest.raises(MapError, match="unsafe SVG"):
        load(tmp_path)


def test_missing_figure_and_out_of_range_position_are_errors(tmp_path, snapshot):
    files = with_figure(snapshot).source_files(tmp_path)
    del files[tmp_path / "topics/demo/figures/cycle.svg"]
    write_files(tmp_path, files)
    with pytest.raises(MapError, match="missing figure topics/demo/figures/cycle.svg"):
        load(tmp_path)
    with pytest.raises(ValidationError, match="must follow one of the section's paragraphs"):
        ReviewSection(
            heading="論点",
            paragraphs=["一段落"],
            figures=[ReviewFigure(file="figures/a.svg", caption="説明", after=2)],
        )
    with pytest.raises(ValidationError):
        ReviewFigure(file="../escape.svg", caption="説明")
    with pytest.raises(ValidationError, match="topic reviews only"):
        Overview(
            review=[
                ReviewSection(
                    heading="概観",
                    paragraphs=["段落"],
                    figures=[ReviewFigure(file="figures/a.svg", caption="説明")],
                )
            ]
        )


def test_other_files_under_topics_are_still_reported(tmp_path, snapshot):
    write_files(tmp_path, with_figure(snapshot).source_files(tmp_path))
    (tmp_path / "topics/demo/figures/notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "topics/demo/stray.svg").write_text(SVG, encoding="utf-8")
    issues = publication_files(tmp_path)
    assert {Path(issue.rpartition(": ")[2]).name for issue in issues} == {"notes.txt", "stray.svg"}
