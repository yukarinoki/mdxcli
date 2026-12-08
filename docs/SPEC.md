# mdxcli 仕様書

mdx I（データ活用社会創成プラットフォーム）の REST API を操作するコマンドラインツール。
awscli と同じように `mdx <対象> <操作> [引数]` の形で使う。

研究室など、1つの mdx プロジェクトを複数人で使う環境を前提にしている。
**他人の VM を誤って止めたり消したりしないこと** を最優先に設計する。

- 対象バージョン: v1〜v3（network 系は v4 で別途定める）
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
- 配布: `pip install` で `mdx` コマンドが入るようにする（`pyproject.toml` の `[project.scripts]`）。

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
| `owned.json` | 0644 | 自分の VM の記録（§4） |
| `audit.log` | 0644 | 操作の記録（JSON Lines、§6） |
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
- API を使ったコマンドの最後に、更新の結果を **stderr** に出す（stdout の結果には混ざらない）。

  | `status` | text の表示 | 意味 |
  |---|---|---|
  | `not_needed` | `Token refresh: not needed (2h 35m left)` | 残りが十分あり、更新しなかった |
  | `refreshed` | `✔ Token refresh: done (2h 59m left)` | 更新して保存した |
  | `failed` | `✘ Token refresh: failed (1h 20m left)` と理由 | 更新に失敗した |
  | `disabled` | `Token refresh: off (2h 35m left)` | 自動更新を止めている |

  `--json` のときは `{"token_refresh": {"status", "error", "token_expires_at", "token_remaining"}}` を 1 行で出す。コマンドがエラーになったときは、エラーの JSON に `token_refresh` を含めて 1 つにまとめる。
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

`<vm>` には UUID か VM 名を書ける。

- UUID の形なら UUID として扱う。
- そうでなければ、対象プロジェクトの VM 一覧から名前が完全一致するものを探す。
  - 0 件: 終了コード 4（見つからない）。
  - 2 件以上: 終了コード 2。候補の UUID を一覧にしてエラーで返す（**曖昧なときに勝手に 1 台を選ばない**）。

### 3.3 出力形式

既定は常に text。設定ファイルや環境変数では変えられない（誰の環境でも同じ結果になるようにするため）。

- 指定なし（text）: **人が読むための表示**。必要な情報だけに絞り、色を付ける。表示は予告なく変わることがあるので、スクリプトや AI は `--json` を使う。
  - 緑は有効・稼働中・成功、黄は処理中・注意、赤は失敗・無効、薄い色は停止中や補足。
  - 一覧は稼働中の VM を先に出す。`PowerON` は `Running`、`PowerOFF` と `Deallocated` は `Stopped` と表示する。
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

（将来: 操作履歴 API に実行者が入っていることが確認できたら、4 の前に「履歴の作成者が自分」の判定を追加する）

### 4.2 `owned.json`

```json
{
  "version": 1,
  "projects": {
    "<project_id>": {
      "owned": {
        "<vm_uuid>": {"name": "shindo-gpu01", "source": "deploy", "added_at": "2026-12-04T13:00:00+09:00"}
      },
      "excluded": {
        "<vm_uuid>": {"name": "shindo-shared", "added_at": "..."}
      }
    }
  }
}
```

- `source` には `deploy` / `clone` / `adopt` のいずれかが入る。
- 記録のキーは UUID にする（VM 名は変わりうるため。名前は表示用）。
- 書き込みは `credentials.toml` と同じく、ロックを取ってから一時ファイル経由で行う。
- このファイルは手元にしかない。別の PC から操作する場合は、そこで `adopt` し直すか、ファイルをコピーする。

---

## 5. 安全レベル

### 5.1 レベルの定義

| レベル | 対象のコマンド | 自分の VM（`me`） | それ以外（`unknown` / `excluded`） |
|---|---|---|---|
| R（読み取り） | list, describe, history, catalog, project, auth status | 実行する | 実行する |
| W（変更） | start, shutdown, stop, reboot | 確認してから実行。`--yes` で確認を省略 | **拒否**（終了コード 10）。§5.3 の手順でだけ実行できる |
| C（作成） | deploy, clone | 確認してから実行。`--yes` で確認を省略 | —（新しい VM は自動で `me` として登録する） |
| D（削除） | destroy | **VM 名を手で入力する確認が必須**。`--yes` は効かない。端末でなければ終了コード 11 | **拒否**（終了コード 10）。§5.3 の手順でだけ実行できる |

### 5.2 追加の安全チェック

- **destroy**: VM の status が停止済み（`PowerOFF` か `Deallocated`）でなければ拒否する（終了コード 10）。先に `mdx vm shutdown` するよう案内する。操作履歴に実行中（`Running`）の処理がある場合も拒否する（停止中でも OVF エクスポートなどが動いていることがあるため）。
- **stop（強制的に電源を切る）**: 確認画面に、保存していないデータが失われる可能性があること、通常は shutdown を使うべきことを表示する（§5.4）。
- **start**: 既に `PowerON` なら何もしないで成功（終了コード 0、`"changed": false`）。shutdown や stop で既に停止済み（`PowerOFF` か `Deallocated`）の場合も同じ。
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

`result` は `ok` / `refused` / `aborted`（確認で No と答えた） / `error` / `dry_run` のいずれか。
トークンは絶対に記録しない。

`mdx audit list [--since 1d] [--vm <vm>]` で記録を見られる。

---

## 7. コマンド一覧

表記: `<必須>` `[任意]`。
API の列は呼び出す mdx REST API。

### 7.1 configure / auth

#### `mdx configure [--profile NAME]`
対話形式で token / project / user / owner_prefix を設定する。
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
    {"id": "uuid", "name": "shindo-gpu01", "status": "PowerON", "owner": "me", "owner_source": "prefix", "raw": {}}
  ]
}
```

- `project_running` は `status == "PowerON"` の数。
- 各 VM の、API が返すその他の項目は `raw` の下にそのまま入れる。
- `--table` のときは表の下に `Project: 9/24 running | Yours: 1/3 running` と表示する。
- text のときも一覧の下に台数と稼働数を出す。

`status` の値: `PowerON` / `PowerOFF` / `Deallocated` / `Suspended` / `NotFound` / `Deploying` / `Detached`（API の値をそのまま使う）。
停止した VM は、数分後に mdx が自動で `Deallocated` にする（履歴では「自動休止」）。

#### `mdx vm describe <vm>`（R）
API: `GET /api/vm/{vm_id}/`
出力: 一覧の項目 + `os_type`, `cpu`, `memory`, `gpu`, `pack_type`, `pack_num`, `service_networks`, `storage_networks`, `hard_disks`, `raw`

#### `mdx vm history <vm> [--limit N]`（R）
API: `GET /api/history/vm/{vm_id}/?page=1&page_size=N`
API のレスポンスをそのまま返す。主な項目: `user_name`（操作した人。自動処理は `System`）, `type`（`仮想マシン起動`、`デプロイ` など）, `start_datetime`, `end_datetime`, `status`（`Running` / `Completed` / `Failed`）。

#### `mdx vm adopt <vm>` / `mdx vm disown <vm>`（ローカルのみ）
`owned.json` に登録する／外す。API は（VM を探すため以外には）呼ばない。
`adopt` は除外リストから外して登録リストに入れる。`disown` は登録リストから外して除外リストに入れる。
`adopt` は端末から実行されたときだけ許可する（AI が勝手に自分の VM にしてしまうのを防ぐため）。端末でなければ終了コード 11。

### 7.4 vm（v2: 電源操作）

すべて §3.5 の共通オプションを使える。成功時の出力:

```json
{"id": "...", "name": "...", "action": "shutdown", "changed": true, "status_before": "PowerON", "status_after": "PowerOFF", "dry_run": false}
```

`--wait` を付けないときは `status_after` を `null` にする（API は 202 を返すだけで、完了を待たないため）。

| コマンド | API | レベル | `--wait` の目標 |
|---|---|---|---|
| `mdx vm start <vm> [--service-level spot\|guarantee]` | `POST /api/vm/{id}/power_on/` ボディ `{"service_level": "spot"}`（既定 spot） | W | `PowerON` |
| `mdx vm shutdown <vm>` | `POST /api/vm/{id}/shutdown/` | W | `PowerOFF` か `Deallocated` |
| `mdx vm stop <vm>` | `POST /api/vm/{id}/power_off/` | W | `PowerOFF` か `Deallocated` |
| `mdx vm reboot <vm>` | `POST /api/vm/{id}/reboot/` | W | `PowerON`（一度 status が変わったのを確認してから） |

`--wait` は `GET /api/vm/{id}/` を 10 秒間隔で確認する。

### 7.5 vm（v3: 作成・削除）

#### `mdx vm deploy --spec <file.yaml> [--name NAME]`（C）
API: `POST /api/vm/deploy/`
spec ファイルの例:

```yaml
vm_name: shindo-gpu01
catalog: <catalog_id>        # mdx catalog list で調べる
template_name: <template>
pack_type: gpu               # gpu | cpu
pack_num: 1
disk_size: 40
os_type: Linux
storage_network: portgroup   # sr-iov | pvrdma | portgroup
network_adapters:
  - adapter_number: 1
    segment: <segment_id>
shared_key: "ssh-ed25519 AAAA..."
power_on: false
```

- `project` は省略すると対象プロジェクトを入れる。
- `vm_name` が `owner_prefix` で始まらない場合は警告を出す（他の人から見て誰の VM か分からなくなるため）。
- 作成に成功したら、`owned.json` に `source: "deploy"` で登録する。VM の UUID は、一覧から名前で探して特定する（`--wait` のとき。付けないときは `pending` に名前だけ仮登録し、次に一覧を取ったときに UUID を埋める）。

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

### 7.9 network（v4、仕様は後で決める）

`mdx network segment list` / `acl list|create|delete` / `dnat list|create|delete` / `global-ip list` を予定している。
ACL や DNAT はプロジェクト全体に影響するため、W レベルより厳しい扱い（D レベル相当）にする予定。

---

## 8. 内部構成（実装の指針）

```
src/mdxcli/
  __init__.py
  __main__.py        # python -m mdxcli
  cli.py             # click のコマンド定義。表示と終了コードの変換だけを担当する
  client.py          # MdxClient: HTTP、認証ヘッダ、401 のときの更新と再試行
  config.py          # 設定と認証情報の読み書き（ロック付き）
  ownership.py       # owned.json と所有者の判定
  safety.py          # 安全レベルの判定、確認プロンプト、TTY の確認
  audit.py           # 監査ログ
  output.py          # json / table の整形
  pretty.py          # text（人向け）の表示
  errors.py          # 例外クラスと終了コードの対応
tests/
```

- 安全チェック（`safety.py`）は、**API を呼ぶ処理の直前で必ず通る**構造にする。コマンドごとにチェックを書くのではなく、変更系の操作は 1 つの関数（例: `guarded_action(level, vm, action_fn)`）を経由させ、そこで所有者の判定 → 安全チェック → 確認 → 監査ログ → 実行の順に処理する。
- テストでは HTTP をモックする（`respx` など）。特に「他人の VM は拒否される」「TTY でなければ 11 になる」「`--yes` が他人の VM と destroy に効かない」を必ずテストする。

## 9. 本物の API での確認状況（2026-12-08）

確認済み:

- [x] 読み取り系のコマンド全部と、トークンの更新
- [x] VM 一覧の各要素に `status` が含まれる
- [x] 操作履歴に実行者（`user_name`）が含まれる。ただし作成の記録が残っていない VM もある

未確認:

- [ ] start / shutdown / stop / reboot / deploy / clone / destroy の実行（偽の API でのテストのみ）
- [ ] トークンの更新を何回も続けられるか（更新できる期間に上限があるか）
- [ ] 操作履歴の「デプロイ」の実行者を、所有者の自動判定に使うか
