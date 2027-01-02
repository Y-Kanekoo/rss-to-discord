# RSS to Discord 通知

`config/feeds.yml` に登録したRSS/Atomフィードの新着を、毎時23分にDiscordへ通知します。通知処理はGitHub Actionsのmainブランチ限定です。

## 対応フィード

| ID | 内容 | 通知先のSecret |
|---|---|---|
| `ja-blog` | テスト・QAブログ | `DISCORD_WEBHOOK_BLOG` または従来の `DISCORD_WEBHOOK_URL` |
| `release-playwright` | Playwrightリリース | `DISCORD_WEBHOOK_RELEASE` |
| `release-cypress` | Cypressリリース | `DISCORD_WEBHOOK_RELEASE` |
| `release-pytest` | pytestリリース | `DISCORD_WEBHOOK_RELEASE` |
| `release-k6` | k6リリース | `DISCORD_WEBHOOK_RELEASE` |
| `release-playwright-python` | Playwright for Pythonリリース | `DISCORD_WEBHOOK_RELEASE` |
| `arxiv-testing` | arXivのSoftware Engineering論文からテスト関連を選択 | `DISCORD_WEBHOOK_ARXIV` |
| `youtube-jasst` | JaSST動画 | `DISCORD_WEBHOOK_VIDEO` |

`DISCORD_WEBHOOK_URL` だけが設定されている既存環境では、従来どおり `ja-blog` のみを処理します。追加カテゴリは対応するSecretを設定すると有効になります。未設定の追加カテゴリは `WARNING: missing_webhook` を出してスキップします。JaSST動画のチャンネルIDは `config/feeds.yml` に記載しています。

## セットアップ

1. Discordの通知先チャンネルでWebhookを作成します。
2. GitHubリポジトリの **Settings → Secrets and variables → Actions** に、上表のSecretを登録します。既存の `DISCORD_WEBHOOK_URL` は引き続き使用できます。
3. **Actions → Check RSS Feed → Run workflow** でmainブランチから実行します。実行すると実際に投稿・状態更新が発生します。

各カテゴリを別チャンネルへ送る場合は、カテゴリごとにWebhookを作成してください。Secretの値をコードや設定ファイルに書かないでください。

WebhookにはDiscordが発行したURLをそのまま登録します。受け付けるのは `https://discord.com/api/webhooks/<ID>/<トークン>` の形式です（`discordapp.com` と `ptb.`・`canary.` も可）。末尾の `/`、443以外のポート、`wait` と `thread_id` 以外のクエリが付いたURLは `invalid_webhook` になり、そのフィードだけ送信しません。

## 処理と状態

1. 有効なフィードとWebhookを選び、`data/sent_articles.json` を読み込みます。
2. フィードごとに未送信GUIDを選び、古い順に処理します。初回はフィードごとに最新5件、arXivとYouTubeは最新3件を送信対象とし、除いた過去分のGUIDも先に記録します。
3. arXivはタイトルと概要のテスト関連語をスコアで判定します。Embedはカテゴリ別の色を使い、リリース名・出典・日時・サムネイルを表示します。
4. 送信前に状態を原子的に保存できることを確認し、Discordの2xx応答を得た記事だけを各送信直後に保存します。429は待機値が0〜60秒のときだけ1回再試行します。
5. あるフィードの取得や配信が失敗しても他フィードの処理を続け、全体はexit 1にします。保存失敗時は以後の送信を止めます。
6. フィード取得の5xx・タイムアウト・DNSや接続の失敗は、1秒後に1回だけ再試行します。4xxや証明書エラーは再試行しません。
7. 実行全体の予算は7分です。足りなくなると `run_budget_exceeded` で終了し、残りは次回の実行で処理します。

従来形式の `sent_guids` と `last_checked` は `ja-blog` の履歴としてそのまま読み込みます。フィードを正常に取得できた実行で `version: 2` とフィード別の `feeds` を追加します。既存の状態ファイルを手作業で変更する必要はありません。`ja-blog` の履歴は互換性のためトップレベルに残ります。他フィードは `feeds.<id>.sent_guids` と `last_checked` を使います。

stdout末尾のJSONには `status`, `dry_run`, `selected`, `sent`, `failed`, `delivery_unknown`, `unpersisted_sent`, `errors` を出力します。stderrには `エラー: <コード> feed=<ID> reason=<理由> status=<HTTPステータス>` の形で失敗の種類を出します（該当しない項目は省略）。Actionsではフィード別の処理結果をジョブサマリにも書きます。例外本文、Webhook URL、フィードURL、応答本文、記事タイトル、GUIDはログに出しません。

部分失敗・状態破損・ブログWebhook不足は非ゼロ終了します。通知stepが失敗しても `persist_state.py` が成功済みの状態を最新mainにGUID和集合で反映し、jobは失敗のままです。永続化失敗時は検証済み状態だけを7日間の回復artifactに保管します。タイムアウトなどは配送結果が不明で、exactly-onceは保証できません。

## 通信と表示の安全対策

- **取得先**: 公開IPのHTTPSだけに接続します。名前解決は接続先ごとに1回とし、検証したIPへ直接つなぎます。リダイレクトは5回までで、移動先も毎回検証します。プロキシ用の環境変数は使いません。
- **応答**: 展開後5 MiB、取得全体で30秒までです。HTTP 200以外の応答はフィードとして扱いません。
- **投稿**: `allowed_mentions` を空にして、記事に含まれる `@everyone` などを通知しません。制御文字と、別のURLに見せかけるMarkdownリンクも無効にします。サムネイルはHTTPSの画像だけを表示します。
- **Webhook**: フィードごとに検証し、不正なWebhookがあっても他のフィードは続けます。
- **状態**: 保存できないGUIDの記事は送りません。1フィード20,000件、状態全体5 MiBを超える見込みのフィードは、送信前に止めます。古い履歴は自動削除しません。
- **Gitの認証**: `persist_state.py` は `GITHUB_TOKEN` があればfetchとpushだけに渡します。なければcheckoutが残した認証を使います。

## カスタマイズ

フィードの追加・URL・カテゴリ・通知先環境変数・初回上限・送信間隔は `config/feeds.yml` を編集します。フィードIDは一意にし、追加カテゴリ用WebhookのSecretも設定してください。頻度は `.github/workflows/check-rss.yml` のcronを編集します。

## ローカル開発

Python 3.12と [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.12.19以上を使います（CIは0.12.19に固定）。依存は `pyproject.toml` と `uv.lock` で固定し、PyPIとuv既定の `first-index` 方針を使います。Requestsは2.33.0です。依存を変えるときは宣言を編集して `uv lock` を実行します。

```sh
uv sync --locked --no-dev
uv run --locked --no-dev python -m unittest discover -s tests -v
```

テストは外部への通信を遮断し、実際のWebhookやSecretsを使いません。通信の受入テストは、`openssl` で作る一時証明書とローカルのサーバだけを使います。送信・状態保存をせずに取得件数を確認する場合は明示的なdry-runを使います。

```sh
uv run --locked --no-dev python scripts/check_rss.py --dry-run
```

実際に送信する場合だけWebhook環境変数を設定し、`uv run --locked --no-dev python scripts/check_rss.py` を実行します。状態ファイルも更新されます。

uvへの移行だけで依存が安全になるわけではありません。Requests 2.33.0はCVE-2024-47081とCVE-2026-25645の対象範囲を外しています。詳細は[公式のセキュリティ情報](https://github.com/psf/requests/security/advisories)を参照してください。

## トラブルシューティング

| コード・症状 | 対処 |
|---|---|
| `missing_webhook` | ブログ用の `DISCORD_WEBHOOK_BLOG` または `DISCORD_WEBHOOK_URL` を設定 |
| `WARNING: missing_webhook` | 対応する追加カテゴリのSecretを設定すると処理開始 |
| `invalid_webhook` | `feed=` のフィードに対応するSecretを、Discordが発行したURLで登録し直す。送信していない記事は次回に処理 |
| `feeds_config_invalid` | `config/feeds.yml` のID、URL、カテゴリ、設定値を確認。シンボリックリンクは不可 |
| `feed_unavailable_or_invalid` | 下の `reason` の表で原因を確認。提供側の一時障害なら次回の実行で回復 |
| `entry_invalid` | `reason=guid_invalid` はGUID、`reason=entry_invalid` は見出しやリンクが不正。その記事だけを送らない |
| `state_capacity_exceeded` | `feed=` のフィードは送信0で停止。履歴を手で削らず、整理方針を決めてから対応 |
| `WARNING: state_capacity_high` | 履歴が10,000件以上。処理は続くが、上限の20,000件に達する前に整理方針を検討 |
| `run_budget_exceeded` | 7分の予算を超過。送信済みの履歴は保存済みで、残りは次回に処理 |
| `state_unreadable_or_invalid` | 空状態へリセットせず、正常な履歴と実投稿を照合して復旧 |
| `delivery_unknown` | Discordの実投稿を確認してから再実行・復旧を判断 |
| `state_save_failed_after_send` | 以後の送信は停止。`unpersisted_sent` と実投稿を照合して状態を修復 |
| `summary_write_failed` | `GITHUB_STEP_SUMMARY` が通常ファイルか確認。シンボリックリンクなら送信前に停止 |
| `recovery_write_failed` | 回復用ファイルを書けなかった警告。pushは続行するため、`persist_state.py` の結果を確認 |
| `state_persistence_failed` | `sent-state-recovery-<run_id>` artifactと最新mainのGUID和集合を確認。古いsnapshotで上書きしない |

`reason` は次の固定値だけです。URLや例外の本文は出しません。

| `reason` | 意味 |
|---|---|
| `http_4xx` / `http_5xx` | 提供側がエラーを返した（`status=` に番号） |
| `timeout` / `dns` / `connect` | 時間切れ、名前解決の失敗、接続の失敗や切断 |
| `tls` | 証明書を検証できない |
| `blocked_address` / `invalid_url` / `redirect_limit` | 非公開の接続先、使えないURL（移動先の欠落を含む）、リダイレクトの回数超過 |
| `too_large` / `unsupported_encoding` / `decode` | サイズ超過、未対応の圧縮形式、壊れた応答 |
| `parse` | RSS/Atomとして解釈できない |
| `guid_invalid` / `entry_invalid` | 保存できないGUID、不正な見出しやリンク |
| `invalid_webhook` / `capacity_limit` / `run_budget_exceeded` | 同じ行のコードと同じ意味 |
| `delivery_unknown` / `delivery_failed` | 投稿されたか不明、投稿の失敗が確定 |
| `unexpected` | 上記以外（200以外の2xxなど） |

失敗時の意味と復旧条件は[ADR 001](docs/adr/001-failure-and-state.md)、検証範囲は[機能別テスト方針](docs/testing-failure-contract.md)を参照してください。
