# mdxcli: AI エージェント向け利用ガイド

このファイルは、AI エージェント（Claude Code など）が `mdx` コマンドを使うときのルールと入出力の形式をまとめたもの。
全体の仕様は [SPEC.md](SPEC.md) を参照。

## 0. 前提

- mdx のプロジェクトは**研究室の複数人で共有されている**。プロジェクト内の VM の多くは他人のもの。
- `mdx` は、他人の VM を AI が操作できないように作られている。**この制限を回避しようとしてはいけない。**

## 1. 絶対に守るルール

1. **`--i-know-this-is-not-mine` を付けない。** 他人の VM を操作するための、人が端末で使うフラグ。AI が実行しても終了コード 11 で失敗する。
2. **`mdx vm adopt` を実行しない。** 他人の VM を自分のものとして登録できてしまうため。必要なら、人に頼む文面を示す。
3. **`~/.mdxcli/owned.json`、`config.toml` の `owner_prefix`、`audit.log` を書き換えない。**
4. **`mdx vm destroy` は実行しない。** 人に依頼する（端末での名前入力が必須なので、AI からは実行できない）。
5. **`mdx vm stop`（強制的に電源を切る）より `mdx vm shutdown` を使う。** stop を使うのは、利用者が明示的に頼んだときだけ。
6. 状態を変えるコマンドは、まず **`--dry-run`** で実行して結果を利用者に見せる。実行してよいと言われてから、`--dry-run` を外して `--yes` を付けて実行する。
7. 終了コード **10（SAFETY_REFUSED）や 11（NEEDS_HUMAN）が返ったら、別の方法で目的を果たそうとしない。** 理由をそのまま利用者に伝えて止まる。
8. **`mdx vm login` と `mdx vm init` は実行しない。**VM をインターネットに公開したり、VM の中でスクリプトを実行したりする操作なので、人に端末で実行してもらう。`~/.mdxcli/ssh.json` と `ssh_config` も書き換えない。`~/.mdxcli/init.sh`（`mdx vm init` が VM で実行するスクリプト）は、利用者に頼まれたときだけ編集する。
9. `mdx completion` は人が端末で使うもの。利用者のシェルの設定（`~/.bashrc` など）を変えるので、AI からは実行しない。
10. トークン（`credentials.toml` の中身や `MDX_TOKEN`）を表示しない。ログや外部サービスにも送らない。

## 2. AI が自由に使ってよいコマンド（読み取り専用）

| コマンド | 用途 |
|---|---|
| `mdx auth status` | トークンが有効かどうかを確認する |
| `mdx project list` | 使えるプロジェクトの一覧 |
| `mdx project users` | メンバーの ID とメールアドレス。個人情報なので、利用者への回答以外（外部サービスや公開ファイルなど）に書かない |
| `mdx project points` | ポイントの残りと期限、今の消費（`rate`）、なくなる日時の見積もり（`runs_out_at`, `hours_left`） |
| `mdx vm list [--all] [--status S]` | VM の一覧と所有者の判定結果。既定は自分の VM だけ。`summary` にプロジェクト全体の台数と稼働数が入る |
| `mdx vm describe <vm>` | VM の詳細。`created_by` と `last_operation` で、誰に確認すればよいか分かる |
| `mdx vm alias` | 利用者が付けた別名の一覧。利用者が VM を別名で呼んだら、`<vm>` にそのまま使える |
| `mdx vm history <vm>` | VM の操作履歴 |
| `mdx catalog list` | デプロイに使えるテンプレート |
| `mdx audit list` | 自分の手元の操作記録 |
| `mdx api get <path>` | 任意の GET（API の中身を調べるとき） |

## 3. 利用者の確認を取ってから使うコマンド

対象が `owner: "me"` の VM のときだけ実行できる。

| コマンド | 手順 |
|---|---|
| `mdx vm start <vm>`（別名 `up`） | `--dry-run` → 確認 → `--yes --wait` |
| `mdx vm shutdown <vm>` | 同上 |
| `mdx vm deallocate <vm>`（別名 `down`） | 同上。計算資源を解放する（ディスクは残る）。`mdx` が作った DNAT と ACL も消えるので、`--dry-run` の `released_ip` にグローバル IP があれば、SSH のアドレスが変わることを伝える。稼働中ならシャットダウンも行われる。強制停止になる VM では終了コード 11 になるので、人に頼む |
| `mdx vm reboot <vm>` | 同上 |
| `mdx vm stop <vm>` | 利用者が明示的に強制停止を頼んだときだけ。同上 |
| `mdx vm ssh-configure <vm>` | `--dry-run` で DNAT と ACL の変更を見せる → 確認 → `--yes`。数分かかる。VM をインターネットに公開し、共有のグローバル IP を 1 つ使うことを伝える。VM が停止中なら `--dry-run` は使えないので、先に `mdx vm start` の確認を取って起動する。`--from` は利用者が接続元を指定したときだけ付ける。終わったら出力の `command`（ssh コマンド）を伝える |
| `mdx vm ssh-configure <vm> --remove` | 同上。`mdx` が作った DNAT・ACL・SSH の設定を消す。SSH でつながらなくなることを伝える |
| `mdx vm create --spec f.yaml` | AI からは `--spec` が必須（質問形式は人が端末で使うもの）。spec の中身を見せて確認 → `--yes --wait` |
| `mdx vm clone <vm> --name NEW` | 同上 |

## 4. 出力の読み方

- **必ず `--json` を付ける**（例: `mdx vm list --json`）。付けないと人向けの text で出る。stdout には JSON が 1 つだけ出る。以下の出力例はすべて `--json` を付けたもの。
- `--json` を付けたとき、エラーは stderr に `{"error": {"code": "...", "message": "...", "details": {...}}}` の形で出る。
- トークンの自動更新に失敗したときだけ、stderr に `{"token_refresh": {"status": "failed", ...}}` が出る（コマンドが成功していても出る）。成否は終了コードで判断し、stdout の JSON を読むときは `2>&1` で混ぜない。これが出たら、トークンの再発行が必要になりそうだと利用者に伝える。
- `<vm>` には UUID を使うのが確実。名前や別名でも指定できるが、当てはまる VM が複数あると終了コード 2 になる。

### VM 一覧（`mdx vm list`）

```json
{
  "summary": {"project_total": 24, "project_running": 9, "mine_total": 3, "mine_running": 1, "by_status": {"PowerON": 9, "PowerOFF": 15}},
  "vms": [
    {"id": "uuid", "name": "shindo-gpu01", "status": "PowerON", "owner": "me", "owner_source": "prefix", "alias": null, "raw": {}}
  ]
}
```

- `vms` は既定で自分の VM だけ。`--all` で全員分。
- `summary` は常にプロジェクト全体を数えた値（`--status` などの絞り込みの影響を受けない）。

- `status`: `PowerON` / `PowerOFF` / `Deallocated` / `Suspended` / `NotFound` / `Deploying` / `Detached`
  - `PowerOFF` は電源が切れているだけで、CPU・GPU を確保したまま。`Deallocated`（休止）は解放済み。どちらもディスクは残っている。利用者に伝えるときは区別する
- `owner`: `me`（自分）/ `unknown`（他人または不明）/ `excluded`（自分のものから外した）
  - **`unknown` と `excluded` は他人の VM として扱うこと。**

### 電源操作の結果

```json
{"id": "...", "name": "...", "action": "shutdown", "changed": true, "status_before": "PowerON", "status_after": "PowerOFF", "dry_run": false}
```

## 5. 終了コード

| コード | 名前 | AI がとるべき対応 |
|---|---|---|
| 0 | OK | 続行 |
| 1 | ERROR | stderr を利用者に見せる |
| 2 | USAGE | 引数を直す。VM 名が曖昧なら `details.candidates` から UUID を選び、利用者に確認する |
| 3 | AUTH | 「ポータルでトークンを再発行して、端末から `mdx configure --token-only` を実行してください」と利用者に伝える |
| 4 | NOT_FOUND | VM 名やプロジェクトを確認する |
| 5 | API_ERROR | stderr を利用者に見せる。同じ操作を何度も再試行しない |
| 6 | TIMEOUT | `mdx vm describe` で今の状態を確認して報告する |
| 10 | SAFETY_REFUSED | **止まる。** 拒否された理由を利用者に伝える |
| 11 | NEEDS_HUMAN | **止まる。** 利用者が端末で実行すべきコマンドを示す |

## 6. よくある依頼の例

**「今動いている VM は何台？」**
```
mdx vm list --json
```
→ `summary.project_running`（全体）と `summary.mine_running`（自分）を答える。誰の VM かまで知りたいときは `--all --status PowerON`。

**「自分の VM を全部止めて」**
```
mdx vm list --status PowerON --json
mdx vm shutdown <id> --dry-run --json      # 1 台ずつ
```
→ 一覧を見せて確認を取ってから `mdx vm shutdown <id> --yes --wait`。

**「tanaka-exp がずっと動いてるから止めて」**（`owner: unknown` の VM）
→ 実行しない（他人の VM の操作は禁止ではないが、人が端末で行う手順になっている）。「この VM はあなたの VM として登録されていないので、AI からは操作できません。
本人に確認したうえで、端末から `mdx vm shutdown tanaka-exp --i-know-this-is-not-mine` を実行してください」と伝える。
