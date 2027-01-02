# テスト（rss-to-discord）

development-hub のテスト標準（https://github.com/Y-Kanekoo/development-hub/blob/main/docs/testing-standard.md）に従います。段階は static → unit → api → e2e の順で、前の段階が失敗したら止めます。

## 段階とコマンド

| 段階 | コマンド |
| --- | --- |
| static | `uv run --locked --no-dev python scripts/scan_secrets.py` |
| unit | `uv run --locked --no-dev python -m unittest discover -s tests -v` |
| api | なし（下の「スキップの記録」を参照） |
| e2e | なし（下の「スキップの記録」を参照） |

最初に `uv sync --locked --no-dev` を実行します。まとめて実行するときは、コミット後に `local-ci run .` を使います（段階の絞り込み: `--stage static,unit`）。

通信・配信・永続化の受入テスト（`tests/test_e2e_*.py`）は unittest で動くため、unit 段階に含まれます。`openssl` と `git` が必要です。検証内容は[機能別テスト方針](testing-failure-contract.md)にあります。

### lint・format・型検査

ruff と mypy は依存に入れていないため local-ci ではスキップし、変更時に版を固定して手動で実行します。

```sh
uvx --from ruff==0.15.9 ruff check scripts/ tests/
uvx --from ruff==0.15.9 ruff format --check scripts/ tests/
uv run --locked --no-dev --with mypy==1.20.0 --with types-requests==2.33.0.20261030 --with types-PyYAML==6.0.12.20261230 mypy scripts/
```

## カバレッジ

カバレッジは計測しておらず、下限もありません（計測ツールが依存にないため）。導入するときは、その時点の実測値を下限として記録し、以後は引き下げません。

## スキップの記録

スキップは `.local-ci.yml` の `skip: true` と `skip_reason` に加えて、この表にも書きます。テストコードに `skip` を追加しません。

| 段階 | 理由 | 解除条件 | 記録日 |
| --- | --- | --- | --- |
| lint | ruff が dev 依存にない | ruff を dev 依存に追加する | 2027-01-03 |
| typecheck | mypy が未導入 | 対象を絞って mypy を導入する | 2027-01-03 |
| api | `tests/api` がない | 土台を追加し、契約テストを書く | 2027-01-03 |
| e2e | Playwright 設定がない（UI がない） | UI を追加し、Playwright を設定する | 2027-01-03 |

## 弱体化の確認（レビュー時）

- [ ] `acv check --base origin/main` が合格（テスト削除・件数減少・skip追加・閾値引き下げなし）
- [ ] 期待値を緩めていない（完全一致を部分一致や存在確認にしていない）
- [ ] カバレッジの除外・`.local-ci.yml` の skip・段階の削除を追加していない（追加したなら理由をこの文書に記録）
- [ ] 外部通信はモックかローカルのフェイクだけ
