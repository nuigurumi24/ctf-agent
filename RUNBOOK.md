# 本番運用手順(防衛省サイバーコンテスト U-25)

自律 CTF ソルバーを**本番の CTFd(大会スコアサーバー)**に対して回すための手順。
ローカル動作確認は `README.md` の「ローカルモード」を参照。

> すべて **WSL のシェル**で実行する。Docker はこのプロジェクトのサンドボックスに必須。
> WSL は `wsl -e` の呼び出しごとに distro が落ちて dockerd が止まるため、**起動〜停止は
> 1つの WSL ターミナルを開きっぱなし**にして、その中で実行すること。

---

## 0. 事前準備(大会前に一度だけ)

1. **agy(Antigravity CLI)にサインイン** — Gemini ティア(tier0)が使えること。
   ```bash
   agy        # 初回のみ対話ログイン。トークンは ~/.gemini/antigravity-cli/ に保存
   agy models # gemini-3.8-flash-* が見えればOK
   ```
   > Claude Code 経由なら、プロンプトに `! agy` と打てばこのセッション内でログインを実行できる。

2. **サンドボックスイメージを用意**(未ビルドなら。6〜7GB、時間がかかる)。
   ```bash
   cd <リポジトリ>
   docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .
   docker images | grep ctf-sandbox   # 確認
   ```

3. **`.env` に本番の接続情報を記入**(`.env` は git 管理外)。
   ```ini
   CTFD_URL=https://<大会のCTFd URL>      # 運営メールで確認
   CTFD_TOKEN=ctfd_xxx                     # CTFd の Settings → Access Tokens で発行
   # または CTFD_TOKEN の代わりに:
   # CTFD_USER=<ユーザー名>
   # CTFD_PASS=<パスワード>

   # API キーは空のままでよい(既定構成はサブスク = agy/* + claude-sdk/*)
   ANTHROPIC_API_KEY=
   GEMINI_API_KEY=
   SUBMIT_MODE=first_auto   # 各モデル1回目は自動、2回目以降は承認(既定)
   CTFD_POLL_INTERVAL_S=60  # ポーリング間隔
   ```

4. **Claude Pro / Gemini Pro のクォータ**が十分あること。課金APIは使わない構成。

---

## 1. 大会当日の起動

1. **OpenVPN 接続**(運営配布の設定で大会ネットワークへ)。※VPN 認証は手動。
   ```bash
   sudo openvpn --config <配布された .ovpn>
   ```

2. **接続確認**(トークンのアカウントが**チームに所属**していること = チーム全体の解答検知が効く)。
   ```bash
   curl -s -H "Authorization: Token $CTFD_TOKEN" "$CTFD_URL/api/v1/users/me" | head
   ```

3. **自律ソルバーを起動**(フルコーディネーター。既定で安い順カスケード、1分ポーリング)。
   ```bash
   uv run ctf-solve -v
   ```
   - `--challenge` を付けない = 全問を自動で巡回し、点数の低い問題から起動。
   - 既定モデル階層: `agy/gemini-3.8-flash-medium → claude-sdk/sonnet/high → claude-sdk/opus/high`
   - よく使うオプション:
     - `--max-challenges 2` … 同時に解く問題数(メモリが厳しければ下げる)
     - `--models agy/gemini-3.8-flash-medium` … モデルを絞る(切り分け用)
     - `--skip "Welcome"` … 手を付けない問題名(繰り返し指定可)
   - 起動時に `⚠️ Solve detection: INDIVIDUAL account ...` が出たら**チーム未所属**の警告。
     トークンのアカウントをチームに入れること。

---

## 2. フラグ提出の承認(`first_auto`)

- **各モデルの1回目の提出は自動**で CTFd に送られる。
- **同じモデルの2回目以降は承認待ち**になる(誤答を重ねず次モデルへ切替を人が判断するため)。
- 承認は**別の WSL ターミナル**(同じリポジトリ)で:
  ```bash
  uv run ctf-approve                 # 承認待ちの候補を一覧
  uv run ctf-approve 3 submit        # #3 をエージェントに提出させる
  uv run ctf-approve 3 correct       # 自分で提出して正解だった(消化扱い)
  uv run ctf-approve 3 reject 理由    # 却下(理由はソルバーに伝わる)
  ```

---

## 3. 結果の確認・停止

- **解けた問題の WriteUp** は `writeups/<問題名>.md` に自動生成される。
- 進行ログは `logs/` 以下(`trace-*.jsonl` が各ソルバーの実行トレース)。
- **停止**: ソルバーを起動したターミナルで `Ctrl+C`。

---

## 4. Claude Code(私)に頼む場合

このセッション中なら、以下のように一言で任せられる(セットアップはメモリに記録済み):
- 「本番CTFdに繋いでソルバー回して」→ 起動〜ログ監視まで実行
- 「承認待ちある?」→ 候補を一覧して提示
- 「#3 提出して」/「#3 却下、理由は〜」→ 承認操作を代行
- 「今どこまで解けた?」→ 解答済み・WriteUp を報告

**私が代われないこと**: agy の対話ログイン、OpenVPN 接続、サブスクのクォータ、提出可否の最終判断。

---

## 5. トラブル時

| 症状 | 対処 |
|---|---|
| `Solve detection: INDIVIDUAL account` 警告 | トークンのアカウントをチームに所属させる |
| agy ソルバーが即終了(quota系) | `agy` の再ログイン / Gemini クォータ確認。カスケードは自動で次モデルへ |
| Docker に繋がらない | WSL ターミナルを開き直し、`docker info` が通るまで待つ(dockerd 自動起動) |
| メモリ逼迫で落ちる | `--max-challenges` を下げる / 他アプリを閉じる |
| 提出が承認待ちで止まる | `ctf-approve` で承認、または `SUBMIT_MODE=auto`(全自動)に変更 |
