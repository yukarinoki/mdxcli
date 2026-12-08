# mdxcli 仕様書

mdx I（データ活用社会創成プラットフォーム）の REST API を操作するコマンドラインツール。
awscli と同じように `mdx <対象> <操作> [引数]` の形で使う。

研究室など、1つの mdx プロジェクトを複数人で使う環境を前提にしている。
**他人の VM を誤って止めたり消したりしないこと** を最優先に設計する。

- AI エージェント向けの利用規約・入出力形式は [AI_USAGE.md](AI_USAGE.md) を参照

---

## 1. 前提と方針

### 1.1 mdx REST API の前提

| 項目 | 内容 |
|---|---|
| ベース URL | `https://oprpl.mdx.jp`（設定で変更可） |
| 認証 | `Authorization: JWT <token>` ヘッダ |
| トークン取得 | 利用者がポータルに学認でログインし、右上の「トークン発行」で取得する（CLI からはできない） |
| トークン更新 | `POST /api/refresh/`、ボディ `{"token": "<現在のトークン>"}`、新しい `token` が返る |
| トークン有効期限 | 3 時間（2026-12 に実測）。更新すると、その時点から 3 時間になる。更新しても古いトークンは期限まで使える。期限が切れたらポータルで再発行する |
| ページング | `{count, next, previous, results}`。`page_size` は 100 が上限なので、`next` がなくなるまで全ページを取る |
| 所有者情報 | **VM の情報に作成者や所有者の項目はない**（参照実装 `mdx-rest-client-python` の docstring で確認した範囲）。このため所有者は CLI の側で管理する（§4） |

### 1.2 実装方針

- Python 3.10 以上。NII の `mdx-rest-client-python` は使わず、薄い HTTP クライアントを自前で実装する。
  - 理由: あのライブラリは API 呼び出しのたびにトークンを更新する、待ち時間に `sleep` で止まる、エラーの扱いが粗い、などの癖があるため。
- 依存: `click`（CLI）、`httpx`（HTTP）、`pyyaml`（spec ファイル）、`tomli-w`（設定の書き込み）。標準ライブラリで足りる部分は標準ライブラリを使う。
- 配布: GitHub から `uv tool install`（または `pipx install`）で入れる（`pyproject.toml` の `[project.scripts]`）。

### 1.3 設計の原則

1. **読むだけの操作は自由に、変える操作は慎重に。**
2. **所有者が分からない VM は他人の VM として扱う**（安全側に倒す）。
3. **人が端末から操作していないときは、他人の VM への変更は一切しない。**
4. **状態を変える操作はすべて記録する。**
5. **出力は機械が読めること**（`--json` を付けると JSON で出す。終了コードで結果の種類を区別する）。

---

## 2. 設定と認証情報

### 2.1 ファイル配置

すべて `~/.mdxcli/` に置く（環境変数 `MDX_HOME` で変更できる）。

| ファイル | 権限 | 内容 |
|---|---|---|
| `config.toml` | 0644 | プロファイルごとの設定 |
| `credentials.toml` | **0600** | プロファイルごとのトークン |
| `token` | **0600** | トークンだけを書いた平文ファイル（任意）。`default` プロファイルで `credentials.toml` にトークンがないときに使う |
| `owned.json` | 0644 | 自分の VM の記録（§4）と別名 |
| `ssh.json` | 0600 | VM ごとの SSH の設定と、`mdx` が作った DNAT・ACL の記録（§7.10） |
| `ssh_config` | 0600 | `ssh.json` から作る SSH の設定。手で書き換えても消える |
| `init.sh` | 0600 | `mdx vm init` で実行するスクリプト。自由に書き換えてよい（§7.11） |
| `audit.log` | 0644 | 操作の記録（JSON Lines、§6） |
| `vm_names.json` | 0600 | 最後に見た VM の ID と名前。Tab 補完だけに使う。消しても困らない |
| `completion.bash` / `.zsh` | 0644 | Tab 補完のスクリプト（§7.12） |
| `.lock` | — | 書き込み時の排他ロック用 |

`credentials.toml` の権限が 0600 でない場合は警告を stderr に出す。

### 2.2 `config.toml`

```toml
[default]
endpoint = "https://oprpl.mdx.jp"
project = "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"   # デフォルトのプロジェクト ID
user = "shindo"                                    # 自分の識別名（監査ログと名前規約に使う）
owner_prefix = "shindo-"                           # この接頭辞で始まる VM は自分のものとみなす（研究室の規約: `<ユーザー名>-`）。空文字なら無効
refresh_below_min = 120                            # 残りがこの分数以下になったらトークンを更新する
auto_refresh = true                                # false にすると自動では更新しない
ssh_config = "~/.ssh/config"                       # Include を足す SSH の設定ファイル

[profile.taura-lab]
project = "..."
```

### 2.3 `credentials.toml`

```toml
[default]
token = "eyJ..."
token_saved_at = "2026-12-04T13:00:00+09:00"
```

### 2.4 設定値の優先順位

上ほど優先される。

1. コマンドラインのオプション（`--profile`、`--project`、`--endpoint`）
2. 環境変数（`MDX_PROFILE`、`MDX_PROJECT`、`MDX_ENDPOINT`、`MDX_TOKEN`）
3. `config.toml` / `credentials.toml` の該当プロファイル
4. 組み込みの既定値

`MDX_TOKEN` が指定されたときは、トークンを更新してもファイルには書き戻さない。

### 2.5 トークンの更新

- `auto_refresh = true`（既定）のとき、コマンドを実行する前にトークンの残り時間（JWT の `exp`）を見て、`refresh_below_min` 分（既定 120）以下なら `POST /api/refresh/` を呼び、新しいトークンを `credentials.toml` に保存する。
  - トークンは 3 時間有効なので、使っている間は約 1 時間ごとに更新される。最後に使ってから少なくとも約 2 時間は有効。
  - 更新するのはコマンドを実行したときだけ。裏で延ばし続けることはしない。
  - 更新に失敗しても、今のトークンのままコマンドを続ける。コマンドが成功すれば終了コードは 0 のまま。
  - `auto_refresh = false` のときは、401 が返っても更新しない。
- 更新の結果は、**失敗したときだけ** stderr に出す。更新した、更新が不要だった、自動更新を止めている、のときは何も出さない（残り時間は `mdx auth status` で見る）。
  - text: `✘ Token refresh: failed (1h 20m left)` と理由。
  - `--json`: `{"token_refresh": {"status": "failed", "error", "token_expires_at", "token_remaining"}}` を 1 行で出す。コマンドもエラーになったときは、エラーの JSON に `token_refresh` を含めて 1 つにまとめる。
- API が 401 を返したら、1 回だけ更新してから再試行する。それでも 401 なら終了コード 3（認証エラー）で終わり、「ポータルでトークンを再発行して `mdx configure` してください」と案内する。
- `credentials.toml` には `.lock` で排他ロック（`fcntl.flock`）を取ってから書き込む。一時ファイルに書いてから rename する。複数のコマンドを同時に実行しても壊れないようにするため。

---

## 3. 共通仕様

### 3.1 グローバルオプション

| オプション | 説明 |
|---|---|
| `--profile NAME` | 使うプロファイル |
| `--project ID` | 対象のプロジェクト ID（デフォルトのプロジェクトを上書き） |
| `--json` / `--table` | 出力形式（§3.3）。コマンドの前にも後ろにも書ける |
| `--endpoint URL` | API のベース URL |
| `--no-color` | 色を付けない |
| `--debug` | HTTP のリクエストとレスポンスを stderr に出す（トークンは伏せ字にする） |

### 3.2 VM の指定方法

`<vm>` には UUID、VM 名、自分で付けた別名（`mdx vm alias`）を書ける。

- UUID の形なら UUID として扱う。
- そうでなければ、対象プロジェクトの VM 一覧から名前か別名が完全一致するものを探す。
  - 0 件: 終了コード 4（見つからない）。
  - 2 件以上: 終了コード 2。候補の UUID を一覧にしてエラーで返す（**曖昧なときに勝手に 1 台を選ばない**）。

### 3.3 出力形式

既定は常に text。設定ファイルや環境変数では変えられない（誰の環境でも同じ結果になるようにするため）。

- 指定なし（text）: **人が読むための表示**。必要な情報だけに絞り、色を付ける。表示は予告なく変わることがあるので、スクリプトや AI は `--json` を使う。
  - 緑は有効・稼働中・成功、黄は処理中・注意、赤は失敗・無効、薄い色は停止中や補足。
  - 一覧は稼働中の VM を先に出す。`PowerON` は `● Running`、`PowerOFF` は `◐ Stopped`、`Deallocated` は `○ Deallocated` と表示し、台数も分けて出す（計算資源を解放したかどうかが違うため）。
  - 実行中の処理がある VM には `busy: OVF Export` のように処理の名前を出す。名前はプロジェクトの操作履歴（最新 100 件）から調べ、見つからなければ `busy` とだけ出す。API の進捗（`progress`）は長い処理で 50 のまま変わらないため出さない。
  - 操作の名前は英語で出す（例: `OVFエクスポート` → `OVF Export`）。対応表にないものは API の値をそのまま出す。`--json` と `--table` は常に API の値のまま。
  - UUID は、一覧では同名の VM があるときだけ出す。
  - 端末以外への出力、`--no-color`、環境変数 `NO_COLOR` のときは色を付けない。
- `--table`: 見出し付きの、桁をそろえた表。
- `--json`: stdout に JSON を 1 つだけ出す。API の返り値（`raw`）も含む。

`--json` と `--table` を両方付けるとエラー（終了コード 2）。`mdx api get` は常に JSON で出す。

エラーは**常に stderr** に出す。`--json` のときは次の形にする。

```json
{"error": {"code": "SAFETY_REFUSED", "message": "...", "details": {}}}
```

### 3.4 終了コード

| コード | 名前 | 意味 |
|---|---|---|
| 0 | OK | 成功（`--dry-run` で問題がなかった場合も含む） |
| 1 | ERROR | 想定外のエラー |
| 2 | USAGE | 引数の誤り、VM 名が曖昧 |
| 3 | AUTH | 認証エラー（トークンの再発行が必要。`mdx configure --token-only` を案内する） |
| 4 | NOT_FOUND | VM やプロジェクトが見つからない |
| 5 | API_ERROR | API がエラーを返した（4xx/5xx、401 以外） |
| 6 | TIMEOUT | `--wait` が時間切れになった |
| 10 | SAFETY_REFUSED | 安全チェックで拒否した（他人の VM、電源が入ったままの削除など） |
| 11 | NEEDS_HUMAN | 人による確認が必要だが、端末から実行されていないため中止した |

### 3.5 状態を変えるコマンドに共通するオプション

| オプション | 説明 |
|---|---|
| `--dry-run` | API は呼ばない。所有者判定と安全チェックだけを行い、何をするはずだったかを出力する |
| `--yes` / `-y` | **自分の VM に対する**確認プロンプトを省略する。他人の VM や destroy には効かない |
| `--wait` | 操作が終わる（目的の status になる）まで待つ |
| `--timeout SEC` | `--wait` の上限（既定 600 秒） |
| `--i-know-this-is-not-mine` | 他人の、または所有者不明の VM を操作する（§5.3） |

---

## 4. 所有者の判定

API に所有者の情報がないため、CLI の側で「自分の VM」を判定する。
判定結果は `owner` に入る。値は次の 3 種類。

| `owner` | 意味 |
|---|---|
| `me` | 自分の VM |
| `unknown` | 自分の VM ではない、または判定できない。**他人の VM と同じ扱い** |
| `excluded` | `mdx vm disown` で明示的に自分のものから外した VM |

### 4.1 判定の順序

上から順に調べ、最初に当てはまったもので決める。

1. `owned.json` の除外リストにある → `excluded`
2. `owned.json` の登録リストにある → `me`（`owner_source: "registry"`）
3. VM 名が `owner_prefix` で始まる → `me`（`owner_source: "prefix"`）
4. どれにも当てはまらない → `unknown`

操作履歴には実行者が入っているが、作成の記録が残っていない VM もあるので、判定には使わない。

### 4.2 `owned.json`

```json
{
  "version": 1,
  "projects": {
    "<project_id>": {
      "owned": {
        "<vm_uuid>": {"name": "shindo-gpu01", "source": "create", "added_at": "2026-12-04T13:00:00+09:00"}
      },
      "excluded": {
        "<vm_uuid>": {"name": "shindo-shared", "added_at": "..."}
      },
      "aliases": {"train": "<vm_uuid>"},
      "pending": {}
    }
  }
}
```

- `source` には `create`（以前は `deploy`）/ `clone` / `adopt` のいずれかが入る。
- 記録のキーは UUID にする（VM 名は変わりうるため。名前は表示用）。
- 書き込みは `credentials.toml` と同じく、ロックを取ってから一時ファイル経由で行う。
- このファイルは手元にしかない。別の PC から操作する場合は、そこで `adopt` し直すか、ファイルをコピーする。

---

## 5. 安全レベル

### 5.1 レベルの定義

| レベル | 対象のコマンド | 自分の VM（`me`） | それ以外（`unknown` / `excluded`） |
|---|---|---|---|
| R（読み取り） | list, describe, history, catalog, project, auth status | 実行する | 実行する |
| W（変更） | start, shutdown, stop, deallocate, reboot | 確認してから実行。`--yes` で確認を省略 | **拒否**（終了コード 10）。§5.3 の手順でだけ実行できる |
| C（作成） | create, clone | 確認してから実行。`--yes` で確認を省略 | —（新しい VM は自動で `me` として登録する） |
| D（削除） | destroy | **VM 名を手で入力する確認が必須**。`--yes` は効かない。端末でなければ終了コード 11 | **拒否**（終了コード 10）。§5.3 の手順でだけ実行できる |

### 5.2 追加の安全チェック

- **destroy**: VM の status が停止済み（`PowerOFF` か `Deallocated`）でなければ拒否する（終了コード 10）。先に `mdx vm shutdown` するよう案内する。操作履歴に実行中（`Running`）の処理がある場合も拒否する（停止中でも OVF エクスポートなどが動いていることがあるため）。
- **stop（強制的に電源を切る）**: 確認画面に、保存していないデータが失われる可能性があること、通常は shutdown を使うべきことを表示する（§5.4）。
- **start**: 既に `PowerON` なら何もしないで成功（終了コード 0、`"changed": false`）。shutdown や stop で既に停止済み（`PowerOFF` か `Deallocated`）の場合と、deallocate で既に `Deallocated` の場合も同じ（`mdx` が作った DNAT か ACL が残っていれば、それだけを消す。§7.4）。
- **同じ VM が複数見つかる**などの曖昧さがあるときは、変更系の操作を行わない（§3.2）。

### 5.3 他人の VM を操作する手順（W / D レベル）

他人の VM の操作は完全には禁止しない。止め忘れの VM を止める、本人に頼まれて片付ける、といった場面のための抜け道として、次の**すべて**を満たしたときだけ実行する。

1. `--i-know-this-is-not-mine` を付けている。
2. stdin と stderr がどちらも端末（TTY）である（確認画面は stderr に出すため。stdout を `| jq` などにつないでいても人の操作とみなす）。端末でなければ終了コード 11 で中止する。
3. 確認プロンプトで **VM 名を正確に手で入力した**。
4. 確認プロンプトで**理由を入力した**（空欄は不可）。理由は監査ログに残す。

`--yes` は、このフラグと一緒に使っても効かない。
destroy の場合は、§5.2 のチェック（停止済みで、実行中の処理がないこと）も満たす必要がある。
この手順で実行した操作は、監査ログに `forced_not_mine: true` と理由が残る。

### 5.4 確認画面

確認画面は英語で表示し、`mdx configure` と同じく罫線の枠で囲む（UTF-8 でない端末では `+`、`-`、`|` を使う）。
**VM 名の入力欄は枠の中に置く**。枠の中で入力させるのが難しい端末では、枠のすぐ下に `> ` を付けて入力させる。
VM 名は完全一致のときだけ受け付ける（大文字小文字も区別する）。違っていたら何もせずに中止する（終了コード 0、`result: "aborted"`）。

枠の色と見出しは、操作の危険度で変える。

| 場面 | 見出し | 色 |
|---|---|---|
| 自分の VM の stop / reboot など | `Confirm` | 黄 |
| 自分の VM の destroy | `DELETE VM` | 赤 |
| 他人の VM の W 操作 | `WARNING: NOT YOUR VM` | 赤 |
| 他人の VM の destroy | `DANGER: DELETING SOMEONE ELSE'S VM` | 赤・太字 |

#### 自分の VM の stop（名前の入力は不要。y/N だけ）

```
$ mdx vm stop shindo-gpu01
┌─ Confirm ────────────────────────────────────────────────────┐
│  VM:     shindo-gpu01 (3f2a...)                              │
│  Status: PowerON    Owner: me (prefix)                       │
│                                                              │
│  This will force power off the VM. Unsaved data may be lost. │
│  Use `mdx vm shutdown` for a graceful shutdown.              │
└──────────────────────────────────────────────────────────────┘
Continue? [y/N]:
```

#### 自分の VM の destroy

```
$ mdx vm destroy shindo-old
┌─ DELETE VM ──────────────────────────────────────────────────┐
│  VM:     shindo-old (5b90...)                                │
│  Status: PowerOFF   Owner: me (registry)                     │
│                                                              │
│  The VM and all of its virtual disks will be deleted.        │
│  This cannot be undone.                                      │
│                                                              │
│  Type the VM name to confirm:                                │
│  > shindo-old_                                               │
└──────────────────────────────────────────────────────────────┘
```

#### 他人の VM の shutdown

```
$ mdx vm shutdown tanaka-exp --i-know-this-is-not-mine
┌─ WARNING: NOT YOUR VM ───────────────────────────────────────┐
│  VM:     tanaka-exp (8c1d...)                                │
│  Status: PowerON    Owner: unknown                           │
│                                                              │
│  This VM is not registered as yours. It may belong to        │
│  another lab member. Make sure the owner agrees.             │
│                                                              │
│  Type the VM name to confirm:                                │
│  > tanaka-exp_                                               │
│  Reason (recorded in the audit log):                         │
│  > idle for 3 days, confirmed with owner on Slack_           │
└──────────────────────────────────────────────────────────────┘
```

#### 他人の VM の destroy

```
$ mdx vm destroy tanaka-exp --i-know-this-is-not-mine
┌─ DANGER: DELETING SOMEONE ELSE'S VM ─────────────────────────┐
│  VM:     tanaka-exp (8c1d...)                                │
│  Status: PowerOFF   Owner: unknown                           │
│  Last operations (from history):                             │
│    2026-12-01 10:22  power_off                               │
│    2026-11-28 09:10  power_on                                │
│                                                              │
│  !! This VM is NOT yours.                                    │
│  !! The VM and ALL of its data will be permanently deleted.  │
│  !! This cannot be undone.                                   │
│                                                              │
│  Type the VM name to confirm:                                │
│  > tanaka-exp_                                               │
│  Reason (recorded in the audit log):                         │
│  > _                                                         │
│  Type "delete" to proceed:                                   │
│  > _                                                         │
└──────────────────────────────────────────────────────────────┘
```

- 他人の VM の destroy だけは、VM 名と理由に加えて `delete` の入力も求める（3 段階の確認）。
- 他人の VM を操作するときは、直近の操作履歴（`GET /api/history/vm/{id}/`、最大 3 件）を枠の中に出す。最近使われていないかを確かめる材料にするため。履歴が取れなかった場合は `(history unavailable)` と出して続ける。

---

## 6. 監査ログ

状態を変えるコマンド（W / C / D レベル、`adopt` / `disown` も含む）は、`--dry-run` や拒否されたものも含めて `~/.mdxcli/audit.log` に 1 行ずつ JSON で記録する。

```json
{"ts":"2026-12-04T13:05:12+09:00","user":"shindo","profile":"default","project":"...","command":"vm shutdown","vm_id":"...","vm_name":"shindo-gpu01","owner":"me","owner_source":"prefix","dry_run":false,"forced_not_mine":false,"reason":null,"result":"ok","exit_code":0,"api_status":202}
```

`result` は `ok` / `refused` / `aborted`（確認で No と答えた） / `error` / `dry_run` / `detached`（`vm init` の途中で Ctrl-C を押した）のいずれか。DNAT と ACL の変更も記録する。
トークンは絶対に記録しない。

`mdx audit list [--since 1d] [--vm <vm>]` で記録を見られる。

---

## 7. コマンド一覧

表記: `<必須>` `[任意]`。
API の列は呼び出す mdx REST API。

### 7.1 configure / auth

#### `mdx configure [--profile NAME]`
対話形式で token / project / user / owner_prefix / ssh_config を設定する。最後に、SSH config に `Include` を足すかを聞く（§7.10）。
**画面の文言はすべて英語**にする（エラーメッセージなど、CLI のほかの出力も英語で統一する）。
端末（TTY）からでなければ実行できない（終了コード 11）。スクリプトからは `configure set` を使う。

##### 画面の流れ

```
$ mdx configure

┌────────────────────────────────────────────────────────────────┐
│  mdxcli setup                                                  │
│                                                                │
│  1. Open the mdx user portal and sign in:                      │
│       https://oprpl.mdx.jp/                                    │
│  2. Click your user name at the top right, then "Token".       │
│  3. Press "Show", copy the token and paste it below.           │
│                                                                │
│  No token menu on the portal?                                  │
│    The API may not be enabled for your project. Ask the mdx    │
│    help desk (mdx-help@mdx.jp) to enable API access            │
│    for your project.                                           │
└────────────────────────────────────────────────────────────────┘

Paste your token here (input is hidden): ********
✔ Token is valid.

Select your default project:
  [1] Example Lab (xxxxxxxx-...)
  [2] ...
Project [1]: 1

Your user name (used for VM ownership) [shindo]:
VM name prefix treated as yours [shindo-]:

✔ Saved to ~/.mdxcli/config.toml and ~/.mdxcli/credentials.toml (profile: default)
  Try: mdx vm list
```

- ポータルにトークン発行のメニューが出ない場合に備えて、mdx の問い合わせ窓口にプロジェクトの API 有効化を依頼するよう枠の中で案内する。
- 枠は罫線文字で描く。端末の文字コードが UTF-8 でない場合は `+`、`-`、`|` で描く。
- リンクは `{endpoint}/` を表示する（endpoint を変えている場合はそれに合わせる。ポータルの URL が API と同じホストかは実装時に確認する）。端末が OSC 8 ハイパーリンクに対応していればクリックできるようにする。
- `--open` を付けると、ブラウザでポータルを開く（`webbrowser.open`）。
- トークンは `getpass` で受け取り、画面に表示しない。前後の空白や改行、先頭の `JWT ` は取り除く。
- 受け取ったら `GET /api/project/assigned/` を呼んで有効か確かめる。無効なら `✘ Token is invalid or expired. Please issue a new one on the portal.` と出して、もう一度入力させる（3 回まで）。
- プロジェクトは同じ API の結果から番号で選ばせる。1 件だけなら自動で選び、そのことを表示する。
- user の既定値は OS のユーザー名。owner_prefix の既定値は `<user>-`。
- 既に設定がある場合は、今の値を `[ ]` に既定値として出す。トークンは `Current token: eyJ0***abcd (Enter to keep)` のように一部だけ見せ、Enter だけなら変えない。
- `--token-only` を付けると、トークンの入力だけを行う（再発行したときの更新用）。

##### スクリプト用

`mdx configure set <key> <value>`、`mdx configure get <key>`、`mdx configure list`（`token` は伏せ字で表示）。
`configure set token` は値を stdin から読む（`echo $T | mdx configure set token -`）。コマンドライン引数に書くとシェルの履歴に残るため。

#### `mdx auth status`（R）
トークンを使って `GET /api/project/assigned/` を呼び、有効かどうかを返す。
出力: `valid`, `profile`, `token_source` と次の項目。

| 項目 | 意味 |
|---|---|
| `token_saved_at` | トークンを保存した時刻（`configure` での貼り付け、または更新）。CLI が記録する |
| `token_expires_at` | 有効期限。トークン（JWT）の `exp` から読む |
| `token_remaining` | 残り時間（例: `2h 41m`）。切れていれば `expired` |

時刻は `--json` では ISO 8601、それ以外では `2026-12-08 16:22` の形で出す。text では次のように表示する。

```
✔ Token is valid
  Expires  2026-12-08 16:22  2h 47m left
  Saved    2026-12-08 13:22
  Profile  default
```

無効なら、再発行の手順を stderr に出して終了コード 3 で終わる。

#### `mdx auth refresh`（R 扱い）
`POST /api/refresh/` を呼び、新しいトークンを保存する。

### 7.2 project

#### `mdx project list`（R）
API: `GET /api/project/assigned/`
API は機関ごとに `projects` をまとめて返すので、プロジェクト単位に展開する。
出力の各要素: `id`, `name`, `organization`, `default`, `raw`

#### `mdx project users`（R）
API: `GET /api/user/project/{project_id}/`（全ページ）
出力の各要素: `id`（履歴の `user_name` と同じ値）, `email`, `admin`, `locked`, `auth`。本名は API にない。

メールアドレスは個人情報なので、実行のたびに取得し、手元のファイルや監査ログには保存しない。

#### `mdx project points [--all]`（R）
API: `GET /api/project/{project_id}/point/`（`count` はあるが `next` はない）
出力: `remaining`, `purchased`, `updated_at`（最終集計）, `rate`, `runs_out_at`, `hours_left`, `expires_unused`, `points`（`id`, `purchased`, `used`, `remaining`, `expires_at`, `usable`）
`remaining` と `purchased` は、残りがあって期限内のものだけの合計。`points` も既定ではそれだけを出し、`--all` で全件を出す。

**残り時間の見積もり**（`points.py`）: 今の使い方が続いた場合に、ポイントがなくなる日時と残り時間。

| 資源 | 単価（2026 年度） | 数え方 |
|---|---|---|
| CPU パック | 0.1 ポイント/時間 | 稼働中の VM のパック数 + 起動保証用の予約分 |
| GPU パック | 50 ポイント/時間 | 同上 |
| 仮想ディスク | 0.03 ポイント/GB/日 | プロジェクトへの**割り当て量**（実際の使用量や VM の数ではない） |

- 単価は API から取れないので、[公式の料金表](https://mdx.jp/mdx1/p/guide/charge)の値をコードに書いている。年度が変わったら見直す。
- 割り当て量は `GET /api/project/{project_id}/overview/resource/`、パック数は稼働中の VM の詳細から取る。
- 期限の早いポイントから使う。使い切る前に期限が来る分があれば `expires_unused` を `true` にする。
- 高速内部ストレージ（0.03 ポイント/GB/日）は、割り当て量を取る API が見つかっていないので**含まない**。
- ノード専有プロジェクトは料金の仕組みが違うので見積もらない。見積もれないときは `rate` などを `null` にし、残りポイントだけを出す。

`users` と `points` の API は、ポータルの画面が使っているもの。公式の資料では確認できていないので、予告なく変わる可能性がある。

### 7.3 vm（v1: 読み取り）

#### `mdx vm list [--all] [--status STATUS] [--name-prefix P]`（R）
API: `GET /api/vm/project/{project_id}/`（全ページ）
既定では**自分の VM（`owner == "me"`）だけ**を出す。`--all` を付けるとプロジェクトの全員の VM を出す（読むだけなので制限しない）。
`--status` と `--name-prefix` は、表示する VM を絞り込む。

どちらの場合も、**プロジェクト全体の VM 数と稼働数**を `summary` として必ず出す（`summary` は絞り込みの影響を受けない）。

JSON の出力:

```json
{
  "summary": {
    "project_total": 24,
    "project_running": 9,
    "mine_total": 3,
    "mine_running": 1,
    "by_status": {"PowerON": 9, "PowerOFF": 14, "Deploying": 1}
  },
  "vms": [
    {"id": "uuid", "name": "shindo-gpu01", "status": "PowerON", "owner": "me", "owner_source": "prefix", "alias": null, "raw": {}}
  ]
}
```

- `project_running` は `status == "PowerON"` の数。
- 各 VM の、API が返すその他の項目は `raw` の下にそのまま入れる。
- `--table` のときは表の下に `Project: 9/24 running | Yours: 1/3 running` と表示する。
- text のときも一覧の下に台数と稼働数を出す。

`status` の値: `PowerON` / `PowerOFF` / `Deallocated` / `Suspended` / `NotFound` / `Deploying` / `Detached`（API の値をそのまま使う）。

| `status` | 電源 | CPU・GPU | ディスク |
|---|---|---|---|
| `PowerON` | 入 | 使用中 | あり |
| `PowerOFF` | 切 | **確保したまま** | あり |
| `Deallocated`（休止） | 切 | **解放済み** | あり |

停止したスポット VM は、数分後に mdx が自動で `Deallocated` にする（履歴では「自動休止」）。すぐ解放したいときは `mdx vm deallocate` を使う。

#### `mdx vm describe <vm>`（R）
API: `GET /api/vm/{vm_id}/`
出力: 一覧の項目 + `os_type`, `cpu`, `memory`, `gpu`, `pack_type`, `pack_num`, `service_networks`, `storage_networks`, `hard_disks`, `created_by`, `last_operation`, `raw`
`created_by`（「デプロイ」をした人）と `last_operation`（人による最後の操作）は、直近 100 件の履歴から調べる。形は `{user, email, type, at}`。記録がなければ `null`。所有者の判定（§4）には使わない。

#### `mdx vm history <vm> [--limit N]`（R）
API: `GET /api/history/vm/{vm_id}/?page=1&page_size=N`
API のレスポンスに `user_email` を加えて返す（`System` や一覧にいない人、一覧を取れないときは `null` で、text では ID を出す）。主な項目: `user_name`（操作した人。自動処理は `System`）, `type`（`仮想マシン起動`、`デプロイ` など）, `start_datetime`, `end_datetime`, `status`（`Running` / `Completed` / `Failed`）。

#### `mdx vm adopt <vm>` / `mdx vm disown <vm>`（ローカルのみ）
`owned.json` に登録する／外す。API は（VM を探すため以外には）呼ばない。
`adopt` は除外リストから外して登録リストに入れる。`disown` は登録リストから外して除外リストに入れる。
`adopt` は端末から実行されたときだけ許可する（AI が勝手に自分の VM にしてしまうのを防ぐため）。端末でなければ終了コード 11。

#### `mdx vm alias [<vm> <name>] [--remove]`（ローカルのみ）
自分の VM に、自分だけの名前を付ける。`mdx` で VM 名を指定するところなら、どこでも使える。SSH の設定にも `Host` として書くので、`ssh <name>` でも使える（付けるのは最初の `login` の前でも後でもよい）。引数なしで一覧を出す。

- `owned.json` の `aliases` に保存する。mdx 上の VM 名は変わらない。1 台に 1 つで、付け直すと前の名前は消える。
- 付けられるのは自分の VM だけ。プロジェクト内の VM 名、ほかの別名、利用者の SSH config にある `Host` と同じ名前は付けられない。
- 後から同じ名前の VM が作られたら、どちらか決めずに終了コード 2 で止まる。
- 削除の確認では、別名ではなく本当の VM 名を入力する。

### 7.4 vm（v2: 電源操作）

すべて §3.5 の共通オプションを使える。成功時の出力:

```json
{"id": "...", "name": "...", "action": "shutdown", "changed": true, "status_before": "PowerON", "status_after": "PowerOFF", "dry_run": false}
```

`mdx vm up` は `start`、`mdx vm down` は `deallocate` の別名で、オプションも動作も同じ（監査ログと出力の `action` には元の名前が入る）。

`deallocate` は計算資源だけを解放し、ディスクは残す。稼働中の VM にも使え、mdx が先にシャットダウンする。ただし VM の中で VMware Tools が動いていないと**強制停止**になるので、その場合は `--yes` を付けても人の確認を求める（端末でなければ終了コード 11）。

**`deallocate` は、`mdx` がその VM 用に作った DNAT と ACL も消す**（自分の VM だけ）。プライベート IP は休止して起動し直すと変わることが多く、残すと共有のグローバル IP をふさぐうえ、同じプライベート IP をもらった別の VM を公開してしまうことがあるため。

- 消えるグローバル IP は確認の枠と `--dry-run` に出し、結果は出力の `released_ip` に入れる（消さなかったときは `null`）。削除のリクエストを送るだけで、反映は待たない。
- ログインユーザーと鍵の設定は残す。次の `login` か `ssh-configure` で、空いているグローバル IP を使って作り直す。前と同じアドレスになるとは限らない。
- ポータルで作った DNAT、別の PC の `mdx` で作った DNAT、内容が変わっている DNAT には触らない（§7.10）。
- `shutdown` と `stop` では消さない。そのあと mdx が自動で休止した VM には、もう一度 `down` を実行すると、確認してから DNAT と ACL だけを消す。

`--wait` を付けないときは `status_after` を `null` にする（API は 202 を返すだけで、完了を待たないため）。

| コマンド | API | レベル | `--wait` の目標 |
|---|---|---|---|
| `mdx vm start <vm> [--service-level spot\|guarantee]` | `POST /api/vm/{id}/power_on/` ボディ `{"service_level": "spot"}`（既定 spot） | W | `PowerON` |
| `mdx vm shutdown <vm>` | `POST /api/vm/{id}/shutdown/` | W | `PowerOFF` か `Deallocated` |
| `mdx vm stop <vm>` | `POST /api/vm/{id}/power_off/` | W | `PowerOFF` か `Deallocated` |
| `mdx vm deallocate <vm>` | `POST /api/vm/{id}/deallocate/` | W | `Deallocated` |
| `mdx vm reboot <vm>` | `POST /api/vm/{id}/reboot/` | W | `PowerON`（一度 status が変わったのを確認してから） |

`--wait` は `GET /api/vm/{id}/` を 5 秒間隔で確認する。

待っている間は、stderr が端末のときだけ、動く表示と経過時間、mdx の進み具合（操作履歴の `progress`。ポータルの「20%」と同じ値）を stderr に出す。進み具合の代わりに、IP アドレス待ちでは VM の OS が起動したか（VMware Tools の状態）を出す。DNAT と ACL は `progress` が完了まで 20 のままなので、済んだものに `✔` だけを付ける。端末でなければ何も出さない。

### 7.5 vm（v3: 作成・削除）

#### `mdx vm create [--name NAME] [--spec <file.yaml>]`（C）
API: `POST /api/vm/deploy/`

**端末から実行したときは、設定を順番に質問するのが基本**（`create.py`）。Enter だけで既定値になる。

| 質問 | 既定 | 備考 |
|---|---|---|
| 名前 | — | `owner_prefix` を自動で付ける。既にある名前と、複数台が作られる `[1-3]` の書き方は受け付けない |
| OS | 一番新しい Ubuntu | `mdx catalog list` のテンプレート |
| 種類 | CPU | GPU 必須のテンプレートでは聞かない |
| コア数 / GPU 数 | 4 / 1 | パック数。テンプレートの最低メモリから下限を決める。上限は 1 ノード分（152 / 8） |
| ディスク | テンプレートの最低容量 | 上限はプロジェクトの残り容量 |
| ネットワーク | — | セグメントが 1 つなら聞かない |
| 公開鍵 | `~/.ssh/*.pub` の最初 | 別のファイルも選べる。秘密鍵や公開鍵でないファイルは送らない |
| 作成後すぐ起動するか | する | |
| SSH の準備をするか | する | すぐ起動するときだけ聞く（Linux で、完了を待つ場合）。プロジェクトのグローバル IP を 1 つ使うことを質問に書く |
| `init.sh` を実行するか | する | SSH の準備をすると答え、`init.sh` があるときだけ聞く |

最後に、設定と 1 時間あたりのポイントを枠で見せて確認する。質問はすべて作成前に済ませ、SSH の準備（`vm login` と同じ手順）と `init.sh` の実行は、作成後に続けて行う。途中で失敗しても VM は残り、続け方を案内する。スポット VM、`storage_network: portgroup`、NVLink なしで作る。ほかの設定にしたいときは `--spec` を使う。
質問形式では作成が終わるまで待つ（`--no-wait` で待たない）。`--spec` のときは `--wait` を付けたときだけ待つ。

端末でないとき（AI やスクリプト）は `--spec` が必須で、なければ終了コード 2。以前の名前 `mdx vm deploy` も使えるが、ヘルプには出さない。

spec ファイルの例:

```yaml
vm_name: shindo-test
catalog: <catalog_id>        # mdx catalog list の ID
template_name: <template>    # mdx catalog list の Template
os_type: Linux
pack_type: cpu               # gpu | cpu
pack_num: 3                  # CPU 3 パックで 3 コア・約 4.5 GB
disk_size: 40                # GB
storage_network: portgroup   # sr-iov | pvrdma | portgroup
service_level: spot          # spot | guarantee
network_adapters:
  - adapter_number: 1
    segment: <segment_id>    # mdx api get /api/segment/project/<project_id>/all/
shared_key: "ssh-ed25519 AAAA..."
power_on: false
```

（この構成に `gpu: "0"` を加えたもので、本物の API で作成できることを確認済み。ポータルは通常プロジェクトでは `gpu` を送らず、代わりに `nvlink` を送っているので、質問形式もそれに合わせた）

- `vm_name` に `name-[1-3]` のような範囲を書くと、mdx は複数の VM を作る。この CLI の `--wait` と所有者の登録は 1 台だけの作成を前提にしているので、使わないこと。
- `project` は省略すると対象プロジェクトを入れる。
- `vm_name` が `owner_prefix` で始まらない場合は警告を出す（他の人から見て誰の VM か分からなくなるため）。
- 作成に成功したら、`owned.json` に `source: "create"` で登録する。VM の UUID は、一覧から名前で探して特定する（`--wait` のとき。作成が終わって `Deploying` でなくなるまで待つ。付けないときは `pending` に名前だけ仮登録し、次に一覧を取ったときに UUID を埋める）。

#### `mdx vm clone <vm> --name NEW [--service-level ...] [--pack-type ...] [--pack-num N]`（C）
API: `POST /api/vm/{id}/clone/`
**元の VM は他人のものでもよい**（読み取りだけなので）。作った VM は `source: "clone"` で自分のものとして登録する。

#### `mdx vm destroy <vm>`（D）
API: `POST /api/vm/{id}/destroy/`
§5.1、§5.2 の条件をすべて満たしたときだけ実行する。他人の VM は §5.3 の手順でだけ実行できる。成功したら `owned.json` から外す。

### 7.6 catalog

#### `mdx catalog list`（R）
API: `GET /api/catalog/project/{project_id}/`（全ページ）

### 7.7 audit

#### `mdx audit list [--since DURATION] [--vm <vm>] [--limit N]`（R）
`audit.log` を読んで返す。API は呼ばない。

### 7.8 api（デバッグ用）

#### `mdx api get <path>`（R）
任意のパスに GET を送り、レスポンスをそのまま返す。**GET だけ**に対応する。POST などは実装しない。
API のレスポンスの中身（履歴の項目など）を確かめるために使う。

### 7.9 network（仕様は後で決める）

DNAT と ACL を直接扱うコマンドはまだない。SSH に必要な分は §7.10 で扱う。

### 7.10 vm（SSH）

#### `mdx vm login <vm> [--user U] [--key FILE] [--from ADDRESS]`
1. `mdx` の設定か、利用者が自分で書いた `Host <VM 名>` があり、22 番が応答すれば、そのまま `ssh` を実行する。
2. 応答がなければ、次の順に調べ、足りないものを作る。**`login` では確認を挟まず**、何をするかを表示して進む（つなぎたくて実行しているため）。
   - VM が停止中 → 起動する。起動後、IP アドレスが割り当たるまで待つ
   - DNAT がない → 空いているグローバル IP で作る。空きがなければ何も変えずに終わる
   - ACL で 22 番が通らない → `--from`（既定は**この端末のグローバル IP だけ**）から、その VM への 22 番だけを許可する
3. つながったら、同じ接続ができる `ssh` コマンドを表示して、`ssh` を実行する。表示するのは、`Include` があれば `ssh <名前>`、なければ `ssh -F ~/.mdxcli/ssh_config <名前>`（別名があれば別名）。鍵の間違いなどは `ssh` のエラーをそのまま見せ、DNAT や ACL は変えない。

人が端末で使うためのコマンドで、端末でなければ終了コード 11。

#### `mdx vm ssh-configure <vm> [--user U] [--key FILE] [--from ADDRESS] [--dry-run] [--yes] [--remove]`
上の 2 と同じ準備を、起動と DNAT・ACL の変更の前に確認してから行う。設定を書き、ログインのコマンドを表示する。`--yes` で確認を省略でき、端末でなくても（AI からも）実行できる。変更が必要なのに、端末でもなく `--yes` もなければ、終了コード 11。
利用者の SSH config は `--yes` を付けても勝手に変えない（`Include` を足すかは端末でだけ聞く）。端末でないときに、利用者の SSH config に同じ名前の `Host` があれば、終了コード 11 で止まる。
`--remove` は、その VM 用に `mdx` が作った DNAT、ACL、SSH の設定を消す。

**安全のための決まり**

- 設定するのは**自分の VM だけ**（他人の VM は終了コード 10）。外部に公開する操作なので、変更は人が端末で確認するか、`--yes` を付けたときだけ行う。`login` は人が端末で実行したときだけ。
- 変更・削除するのは `mdx` が作った DNAT と ACL だけ。作ったものの ID と内容を `~/.mdxcli/ssh.json` に記録し、今の内容が記録と違えば（ポータルで別の VM に付け替えたなど）触らない。
- 端末の IP が変わったら新しいルールを作り、`mdx` が作った古いルールは消す。
- すでに誰でも 22 番に接続できるルールがあるときは、ACL を作らず、そのことを表示する。
- `vm deallocate`（`down`）でも、その VM 用に作った DNAT と ACL を消す（§7.4）。
- `vm destroy` が成功したら、`--remove` と同じ片付けをする。消せなかったものは記録に残し、VM を消した後でも `--remove` でやり直せる。
- 変更は監査ログに残す。

**待ち時間**: mdx が DNAT や ACL を反映するには 2〜3 分かかる。作成は、必要なリクエストを**全部送ってから、まとめて 1 回だけ待つ**。VM の起動とは同時にできない（DNAT と ACL に必要な IP アドレスが起動後に決まるため）。その代わり、DNAT が残っている VM への `login` では、前の設定で応答があった時点で待つのをやめてつなぐ。**削除は、リクエストを送ったらすぐ終わる。**

**SSH の設定ファイル**: VM の設定は `~/.mdxcli/ssh_config` に書く。利用者の SSH config には、先頭に `Include` を 1 行足すだけ（ほかは変えない。元のファイルは `config.before-mdxcli` に残す）。
足す前に必ず聞く。聞くのは `mdx configure` と `mdx vm ssh-configure`。`mdx vm login` は `Include` がなくても使える。場所は設定の `ssh_config`（既定 `~/.ssh/config`）。
グローバル IP は VM の間で使い回されるので、ホスト鍵は `HostKeyAlias` で VM ごとに覚える。

**API**: `POST /api/dnat/` と `PUT|DELETE /api/dnat/{id}/`（`pool_address`, `segment`, `dst_address`）、`POST /api/acl/` と `DELETE /api/acl/{id}/`（`segment`, `protocol`, `src_address`, `src_mask`, `src_port`, `dst_address`, `dst_mask`, `dst_port`）、`GET /api/global_ip/project/{project_id}/assignable/`。
端末のグローバル IP は `https://checkip.amazonaws.com` で調べる（`--from` を付けたときと、誰でも接続できるときは使わない）。

### 7.11 vm（初期設定）

#### `mdx vm init <vm> [--script FILE]`
自分で書いたシェルスクリプト（既定は `~/.mdxcli/init.sh`）を、SSH 越しに VM で実行する。**SSH でつながることが前提。** つながらなければ、起動も DNAT・ACL の変更もせず、`mdx vm ssh-configure <vm>` を勧めて終わる（終了コード 1）。

- `init.sh` がなければひな形を書いて中身を見せ、そのまま実行するか聞く（既定は実行しない）。
- `mdx vm create` の質問で頼んだときは、作成、起動、SSH の準備に続けて実行する（§7.5）。
- ログインユーザーの権限で `bash` で実行する。mdx の Ubuntu テンプレートでは `sudo` にパスワードは要らない。質問には答えられない（標準入力は空）。
- 出力は stderr に流し、VM の `~/.mdx-init/log` にも残す（最後の 1 回分）。スクリプトも `~/.mdx-init/script` に残る。
- **接続が切れても、Ctrl-C を押しても、スクリプトは VM で動き続ける。** 切れたときは 3 回までつなぐ。実行ごとの ID で見分けるので、二重には実行しない。前の実行がまだ動いていれば、新しく始めずにそちらの出力を見せる。
- 初めてつなぐ VM のホスト鍵は自動で受け入れる（`StrictHostKeyChecking=accept-new`）。前と違う鍵は拒否する。
- スクリプトが失敗したら終了コード 1。VM はそのまま残る。直してから同じコマンドでやり直せる。
- **自分の VM だけ**（他人の VM は終了コード 10）。人が端末で使うためのコマンドで、端末でなければ終了コード 11。監査ログに残す。

### 7.12 completion（Tab 補完）

#### `mdx completion [bash|zsh|fish] [--print]`
Tab 補完を使えるようにする。シェルを省くと `$SHELL` から決める。スクリプトを `~/.mdxcli/` に置き、`~/.bashrc` か `~/.zshrc` の最後に、それを読み込む 1 行（とコメント 1 行）を足す。fish では `~/.config/fish/completions/mdx.fish` に置くだけ。
変更の前に必ず聞く。端末でなければ終了コード 11。`--print` はスクリプトを表示するだけで、何も変えない。bash は 4.4 以上が必要（macOS に最初から入っている bash は古いので zsh を使う）。

補完するのは、コマンド、オプション、選択肢、ファイル名、VM 名と別名。

- **操作するコマンドでは自分の VM だけ**を出す。`describe`、`history`、`adopt`、`clone` と `audit list --vm` では全員の VM を出す。
- VM 名は `vm_names.json` から出す。`mdx` が一覧を取るたびに書き換え、5 分より古ければ API から取り直す（通信の待ち時間は 2 秒まで。だめなら古い名前を出す）。トークンの更新はしない。
- 候補はそのままコマンドラインに入るので、英数字などの文字と `.` `_` `-` だけの名前に限る（`$(...)` のような VM 名を、シェルに実行させないため）。
- 失敗しても何も表示しない。

---

## 8. 内部構成（実装の指針）

```
src/mdxcli/
  __init__.py
  __main__.py        # python -m mdxcli
  cli.py             # click のコマンド定義。表示と終了コードの変換だけを担当する
  client.py          # MdxClient: HTTP、認証ヘッダ、401 のときの更新と再試行
  config.py          # 設定と認証情報の読み書き（ロック付き）
  completion.py      # Tab 補完
  initvm.py          # 初期設定のスクリプトの実行
  ownership.py       # owned.json と所有者の判定
  safety.py          # 安全レベルの判定、確認プロンプト、TTY の確認
  audit.py           # 監査ログ
  vms.py             # VM の一覧と検索、状態が変わるのを待つ処理
  ui.py              # 枠、入力、待っている間の表示（stderr）
  output.py          # json / table の整形
  pretty.py          # text（人向け）の表示
  ssh.py             # SSH の設定、DNAT、ACL
  create.py          # vm create の質問
  points.py          # ポイントの単価と残り時間の見積もり
  errors.py          # 例外クラスと終了コードの対応
tests/
```

- 安全チェック（`safety.py`）は、**API を呼ぶ処理の直前で必ず通る**構造にする。コマンドごとにチェックを書くのではなく、変更系の操作は 1 つの関数（例: `guarded_action(level, vm, action_fn)`）を経由させ、そこで所有者の判定 → 安全チェック → 確認 → 監査ログ → 実行の順に処理する。
- テストでは HTTP をモックする（`httpx.MockTransport`）。特に「他人の VM は拒否される」「TTY でなければ 11 になる」「`--yes` が他人の VM と destroy に効かない」を必ずテストする。

## 9. 本物の API での確認状況（2026-12-08）

確認済み:

- [x] 読み取り系のコマンド全部と、トークンの更新
- [x] create（`--spec`。当時の名前は deploy）/ start / reboot / shutdown / stop（CPU 3 パックの VM で確認。作成は約 1 分）
- [x] 起動直後は `ipv4_address` に、アドレスではなく「割り当たるまで5分程度かかります」という文が入る
- [x] ユーザー一覧とポイントの取得
- [x] deallocate（稼働中の VM で十数秒）
- [x] `vm login`（DNAT の作成と更新を含む。DNAT の反映は約 2 分半）と `vm init`
- [x] DNAT と ACL の削除（API を直接呼んで確認）
- [x] VM 一覧の各要素に `status` が含まれる
- [x] 操作履歴に実行者（`user_name`）が含まれる。ただし作成の記録が残っていない VM もある

未確認:

- [ ] 質問形式の create（偽の API でのテストのみ）と、GPU の VM の作成
- [ ] ACL の作成と、`ssh-configure --remove` や destroy に伴う DNAT・ACL の片付け（偽の API でのテストのみ）
- [ ] deallocate に伴う DNAT・ACL の片付け（偽の API でのテストのみ）
- [ ] clone と destroy の実行（偽の API でのテスト、または dry-run のみ）
- [ ] トークンの更新を何回も続けられるか（更新できる期間に上限があるか）
