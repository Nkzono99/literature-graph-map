"""Command-line entry point. External research is an explicit, bounded operation."""

import argparse
import sys
from datetime import date
from pathlib import Path

import yaml
from pydantic import ValidationError

from .lint import plain_author_gaps, summary_gaps, uncited_entries
from .models import Overview, Topic, Work
from .operations import (
    add_seeds,
    commit,
    discover,
    export_snapshot,
    new_topic,
    public_snapshot,
    refresh,
    research_handoff,
)
from .providers import Crossref, Settings, settings
from .render import SUMMARY_LABELS, readme_text, render, rendered_files
from .storage import (
    MapError,
    inside,
    json_text,
    load,
    private_directory,
    publication_files,
    publication_issues,
    write_files,
    yaml_text,
)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="研究の概観と文献一覧のHTMLサイトを生成します。")
    root.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="公開する文献マップのリポジトリ（既定: 現在のディレクトリ）",
    )
    root.add_argument("--private-dir", type=Path, help="repo外の非公開作業ディレクトリ")
    commands = root.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="空の文献マップを作成")
    init.add_argument("--license", type=Path, help="管理者が選んだライセンス文書")
    survey = commands.add_parser("survey", help="テーマの草稿と調査用の補助ファイルを作成")
    survey.add_argument("theme")
    survey.add_argument("--id")
    survey.add_argument("--parent")
    survey.add_argument(
        "--seed",
        action="append",
        default=[],
        help="DOI、doi.org URL、BibTeX/RIS/Markdown/PDFのファイル",
    )
    survey.add_argument(
        "--query", action="append", default=[], help="検索語（英語等）。複数回指定可能"
    )
    survey.add_argument("--offline", action="store_true", help="通信せず調査依頼を作成")
    add = commands.add_parser("add", help="種文献を同定しテーマに追加")
    add.add_argument("topic_id")
    add.add_argument("seeds", nargs="+")
    update = commands.add_parser("update", help="既存書誌の更新と新規候補の探索")
    update.add_argument("topic_id")
    update.add_argument("--query", action="append", default=[])
    update.add_argument(
        "--since", type=date.fromisoformat, help="新規候補の出版日フィルタ YYYY-MM-DD"
    )
    commands.add_parser("render", help="通信なしで正本から_site/のHTMLを再生成")
    check = commands.add_parser("check", help="データ形式と参照を検証")
    check.add_argument(
        "--public", action="store_true", help="公開対象フィールドと生成内容の漏えい検査も行う"
    )
    lint = commands.add_parser(
        "lint", help="文献の要点漏れと平文の著者名を検出し、求めに応じて概観で未引用の文献を示す"
    )
    lint.add_argument("topic_id", nargs="?", help="省略時は入れ子を含む全テーマと概観を検査")
    lint.add_argument("--json", action="store_true", help="検査結果をJSONで出力")
    lint.add_argument(
        "--uncited",
        action="store_true",
        help="概観本文で引用していない文献を参考として表示（終了コードには影響しない）",
    )
    readme = commands.add_parser("readme", help="READMEの収録テーマ一覧を正本から生成")
    readme.add_argument(
        "--check", action="store_true", help="書き換えずに、一覧が最新かどうかだけ確認"
    )
    export = commands.add_parser(
        "export", help="許可したフィールドだけを新しい公開スナップショットへ出力"
    )
    export.add_argument("destination", type=Path)
    schema = commands.add_parser("schema", help="JSON Schemaを出力")
    schema.add_argument("--output", type=Path, default=Path("schemas"))
    config = commands.add_parser("config", help="一度設定した探索上限をrepo外に保存")
    config.add_argument("--max-candidates", type=int)
    config.add_argument("--max-search-calls", type=int)
    config.add_argument("--timeout-seconds", type=int)
    config.add_argument("--mailto", help="Crossref polite pool用連絡先（非公開設定）")
    return root


def run_lint(args: argparse.Namespace, repo: Path) -> int:
    snapshot = load(repo)
    uncited = uncited_entries(snapshot, args.topic_id) if args.uncited else []
    summaries = summary_gaps(snapshot, args.topic_id)
    names = plain_author_gaps(snapshot, args.topic_id)
    count = len(snapshot.topics) if args.topic_id is None else 1
    if args.json:
        print(
            json_text(
                {
                    "topics_checked": count,
                    "missing_count": len(summaries) + len(names),
                    "missing_summaries": summaries,
                    "plain_author_names": names,
                    "uncited": uncited,
                }
            ),
            end="",
        )
    else:
        for gap in summaries:
            reason = "未記入" if gap["reason"] == "missing" else "仮置きの文言"
            print(
                f"{gap['path']}: summary.{gap['field']}: 要点不足 {gap['paper_id']}"
                f" / {SUMMARY_LABELS[gap['field']]} / {gap['citation']} / {gap['title']}"
                f" / {reason}"
            )
        print(f"要点検査: {count}テーマ / 不足{len(summaries)}項目")
        for gap in names:
            print(
                f"{gap['path']}: review: 平文の著者名 {gap['text']} / {gap['heading']}"
                " / [@P000000]の引用に置き換える"
            )
        print(f"著者名の検査: {count}テーマ / 平文の著者名{len(names)}件")
        if args.uncited:
            for gap in uncited:
                print(
                    f"{gap['path']}: review: 参考・未引用 {gap['paper_id']}"
                    f" / {gap['citation']} / {gap['title']}"
                )
            print(f"概観で未引用の文献（参考）: {count}テーマ / {len(uncited)}件")
    return 1 if summaries or names else 0


def run(args: argparse.Namespace) -> int:
    if args.command == "schema":
        output = args.output.resolve()
        write_files(
            output,
            {
                output / f"{name}.schema.json": json_text(model.model_json_schema())
                for name, model in (("work", Work), ("topic", Topic), ("overview", Overview))
            },
        )
        print(f"JSON Schemaを生成: {output}")
        return 0
    repo = args.repo.resolve()
    if args.command == "lint":
        return run_lint(args, repo)
    if args.command == "readme":
        path = inside(repo, repo / "README.md")
        if not path.is_file():
            raise MapError("README.md not found")
        before = path.read_text(encoding="utf-8")
        after = readme_text(before, load(repo))
        if args.check:
            if before != after:
                print(
                    "README.md の収録テーマ一覧が正本と異なります。`lgm readme` で更新してください。"
                )
                return 1
            print("README.md の収録テーマ一覧は最新です。")
            return 0
        write_files(repo, {path: after})
        print(f"README.md の収録テーマ一覧を更新: {path}")
        return 0
    private = private_directory(repo, args.private_dir)
    if args.command == "config":
        data = settings(private).model_dump()
        for key in Settings.model_fields:
            value = getattr(args, key, None)
            if value is not None:
                data[key] = value
        config = Settings.model_validate(data)
        write_files(private, {private / "settings.yaml": yaml_text(config)})
        print(f"探索設定を保存: {private / 'settings.yaml'}")
        return 0
    snapshot = load(repo)
    if args.command == "init":
        license_text = args.license.read_text(encoding="utf-8-sig") if args.license else None
        if license_text is not None:
            license_path = inside(repo, repo / "LICENSE")
            if license_path.exists() and license_path.read_text(encoding="utf-8") != license_text:
                raise MapError("LICENSE already exists; edit it explicitly to change the license")
        commit(repo, snapshot)
        if license_text is not None:
            write_files(repo, {repo / "LICENSE": license_text})
        print(f"初期化: {repo / 'data/works.jsonl'}")
    elif args.command == "render":
        render(repo, snapshot)
        print(f"HTMLサイトを生成: {repo / '_site/index.html'}")
    elif args.command == "check":
        issues = []
        if args.public:
            issues.extend(publication_files(repo))
            public = public_snapshot(snapshot)
            if set(public.topics) != set(snapshot.topics):
                issues.append(
                    "private topics are present in the publication repository; move them outside it"
                )
            if set(public.works) != set(snapshot.works):
                issues.append("unreferenced works are present in the public ledger")
            files = list({**public.source_files(repo), **rendered_files(repo, public)}.items())
            # Include original YAML comments and hand-written public prose.
            paths = list((repo / "topics").rglob("README.md"))
            paths += list((repo / "topics").rglob("topic.yaml"))
            paths += [
                repo / "data/works.jsonl",
                repo / "overview.yaml",
                repo / "COPYRIGHT.md",
                repo / "LICENSE",
            ]
            for path in paths:
                inside(repo, path)
                if path.is_file():
                    files.append((path, path.read_text(encoding="utf-8")))
            for path, text in files:
                issues.extend(
                    f"{path.relative_to(repo)}: {issue}" for issue in publication_issues(text)
                )
        if issues:
            raise MapError("\n".join(dict.fromkeys(issues)))
        print(f"検証OK: {len(snapshot.works)}文献 / {len(snapshot.topics)}テーマ")
    elif args.command == "export":
        count = export_snapshot(repo, snapshot, args.destination)
        print(
            f"公開用スナップショットを出力: {args.destination.resolve()}（{count}ファイル）。pushは行っていません。"
        )
    else:
        config = settings(private)
        provider = Crossref(private, config)
        try:
            if args.command == "survey":
                if args.offline and args.seed:
                    raise MapError("--offline cannot resolve new seeds; add them with `lgm add`")
                topic = new_topic(snapshot, args.theme, args.id, args.parent)
                limitations = []
                if not args.offline:
                    limitations += add_seeds(snapshot, topic, args.seed, provider, private)
                    limitations += discover(topic, provider, args.query or [args.theme])
                else:
                    limitations = ["オフライン草稿。検索・採否・内容確認は未実行。"]
            else:
                if args.topic_id not in snapshot.topics:
                    raise MapError(f"unknown topic: {args.topic_id}")
                topic = snapshot.topics[args.topic_id]
                if args.command == "add":
                    before = len(topic.entries)
                    limitations = add_seeds(snapshot, topic, args.seeds, provider, private)
                    topic.survey.changes = (
                        f"文献追加{len(topic.entries) - before}件。新規文献の内容と関係は未確認。"
                    )
                else:
                    limitations = refresh(snapshot, topic, provider)
                    limitations += discover(
                        topic,
                        provider,
                        args.query or topic.survey.queries or [topic.question],
                        str(args.since) if args.since else None,
                    )
                    topic.survey.changes = (
                        "書誌更新と候補探索。OA・新規版の確認は調査データで補完。"
                    )
            topic.survey.limitations = list(dict.fromkeys(topic.survey.limitations + limitations))
            topic.survey.publication_status = "draft"
            topic.survey.reviewed_at = None
            commit(repo, snapshot)
            request = research_handoff(private, topic, snapshot, provider.events)
            print(f"草稿: {repo / snapshot.paths[topic.topic_id] / 'topic.yaml'}")
            print(f"調査メモ: {request}")
            print(f"補足: {len(topic.survey.limitations)}件。正本を編集して内容を更新できます。")
        finally:
            provider.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        return run(args)
    except ValidationError as exc:
        # Never print rejected field values: they can contain the secret being rejected.
        errors = "; ".join(
            ".".join(str(part) for part in e["loc"]) + ": " + e["msg"]
            for e in exc.errors(include_input=False, include_url=False)
        )
        print("検証エラー: " + errors, file=sys.stderr)
    except (MapError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"エラー: {exc}", file=sys.stderr)
    return 1
