# 通知失敗・状態保全の機能別テスト方針

## 目的と判定

失敗を成功に見せず、確認済み送信履歴を保全し、未確認の配送を成功扱いしないことを検証します。
元のmain `2f33780a7b8000b226ea01b55c75caaa382b9f94` では既存16件が成功する一方、
先に追加した9件の回帰テストは失敗を再現しました（subtestを含む14 failure / 1 error）。
旧テストで意図的に固定していた破損JSONの空状態fallbackは、fail-closedの期待値へ変更します。

| 機能・リスク | unit | integration / CLI | 合格条件 |
|---|---|---|---|
| 状態読み込み | 欠落、JSON破損、型不正、UTF-8、重複キー、権限エラー | 破損状態で実CLI終了 | 初回以外はfail-closed、元bytes不変、送信0 |
| 原子的保存 | dump/replace失敗と一時ファイル掃除 | 保存不可、2件目成功後のcheckpoint失敗 | 旧stateを保持、追加送信停止、未保存成功件数を報告 |
| 部分失敗 | 成功だけ記録 | HTTP 204/500、実CLI exit、再実行 | exit 1、成功済みを再送せず失敗分だけ再試行 |
| 初回制限 | ブログ最新5件、追加フィードの設定上限、初回失敗後の追加記事 | 2回連続実行 | 前回失敗分が初回制限で消えない |
| レート制限 | 429→成功、429→429、不正待機値 | CLI 429再失敗 | 明示429だけ1回再試行、0〜60秒の有限待機 |
| 配送結果不明 | Timeout/ConnectionError | 429→成功と別記事timeout | 即時再送せず、unknownを報告、成功扱いしない |
| GUID重複・不正記事 | 重複GUID、不正GUID/title | CLIに重複記事 | GUIDごとに1回、他の正常記事は処理可能 |
| 設定とdry-run | 未設定/空白Webhook、明示dry-run | 実__main__経由の両モード | 未設定はexit 1、dry-runは送信/保存0でexit 0 |
| エラー機密性 | feed/HTTP/state/git例外に偽token | CLIのHTTPError/Timeout出力 | 偽token・URL・例外本文をstdout/stderrへ出さない |
| 永続化の競合 | GUID和集合、時刻、未知metadata衝突 | 最新main、fetch後の並行code+state commit、初回欠落と並行削除 | forceなし、両方のGUIDと最新コードを保持 |
| push障害 | ログの秘匿 | 3回拒否、成功後の応答不明、remote破損 | 成功済みを保持、重複commit回避、検証済み回復snapshot |
| Actions契約 | YAML条件の回帰検査 | 同じsuiteをpush/PR CIで実行 | 部分失敗後もpersist、job失敗維持、既存cron/権限維持 |
| 複数フィード移行 | 旧状態、フィード別初回上限、GUID分離 | 旧状態からの実行と再実行 | ブログの履歴を失わず、他フィードのGUIDを独立保存 |
| フィード間の障害分離 | 片方の取得失敗と他方の送信成功 | 複数フィード実行 | 成功分を保存し、全体はexit 1 |
| 複数フィードの永続化 | フィード別GUID和集合と時刻 | 新スキーマのマージunitと既存Git integration | 別フィードの履歴を消さない |
| HTTPエラー機密性 | `requests.Response` のURL・本文に偽token | 複数フィード処理 | stdout/stderrにWebhook URL・記事内容を出さない |
| 接続先の制限（SSRF） | IP・ホスト名・URLの判定表 | 内部アドレス、DNSの応答、リダイレクト先を疑似サーバで観測 | 内部宛てのTCP接続0、名前解決は接続先ごとに1回、6回目のリダイレクトを拒否 |
| TLSとIPの固定 | ライブラリ例外の分類 | 正常・名前不一致・未信頼の証明書、接続後の相手IP | 元のホスト名でSNIと証明書を検証、`tls` は再試行しない |
| プロキシ | - | プロキシ用の環境変数を設定して取得と送信 | プロキシへの接続0 |
| 応答サイズと展開 | 上限の前後1バイト、gzipの連結、壊れた圧縮 | 圧縮爆弾、過大な `Content-Length`、chunked | 上限+1バイトで停止、過大な宣言では本文の読取り0バイト |
| 取得全体の期限 | 期限切れ後の読取り | 低速なヘッダと本文、応答しないIPが複数 | 期限を短縮した条件で、全体の期限内に `timeout` |
| 一時障害の再試行 | 再試行前の予算確認 | 503→200、503→503、404、証明書エラー | 一時障害だけを1回再試行し、固定の `reason` を出す |
| フィード単位のWebhook検証 | 受理・拒否するURLの表 | 1フィードだけ不正なWebhook | 該当フィードは送信0で `invalid_webhook`、他フィードは送信 |
| 表示の無害化 | 制御文字、双方向制御文字、Markdownリンク、文字数 | 実際に送るJSON | `allowed_mentions` が空、偽装リンクが無効 |
| 送信前のGUIDと容量の検査 | GUIDの規則、状態サイズの境界 | 不正GUIDと上限に達したフィードを2回実行 | 送信0で後続は継続、再実行しても重複しない |
| 実行全体の予算 | 419秒時点の待機 | 途中で予算切れ→再実行 | 送信済みを保存してexit 1、再実行で重複0 |
| シンボリックリンク | 読込と保存を別々に検査、FIFO | 状態・設定・サマリをリンクに置換 | リンク先を読み書きせず、送信0で停止 |
| Gitの認証 | askpassが答える方式・ホスト・質問 | Basic認証つき `git http-backend` へのfetchとpush | トークンは許可したホストだけに渡り、gitの引数に0件 |
| 強制終了からの回復 | 最初のgitより前の書込み、書込み失敗 | fetch中にプロセスを強制終了 | 回復ファイルがローカルの状態と一致 |

## 実行

```sh
uv sync --locked --no-dev
uv run --locked --no-dev python -m unittest discover -s tests -v
uv pip check
uv lock --check --offline
git diff --check
```

unitとCLIはHTTP境界をモックにし、socket接続とDNSをブロックします。CLIも同じ遮断を子プロセス内で適用します。
通信の受入テスト（`tests/test_e2e_*.py`）はモックの代わりに `tests/_tls_harness.py` を使います。
これは `openssl` で作る一時証明書のHTTPSサーバと、DNS・接続先をループバックへ置き換える層です。登録していない宛先への接続は失敗します。
Git integrationは一時ディレクトリ内のbare remoteを使い、`GIT_ALLOW_PROTOCOL=file`で
ネットワークprotocolを禁止します。認証の受入テストだけは、ループバックの `git http-backend` へHTTPで接続します。
どちらもsystem/global Git設定を無効にし、実際の認証情報を使いません。
stateはすべて一時領域の合成データです。テストは本番stateを読み書きしません。

## マージ条件

- 同じ最終headに対する全テスト・lock整合・負の検査・独立レビューが成功
- 最新mainの送信済みstate blobをPR差分に含めず、synthetic mergeでも保全
- push/PRはテストだけを起動すること、mainへの通常mergeも通知を即時起動しないことを確認
- 未解決review・失敗check・競合があればマージしない。force push、admin bypass、branch削除を使わない
- マージ後のmainテストCIがterminalになるまで確認

## 未検証と残余リスク

名前解決はOSの呼出しなので、取得全体の期限では中断できません（OSのリゾルバの制限時間に従います）。
本番Discordへの送信、実ネットワーク障害、本番GitHub tokenの権限、artifact実アップロード、
runnerの物理的クラッシュはオフラインsuiteでは検証できません。特に通知workflowの実行は
既存の予定実行に委ね、テスト目的で手動起動しません。監視の緑は本番配信成功の保証ではありません。
