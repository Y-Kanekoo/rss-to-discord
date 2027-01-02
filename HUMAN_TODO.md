# HUMAN TODO

- [ ] AGENTS.md の「プロジェクト固有」と README.md の目的・受け入れ条件を記入する #p2 #docs
- [ ] 通知を使う場合だけ Discord Webhook を作成し、実行環境の DISCORD_WEBHOOK_URL に設定する（リポジトリには保存しない） #p3 #discord
- [ ] 通信境界の変更をマージする前に、登録済みの5つの `DISCORD_WEBHOOK_*`（URL・BLOG・RELEASE・ARXIV・VIDEO）が README.md の Webhook 形式に合うか、値を画面やログに出さずに確認する（末尾の `/` は不可） #p1 #discord
- [ ] `youtube-jasst` が 02:55〜07:50 UTC に失敗し続ける件の扱いを決める（現状どおり全体を失敗にするか、提供側の障害として分けるか）。`reason` と `status` の実測値を見て判断する #p2 #ops
- [ ] GitHub Actions の設定で、アクションの SHA 固定を必須にするか検討する（`sha_pinning_required`） #p3 #security
