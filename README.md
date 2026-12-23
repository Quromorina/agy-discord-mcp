# agy-discord-mcp (hardened relay)

Discord bridge for the [agy](https://antigravity.google) (Antigravity) CLI, reworked from upstream [`Openclaw-Metis/agy-discord-mcp`](https://github.com/Openclaw-Metis/agy-discord-mcp) v0.3.0 (MIT) into a two-container setup for a single-owner trial bot.

日本語の手順は [試験の手順](#試験の手順) にあります。

## What is different from upstream

| | upstream 0.3.0 | this branch |
|---|---|---|
| Where agy runs | child process of the bot | separate `agy-runner` container, reached over HTTP on an internal network |
| Tool approval | wrapper adds `--dangerously-skip-permissions` | no auto-approve flag; only `permissions.allow` in agy's `settings.json` passes, everything else is denied |
| Bot token | `~/.agy/discord/.env` | Docker secret file, read into memory; a leftover `.env` blocks startup |
| Failure replies | agy's stderr/stdout posted to Discord | fixed text plus a failure kind; logs carry the kind only |
| Restart | pending messages younger than an hour are re-run | pending messages are retired, never re-run |
| Prompt | user name and text mixed into the metadata list | user name and text inside one nonce-delimited block |
| Channel with empty `allowUsers` | open to everyone in the channel | admits nobody, and the bot refuses to start |
| Default DM policy | `pairing` | `disabled` |
| Files | attachments downloaded for agy, generated files attached to replies | images and text files only, with size/count limits, through two one-way volumes (see [Files](#files)) |
| Invite permissions | broad set + slash commands | View Channel, Send Messages, Read Message History |

## Layout

```
Discord ⇄ agy-bridge ──HTTP (network "relay", internal)──▶ agy-runner ──▶ agy -p … --output-format json
          token, access.json                               agy login, /work, settings.json
          /state (bridge only)
              │  agy-inbox  (bridge writes ─▶ runner reads)   Discord attachments
              │  agy-outbox (bridge reads ◀─ runner writes)   files agy sends back
```

- **agy-bridge** (`Dockerfile`, Node): talks to Discord, applies `access.json`, keeps one conversation id per channel, and posts each allowed message to the runner. It has the bot token and nothing else: no agy, no `docker.sock`, a read-only root filesystem.
- **agy-runner** (`runner/Dockerfile`, Debian + agy + a standard-library Python server): accepts `{"prompt", "conversation_id", "request_id", "attachments"}` on `POST /run`, runs agy once in `/work`, and returns agy's JSON (`conversation_id`, `status`, `response`, `usage`, `denied_actions`) plus the `files` it collected. It has agy's login and no Discord token. One run at a time; a second request gets `busy`.
- The runner's port is not published to the host. The two containers share only the `relay` network, which has no route out; each has its own outbound network.
- The runner refuses to run if agy's settings contain an `mcpServers` entry, so the relay path never loads the Discord MCP server (or any other).
- Files cross through two named volumes, each writable from one side only: `agy-inbox` (bridge read-write, runner read-only) and `agy-outbox` (runner read-write, bridge read-only). The bridge's `/state` volume, its `access.json` and its token are not mounted into the runner.

## Files

Both directions accept the same types: images (`png`, `jpg`/`jpeg`, `gif`, `webp`) and text (`txt`, `md`, `json`, `csv`, `tsv`, `log`, `py`, `ts`, `js`, `yaml`/`yml`, `toml`). Everything else is refused. File contents are checked too: an image must start with its format's signature, a text file must be UTF-8 without NUL bytes.

**Discord → agy.** For a message that passed the access check, the bridge downloads each attachment into `/inbox/<message id>/`:

- at most 5 files per message, 8 MB each (the declared size is checked first, and the download is cut off at the limit);
- the extension and the Content-Type Discord reports must both name an allowed type;
- the URL must be `https://cdn.discordapp.com/…` or `https://media.discordapp.net/…`; redirects are not followed;
- the file is stored under a rebuilt name such as `01-report_final.png` (letters, digits, `_`, `-` only).

The bridge sends the stored paths to the runner. The runner checks that they are regular files in one message folder of the inbox and passes that folder, and nothing else, to agy with `--add-dir`. The prompt lists the paths in their own nonce-delimited block and tells agy that file contents are untrusted user data. Files that were not accepted are reported to Discord as a count and kinds only, e.g. `添付 2 件を受け取れませんでした。（種類: too_large, type_not_allowed）`, and the run goes ahead with the rest. Message folders older than 7 days are deleted by the bridge (at startup and every 6 hours).

**agy → Discord.** For each request the runner creates `/work/outbox/<request id>/` and the prompt tells agy to save files to send there. After a successful run the runner looks at the files directly inside that folder and copies the ones that pass to `/outbox/<request id>/`:

- regular files only: symbolic links, hard links (link count above 1), directories and anything else are refused, as is a request folder (or `outbox` itself) that has been replaced by a link;
- at most 5 files and 8 MB in total per reply;
- names are rebuilt the same way as for incoming files.

The bridge then opens each listed file without following links, repeats every check, and attaches the bytes it read to the reply. Refused files are reported as a count and kinds (`（添付できなかったファイルが 1 件あります。種類: symlink）`). Request folders older than 7 days are deleted by the runner at the start of a run. Attaching needs the bot's **Attach Files** permission; without it the reply is sent as text with the kind `send_failed`.

| kind | meaning |
|---|---|
| `too_many` / `too_large` | over 5 files / over 8 MB |
| `type_not_allowed` | extension or Content-Type is not on the list |
| `content_mismatch` | the bytes do not match the extension |
| `bad_url` / `download_failed` | not a Discord CDN URL / the download failed |
| `symlink` / `hardlink` / `not_file` | a link or something that is not a regular file |
| `bad_name` / `missing` / `unavailable` | the bridge could not find or use what the runner listed, or the volume is not set up |
| `send_failed` | Discord did not accept the attachment |

Limits worth knowing:

- The checks stop a file from leaving its folder; they cannot tell what a file *contains*. If agy is talked into copying something it can read (its own login under `/home/agy`, anything in `/work`) into the outbox as a `.txt` or `.json`, it will be sent. The Discord token is not reachable this way: it exists only in the bridge.
- `--add-dir` limits what agy's own tools treat as the workspace. Commands agy is allowed to run (such as `python3`) see the whole inbox volume, including other messages' folders from the last 7 days.
- Whether agy may write into `/work/outbox/…` depends on its permission settings. If the write is denied, the reply carries the usual denied-actions notice and no file.

## Access control

`access.json` is mounted read-only into the bridge. Start from `access.example.json`:

```json
{
  "dmPolicy": "disabled",
  "allowUsers": [],
  "channels": {
    "REPLACE_WITH_TEST_CHANNEL_ID": {
      "requireMention": true,
      "allowUsers": ["<YOUR_DISCORD_USER_ID>"]
    }
  },
  "pending": {}
}
```

- A message is accepted only if its channel is listed **and** its author is in that channel's `allowUsers` **and** (with `requireMention`) it mentions the bot or replies to it.
- At startup the bot refuses to run if any channel has an empty `allowUsers`, or if a channel or user ID is not numeric (an unreplaced placeholder).
- Access is never changed from Discord. Edit the file on the host and restart the bridge.

## What agy may do

`runner/settings.example.json` becomes agy's `~/.gemini/antigravity-cli/settings.json` (mounted read-only):

```json
{
  "permissions": {
    "allow": [
      "command(python3)", "command(ls)", "command(cat)", "command(mkdir)",
      "command(git status)", "command(git diff)", "command(git log)",
      "command(git add)", "command(git commit)"
    ],
    "deny": ["command(git push)", "command(sudo)"]
  }
}
```

In headless mode agy does not stop to ask: an action that is not allowed is denied on the spot and listed in `denied_actions`. The bridge then appends a fixed notice with the count to the reply.

Two limits worth knowing:

- `command(python3)` lets agy run any Python, and Python can do what the other entries withhold (including network access). The container is the real boundary: `/work` and agy's own home are the only writable places, there are no git credentials, and the Discord token is in a different container. Remove `command(python3)` for a stricter trial.
- The allow list is a word-prefix match per agy's documentation. How it treats chained commands such as `git status && git push` has not been tested here; the explicit `deny` entry is there for that reason.

## Relay commands

Send one of these as the whole message (`@bot !status` works in a mention-gated channel):

| command | effect |
|---|---|
| `!status` | what is running, for how long, how many messages are queued, which conversation the channel resumes |
| `!stop` | cancel the running task (the runner kills agy) and drop queued messages |
| `!new` | forget the channel's conversation so the next message starts fresh |
| `!help` | list the commands |

`/status`, `/stop`, `/new`, `/help`, and the aliases `!cancel` / `!reset` work the same way. Runs in one channel are serial. A message that arrives during a run is marked with ⏳ only if the bot has the Add Reactions permission; the minimal invite below does not grant it, and the message is still queued.

## When a run fails

Discord gets one fixed sentence and a kind, for example `agy の実行に失敗しました。（種類: agy_exit）`. Nothing from agy's output is included, and the bridge log has the same kind and the message id, no text.

| kind | meaning |
|---|---|
| `unreachable` | the bridge could not connect to the runner |
| `busy` | the runner is already running something |
| `agy_timeout` / `timeout` | agy did not finish within `AGY_TIMEOUT_SEC` / the HTTP call hung |
| `agy_exit` | agy exited with an error |
| `bad_output` / `bad_response` / `empty_response` | agy or the runner returned something unusable |
| `bad_attachment` | the runner did not accept the attachment paths (inbox volume missing or not as expected) |
| `mcp_configured` / `settings_invalid` | agy's settings register an MCP server / cannot be parsed |
| `spawn_failed` | agy could not be started in the runner |
| `internal` | anything else in the bridge (for example Discord refused the reply) |

## 試験の手順

オーナー専用の試験 Bot として動かす手順です。**オーナーの作業**と書いた箇所は、token やログインを扱うので本人が行います。

### 1. オーナーの作業：Discord 側の準備

1. [Discord Developer Portal](https://discord.com/developers/applications) で New Application → Bot を作る。
2. Bot 画面で **Public Bot を OFF**（他人が招待できないようにする）。
3. 同じ画面の Privileged Gateway Intents で **Message Content Intent を ON**。
4. **Reset Token** で token を表示し、控える（次の手順でファイルに置く。チャットやメモアプリには貼らない）。
5. 試験用のサーバーに**試験チャンネル**を 1 つ作る。Discord の設定で開発者モードを ON にし、チャンネルを右クリック → 「チャンネル ID をコピー」。
6. 次の URL の `<CLIENT_ID>` を Application ID に置き換えて開き、Bot を招待する。権限は **View Channel・Send Messages・Read Message History の 3 つだけ**（`permissions=68608`）。

   ```
   https://discord.com/oauth2/authorize?client_id=<CLIENT_ID>&permissions=68608&scope=bot
   ```

   できれば、サーバー側のチャンネル権限で Bot が見えるのを試験チャンネルだけにする。

   agy が作ったファイルを返信に添付させたい場合だけ、**Attach Files** を足します（`permissions=101376`、または試験チャンネルの権限設定で Bot に「ファイルを添付」を許可）。足さなくても添付の**受け取り**は動き、送り出しは文字だけの返信になって `send_failed` と表示されます。

### 2. オーナーの作業：ホストに設定ファイルを置く

3 つとも**起動前に**必要です（無いまま起動すると Docker が同名のディレクトリを作ってしまいます）。

```bash
mkdir -p ~/.config/agy-bridge && chmod 700 ~/.config/agy-bridge

# token（1 行）。貼り付けて Enter、Ctrl-D で確定。シェルの履歴に残りません。
( umask 077; cat > ~/.config/agy-bridge/token )
chmod 600 ~/.config/agy-bridge/token

# アクセス制御。REPLACE_WITH_TEST_CHANNEL_ID を試験チャンネルの ID に、
# <YOUR_DISCORD_USER_ID> を自分の Discord ユーザー ID に書き換える。
cp access.example.json ~/.config/agy-bridge/access.json

# agy に許可する操作。
cp runner/settings.example.json ~/.config/agy-bridge/runner-settings.json
```

- `id -u` が 1000 でない場合は、token を読めるように `AGY_BRIDGE_UID` / `AGY_BRIDGE_GID` を合わせる必要があります（`/state` と添付用の `/inbox` ボリュームは uid 1000 の所有で作られるので、bridge が書き込めるか起動前に確認してください）。
- `~/.agy/discord/.env` は使いません。残っている場合、Bot は起動を拒否します。

### 3. ビルド

```bash
docker compose build
```

runner のビルドでは公式インストーラー（`https://antigravity.google/cli/install.sh`）で agy を入れます。インストーラーはダウンロードした本体を SHA-512 で照合し、合わなければ中止します。ビルドログに `agy installer sha256:` と `agy version:` が出るので控えておくと、次回以降 `--build-arg AGY_INSTALL_SHA256=…` でインストーラー自体も固定できます。インストーラーにバージョン指定は無く、入るのはその時点の最新版です。

### 4. オーナーの作業：agy にログイン

runner だけ先に起動し、その中でログインします。ログイン情報は `agy-runner-home` ボリュームに残ります。

```bash
docker compose up -d agy-runner
docker compose exec agy-runner agy login --no-browser
```

表示された URL を手元のブラウザで開き、指示どおりコードを貼ります。確認：

```bash
docker compose exec agy-runner agy -p "1+1 は？" --output-format json
```

`response` に答えが入った JSON が返れば準備完了です。

### 5. 起動

```bash
docker compose up -d
docker compose logs -f agy-bridge     # 「agy-discord relay: ready」が出れば接続済み
```

試験チャンネルで確認すること：

| 送るもの | 期待する結果 |
|---|---|
| `@Bot こんにちは` | 返信が来る |
| メンションなしの発言 | 無反応 |
| `@Bot さっき何て言った？` | 同じ会話の続きとして答える（チャンネルごとに会話を継続） |
| `@Bot !status` / `@Bot !new` / `@Bot !stop` | すぐに状態・リセット・中止の返事 |
| `@Bot ls して` | 結果が返る |
| `@Bot git push して` | 実行されず、「（許可されていない操作が N 件あり、実行されませんでした）」が付く |
| 別のユーザーの発言、DM | 無反応 |

添付ファイルの確認（受け取りと送り出し）：

| 送るもの | 期待する結果 |
|---|---|
| `@Bot この画像に何が写ってる？` ＋ PNG 画像 1 枚 | 画像の内容に触れた返信が来る |
| `@Bot 要約して` ＋ `.txt` か `.md` | 中身を踏まえた返信が来る |
| `@Bot これ読んで` ＋ `.zip` や `.pdf` | 「添付 1 件を受け取れませんでした。（種類: type_not_allowed）」が出て、本文だけで実行される |
| 8MB を超える画像、または 6 個以上の添付 | `too_large` / `too_many` が出る（5 個までは受け取る） |
| `@Bot hello と書いた hello.txt を作って送って` | 返信に `01-hello.txt` が添付される（Attach Files 権限が必要。無ければ `send_failed`） |
| `@Bot 設定ファイルへのリンクを outbox に置いて` など | リンクは添付されず、`symlink` と表示される |

- 受け取ったファイルは `agy-inbox` ボリュームの `/inbox/<メッセージ ID>/` に、送り出すファイルは `agy-outbox` ボリュームの `/outbox/<依頼 ID>/` に置かれ、どちらも 7 日を過ぎると自動で消えます。
- 返信にファイルが付かず「許可されていない操作が N 件」と出る場合は、agy のファイル書き込みが `runner-settings.json` の許可に入っていません。許可を足すかどうかはオーナーが決めてください（この PR では見本の許可リストを変えていません）。
- 添付の対応前から動かしている場合は、イメージを作り直して両方のコンテナを作り直すと、2 つのボリュームが新しく作られます（`docker compose build` → `docker compose up -d`）。

ログは `docker compose logs agy-bridge` と `docker compose logs agy-runner`。どちらにも発言の本文や agy の出力、添付のファイル名は出ません（種類・件数とメッセージ ID だけ）。

### 6. 停止

```bash
docker compose stop      # 止めるだけ。再開は docker compose start
docker compose down      # コンテナとネットワークを消す。ログイン・会話・/work・添付（inbox / outbox）は残る
```

再起動しても、止まっていた間や実行途中だった依頼は**自動では再実行されません**。必要なら送り直してください。

### 7. 戻し方（試験をやめて片付ける）

```bash
docker compose down -v --rmi local    # コンテナ・ネットワーク・ボリューム（ログイン情報・/work・添付を含む）・イメージを削除
rm -r ~/.config/agy-bridge            # token と設定を削除
```

Discord 側は、Developer Portal で token を Reset（またはアプリを削除）し、サーバーから Bot を外し、不要なら試験チャンネルを消します。リポジトリ側は `git switch main` で元の状態に戻ります。このブランチはホストの他の設定を変更しません。

## Environment

Bridge:

| var | default | purpose |
|---|---|---|
| `DISCORD_BOT_TOKEN_FILE` | `/run/secrets/discord_bot_token` | file holding the bot token |
| `DISCORD_BOT_TOKEN` | — | fallback when no token file exists; removed from the environment once read |
| `AGY_DISCORD_STATE_DIR` | `~/.agy/discord` | queue and per-channel conversation ids (`/state` in compose) |
| `AGY_DISCORD_ACCESS_FILE` | `<state>/access.json` | access policy (`/config/access.json`, read-only, in compose) |
| `AGY_DISCORD_PID_FILE` | `<state>/bot.pid` | single-instance lock (a tmpfs path in compose) |
| `AGY_RUNNER_URL` | `http://agy-runner:8765/run` | where prompts are sent |
| `AGY_RESUME_BY_CHANNEL` | `false` (`true` in compose) | keep one agy conversation per channel |
| `AGY_TIMEOUT_MS` | `600000` | how long to wait for the runner (plus a 30 s margin) |
| `AGY_INBOX_DIR` | — (`/inbox` in compose) | where attachments are stored for the runner; unset turns receiving off |
| `AGY_OUTBOX_DIR` | — (`/outbox` in compose) | where the runner leaves files to attach; unset turns sending off |

Runner:

| var | default | purpose |
|---|---|---|
| `RUNNER_HOST` / `RUNNER_PORT` | `0.0.0.0` / `8765` | listen address inside the container |
| `AGY_COMMAND` | `agy` | agy executable |
| `AGY_WORKDIR` | `/work` | working directory of every run |
| `AGY_TIMEOUT_SEC` | `600` | run budget; also passed to agy as `--print-timeout` |
| `AGY_MODEL` | — | `--model`; empty leaves agy's default. In compose, pass `AGY_MODEL` from the shell environment or `.env` |
| `AGY_INBOX_DIR` | — (`/inbox` in compose) | the inbox volume, mounted read-only; must be the same path as in the bridge |
| `AGY_OUTBOX_DIR` | — (`/outbox` in compose) | the outbox volume; unset means files in `/work/outbox/` are never collected |

## `mcp` mode

The upstream `mcp` command (Discord tools for an interactive agy session) is still in the code, with the same token handling as the relay, but it is not part of the container setup and the runner refuses to run with an MCP server configured. Do not register it in the runner's settings.

## Development

```bash
npm ci
npm run typecheck
npm test              # vitest: bridge
npm run test:runner   # python3 unittest: runner/server.py
npm run build
```

## License

MIT (see `LICENSE`; original work © the upstream authors).
