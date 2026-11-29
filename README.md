# CTF Agent

Autonomous CTF (Capture The Flag) solver that races multiple AI models against challenges in parallel. Built in a weekend, we used it to solve all 52/52 challenges and win **1st place at BSidesSF 2026 CTF**.

Built by [Veria Labs](https://verialabs.com), founded by members of [.;,;.](https://ctftime.org/team/222911) (smiley), the [#1 US CTF team on CTFTime in 2024 and 2025](https://ctftime.org/stats/2024/US). We build AI agents that find and exploit real security vulnerabilities for large enterprises.

> **知見の蓄積は [`KNOWLEDGE.md`](KNOWLEDGE.md) へ** — 大会を跨いで再利用できるテクニック・つまずき・プロセス教訓。`writeups/`(解けた問題ごとの自動記録)とは別物。

## ブランチ運用

- **`main` = 知識蓄積のトランク**。`KNOWLEDGE.md` と、どの大会でも効く汎用の改善・バグ修正だけを置く。大会固有の設定(モデル構成・接続URL・skipルール等)は置かない。
- **大会ごとに `main` からブランチを切る**: `git switch main && git switch -c <大会名>`(例: `mod-student-ctf`)。大会固有の変更はそのブランチに閉じる。
- **大会後、`main` へ戻すのは「再利用できる学び(`KNOWLEDGE.md` 更新)と汎用バグ修正」だけ**。大会固有のコミットは main にマージしない(必要なコミットだけ cherry-pick、または `KNOWLEDGE.md` に要点を転記)。
- 解けた/解けなかった直後に、再利用できる学びを1〜2行 `KNOWLEDGE.md` に足すのを習慣に。

## 防衛省サイバーコンテスト U-25 学生大会 向け運用(ブランチ `mod-student-ctf`)

2026年11月29日(日)10:00〜18:00、オンライン / Jeopardy 形式 / OpenVPN 接続必須。このブランチは同大会向けに次の点を変更しています。

| 項目 | 内容 |
|---|---|
| モデル | `anthropic/claude-haiku-5-5/medium`、`google/gemini-3-flash-preview`、`anthropic/claude-sonnet-5-5/medium`(`--models` で変更可) |
| コーディネーター | 既定は `none`(LLM を使わない)。点数の低い問題から自動起動し、空きが出たら次の問題へ |
| 予算 | 全体 $20 / 1問 $0.8 で強制停止(実行途中の費用も毎ツール呼び出しで集計) |
| 提出 | 既定は **manual**。フラグ候補はオペレーターの承認なしに CTFd へ送られない |
| 誤答 | 1問あたり全モデル合計 5 回で打ち止め。通信エラー・レート制限は誤答に数えず再提出可 |
| スコープ | プロンプトで「接続情報のホスト以外を攻撃しない」「スコアサーバーに触れない」「DoS しない」を明示 |
| 外部サービス | webhook.site ツールは既定で無効(問題内容の第三者開示を避けるため) |
| VPN 設定を配る問題 | `.ovpn` を含む問題は自動でスキップ(手動で対応) |

### 大会前の確認事項
- **規約に AI 利用の明記はありません。** 「開催中に問題内容や解答を第三者に開示すること」は禁止されています。外部 LLM API に問題文を送ることがこれに当たらないか、事前に運営(mod2627contest_u-25@mssinc.jp)へ確認することを推奨します。
- 運営からの参加要領メールで、提出回数制限・ヒント減点・禁止事項の追加を確認してください。

### セットアップ(WSL)
`/mnt/d/...` 上では起動に数分かかるため、**WSL のホーム以下に clone して使ってください。**
```bash
git clone <this repo> ~/ctf-agent && cd ~/ctf-agent && git switch mod-student-ctf
uv sync
docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .
cp .env.example .env   # CTFD_URL / CTFD_USER / CTFD_PASS / ANTHROPIC_API_KEY / GEMINI_API_KEY を記入
sudo openvpn --config <運営配布の .ovpn>   # 別ターミナルで。コンテナは WSL の経路で問題サーバーへ届く
```
コンテナは最大で「問題数 × モデル数」(既定 4×3=12)個起動します。メモリが足りなければ `--max-challenges` を下げてください。

### 当日の操作
```bash
# 1. ドライラン(提出しない)で接続とログインを確認
uv run ctf-solve --no-submit --max-challenges 1 -v

# 2. 本番(manual 提出)
uv run ctf-solve --skip "Welcome" -v

# 3. 別ターミナルでフラグ候補を確認・承認
uv run ctf-approve                     # 承認待ち一覧
uv run ctf-approve 3 submit            # エージェントに CTFd へ提出させる(結果がソルバーに返る)
uv run ctf-approve 3 correct           # 自分でブラウザから提出して正解だった
uv run ctf-approve 3 reject 形式が違う  # 却下(メモはソルバーに渡る)
```
候補が出ると端末にベルと `=== FLAG CANDIDATE #n ===` が表示され、`logs/candidates.jsonl` にも記録されます。承認待ちのソルバーは待機中で費用はかかりません(30分で期限切れ)。

### 制限事項
- `claude-sdk/*` と `codex/*` のソルバーは、実行途中の予算チェックが効きません(1ターン終了ごと)。このブランチの既定構成では使っていません。
- Sonnet 5.5 は pwn などで安全分類器による拒否(refusal)を返すことがあります。拒否されたソルバーはエラー扱いで止まり、他のモデルが続行します(pydantic-ai がサーバー側 fallback の応答形式に未対応のため、fallback は無効)。
- reCAPTCHA やブラウザ操作が必要な問題、外部からの接続を受ける問題(リバースシェル等)は手動対応が必要です。

## クイックスタート（日本語 / WSL環境）

WSL環境上で、ローカルモードにて自律エージェントの動作確認を行う手順です。

### 1. 事前準備
1. **WSL環境の準備**: WSLを起動し、プロジェクトのルートディレクトリに移動します。

2. **DockerとWSL of 連携**: WSL上で `docker ps` が通ることを確認します。権限エラーが発生する場合は、以下を実行してソケットファイルに権限を付与してください。
   ```bash
   sudo chmod 666 /var/run/docker.sock
   ```
3. **`uv`（パッケージマネージャー）のインストールと同期**:
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source $HOME/.local/bin/env
   uv sync
   ```
4. **サンドボックス用Dockerイメージのビルド**:
   ```bash
   docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .
   ```
5. **APIキーの設定（2通りの方法）**:
   利用するLLMのAPIキーを設定します。以下のいずれかの方法で行ってください。

   * **方法1: `.env` ファイルに記述する（推奨・永続的）**
     プロジェクトのルートに `.env` ファイルを作成し、使用するキーを入力します。
     ```bash
     cp .env.example .env
     ```
     `.env` ファイルを開き、キーを記述します。
     （例: `GEMINI_API_KEY=AIzaSy...`, `OPENAI_API_KEY=sk-...`, `ANTHROPIC_API_KEY=sk-ant-...` 等）
   
   * **方法2: 実行時に直接コマンドラインから渡す（一時的）**
     実行コマンドの前に直接環境変数を記述して渡します（詳細は次のステップを参照）。

### 2. ローカルでのテスト実行方法
ローカルに配置した問題（例: `challenges/test-easy`）に対して、特定のモデルを指定して実行します。APIキーの設定方法に合わせてコマンドを選択してください。

* **方法1: `.env` ファイルを使用する場合**
  ```bash
  uv run ctf-solve --local --challenge challenges/test-easy --models google/gemini-3-flash-preview -v
  ```

* **方法2: コマンドラインで直接APIキーを渡す場合**
  ```bash
  GEMINI_API_KEY="あなたのAPIキー" uv run ctf-solve --local --challenge challenges/test-easy --models google/gemini-3-flash-preview -v
  ```
  *(※OpenAIの場合は `OPENAI_API_KEY="sk-..."`、Anthropicの場合は `ANTHROPIC_API_KEY="sk-..."` に置き換えてください)*
* **注意点**: 
  * スペースを含むディレクトリ名（例: `template copy`）を指定する場合は、`--challenge "challenges/template copy"` のようにダブルクォーテーションで囲んでください。
  * エージェントは大量のAPIリクエストを連続で送信するため、無料枠（Free Tier）のAPIキーではすぐに **429（ RESOURCE_EXHAUSTED）** 等の制限エラーに達する場合があります。その際は有料プラン（従量課金設定）のキーを使用するか、別プロバイダのモデルへの切り替えを検討してください。

## Results

| Competition | Challenges Solved | Result |
|-------------|:-:|--------|
| **BSidesSF 2026** | 52/52 (100%) | **1st place ($1,500)** |

The agent solves challenges across all categories — pwn, rev, crypto, forensics, web, and misc.

## How It Works

A **coordinator** LLM manages the competition while **solver swarms** attack individual challenges. Each swarm runs multiple models simultaneously — the first to find the flag wins.

```
                        +-----------------+
                        |  CTFd Platform  |
                        +--------+--------+
                                 |
                        +--------v--------+
                        |  Poller (5s)    |
                        +--------+--------+
                                 |
                        +--------v--------+
                        | Coordinator LLM |
                        | (Claude/Codex)  |
                        +--------+--------+
                                 |
              +------------------+------------------+
              |                  |                  |
     +--------v--------+ +------v---------+ +------v---------+
     | Swarm:          | | Swarm:         | | Swarm:         |
     | challenge-1     | | challenge-2    | | challenge-N    |
     |                 | |                | |                |
     |  Opus (med)     | |  Opus (med)    | |                |
     |  Opus (max)     | |  Opus (max)    | |     ...        |
     |  GPT-5.4        | |  GPT-5.4       | |                |
     |  GPT-5.4-mini   | |  GPT-5.4-mini  | |                |
     |  GPT-5.3-codex  | |  GPT-5.3-codex | |                |
     +--------+--------+ +--------+-------+ +----------------+
              |                    |
     +--------v--------+  +-------v--------+
     | Docker Sandbox  |  | Docker Sandbox |
     | (isolated)      |  | (isolated)     |
     |                 |  |                |
     | pwntools, r2,   |  | pwntools, r2,  |
     | gdb, python...  |  | gdb, python... |
     +-----------------+  +----------------+
```

Each solver runs in an isolated Docker container with CTF tools pre-installed. Solvers never give up — they keep trying different approaches until the flag is found.

## Quick Start

```bash
# Install
uv sync

# Build sandbox image
docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .

# Configure credentials
cp .env.example .env
# Edit .env with your API keys and CTFd token

# Run against a CTFd instance
uv run ctf-solve \
  --ctfd-url https://ctf.example.com \
  --ctfd-token ctfd_your_token \
  --challenges-dir challenges \
  --max-challenges 10 \
  -v
```

## Coordinator Backends

```bash
# Rule-based coordinator, no LLM cost (default on this branch)
uv run ctf-solve --coordinator none ...

# Claude SDK coordinator
uv run ctf-solve --coordinator claude ...

# Codex coordinator (GPT-5.4 via JSON-RPC)
uv run ctf-solve --coordinator codex ...
```

## Solver Models

Default model lineup (configurable in `backend/models.py`):

| Model | Provider | Notes |
|-------|----------|-------|
| Claude Opus 4.6 (medium) | Claude SDK | Balanced speed/quality |
| Claude Opus 4.6 (max) | Claude SDK | Deep reasoning |
| GPT-5.4 | Codex | Best overall solver |
| GPT-5.4-mini | Codex | Fast, good for easy challenges |
| GPT-5.3-codex | Codex | Reasoning model (xhigh effort) |

## Sandbox Tooling

Each solver gets an isolated Docker container pre-loaded with CTF tools:

| Category | Tools |
|----------|-------|
| **Binary** | radare2, GDB, objdump, binwalk, strings, readelf |
| **Pwn** | pwntools, ROPgadget, angr, unicorn, capstone |
| **Crypto** | SageMath, RsaCtfTool, z3, gmpy2, pycryptodome, cado-nfs |
| **Forensics** | volatility3, Sleuthkit (mmls/fls/icat), foremost, exiftool |
| **Stego** | steghide, stegseek, zsteg, ImageMagick, tesseract OCR |
| **Web** | curl, nmap, Python requests, flask |
| **Misc** | ffmpeg, sox, Pillow, numpy, scipy, PyTorch, podman |

## Features

- **Multi-model racing** — multiple AI models attack each challenge simultaneously
- **Auto-spawn** — new challenges detected and attacked automatically
- **Coordinator LLM** — reads solver traces, crafts targeted technical guidance
- **Cross-solver insights** — findings shared between models via message bus
- **Docker sandboxes** — isolated containers with full CTF tooling
- **Operator messaging** — send hints to running solvers mid-competition

## Configuration

Copy `.env.example` to `.env` and fill in your keys:

```bash
cp .env.example .env
```

```env
CTFD_URL=https://ctf.example.com
CTFD_TOKEN=ctfd_your_token
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...
GEMINI_API_KEY=...
```

All settings can also be passed as environment variables or CLI flags.

## Requirements

- Python 3.14+
- Docker
- API keys for at least one provider (Anthropic, OpenAI, Google)
- `codex` CLI (for Codex solver/coordinator)
- `claude` CLI (bundled with claude-agent-sdk)

## Acknowledgements

- [es3n1n/Eruditus](https://github.com/es3n1n/Eruditus) — CTFd interaction and HTML helpers in `pull_challenges.py`
