# dataset-shared

Queria データセットリポジトリの共通スクリプト。

各データセットリポが `shared/` に置いて使い、ビルド・デプロイの共通処理を提供する。

## 使い方

各データセットリポで:

```bash
# dataset-shared を shared/ に置く（初回のみ。shared/ は .gitignore に入れる）
git clone https://github.com/queria-io/dataset-shared.git shared

# main に合わせてから、ビルドして Queria に公開する
git -C shared pull
scripts/build.sh
```

submodule だったころに clone したリポジトリでは、`shared/` が古いコミットを指したまま（detached HEAD）残り、`git -C shared pull` が "You are not currently on a branch" で止まる。初回だけ `git -C shared checkout main` してから pull する。

GitHub Actions では、共通の Apply（`sync.yml`）が dataset-shared を `shared/` に checkout する（使うブランチは「どのコミットの dataset-shared で動くか」）。PR で回すビルドなど自前のワークフローで `shared/` を使うときは、checkout の後に置く。

```yaml
      - uses: actions/checkout@v5
      - run: git clone --depth=1 https://github.com/queria-io/dataset-shared.git shared
```

公開先は選ばない。データセットは `tabledoc.yml` の `name`、アカウントはトークンが決める（手元では `FDL_TOKEN` か `queria login`、GitHub Actions では OIDC で取るトークン）。
公開せずに 1 回転させたいときは queria-cli の `tools/rotate.py` をスタンドインに向けて回す
（fdl の `local` ターゲットに相当するものは無い。書き込みは必ず `fdl push` でリモートを経由する）。

## データファイルの書き込み先（fdl のデータセット）

`scripts/build-fdl.sh` は、新しいデータファイルを手元のフォルダに書き、コミットでアップロードします。

### v1 と v2 の並行公開

リポジトリの Actions 変数 `FDL_V2` が `true` のときは、main の Apply で v1 を公開した後に、同じ Parquet を参照する v2 も公開します。`queria-io/places` は `PLACES_FDL_V2` でも有効になります。`POST /api/oidc/github/r2-credentials` がそのリポジトリとデータセットに認証情報を発行する設定が、先に必要です。無いと 403 で v2 の公開が失敗します。書き込みにはその場で取得した 1 時間の一時認証情報を使います。`fdl` は AWS の設定の `credential_process` として `publish_v2.py credentials <データセット>` を呼び、期限が切れる前に取り直します。`directory` で渡したデータセットは 1 つずつ公開します。`city_steps` の Apply では v2 を公開しません。

### v2 のコミットで使うメモリと一時ディスク

FDL CLI 0.55.0 以降では、リモートのデータを含む公開用のコミットに `FDL_SCAN_MEMORY_MIB=3072` を渡します。これは接続ごとの DuckDB バッファの設定です。プロセス全体ではこれより多くのメモリを使います。府省の文書（queria/gov_documents）の約6.6億行の search.page_bigrams では、0.56.0 までは複合主キーの検査に 8192 MiB を割り当てます。0.56.1 以降はメモリ不足時に検査を分割できるため、通常の 3072 MiB を使います。このデータセットの隔離検証とステージングでも同じ上限を使います。メタデータだけの更新や通常のローカルビルドには設定しません。

初回は DuckLake の現行データファイルと削除ファイルの合計サイズを調べます。作業ディレクトリの空き容量が合計サイズに加えてその半分か 4 GiB の大きい方を確保できる場合に、`FDL_SCAN_TEMP_DIR` を指定します。FDL は全ファイルをリモートから取得するときだけ、SHA-256 の計算時に保存したファイルをキー検査とプロファイル生成に再利用します。空き容量が少ない場合やサイズが分からない場合は一時保存を省きます。この場合も DuckDB が作業用のディスクを使うことがあります。

### Python で v2 をビルドする

`tabledoc.yml` がなく `datapackage.json` があるデータセットでは、`FDL_V2` に fdl-cli 0.55.0 の wheel を入れた仮想環境の `bin/fdl` を指定します。`build-v2.sh` が同じ環境で作業用 SQLite カタログを作り、前回のファイルを参照しながら新しいファイルをローカルに書きます。更新前後の行が等しければ既存ファイルを再利用します。データセットの Python 環境には共通処理から旧 CLI を追加しません。個別のスクリプトに旧 API が残る場合は別途移行してください。

ローカルの動作確認では `FDL_V2_STORE` に空の絶対パスを指定し、`FDL_REMOTE` をそのフォルダの `file://` URL（末尾に `/`）にします。認証が必要な読み取りには Actions の OIDC、ローカルでは `QUERIA_TOKEN` または `FDL_TOKEN` を使います。

`fdl.build` の `start`、`same_contents`、`freeze` が使えなければ、作業用カタログを消す前に停止します。v1 と並行公開する場合は従来の処理を維持します。

v2 のテストは専用環境で `"$(dirname "$FDL_V2")/python" -m unittest discover -s tests/native -v` を実行します。テスト用データセットには FDL をインストールせず、一時フォルダへの初回公開、同じ内容の再ビルド、データ更新を確認します。

### FDL のバージョンを変える

[共通設定](scripts/fdl_versions.json) の `default` が公開用のバージョンです。現在は Python 版だけを選択し、 `python_wheels` に、公式リリースの版と SHA-256 を一緒に登録します。Python 版は安定版の `fdl_cli-<version>-py3-none-any.whl` を使い、同じ版を両方に登録すると検査で止まります。特定のリポジトリで先に試す場合は `repositories` の `owner/repo` に `version` を指定します。PR のスキーマ検査も同じバージョンを参照します。認証の検証専用の `staging_check` は実データのビルドと別に指定します。

Python 版の CLI はハッシュ照合後に実行ごとの仮想環境へ入れ、バージョンを照合してから実行パスを渡します。`fdl.build` を含む wheel なら、v2 専用のビルドと公開に同じ仮想環境を使います。スキーマは同じタグの `src/fdl/schemas/v2/` を参照します。

- Python 版の依存は `scripts/fdl-requirements.txt` のバージョンとハッシュで固定します。Python 版のバージョンを変えたら、fdl のリポジトリの同じタグで `uv export --frozen --no-emit-project --no-dev --no-annotate --no-header` を実行し、このファイルを置き換えてください。
- `candidate` は移行先の候補です。FDL 形式の宣言を持つ PR では、公開中のバージョンと移行候補の両方のスキーマを検査します。候補の指定だけでは公開に使うバージョンは変わりません。
- 0.53.0 以降で列の識別子に外部定義が必要な場合、指定がなければ `queria/vocabulary` の 1.2.0 を `fdl:definitions` に追加し、`fdl lock` で解決します。独自の定義元がある場合は宣言に明記してください。公開前に前のバージョンの列の識別子が消えていないか、識別子が実際に解決されたかを確認します。
- 旧形式で `entities: null` のバージョンは、0.51.0 の `repackage` で移せません。既存の公開ファイルを保持し、元の表と列の宣言を含む通常のビルドで新しいコミットを作ります。初回と次回の更新を隔離先で確認してから公開に使うバージョンを切り替えます。
- v1 とその並行公開には [fdl-cli 0.50.2 まで](https://github.com/queria-io/fdl/tree/cli-v0.51.0#readme)を指定します。0.51.0 は PyPI からインストールしても Rust の実行ファイルだけが入ります。
- `python_cli` で v1 のビルド、並行公開、v1 の単体テストに使う Python パッケージ fdl-cli を一括指定します。各リポジトリの uv.lock と異なる場合があります。変更したら `python3 scripts/fdl_versions.py --sync-helpers` で`publish_v2.py` の依存宣言を更新してください。CI で一致を検査します。
- 旧 Actions 変数 `FDL_V2_VERSION` と `FDL_V2_SHA256` が残っている場合は設定と一致する組だけを受け付けます。次にバージョンを変える前に両方の変数を外します。取得や照合に失敗すると、v1 の公開も始めません。
- `repositories` の `parallel`（真偽値）は v1 との並行公開を、`readers`（文字列 `"true"`、`"v1"`、`""`）は読取先を指定します。省略すると従来の Actions 変数を使います。`city_steps` の対象は従来どおり v1 です。
- `GITHUB_REPOSITORY=queria-io/ontology python3 scripts/fdl_versions.py` で選択結果を確認できます。対象ディレクトリで実行してください。通常の Apply はスクリプトの参照先（stable、main、SHARED_REF）の設定を使います。公開用 CLI の既定のバージョンは 0.55.0 です。バージョンの設定を持たない旧 stable は旧コマンドを呼ぶため、移行期間だけ 2b26508 の設定（既定 2.0.0-alpha.8）を使います。stable に設定が入ると、その設定に自動で切り替わります。公開前検査の適用にはスクリプト側も更新が必要です。

Queria の画面・検索・API は、Actions 変数 `FDL_V2_READERS` を `true` にするまで v1 を読みます。`true` にして Apply を実行すると、v2 を公開した後に `POST /api/datasets/<handle>/<name>/publish` へ v2 のコミットの ID を送り、v2 に切り替えます。データが変わっていなくても切り替わります。送信に失敗したらビルドも失敗します。もう一度 Apply を実行すると、同じ ID を送り直します。Queria の応答に `warnings` があれば、警告としてログに出します。ビルドは失敗しません。

v2 に切り替えた後で v1 に戻すときは、`FDL_V2_READERS` を `v1` にして Apply を実行します。v2 を公開する前に main の v1 のバージョンを送るので、v2 の公開に失敗しても v1 に戻ります。

`scripts/build-fdl.sh` が `scripts/publish_v2.py` を呼びます。説明は公開済みの v1 のカタログ（`_tabledoc`）から `scripts/describe_v2.py` が作るので、リポジトリのファイルを v2 の形に書き換える必要はありません。v2 の最新のコミットを検証して親に使い、v2 がまだ無ければ 1.0.0 から始めます。変更がなければ同じコミットを再公開します。親の目録は取得したバイト列のまま保存し、`commit`、`push`、`publish` に同じ `--to remote` を指定します。表の `fdl:files` と `path` を省く形式には、公開済みの目録との一致を確かめてから親の Iceberg カタログを読み込める fdl が必要です。データファイルは R2 に置いたまま、最新のコミットから変わったテーブルだけを `fdl commit --to` が R2 から読み、ハッシュとプロファイルを作ります。ダウンロードするのは、説明（`_tabledoc`）、README などの文書、v2 にまだ無い `asset: true` の列が指すファイルです。DuckLake のカタログの写しを v2 のコミットに残せないときと、読めないテーブルがあってプロファイルか主キーの検査が欠けたときは、公開せずに失敗します。

### データと語彙の依存先

`dependencies` に対応する CLI では、データの入力と列の識別子を定義する語彙を同じ欄に書きます。次は、日付と識別子の定義を別のデータセットから取り込むときの宣言例です。

```json
{
  "dependencies": {
    "dates": "queria/calendar@^1.2.1",
    "vocabulary": "queria/vocabulary@1.2.0"
  }
}
```

共通ビルドは旧 `fdl:dependencies` と `fdl:definitions` を作業用の目録で統合します。同じ別名で異なる指定があると停止します。旧 CLI で新しい宣言を読む場合も停止するため、先に CLI を切り替えてください。ビルドで解決したバージョンとハッシュは一時プロジェクトの `fdl-lock.json` に固定します。説明だけを更新するときは親の依存先を維持します。

`dependencies` を明記するときは語彙も指定してください。従来の宣言に定義元がなく、説明ファイルの列に未定義の識別子があるときは、共通ビルドが `queria/vocabulary` の 1.2.0 を補います。語彙のために dbt の接続は追加しません。旧形式の読み取りに対応する開発版 CLI では、移行後も `queria/vocabulary` の 1.2.0 を固定できます。

公開前に、データセット内で定義されていない識別子を使う列があれば、直接の依存先の固定目録だけを読みます。ハッシュ・データセット ID・コミット ID を照合し、旧名も含めて定義を探します。識別子の定義が見つからないか複数のバージョンや提供元にまたがる場合は停止します。表の所在だけを示す `register` は定義として数えません。

SQL が読んだほかのデータセットのテーブル名は、各表の `dependencies` に文字列の配列で記録します。旧版では `fdl:dependencies`、2.0.0-alpha.9 までは `fdl:upstreams` です。`scripts/upstreams.py` が、`profiles.yml` で ATTACH した data.queria.io のデータセットと、dbt がコンパイルした SQL から求めます。設定は要りません。v2 だけを公開するビルドは、始めたときのバージョンを記録します。v2 で公開していないデータセットと非公開のデータセットは、警告を出して記録から外します。Python のモデルが直接読むテーブルは記録しません。

番号の定義と列の関係は v1 の説明には書けないので、データセットの `v2/` フォルダに置きます。`v2/datapackage.json` に書けるのは、`queria:entities`（旧CLIでは `entities`）と、ほかのデータセットの定義を使うときの参照先（`dependencies`、旧 CLI では `fdl:definitions`）です。参照先は、公開のたびに `fdl lock`（2.0.0-alpha.9 までの fdl では `fdl pin`）でその時点の最新バージョンに固定します。`v2/` の下の `*.fdl.yml` と `*.fdl.md` には、変換した説明に無い項目だけを書きます。同じテーブルの同じ項目を両方に書くと、`fdl commit` が失敗します。書式は [FDL v2 の README](https://github.com/queria-io/fdl/blob/v2/crates/fdl/README.md) にあります。

```yaml
# v2/sales.fdl.yml
table: main.sales
queria:relations:
  - { subject: order_id, property: customer, object: customer_id }
```

Mac でビルドするデータセットも、同じスクリプトで v2 を公開できます。[fdl v2](https://github.com/queria-io/fdl/releases) の Mac 用のバイナリを、`sync.yml` の `FDL_VERSION` と同じバージョンでダウンロードし、`queria login` をしてから、次のように実行します。

```bash
FDL_V2=<fdl v2 のバイナリの絶対パス> scripts/build.sh
```

v2 を公開済みのデータセットで `FDL_V2` を付けずに実行すると、ビルドを始めずに終了します。公開先を認証なしで読んで判定するので、非公開のデータセットでは終了しません。

認証情報は `POST /api/datasets/<handle>/<name>/store-credentials` が発行します。受け取れるのは queria の組織のメンバーだけです。Queria の画面・検索・API も v2 に切り替えるときは、`FDL_V2_READERS=true` を付けます。

公開中の v1 と v2 の最新のバージョンは、次のコマンドで比べます。公開のデータセットだけを、認証なしで読みます。テーブルごとに行数・列と型・データファイルを比べます。v1 だけにある公開のビューと、カタログの中に残っている行も違いとして出します。違いがあれば終了コード 1 を返します。v2 は失効・撤回した版を除き、最新の有効な版の目録を SHA-256 で照合します。ファイル一覧のない表では、表の場所とメタデータの URL が対象の公開先・コミット・表に一致するかも確認します。検査に失敗した場合は終了コード 2 を返します。

```bash
uv run scripts/compare_v2.py places zipcode
```

次のデータセットは v2 の公開が失敗します。

- 公開するビューがある。テーブルに変える
- 128 ビットの整数か `UBIGINT` の列がある。`BIGINT` か `DECIMAL` に変換する
- 1 つの列に同じ言語の説明が 2 つある
- 宣言した主キーの列に空の値があるか、主キーが同じ行が 2 つ以上ある

README・テーブルのガイド・画像と、それらがリンクするファイルも v2 で配布します。`asset: true` の列が指すファイルも配布します。v2 にまだ無いファイルは、v1 の `assets/<sha256>` から取得します。同じデータセットの中でどの表からどの表を作ったかは、v1 のカタログの `table_dependencies` と VIEW の SQL から v2 に渡します。テーブルを作った SQL も、v1 のカタログにあれば渡します。ほかのデータセットへの依存は、まだ渡しません。列の `entity:` に国の付かない名前（`city` など）を書いてあれば、v2 では `jp.city` のように国を付けます。

v2 の失敗は Apply の失敗として通知します。公開済みの v1 はそのまま残ります。再試行は Apply を再実行します。変数を外すと次回から v1 だけを公開します。

### v2 だけの公開

`tabledoc.yml` が無く `datapackage.json` があるデータセットは、`scripts/build-fdl.sh` が v2 だけを公開します。v1 は公開しません。Queria の画面・検索・API は、公開のたびにその v2 のバージョンに切り替わります。`scripts/build.sh`・`main.py`・`profiles.yml`・dbt のモデルは v1 のときのまま使えます。

説明は [FDL v2 の README](https://github.com/queria-io/fdl/blob/v2/crates/fdl/README.md) の書式で、次のファイルに書きます。

| ファイル | 書くもの |
| --- | --- |
| `datapackage.json` | データセットの名前・説明・ライセンス・出典、`entities` |
| `schemas/<スキーマ>.fdl.yml` | スキーマの説明 |
| `models/**/<テーブル>.fdl.yml` | テーブルと列の説明、`relations` |
| `models/**/<テーブル>.fdl.md` | 上と同じ。後ろにテーブルのガイドを書く |
| `semantics/<モデル名>.ossie.yaml` | Apache Ossie のセマンティックモデル（任意） |

公開先と DuckLake カタログの場所は共通ビルドが設定します。リポジトリの `datapackage.json` に書く必要はありません。データセットの UUID は `id` に書きます。従来の `fdl:id` は同じ UUID のまま `id` に移してください。一時目録を作る際も共通ビルドが変換し、両方に異なる値があれば停止します。

説明のないテーブルを一覧に載せない場合は、`scripts/build.sh` で共通ビルドの呼び出し前に `export FDL_HIDE_UNDESCRIBED=1` を指定します。テーブルやスキーマの `hidden` が優先されます。一覧に載せない表もクエリできます。既定値は `0` です。変数を指定しない場合は従来の `"fdl:undescribed": "hidden"` を引き継ぎます。共通ビルドを更新してから同じ変更で変数を指定し、元の設定を削除してください。`fdl config listing` が使える場合は、共通ビルドが作業用の `.fdl/config.json` に設定を渡します。

dbt モデルの説明を取り込む場合は、データセットの `scripts/build.sh` で共通ビルドの呼び出し前に指定します。

```bash
export FDL_DBT_MANIFEST=target/manifest.json
```

コンパイル済み SQL も公開する場合は、変数の値などが含まれないか確認し、`FDL_DBT_SQL=1` を追加で export します。制約を取り込む場合は `FDL_DBT_IMPORT_CONSTRAINTS=1` を export します。環境変数で manifest を指定すると、両方とも既定で無効です。

既定の CLI は 0.55.0 です。移行には 0.56.1 を使います。ローカルの検証では `FDL_V2_STORE` に専用フォルダを指定します。復元情報は `commits/<commit>/recovery.json` に保存されます。0.56 以降では、共通ビルドが公開のたびに `commits/<commit>/metadata.db` も保存します。データの場所を公開 URL にした DuckLake カタログで、データセットの `metadata.db` の URL から読めます。依存先の固定には、`install --help` が `--frozen` に対応していれば `install`、従来の CLI なら `lock` を使います。

同じ URL で公開履歴を引き継ぐ場合、読み取り側は `fdl:version` を持つ旧形式の行をそのまま残し、末尾に `name` でバージョンを表す新形式の行が続く一覧を受け付けます。最初の新形式の行は、失効分を含む旧形式の最大メジャー番号に 1 を足し、マイナーとパッチを 0 にします。たとえば 1.2.1 までの一覧に 2.0.0 が続きます。以降は新形式の昇順に限ります。既存のコミットを指定した場合は元のパスとハッシュで照合します。`scripts/compare_v2.py` は、旧形式では `/rest/v1/config` が指すコミットも照合し、新形式では `/rest/<commit>` だけを使って表を検証します。失効処理中の旧行があれば移行を停止します。

### ローカルで既存の履歴を移行する

既定版以外の仮想環境で試験するときは、例として `FDL_TEST_CLI_VERSION=0.56.1 python -m unittest discover -s tests/native` を実行します。この変数はテストが期待する版だけを変更します。

`host migrate` 対応の開発版 CLI を使います。旧形式の一覧、公開記録（取下げや失効の記録を含む）、有効な目録などを同じローカルフォルダに保存してください。一覧から公開記録を作り直すことはできません。データセットの登録 ID を確認し、移行前の一覧そのものの SHA-256（小文字64桁）と合わせて、初回だけ次のように指定します。

```bash
export FDL_V2=/absolute/path/to/venv/bin/fdl
export FDL_V2_STORE=/absolute/path/to/local-copy
export FDL_REMOTE="file://$FDL_V2_STORE/"
export FDL_MIGRATED_ID="$REGISTERED_ID"
export FDL_MIGRATION_SHA256="$INDEX_SHA256"
scripts/build.sh
```

この段階では保存先を更新しません。既存の表をすべて再構築し、旧版を親コミットに使いません。旧版にあった表の欠落、登録 ID や一覧の不一致、旧記録の欠落があれば停止します。初回の指定がない通常ビルドが旧形式の一覧を自動移行することはありません。

表示された FDL_SOURCE の内容と HEAD を確認し、反映するときだけ次を実行します。作業ディレクトリはデータセットのルートです。

```bash
export FDL_SOURCE=/absolute/path/to/prepared-project
"$(dirname "$FDL_V2")/python" -Es shared/scripts/build_v2.py migrate --commit "$REVIEWED_HEAD" --yes
unset FDL_SOURCE FDL_MIGRATION_SHA256
```

次のビルドでは登録 ID だけを移行の指定として残し、同じ `FDL_V2_STORE` で `scripts/build.sh` を実行します。復旧情報・履歴・有効な目録を照合して最新版から再開します。入力や説明が変わらなければ版番号を維持します。途中で中断した場合は失敗時に表示される一時プロジェクトを保存し、同じ HEAD と初回の ID・SHA-256 で上記の `migrate` を再実行してください。すでに版を予約している場合は `host repair` で復旧できます。別の書き手と同時に実行しないでください。

この CLI では共通ビルドが表の表示設定を `queria:hidden`、同じデータセット内の依存先を `queria:dependsOn` に記録します。SQL は明示した場合だけ `queria:sql` に記録します。プロファイルは `--profile` で生成します。dbt からの制約の自動取り込みには対応していないため、指定がある場合は停止します。ステージングへの転送には従来の形式を使ってください。

従来の dbt 設定に対応した CLI で `fdl config` が使える場合は、ビルド用の一時ディレクトリ内で `.fdl/config.json` に公開先・DuckLake・dbt の設定を渡します。旧 CLI では一時ディレクトリの目録に限り従来の設定を渡します。既存のリポジトリに `fdl:dbt` があり、環境変数で manifest を指定していない場合はその設定を引き継ぎます。共通ビルドを更新してから、上記の環境変数に移してください。ビルドはリポジトリの宣言を書き換えません。

main の通常の Apply は `datapackage.json` があり `tabledoc.yml` がない対象に v2 を自動で用意します。ビルドは最新の v2 のバージョンから始まり、変わったテーブルのデータファイルだけを送ります。行が最新のバージョンと同じときは、説明だけの新しいバージョンになります。main への push で説明か `.github/` だけが変わったときは、ビルドを実行せずに説明を公開します。

### Queria の移行後に Sync を再開する

対象は `datapackage.json` から v2 だけを作るデータセットです。複数の対象を持つリポジトリでは、次節のディレクトリ別の指定を使います。

1. 読み取り側と依存元を混在履歴に対応させます。旧版の書き手を止め、書き込み権限を解除します。移行担当には履歴の読み取り、`releases/` の LIST、排他制御と書き込みの権限が必要です。公開 URL と登録時の FDL ID を照合します。
2. リモートではローカル用の `FDL_V2_STORE` と `FDL_REMOTE` を解除し、保存した旧一覧の SHA-256 と登録 ID を使って上の検査を行います。旧バージョンとの全表・行・添付・説明・依存先の比較は別途行ってください。反映には明示した HEAD が必要です。反映時に公開した版が最新であることを確認してから Queria に登録します。
3. 旧バージョン、新しい固定バージョン、最新バージョンの照合が済むまで検査した作業ディレクトリを保存します。登録だけが失敗した場合も同じ HEAD で再試行できます。次のバージョンの公開後は古いコミットを再登録しません。
4. 対応する共通スクリプトと検証済みの CLI を選びます。単一対象の Sync にはリポジトリ変数 `FDL_MIGRATED_ID` だけを追加します。移行済みの対象には `migration` で指定した CLI 0.56.1 を使い、指定がない場合は従来の CLIを使います。初回用の SHA-256 と作業ディレクトリは渡しません。旧バージョンだけの一覧、ID 不一致、移行記録の欠落があれば停止します。既定の 0.55.0 は混在履歴に使えません。

#### 同じリポジトリで移行済みと未移行のデータセットを作る

各データセットの初回移行と登録を個別に済ませてから、リポジトリ直下の `.github/fdl-migrations.json` に移行済みのディレクトリと登録 FDL ID を記載します。ID は公開済みの宣言と照合します。以下は架空の例です。

```json
{
  "cities/example": "01912345-6789-7890-aaaa-012345678901",
  "themes/sample": "01912345-6789-7890-aaaa-012345678902"
}
```

- ルートは `.` です。`directory` と `working_directory` のどちらもリポジトリ直下からの相対パスで指定します。リポジトリ変数 `FDL_MIGRATED_ID` と併用しません。
- 通常の main の Sync が対象です。旧 `city_steps`、移行済みの対象での `tabledoc.yml`、重複 ID、宣言との不一致は停止します。
- 共通スクリプトの `fdl_versions.json` に、配布された移行用の CLIを `migration`、その wheel の検証済み SHA-256 を `python_wheels` に登録する必要があります。未設定なら対象を含むグループはビルド前に停止します。共通の依存ファイルで両方の wheel が動くことも確認してください。
- 指定した対象は別の仮想環境の CLI を使い、新規作成は行いません。未指定の対象では従来の CLI と新規作成の設定を保ちます。すべての切り替えが済むまで、旧 CLI の既定値を変更しないでください。
- 実際の切り替えでは、対応した Sync ワークフローと共通スクリプトを先に用意します。旧書き手を停止したまま初回移行と設定の反映を済ませます。旧 CLI に戻すために移行済みの項目を削除しないでください。

### Apache Ossie のモデルを登録する

Queria ではデータセットのルートから見て `semantics/<モデル名>.ossie.yaml` に置くことを推奨します。FDL は配置を制限しません。1 ファイルに 1 モデルを書き、名前付きファイルの公開に対応した FDL で、各ファイルを `datapackage.json` の `resources` に登録します。

```json
{
  "resources": [
    { "name": "metrics", "path": "semantics/edinet.ossie.yaml" }
  ]
}
```

`name` は利用者が指定する論理名です。ファイルを移動するときは `name` を保ち、`path` を更新します。モデルが複数ある場合は、それぞれ異なる論理名で登録します。

### 実体の定義を公開前に検査する

新しい CLI では `datapackage.json` にパッケージ全体の定義だけを置きます。表と列の宣言は `*.fdl.yml` または `*.fdl.md` の先頭に書きます。

```yaml
table: main.countries
primary_key: [country_code]
queria:register:
  column: country_code
  label: country_name
columns:
  - name: country_code
    rdfType: https://schema.org/Country
  - name: country_name
    title: 国名
```

`rdfType` は列の値が指す対象のクラス URI です。国と地域を含む従来の `country` は `https://queria.io/ns#country` に移します。例のように国だけを含む場合は `https://schema.org/Country` を明示できます。市区町村は `https://queria.io/ns#jp.city` を使います。同じクラスでもコードの桁や有効な時期が違う場合があります。単純に値を結合できるとは限りません。名称列に型を付ける場合は `queria:form: name` を併記してください。名称列は識別子として扱いません。

`queria:register` はコードから名前を引くための表を示します。外部キーや一意性は保証しません。年度ごとに名前が変わる場合は利用側で年度も指定します。`queria:relations` の両端と台帳のコードには識別子列を指定してください。共通ビルドは公開前に列を検査し、外部のクラス URI を直接取得しません。

旧 `entities`、`register`、`entity`、`form`、`relations` は対応する CLI の作業用コピーでのみ変換します。旧 CLI に新しい列宣言を渡すことはできません。

共通の Check は PR のマージ結果とベースを比較します。独自の CI では、PR のマージコミットを親まで取得し、`uv run --no-project --with pyyaml python shared/scripts/check_entities.py --base "$BASE_SHA" dataset/datapackage.json` のように対象ファイルを渡してください。

v2 の公開処理では、コミット後、push 前に、今回の宣言と直前の公開バージョンの両方を生成した目録と比べます。初回は宣言だけを使います。実体名、言語別の題・説明・別名、旧名、パターン、登録簿の有無を検査します。文章の変更は許容します。別名の一部だけの削除や意味の違いは判定しません。意図的に定義を廃止する場合も止まるため、参照元の移行を確認し、検査の変更を別途レビューしてください。並行公開では v1 はこの検査より先に公開されます。

公開せずに試すときは、公開済みのバージョンを 2.0.0-alpha.9 までの fdl で手元のフォルダに写し、そのフォルダを公開先にします。

```bash
fdl mirror https://data.queria.io/datasets/queria/<名前>/ /tmp/store
FDL_V2=<fdl v2 のバイナリの絶対パス> FDL_V2_STORE=/tmp/store scripts/build.sh
```

v1 のときと次の点が違います。

- `FDL_CHANGED_ONLY` は使わない。既定では全モデルを作り直す
- `save_minutes` を渡しても、ビルドの途中では保存しない
- `push_version`（保存だけやり直す）は使えない。もう一度 Apply を実行する
- `city_steps` の Apply では使えない

### 入力ファイルと SQL による dbt の差分ビルド

Python 版 FDL v2 で、入力がローカルファイルに確定し、モデル間の依存を
`ref()` で宣言したデータセット向けです。Calendar と Ontology のように
`main.py` で入力を生成してから、dbt の実行前に次の関数を呼びます。

```python
from shared.scripts.dbt_select import selection

selected = selection({"raw_holidays": Path(".queria/holidays.csv"),
                      "raw_kyureki": Path(".queria/kyureki.csv")})
```

- `None` なら従来通り全件、空リストならモデルの構築だけを省きます。
  それ以外は `dbtRunner` に `["run", "--select", *selected]` を渡します。
  `raw_holidays+` なら祝日を読むモデルとその下流が対象です。dbt を起動した場合はテストと docs を全件実行します。
- ローカルでは作業ツリー外の永続ディレクトリを `FDL_DBT_STATE_DIR` に指定して
  `scripts/build.sh` を実行します。通常の Sync ではリポジトリ変数
  `FDL_DBT_SELECTIVE=true` で Actions のキャッシュを使います。複数ディレクトリや
  city_steps は対象外です。変数を外すと全件ビルドに戻ります。
- キャッシュに保存するのはファイル名と SHA-256、公開に成功した FDL コミットです。
  親コミットの不一致、初回、キャッシュの欠落、モデルの追加・削除、マクロや
  dbt 設定、uv.lock の変更、`FDL_ALLOW_EMPTY=1` の場合は全件を構築します。
- 1 モデルにつき 1 SQL ファイルとし、全ての `raw_*` に入力を 1 ファイルずつ指定します。
  外部テーブル、現在時刻、環境変数などで結果が変わるプロジェクトや、
  モデル以外の seed・snapshot を build するプロジェクトでは有効にしないでください。
  入力の取得・生成自体は毎回実行します。

起動前にも判定する場合は、データセットの `scripts/build.sh` で
`FDL_DBT_PREPARE=1` を export し、`main.py` に入力生成の `prepare_inputs()` と
モデル名から入力パスを引く `inputs()` を定義します。`FDL_DBT_PREPARED=1` の場合、
main は生成済みの入力を使います。dbt は main の中で遅延 import します。

入力、SQL、設定、追跡対象の説明ファイルなどが前回と同じ場合、次の2点を確認して
dbt のテスト・docs と FDL の起動を省きます。

- 公開目録の最新コミットがキャッシュに記録した公開コミットと一致する。
- 公開目録のハッシュで検証した最新マニフェストの `fdl:ducklakeCatalog.path` が
  `commits/<HEAD の値>.db` と一致する。

説明だけの更新では以前のカタログを引き継ぐため、公開コミットと `commits/HEAD` は異なることがあります。
説明の変更は公開対象です。強制再構築は状態ディレクトリの指定を外してください。

### セットアップ前の変更判定

通常の Apply で、前回の公開から入力が変わっていなければ uv、Python、FDL の準備、依存関係の
インストールとビルド・公開をまとめて省けます。対象は共通の sync.yml と build-v2.sh を使う単一の
ネイティブデータセットです。ワークフローと選択された shared の両方がこの機能を含む必要があります。
`working_directory` には対応します。`directory` や `city_steps` を使うジョブには適用しません。

#### 入力の宣言

`datapackage.json` のあるディレクトリで `scripts/inputs.json` を Git に登録します。
たとえば日本郵便の配布ファイルを1つだけ使う場合は次のように書きます。

```json
{
  "version": 1,
  "git": true,
  "https": [
    "https://www.post.japanpost.jp/service/search/zipcode/download/utf/zip/utf_ken_all.zip"
  ]
}
```

リポジトリ内のファイルだけで作る場合は `"https": []` とします。
`git` は必ず true にします。専用の Python 関数、共通側のデータセット登録、Actions 変数の追加は不要です。
通常の公開時は、組織の公開リポジトリの main で `ubuntu-latest` を使う場合、入力の宣言があると
データセットと dataset-shared の main を同時に取得します。これにより、宣言の追加後は
共通スクリプトも main に追従します。明示した `SHARED_REF` は優先され、main 以外なら従来の順に取得します。
宣言の有無は公開 URL の HEAD で先に確認し、実際に取得した Git ツリーで再確認します。
HEAD が失敗した場合も順に取得して宣言を確認します。配布元の確認に失敗した場合は省略しません。
`FDL_DBT_SELECTIVE=false` で無効化できます。特殊な実行オプションや環境変数の上書きを使う場合は対象外です。

既存の Calendar と Ontology では宣言ファイルがない間だけ従来の判定を使います。

この宣言は入力をすべて列挙したという約束です。Python、SQL、マクロ、上流データ、実行日時や
環境変数への依存を確認してください。新しい入力元を加えたら宣言も更新してください。
配布一覧の URL だけでは添付ファイルの差し替えを検出できません。毎回の取得時刻自体を記録する処理、
日付で出力が変わる処理、認証が必要な取得、動的な巡回には使えません。
URL に秘密情報を含めないでください。応答内容が利用者やヘッダーで変わる場合も対象外です。

#### Queria の公開データセットを使う場合

物価指数のように内閣府と e-Stat の公開最新版を読む場合、上流は datapackage.json に書きます。

```json
{
  "dependencies": {
    "cao": "queria/cao@*",
    "e_stat": "queria/e_stat@*"
  }
}
```

scripts/inputs.json は入力を列挙したという宣言です。Git 以外の入力が上流だけなら
`{"version":1,"git":true,"https":[]}` とします。旧 upstreams との併記はできません。
対象は公開データセットと同名の別名で、最大16件です。最新版は `queria/NAME@*`、固定版は `queria/NAME@2.0.0` または `queria/NAME@=2.0.0` と書きます。セットアップ前に最大4件ずつ
公開一覧を確認します。ビルド時は選んだバージョンを一時プロジェクトで固定し、
FDL のロックとコミット ID・ハッシュを照合します。dbt の `profiles.yml` には、入力ごとに次のような読み取り専用の接続を置きます。

```yaml
- path: "ducklake:{{ env_var('UPSTREAM_CATALOGS', 'https://data.queria.io/datasets/queria') }}/calendar/metadata.db"
  alias: calendar
  is_ducklake: true
  read_only: true
```

開発版 CLI のローカルビルドで新形式を選ぶと、共通ビルドは作業用プロファイルにだけ `rest/<commit>` の Iceberg 接続を書き、`DBT_PROFILES_DIR` をそこに向けます。元のプロファイルと出力先の DuckLake は維持します。旧形式の入力は通常、検証したカタログを `UPSTREAM_CATALOGS/<名前>/metadata.db` に保存します。旧形式でも固定 REST を検証するときは `FDL_ICEBERG_INPUTS=all` を指定します。全入力に固定カタログが必要です。

未掲載・失効・取下げ、接続設定やロックの不一致は停止条件です。最新版や別の .db には切り替えません。開発版での固定 Iceberg 入力は公開・読み取り専用の dbt 接続に限ります。独自スクリプトで .db を直接開く場合は、その処理も別途変更してください。

v2 の上流の説明を SQL で読むときは
`FDL_INPUT_MANIFESTS/<名前>/datapackage.json` にある同じコミットの目録を使います。
ビルド中に上流の最新版を再解決すると、表と説明が異なるコミットになる場合があります。
Overture Maps の一覧が404の場合だけ従来の
FDL-Version でコミットを固定し、取得時のヘッダーも照合します。この場合はロック対象外です。
判定時とビルド開始時で選択結果が変われば停止します。固定後に新版が追加されても選んだ版を維持し、新形式ではコミット前にも同じ版が有効か確認します。公開後に再確認して一致した場合だけ判定値を保存します。
旧 `upstreams` では公開一覧と `metadata.db` の FDL-Version が一致することを判定時とビルド開始前に確認します。新形式のバージョンが選ばれた場合は DuckLake 入力として使えないため、古い `.db` への切り替えやビルドの省略をせず停止します。

リポジトリに `fdl-lock.json` がある場合、固定入力と一致しない依存や未対応の定義を検出すると停止します。ロックの自動更新はしません。バージョン 1 のロックは目録パスも、バージョン 2 は一覧から取得した目録のハッシュと ID を照合します。説明だけの更新で前の `.db` を再利用する場合も、目録の指定先・サイズ・ハッシュを確認し、コミット前に目録と `.db` のハッシュを再確認します。

上流が変わっても自動でジョブは起動しません。次回実行時に判定します。

#### 判定と再実行

本番で入力宣言と公開済みの判定値があるときは、入力の照合と並行して OIDC からデータセット用の
一時認証情報を取得し、curl で R2 を読みます。追加の依存関係はありません。
公開一覧と `commits/HEAD` と目録を同時に取得します。目録のパスはキャッシュ内のコミット ID と
検証済みの形式（`r2-layout`）から予測し、形式が不明なら新形式を試します。
公開一覧が同じコミットの別形式を指す場合は、一覧に従って目録を読み直します。
旧形式の初回は最大4回の取得になります。予測した目録だけでは省略を決めません。

ビルドを省略するには公開一覧が選んだ最新の有効な版、目録のハッシュ、名前、コミット、
カタログのパスが一致する必要があります。説明だけの更新では公開コミットと HEAD が異なるので、
HEAD は目録の `fdl:ducklakeCatalog.path` に対して照合します。
オブジェクトは個別に取得するため、公開と同時に読み取る処理に対して一括読み取りの保証はありません。
入力宣言なし、または旧版の共通スクリプトを選択している場合は従来の判定経路を使います。

1. リポジトリ全体の Git ツリー、データセット名、FDL wheel、共通のビルド処理とマクロ、
   各 URL の応答本文の SHA-256 を照合します。配布元が更新情報を正しく返すことが前提です。
   初回は本文を取得し、URL ごとにハッシュと強い ETag（同じ本文に最大4件）を保存します。
   ETag がない場合は、応答日時より60秒以上古い Last-Modified を使えます。
   強い ETag があれば次回は条件付き HEAD を先に送ります。304 または検証済みの強い ETag と一致した場合は本文を取得しません。
   未知の ETag や HEAD 非対応の場合は条件付き GET で確認します。304 なら前回のハッシュを使います。
   200 の本文が同じ SHA-256 の場合だけ新しい ETag を併記します。更新日時やサイズの一致だけで未知の ETag を登録しません。
   利用できる更新情報がない場合や GET が 200 の場合は、本文を取得して照合します。
2. 上記の公開コミットとカタログも一致した場合だけ終了します。
3. 初回や変更時は通常のビルドを行います。公開成功後に外部入力を再照合し、開始時と一致した場合だけ
   次回用に名前・判定値・コミットを保存します。説明だけの公開では新しい判定値を保存しません。
   ビルドは従来どおり自分で入力を取得するため、途中の一時的な差し替えまでは保証できません。

宣言の誤り、キャッシュ欠損、公開状態の不一致、取得失敗時は省略しません。
公開 HTTPS の IPv4、標準ポート、リダイレクトなし、空でない HTTP 200 の本文が対象です。
1回の照合は最大12 URL、合計32 MiB、取得時間の目安30秒です。上限を超えると通常経路に戻ります。
`prepare` や `mode`、`allow_empty`、`DATASET_ENV` などの指定がある実行は事前判定を使いません。
依存パッケージの新しい配布やランナー自体の更新を反映する場合は `FDL_DBT_SELECTIVE=false` を指定します。

共通処理の照合範囲は `scripts/dbt_select.py` の `BUILD_FILES` と
`scripts/declared_inputs.py` の `fingerprint` で管理します。
認証・ステージング検証スクリプトの変更だけでは無効になりません。

Calendar と Ontology の Verify staging publish で `full_build` を選ぶと、
一時データセットを初回公開し、SQL、入力の順に変更して再公開します。
各公開後に読み戻したデータで再実行し、変更がないときに両方の実行が省かれることを確認します。

## 提供マクロ

`macros/` に共通の dbt マクロを配置。各データセットの `dbt_project.yml` で参照する:

```yaml
macro-paths: ["macros", "shared/macros"]
```

- `macros/catalog.sql`: dbt-duckdb の `duckdb__get_catalog` オーバーライド。全アタッチ DB を対象にする修正
- `macros/generate_schema_name.sql`: サブディレクトリ名をスキーマ名として使用
- `macros/generate_alias_name.sql`: `vars: {public_names: true}` のデータセットで、mart のテーブルの公開名から層（`mart_`）・スキーマ名・データセット名を外す（`models/plans/mart/plans_documents.sql` は `plans.documents`）。モデルのファイル名はプロジェクトの中で一意のままでよい。`alias` を書いたモデルはそれが優先される
- `macros/local_government_code.sql`: 5 桁の市区町村コードに検査数字を付けて 6 桁の全国地方公共団体コードにする（`{{ local_government_code('city_code') }}`）
- `macros/replace_partitions.sql`: incremental の作り方 `replace_partitions`。モデルは毎回すべての行を作り、前の版と分割（`partitioned_by` の値）ごとに行数と行のハッシュの合計を比べて、違う分割だけを消して入れ直す。変わらない分割は前の版のデータファイルをそのまま使うので、新しいファイルは変わった分割の分だけになる。無くなった分割は消え、増えた分割は加わる。モデルの `config()` に `materialized='incremental'`・`incremental_strategy='replace_partitions'` を書き（`scripts/check_models.py` は `config()` だけを読む）、`partitioned_by` を付けて使う。列の名前・並び・型が前の版と違うときは、すべての分割を書き直す（`--full-refresh` と同じ）。`partitioned_by` を変えたときは `--full-refresh` で作り直す。入れ直す行の並びはモデルの `order by` のまま

## 雛形

- `templates/profiles.yml`: 新しいデータセットの dbt プロファイル。`fdl clone` が作る作業カタログ（`FDL_WORKING`）の ATTACH と書き込み先（`FDL_DATA_PATH`、`DATA_INLINING_ROW_LIMIT 0` つき）、`QUERIA_USER_AGENT` の受け渡し、公開中のデータファイルをトークン付きで読む plugin（`scripts/fdl_read.py`）まで入っている。dbt の外の Python で公開中のカタログを読むときは、ATTACH の前に `fdl_read.refresh(conn)` を呼ぶ。1 時間を超える取り込みでは、ループの中のトランザクションの外でも呼ぶ（前回から 10 分経っていればトークンを張り直す）。plugin と `fdl_read.refresh()` は `build-fdl.sh` が渡す `FDL_WORKING` と `FDL_REMOTE` の両方があるときだけトークンを渡すので、`build-fdl.sh` を通さずに手元で実行するときは両方を設定する。既存のリポジトリを写すと古い形が混ざるので、ここから作る

```bash
sed 's/DATASET_NAME/<name>/g' shared/templates/profiles.yml > profiles.yml
```

## 提供スクリプト

- `scripts/checks.py`: ビルドが実行した dbt のテストの一覧を JSON で出す。`python scripts/checks.py target/manifest.json target/run_results.json`。1 件は、テストの名前（`name`）、SQL の先頭のコメント（`description`）、読むテーブル（`tables`）、結果（`status`）、かかった秒数（`seconds`）、実行した SQL（`sql`）。実行しなかったテストは含まない
- `scripts/build-fdl.sh`: `refs/heads/apply` ブランチで `fdl clone` → ビルド → `fdl commit` → `fdl push` を回し、apply を main に取り込む。ここでの main はデータセットの既定のブランチ（HEAD が指すブランチ。変更していなければ `refs/heads/main`）を指す。apply ブランチにはこのコードから作ったバージョンだけが積まれる。main に前回のビルドより後の人の変更（`fdl clone` と `fdl push`、apply 以外のブランチのマージ）が無ければ `fdl merge` して main を進め、あれば main を変えずにビルドを失敗させる（`scripts/sync_branch.py`）。merge が衝突したときや main に push できないときも同じく失敗させる。このときは、人が main を clone して apply を `fdl merge` し、`fdl push` する。apply は main を取り込まないので、main で行や説明を変えると以後のビルドが毎回失敗する。説明はこのリポジトリのファイルで変更し、データの誤りは元データの公開元に報告する。commit の前に `tabledoc load`（[tabledoc](https://github.com/queria-io/tabledoc)）が説明を検査し、作業カタログの `_tabledoc` スキーマのテーブル（普通の DuckLake のテーブル）に書き直す。説明と README.md・テーブルのガイドなどのファイルは、データと同じバージョンに入る。主キー・asset 列・ビューが読む別のデータセットと、`_tabledoc` のテーブルや `FDL_UNDESCRIBED=hidden` で説明の無いテーブルにプロファイルを作らないことは、tabledoc が `fdl table` と `fdl dependency` で宣言する。それより前のバージョンの説明を持つ `_queria`・`_meta` スキーマは、load の後に削除する。あわせて `fdl commit --assets` に渡すファイル（README.md・テーブルのガイド・ドキュメントと、`FDL_ASSETS` のファイルへのリンク）を `.fdl/` の外の一時フォルダに書き出す。`.fdl/` の下には fdl だけが書く。ビルドが dbt の `target/manifest.json` を書いたときは、モデルの SQL（`sql`）と依存先（`depends_on`）、profiles.yml が読むだけで ATTACH する公開データセットのエイリアス（`catalogs`）も tabledoc が入れる。ビルドがモデルの一部だけを実行したときは、ビルドの後に `dbt compile` ですべてのモデルの SQL をそろえる。コンパイルできないときは警告を出し、一部のテーブルの SQL が無いままバージョンを作る。ビルドが dbt を実行しなかったときは `dbt parse` で `target/manifest.json` を作り、SQL と依存先は apply の先頭の `_tabledoc` から引き継ぐ。記述に書いた値が優先される。main への push で、前回のビルドから説明のファイル（tabledoc.yml・モデルの隣の `*.tabledoc.yml`・Markdown・docs/）と `.github/`（ワークフローは打ち切り時間の変更だけ）しか変わっていないときは、ビルドを実行せず、apply のデータのまま新しい説明でバージョンを作る（`dbt parse` で `target/manifest.json` だけを作り、tabledoc がモデルの隣の `*.tabledoc.yml` をテーブルに対応付ける。SQL と依存先は apply の先頭の `_tabledoc` から引き継ぐ。apply の先頭が `_tabledoc` を持たないバージョン（それより前の `_queria` や `_meta` だけを持つバージョンを含む）のときと、そのファイルを読めないときはビルドする）。説明も変わっていなければバージョンを作らない。どのコミットのコードでデータを作ったかは、各バージョンのメッセージの `Built-From: <SHA>` に記録する（`scripts/built_from.py`）。スケジュールと手動の実行は常にビルドし、run を起こしたコミットではなく、job が始まる時点のブランチの先頭のコードを使う。main への push で起きた run は、run を起こしたコミットよりブランチが先に進み、その先頭のコミットにこのワークフローの run（待ち・実行中・成功）があるときは、ビルドの前に止まり、何も push せずに成功で終える。新しい run が新しいコードでビルドするためである（`scripts/superseded.py`）。ビルドを始めた後にブランチが進んでも、その run はビルドしたものを push する（長いビルドを捨てないため。新しい run はその上にビルドする）。先頭のコミットにこのワークフローの run が無いとき（`paths-ignore` で起きなかったとき）・その run が失敗か取り消しで終わったとき・GitHub を読めないとき（非公開のリポジトリ）は、そのままビルドする。push で変わったディレクトリだけを `directory` に渡すワークフローは `changed_directories: true` を渡す。この場合は、そのディレクトリが先頭のコミットまでに変わったときだけ止まる

## 取得の共通部品

`fetch.py` は、データセットの取得処理（`main.py` や `pipelines/*.py`）で使う部品。標準ライブラリだけで書いてある。各データセットリポからは `shared/` 経由で読む。

```python
from shared.fetch import RangeFile, RangeNotSupported, download, fetch, replacing, write_atomic

body = fetch(url, user_agent=USER_AGENT, not_found_ok=True)  # 404 は None
write_atomic(Path("data/csv/01.csv"), body)

with replacing(Path("data/places/place.ndjson")) as partial:
    rows = write_rows(partial)
    if rows == 0:
        raise RuntimeError("no rows")  # 前回の place.ndjson は残る
```

- `fetch` / `content_length`: 5xx・429・接続断・タイムアウト・本文の途中切れ・TLS の失敗を、5 / 10 / 20 / 40 秒の間隔で4回まで再試行する。それ以外の 4xx はすぐ上げる。`timeout` / `retries` / `backoff` で変えられる
- `RangeFile`: HTTP の Range で読むシーク可能なファイル。`zipfile.ZipFile(io.BufferedReader(RangeFile(url), 1 << 16))` のように渡すと、大きな zip の目次と必要なメンバーだけを読む。Range が効かずに 200 で全体が返ってきたら `RangeNotSupported` で止める。同じ配信元でも、要求を送る場所（手元と GitHub のランナー）で Range を無視することがあるので、受けた側は `download` に切り替える
- `download`: 本文を少しずつファイルに書く。途中で切れたら最初から取り直し、書き終わるまでは置き換えない
- `replacing` / `write_atomic`: 一時ファイル（`<名前>.part`）に書いてから置き換える。途中で失敗したときと、`with` の中で例外を投げたとき（0件だった、など）は前回の出力を残す。取得済みのファイルを `exists()` で飛ばすデータセットでは、書きかけのファイルが取得済みとして残らない

データセットに新しく取得処理を書くときは、`urlopen` を直接呼ばずにこれを使う。テストは `uv run --no-project --python 3.13 python -m unittest discover -s tests` で流す。

## 変わった単位だけの取り込み

`ingest.py` は、統計表 1 つ・1 か月分などの単位に分けて、変わった単位だけを取得し、作業中のカタログの表の行を単位ごとに入れ替える部品。毎回全部を取り直せない配布元に使う。読むデータセットは `pyproject.toml` に `duckdb` を追加する（`write_batches` を使うときは `pyarrow` も）。

```python
from shared.ingest import ingest, write_batches

ingest(
    "e_stat._source.small_area",                                # カタログ.スキーマ.表
    {table["@id"]: table["UPDATED_DATE"] for table in tables},  # 単位 → 版
    lambda unit, out: write_batches(fetch_table(unit), out),    # 1 単位を out に Parquet で書く
    max_minutes=60,
)
```

- 版が前回と同じ単位は取得しない。版が `None` の単位は毎回取得する。`refresh=True` で全部を取り直す
- `fetch` は 1 単位の行をすべて書く。行を dict で作るときは `write_rows(rows, out, schema)`、Arrow の表で作るときは `write_batches(tables, out)` を使う。0 件の単位は、0 行のファイルを書いても、何も書かなくてもよい。メモリは 1 単位分しか使わないので、大きい表は単位を細かくする
- 行の入れ替えと版の記録は、単位ごとに 1 つのトランザクションで行う。`max_minutes` を過ぎると次の単位に進まず、残りは次の実行で取得する
- `workers=4` のように指定すると、その数の単位を同時に取得する。行の入れ替えは順に行う。配布元が同時の接続を制限していないかを確かめてから使う
- 小さい単位が何千もあるときは `batch=100` のように指定する。その数の単位を 1 つのファイルにまとめて書くので、公開先に上げるファイルが減る
- 取得し終えた単位のファイルは `data/ingest/` に残り、やり直すときは取得せずに読む
- 取得と入れ替えに 30 分（`save_minutes`）かけるごとに、終えた単位を `apply` ブランチのバージョンとして保存する。`main` には入れない。後の取得や dbt が失敗しても、次の実行は保存した続きから始まる。保存したバージョンには `Built-From` が無いので、次の実行は説明だけの変更でもビルドを省かない
- 取得に失敗した単位と、行数が前回の半分未満（`min_rows`）に減った単位は、前の行を残して次に進み、次の実行で取り直す。戻り値の `failed` に入る。その数が単位の 1 割（`max_failed`）を超えたら止まる
- 増えた列と STRUCT の項目は表に足す。型が変わったときは、その単位の前の行を残して止まる
- `remove_missing=True` にすると、単位の一覧から無くなった単位の行を消し、`_units` に消した時刻を残す。その単位が一覧に戻ると、もう一度取得する。一覧が配布元の全部のときだけ指定する。取り込み済みの単位の 2 割（`max_removed`）を超えて消えるときは止まる
- 日付で区切って取得する配布元は、`periods(date(2020, 1, 1), by="month", refetch_days=180)` で単位の一覧を作る。終わってから 180 日を過ぎた月は 1 度だけ、それより新しい月は毎回取得する。先の日付の予告も取るときは `ahead_days` を渡す
- 公開中の表から載せ替えるときは、`ingest` の前に `seed` を呼ぶ。公開中の行を `_source` の表に入れ、取り込み済みの単位を取り直さない。表がもうあれば何もしない

  ```python
  seed(
      "kokkai._source.speeches",
      {unit: version for unit, version in units.items() if unit < "2026-12"},  # 行がすべてそろっている単位だけ
      "select strftime(date, '%Y-%m') as _unit, speech_id as speechID from kokkai.minutes.speeches",  # 列の名前と型は fetch のファイルに合わせる
  )
  ```

- `FDL_WORKING` が無い実行（PR のビルド確認）では、`target/<カタログ>.duckdb` に書く。単位の一覧の後ろから取得し、行のある単位が 1 つ（`sample`）そろったら終わる。`ci/profiles.yml` の `path` を同じファイルにすると、dbt がこの表を読む
- 表には単位を入れた `_unit` 列が付く。同じスキーマの `_units` に、単位ごとの版・行数・取り込んだ時刻（`loaded_at`）・版を最後に確かめた時刻（`checked_at`）・配布元の一覧から無くなって行を消した時刻（`removed_at`）を記録する。dbt は `_source` の表を source として読む
- `_source` のように名前が `_` で始まるスキーマの表は、説明を書かなければ、公開の一覧と検索に出ない（`scripts/hide_internal.py`）。SQL では読める
- `fetch` が取得したファイルの記録のリストを返すと、同じスキーマの `_source_files` に、単位ごとに URL・掲載ページの URL・SHA-256・大きさ・取得した時刻などを記録する。記録は `fetch_file` の戻り値に `page_url` を足して作る。単位を入れ替えると記録も入れ替わる。`seed` で載せ替えた行には、取り直すまで記録が無い

  ```python
  def fetch_archive(unit, out):
      with tempfile.TemporaryDirectory() as tmp:
          source = fetch_file(urls[unit], Path(tmp) / "archive.zip")
          write_batches(read_archive(Path(tmp) / "archive.zip"), out)
      return [{**source, "page_url": PAGE}]
  ```

## PDF の本文

`pdf_text.py` は、PDF からページごとの本文を取り出す部品。PyMuPDF を使うので、読むデータセットは `pyproject.toml` に `pymupdf` を追加する。

```python
from shared.pdf_text import load_cid_map, pdf_pages

cid_map = load_cid_map(USER_AGENT)
pages = pdf_pages(Path("data/pdf/a.pdf").read_bytes(), cid_map)  # Page(page, label, text, cid_repaired_chars)
```

- 本文は NFKC で正規化する
- 文字コードの対応表（ToUnicode）が無いフォントでは、PyMuPDF が文字の代わりに Adobe-Japan1 の CID を返す。ページの中でその文字の 5% 超が普段の日本語の文書に出ない文字コードになるフォントでは、U+3000 より前の文字を CID とみなし、Adobe の [Adobe-Japan1-UCS2](https://github.com/adobe-type-tools/mapping-resources-pdf)（コミット固定）で文字に戻す。戻した文字の数は `cid_repaired_chars`
- テストは CI の test.yml で他のテストと一緒に流す（手元では `--with pymupdf` を付ける）

## 行政事業レビューが挙げる計画・通知等

`review_plans.py` は、行政事業レビュー見える化サイトのシート（1-3 政策・施策、法令等、2024 年度から）が「関係する計画・通知等」に挙げる URL のうち、指定したサイトの PDF を取得して、ページごとの本文の Parquet にする部品。省庁のデータセットが、自分のサイトの文書だけを取り込むのに使う。`pymupdf` と `duckdb` を使う。URL は、シートをテーブルにした Queria の公開データセット `queria/rssystem` の `review.related_plans` から読む（`QUERIA_USER_AGENT` があればその名前で読む）。

```python
from shared.review_plans import build_plans_parquet, download_plans

download_plans({"www.mlit.go.jp"}, user_agent=USER_AGENT, pdf_dir=Path("data/plans"))
build_plans_parquet(user_agent=USER_AGENT, pdf_dir=Path("data/plans"), parquet_dir=Path("data/parquet"))
```

- 出力は `plans_documents.parquet`（url・sha256・title・bytes・page_count・fetched_url・fetched_at、1 行がシートの 1 URL）と `plans_pages.parquet`（sha256・page・page_label・text・cid_repaired_chars）
- PDF は 1 秒に 1 回の頻度で取得する。404 などのクライアントエラーと PDF ではない応答は飛ばし、429 と 5xx は再試行しても解消しなければ止める。開けない PDF（壊れている・パスワードが要る）も飛ばす。PDF が 1 件も取得できない場合や、読めるページが 1 件もない場合は Parquet を書く前に止める
- 手元では取得済みの URL を `pdf_dir/index.json` で覚えて取り直さない
- 同じ URL に複数の名前があるときは、新しい年度のシートで最も多く書かれている名前を使う
- サイトが移転してシートの URL が転送のお知らせになっているときは、`moved`（シートの URL の先頭 → 移転先の URL の先頭の辞書）を渡す。移転先が `hosts` のサイトになる URL も集め、移転先から取得する。`url` はシートの URL のまま、取得した URL は `fetched_url` に入る
- 通常の HTTP クライアントでは取得できないサイトは、`fetch`（URL と保存先を受け、`fetch_file` と同じ形の行を返す関数。取得できない URL は `None`）を渡す。省くと `fetch_plan(user_agent)` で、`shared/fetch.py` の `fetch_file` を使う

## 会議の資料

`council_materials.py` は、府省のサイトの会議のページから、資料の PDF の一覧・原本・文字起こしを取り込む部品。`ingest` で変わった分だけを取り込む。

```python
from shared.council_materials import Site, ingest_files, ingest_links

SITE = Site(
    catalog="cas",
    index_url="https://www.cas.go.jp/jp/seisakukaigi/index.html",
    is_council=lambda url: url.startswith("https://www.cas.go.jp/jp/seisaku"),
    user_agent=USER_AGENT,
)
ingest_files(SITE, ingest_links(SITE), max_minutes=120)
```

- `<catalog>._source.council_links`: 1 行が会議のページにある PDF へのリンク 1 つ。会議・回・開催日・題名を持つ。会議ごとに毎回取り直す
- `<catalog>._source.council_files`: 1 行が取得した PDF 1 つ。ページごとの文字起こしを `pages` に持つ。同じ URL は 1 度だけ取得し、掲載が終わっても残す
- 府省が作った資料（`provider = 'government'`）だけ、原本を `data/assets/<sha256>.pdf` に置き、文字起こしを持つ。企業・団体・有識者が出した資料（`other`）と、作成者が分からない資料（`unknown`）は題名とリンクだけにする。題名と 1 ページ目の文字で見分けるので、誤ることがある。どちらにも作成者の名前が無い資料は、同じ掲載ページに府省以外の提出資料が無ければ府省の資料とみなす
- 文字の入っていないページと、記号に化けるページは、国立国会図書館の [NDLOCR-Lite](https://github.com/ndl-lab/ndlocr-lite)（CC BY 4.0）で読み、`transcription` を `ocr` にする。目次の点線のように続く記号は、化けた文字に数えない
- 読み方を変えたときは `reading_versions` の `now` を上げる。文字認識をしたページのある PDF だけを、次の回から読み直す
- 1 秒に 1 回の頻度で、同時に 2 本まで取得する。文字起こしは CPU の数のプロセスで並行に行い、その間も次の取得を続ける。`max_minutes` を 10 分過ぎても終わらない PDF は、次の回に回す。原本は最後の commit で上げるので、途中の保存はしない。`max_minutes` で 1 回の長さを決め、残りは次の回に回す

- 会議の一覧が複数のページに分かれているサイトは `Site(is_index=...)`、一覧の文字だけでは会議の名前が分からないサイトは `Site(name=...)`、たどるリンクを選ぶときは `Site(follows=...)` を渡す
- 会議が数百あって毎回全部をたどれないサイトは、`ingest_links(SITE, skip_unchanged=True)` にする。会議のページのリンクが前回と同じ会議は飛ばす

使うデータセットは pyproject.toml に `pymupdf`・`pyarrow`・`ndlocr-lite` を追加する。

### 白書

`white_papers.py` は、白書の掲載ページから年版ごとの PDF を取り込む部品。取得と文字起こしは会議の資料と同じで、すべて原本をアセットにする。

```python
from shared.white_papers import WhitePaper, ingest_white_papers

PAPERS = [WhitePaper("防災白書", "https://www.bousai.go.jp/kaigirep/hakusho/index.html")]
ingest_white_papers("cao", PAPERS, user_agent=USER_AGENT, max_minutes=60)
```

`<catalog>._source.white_paper_links` と `white_paper_files` に書く。`council` に白書の名前、`meeting` に年版（西暦の 4 桁）が入る。1 つのページに複数の白書があるときは、見出しに含まれる語を 3 番目に渡す。令和3年版から取り込む。掲載ページから過去の年版をたどれないときは、年版のページの URL を `edition_url` に渡す（`{reiwa}` に令和の年、`{previous}` にその前の年が入る）。PDF がすべて載っているページが分かっているときは、`pages` に渡すと、リンク先をたどらずにそのページだけを読む。年がファイル名の日付にしか無いときは `dated_files=True` にする。

### どのコミットの dataset-shared で動くか

共通の Apply と Check のワークフローは main のものが動き、その中で使うスクリプト・マクロ・取得の部品は、
データセットによって次のブランチを `shared/` に checkout する。各リポで固定を上げる作業は無い。

- `dataset-gtfs-data`・`dataset-jgrants`・`dataset-wikipedia`（毎日ビルドし、ふだん失敗しないもの）は `main`。マージした変更を先に試す
- [入力の宣言](#入力の宣言)を使う公開データセットの通常の Apply は、並列取得の対象なら `main`。
- ほかのデータセットは `stable`。`promote.yml` が 6 時間ごとに、上の 3 つの最新のビルド（スケジュールか手動）がすべて成功していれば、
  そのすべてが使った main のコミットまで `stable` を進める。1 つでも失敗していれば進めない（`scripts/promote.py`）
- 急いで全体に出す直しは、Promote を手動で実行し、`sha` に main のコミットを渡す
- ほかのデータセットで main を試すときは、そのリポジトリの変数 `SHARED_REF` を `main` にする。試し終えたら消す
- `.github/workflows/` の変更は `stable` を待たずに全データセットに届く。`scripts/` の新しい引数や環境変数に頼る変更は、
  先に `scripts/` だけをマージし、`stable` に入ってから出す
- main への変更はデータセットのシークレットと書き込み権を持って動くので、PR で出して確認してからマージする

手元でビルドするときは、`git -C shared pull` で main に合わせてから流す（上の「使い方」）。

## Queria のトークン（fdl のデータセット）

GitHub Actions のジョブに `id-token: write` があると、`scripts/build-fdl.sh` はリポジトリのシークレットを使わず、ジョブの OIDC トークンを Queria で 1 時間の API トークンに交換して書きます（`scripts/queria_token.py`）。fdl は credential helper として、トークンが要るたびにこれを呼びます。残りが 10 分を切ると交換し直すので、1 時間を超えるビルドも止まりません。交換できるのは Queria に登録したリポジトリ・ワークフロー・ブランチ（dataset-shared の main の Apply を呼ぶ、各リポの main のジョブ）だけです。

呼び出し側の Apply に `permissions` を書きます。Queria のトークンはシークレットで渡しません。Queria が交換を断ったときは、ビルドが止まります。

```yaml
name: Apply

jobs:
  sync:
    permissions:
      contents: read
      id-token: write
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    secrets:
      DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
```

ジオコーディングは `shared.scripts.queria_token.geocoder_token()` をバッチの送信直前に呼ぶ。登録済みの main の Sync で GitHub OIDC を 15 分有効なトークンに交換する。残り 90 秒から再取得し、交換に失敗したら停止する。ローカル実行時だけ環境変数 `QUERIA_API_KEY` を使う。

`secrets: inherit` は使わない。inherit はリポジトリのシークレットを全部渡すので、使うものだけを明示的に渡す。取得元の API キー（`ESTAT_API_KEY`・`REINFOLIB_API_KEY`・`EDINET_API_KEY`・`GBIZINFO_API_TOKEN`・`HOUJIN_BANGOU_APP_ID`・`FOURSQUARE_TOKEN`）は、使うデータセットだけが追加する。この一覧に無い環境変数は、呼び出し側が secret `DATASET_ENV` に `KEY=VALUE` を 1 行に 1 つ書いて渡す（Build and push の手順だけで使える。値はログで伏せる）。

手元で流すときは `FDL_TOKEN` か `queria login` を使います。

### 無いデータセットを作る

データセットが Queria に無いと、ビルドは止まります。Apply を呼ぶ側の `with` に `create_dataset: public`（非公開なら `private`）を書くと、無いデータセットをビルドの前にその公開範囲で作ります（`scripts/create_dataset.py`）。名前は `tabledoc.yml` の `name` です。すでにあるデータセットの公開範囲は変えません。

```yaml
    with:
      directory: cities/himi
      create_dataset: public
```

手元では `FDL_CREATE=public` を付けて流します。`FDL_TOKEN` か `QUERIA_TOKEN` が必要です。Queria で削除したデータセットも、ディレクトリが残っていれば次のビルドで作り直されるので、やめるときはディレクトリも消します。

## 共通ワークフロー

`.github/workflows/sync.yml` を各データセットリポが
`uses: queria-io/dataset-shared/.github/workflows/sync.yml@main` で呼ぶ。

同じリポジトリの job は 1 つずつ実行する。1 つのリポジトリに複数のデータセットを置き、同時に
作るときは、`concurrency_group` に範囲の名前を渡す。同じ名前を渡した job は 1 つずつ実行する。
同じデータセットを作る job には、いつも同じ名前を渡す（同じデータセットに同時に書くと、
後から書いた側の push が失敗する）。

Apply を打ち切るまでの分数は `timeout_minutes` で決まる。既定は 90 分で、数えるのは
job が走り出してからの時間（`concurrency` の待ち時間は入らない）。これを超える
データセットは自分の実測値を呼び出し側から渡す。

```yaml
jobs:
  sync:
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    with:
      timeout_minutes: 240
```

| データセット | 渡す値 | 成功ランの実測（最大） |
| --- | --- | --- |
| reinfolib | 180 | 131 分 |
| edinet | 240 | 147 分 |
| nlftp | 240 | 149 分 |
| e-stat | 300 | 210 分 |
| meti | 360 | 280 分 |

残りは既定の 90 分で足りる。実測の最大は metro_tokyo の 38 分と jma の 33 分で、
他の 14 リポは 5 分以内。

`meti` の 360 分は GitHub ホステッドランナーの上限で、それ以上は渡せない。2026-08 に
1 分から 280 分へ増えて以降 275〜280 分で並んでおり、上限まで 80 分しかない。次に
取り込み範囲を広げる前にビルドを分ける。

Checkpoint の上限は 180 分の固定値。実測の最大は nlftp の 74 分。

fdl で上げるデータセットは、新しいデータファイルを手元に書いてから `fdl commit` で上げるので、
1 回のビルドが書く量だけランナーのディスクが要る。
書く量がランナーの空きに近いデータセットは `free_disk: true` を渡すと、ビルドを実行する前に使わないツール
（.NET・Android SDK・GHC・CodeQL）を消して空ける。前後の空きはログに出る。説明だけの変更でビルドを省くときは消さない。

`fdl commit` は、テーブルの行が前のバージョンと同じならバージョンを作らない。行グループの大きさや圧縮だけを変えたときは、
書き直したファイルが上がらないので、`allow_empty: true` を渡して実行する（`fdl commit --allow-empty`）。
手動の実行で渡せるように、呼び出し側の `workflow_dispatch` に同じ名前の入力を置いて `allow_empty: ${{ inputs.allow_empty == true }}` で渡す。

1 つのリポジトリに複数のデータセットを置くリポは、データセットのディレクトリを `directory` で渡す。
そのディレクトリで `shared/scripts/build-fdl.sh` を実行するので、ディレクトリには tabledoc.yml・dbt の設定・main.py を置く。
データセットごとに呼ぶときは matrix にする。

```yaml
jobs:
  build:
    strategy:
      max-parallel: 1
      matrix:
        dataset: [a, b]
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    with:
      directory: datasets/${{ matrix.dataset }}
```

データセットが多く、1 つずつ job にすると matrix の上限（256）を超えるときは、`directory` に空白か改行で区切って
複数のディレクトリを渡す。1 つの job の中で順に実行し、失敗したディレクトリがあっても残りを実行してから job を失敗にする。

ディレクトリの設定や説明をコードから書くリポは、そのコマンドを `prepare` で渡す（例 `uv run python scripts/generate.py`）。
依存を入れた後、ビルドの前に 1 回だけリポジトリ直下（`working_directory` を渡したときはそのディレクトリ）で実行する。失敗したらビルドしない。

自治体の main の `sync.yml` で `city_steps: true` を渡すと、1〜10 件の `cities/`・`prefectures/` の
ディレクトリを入力順に `Apply target 1` から `Apply target 10` までのステップで処理する。
指定する入力は `directory` と `timeout_minutes: 180`、`city_steps` に限る。通常の失敗では残りを続け、取消や後続への引き継ぎでは残りを実行しない。
番号だけでは対象は決まらないため、元の組の順序と対応させる。既定は一括実行のまま。

API のコードなど、データセット以外のものと同じリポジトリにデータセットを 1 つずつ置くリポは、データセットのディレクトリを
`working_directory` で渡す。ディレクトリの中は、データセットをリポジトリ直下に置くリポと同じ置き方にする
（`pyproject.toml`・`uv.lock`・`scripts/build.sh`・`dbt_project.yml`）。依存の install と `scripts/build.sh` をそのディレクトリで
実行し、dataset-shared をその下の `shared/` に置く。ワークフローはリポジトリ直下の `.github/workflows/` に置き、
push の `paths` でそのディレクトリに絞る。

```yaml
on:
  push:
    branches: [main]
    paths:
      - "apis/geocoder/**"
      - "!apis/geocoder/worker/**"
jobs:
  sync:
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    with:
      working_directory: apis/geocoder
```

`changed_only` は、push の `paths` の否定（`!apis/geocoder/worker/**`）を `paths-ignore` と同じく、データを変えないパスとして扱う。
`changed_only` と、説明だけの変更でビルドを省く判定（`scripts/built_from.py`）は、そのディレクトリの中の変更と、
リポジトリ直下の `.github/` の変更だけを見る。他のディレクトリの変更と、ディレクトリの中の `.github/`（GitHub は動かさない）は
データを変えないものとして扱う。`directory` とは一緒に渡さない。

月次は全件、日次は差分のように、同じデータセットをモードを変えて作るリポは、日次のワークフローからも
共通の Apply を呼び、`mode` を渡す。値は `SYNC_MODE` としてビルドに渡り、意味は各リポの `main.py` が決める。

```yaml
jobs:
  sync:
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    with:
      mode: incremental
```

### 変えた表だけ作り直す

dbt で作るデータセットは、`changed_only: true` を渡すと、main への push で起きた run が
前回のビルドからコードが変わったモデルと、それを読むモデルだけを作り直す
（`scripts/changed_models.py`）。他の表は apply の先頭のバージョンのファイルをそのまま持ち越す。
新しいデータファイルが変えた表の分だけになるので、アップロードの時間も、`fdl push` のときに
data.queria.io がデータファイルの有無を確かめる時間も短くなる。

```yaml
jobs:
  sync:
    uses: queria-io/dataset-shared/.github/workflows/sync.yml@main
    with:
      changed_only: true
```

作り直すモデルは、dbt の `state:modified+` で選ぶ。比べる相手は、apply の先頭のバージョンが
`Built-From` に記録したコミットのプロジェクトである。作業カタログにテーブルが無い親のモデル
（post-hook で消されたものなど）も一緒に作る。選んだモデルの名前は `FDL_SELECT` に空白区切りで入るので、
データセットの main.py が `dbt run --select` に渡す。

```python
select = os.environ.get("FDL_SELECT", "").split()
dbt.invoke(["run", *(["--select", *select] if select else [])])
```

次のときは、これまでどおり全部のモデルを作る。

- スケジュールと手動の実行
- apply の先頭が `Built-From` と `Shared-From`（そのとき使った dataset-shared のコミット）を記録していない
- dbt のプロジェクト（`dbt_project.yml` とモデル・マクロ・シード・テストのフォルダ）と説明のファイル以外が変わった（main.py・profiles.yml・uv.lock・上流の版を決めるスクリプトなど）。呼び出し側のワークフローが `on.push.paths-ignore` に書いたパス（Worker のコードなど）は、データを作らないものとして数えない
- dataset-shared の `macros/` が `Shared-From` から変わった
- 変わったモデルを選べなかった（dbt が失敗したなど）

モデルのコードが変わっていなければ、ビルドを実行せずにバージョンを作る（説明だけが変わったときと同じ）。
選んだモデルだけを作ると、他の表は前に作ったときの上流データのまま残る。上流のデータセットの版を
リポジトリのコードで固定していないデータセットは渡さない。

### main への反映で応答が途絶えたとき

既定ブランチを更新する PUT の応答が時間切れになった場合、`scripts/push_main.py` が公開先の先頭を読み直す。
マージしたバージョンと一致した場合だけ、同じ作業カタログで `fdl push` をもう一度実行し、参照一覧の更新などを完了する。
先頭が異なる場合や確認できない場合、再試行が失敗した場合は処理を止める。

### 保存だけやり直す

`fdl push` は 3 回まで試す。2 回目以降は、前の試行で上がったデータファイルを送り直さないので、
apply を進めるところだけをやり直す。3 回とも失敗したときは、ログの `::error::` にバージョン ID が出る。
そのバージョンはデータごと上がっているので、`push_version` にその ID を渡して Apply を手動で実行すると、
ビルドをせずに apply をそのバージョンへ進め、main に取り込む（`scripts/push_version.py`）。
apply がそのバージョンの作られた後に動いていたときは、何もせずに失敗する。そのときは Apply をやり直す。

手動の実行で渡せるように、呼び出し側の `workflow_dispatch` に同じ名前の入力を置いて
`push_version: ${{ inputs.push_version }}` で渡す。

### 手元で流す作業を Issue に残す

`.github/workflows/local-run.yml` は、GitHub ホステッドのランナーでは取り込めない更新
（取得元が日本国外の IP を弾く、メモリが足りない など）を見つけたときに呼ぶ。
手元で `scripts/build.sh` を流す作業を、organization の変数 `LOCAL_RUN_ISSUE_REPO`
（`owner/name`）のリポジトリに Issue として立てる。同じデータセットの Issue が開いていれば
コメントを足す。トークンは secret の `LOCAL_RUN_ISSUE_TOKEN`（そのリポジトリの Issues だけを
書ける fine-grained token）で、変数かトークンが無いときは何もしない。

```yaml
jobs:
  check:
    runs-on: ubuntu-latest
    outputs:
      reason: ${{ steps.check.outputs.reason }}
    steps:
      - id: check
        run: echo "reason=..." >> "$GITHUB_OUTPUT"  # 手元で流すときだけ空でない値を出す
  local-run:
    needs: check
    if: needs.check.outputs.reason != ''
    uses: queria-io/dataset-shared/.github/workflows/local-run.yml@main
    with:
      reason: ${{ needs.check.outputs.reason }}
    secrets:
      LOCAL_RUN_ISSUE_TOKEN: ${{ secrets.LOCAL_RUN_ISSUE_TOKEN }}
```

### PR で Apply の前の検査を流す

`.github/workflows/check.yml` は、Apply の `scripts/build-fdl.sh` がビルドの前に止まる検査を PR で流す。
`scripts/check_models.py`（層と冪等の決まり）、`tabledoc validate`（`build-fdl.sh` と同じバージョン。`tabledoc.yml` の無いデータセットでは、`datapackage.json` と `*.fdl.yml` の書式を見る `scripts/check_fdl.py`）、`scripts/check_descriptions.py`（説明の長さ・言語・書き方。「記述の規約」）を流し、
`tests` にパスを渡すとその pytest も流す。データの取得・dbt のビルド・Queria への書き込みはせず、
シークレットも使わない。PR に検査が無いと、決まりに当たるモデルがマージされてから Apply で初めて分かり、
その日の定期の更新が出ない。

```yaml
name: Check

on:
  pull_request:

jobs:
  check:
    uses: queria-io/dataset-shared/.github/workflows/check.yml@main
    with:
      tests: tests_py  # 取得や変換の単体テストを置いたパス。無ければ省く
```

## 層の切り方

出荷物の本体は Silver に置く。型が揃い名寄せ済みで、用途に依存しない粒度のもの。
どのデータセットも、出荷する表を `raw` → `stg` → `mart` の 3 層で作る。変換が薄くても層を省かない。
突き合わせや名寄せのように途中の段が多いデータセットは、`stg` と `mart` の間に `intermediate` を足す
（dbt の [How we structure our dbt projects](https://docs.getdbt.com/best-practices/how-we-structure/3-intermediate) の intermediate と同じ役割）。

- `models/*/raw`: 取得したままの形を保つ Bronze。列名と値を変えず、型は文字列のままでよい。
  提供元から取り直さずに作り直せることだけを担い、出荷しない。取得ファイルを読むのはこの層だけ。
  raw と stg は `ephemeral` にする。取り直しが重くて raw をテーブルに残すときだけ、テーブルの `<model>.tabledoc.yml` に `hidden: true` を書く
- `models/*/stg`: raw を 1 つ読んで、型付け・列名の付け替え・コードや表記の正規化・名寄せをする。
  raw のほかは読まない
- `models/*/intermediate`（任意）: stg と intermediate を読み、mart の準備をする。複数の表の結合・粒度の変換・
  複雑な処理の切り出しを、1 つの目的ごとに 1 つのモデルにする。名前は `int_` で始め、利用者に見せる表にしない
  （テーブルの `<model>.tabledoc.yml` に `hidden: true`）。途中の段の少ないデータセットでは作らない
- `models/*/mart`: stg と intermediate を読み、結合・縦持ちと横持ちの変換・粒度の決定をする。出荷する表はここに置く

`pipelines/` の Python は取得と、Excel・PDF・GML などを表に読める形へ変えるところまでを担う。
縦持ちへの変換、列名の付け替え、コードの変換など中身の加工は dbt の stg・mart で行う。
手で管理する参照表（`reference/` の CSV など）は、stg か mart から読んでよい。
他のデータセットの表を読むときは、その表を raw とみなし、stg で読む。

出荷されるのは、ビルドがカタログに書いた表すべて。fdl はカタログの表を
全部バージョンに入れる。Queria の画面と検索に出さない表は、テーブルの `<model>.tabledoc.yml` に
`hidden: true` と書く。層はモデルを読む側のための区切りで、
ディレクトリでは出荷も掲載も決まらない。

バージョンに入れない途中の表は、`profiles.yml` の `attach` に手元の DuckDB のファイルを足し、モデルに
`config(database='<その別名>')` と書いて、そこに作る。`scripts/build-fdl.sh` は、データベースがデータセットの
カタログでないモデルを `scripts/published_manifest.py` で除いてから `tabledoc load` に渡す。
このモデルに `<model>.tabledoc.yml` は置かない。

用途別の集計はデータセットに入れない。ショーケース用のデモデータセットへ寄せる。
Queria が配るのは集計の結論ではなく、利用者が自分の用途で組み立てられる素材のため。
Gold にあたる層をデータセット側に持つと、用途の数だけテーブルが増え、
どれが素材でどれが誰かの解釈なのかが利用者から見分けられなくなる。

`scripts/build-fdl.sh` はビルドの前に `scripts/check_models.py` を実行し、次のどれかに当たるモデルがあると止まる。

- `raw`・`stg`・`intermediate`・`mart` のどのディレクトリにも無い
- `raw` 以外でファイルを読む（`read_parquet`・`read_csv`・`st_read` など）。`reference/` の下のファイルは除く
- `stg` が `raw` 以外を、`intermediate` が `stg`・`intermediate` 以外を、`mart` が `stg`・`intermediate`・`mart` 以外を、
  `raw` が `raw` 以外を `ref` で読む。dbt の Python モデル（`.py`）の `dbt.ref("...")` も同じく調べる
- dbt の yml（`models:`・`sources:` などを持つ yml）に `description` か `meta` がある

### 行や値が大きく減ったとき

取得元のファイルが見出しだけになった、列名が変わった、結合が 1 行も合わなくなった、といった変更は、
ビルドが成功したままテーブルの中身だけを減らす。`scripts/build-fdl.sh` はビルドのあとに
`scripts/check_shrink.py` を実行し、前のバージョンと比べて次のどちらかに当たるテーブルがあると、
公開せずにビルドを止める。比べるのは DuckLake が持つ統計（ファイルごとの行数と列ごとの NULL の数）で、
データファイルは読まない。

- 行数が前のバージョンの 80% 未満になった
- 列の NULL の割合が 20 ポイントを超えて増え、値の入った行の数も前より減った（値の無い行が増えただけなら止めない）

前のバージョンが 100 行未満のテーブルは、0 行になったときだけ止める。取得したファイルの一覧やコード表は、
1 行の増減で割合が大きく動くためである。

消えたテーブル・新しいテーブル・新しい列と、名前が `_` で始まるスキーマは比べない。

意図して減らすときは、リポジトリの変数（Settings → Secrets and variables → Actions → Variables）の
`FDL_ALLOW_SHRINK` に、減ってよいテーブルを `schema.table` の形で空白区切りで入れてからビルドする
（全部のテーブルなら `*`）。公開できたら変数を消す。手元では環境変数 `FDL_ALLOW_SHRINK` で渡す。

品質の指摘のように、元のデータが良くなると行が減るテーブルは、Apply を呼ぶ側の `with` の `allow_shrink` に同じ形で書いておく。

### 説明や表が消えたとき

説明とモデルの SQL はバージョンごとに書き直すので、データが正しくても、説明だけが抜けたバージョンができることがある。
`scripts/build-fdl.sh` は `tabledoc load` のあとに `scripts/check_description.py` を実行し、前のバージョンと比べて
次のどれかに当たると、公開せずにビルドを止める。

- 残っているテーブルの説明か、その列の説明がすべて、ある言語で無くなった
- SQL を持っていたテーブルの半分以上で SQL が無くなった
- テーブルが無くなり、ビルドしたコードが前のバージョンのコードより古い（新しいコードなら、削除か改名とみなして通す）

名前が `_` で始まるスキーマは比べない。意図して説明を消すときは、上と同じ `FDL_ALLOW_SHRINK` にテーブルを入れる。

### 統計が実際の値と違うとき

DuckLake のカタログは、データファイルごとに列の最小値と最大値を持つ。読む側はこの値を見て、条件に合う行が無い
ファイルを読み飛ばす。値が間違っていると、クエリは成功したまま行が欠ける（`WHERE revenue < 0` が 0 行になる、
`min()`・`max()` が違う値を返す）。DuckDB 1.5.4 は、18 桁を超える decimal の列について、行グループが 2 つ以上ある
ファイルの値を間違って書く。

`scripts/build-fdl.sh` はビルドのあとに `scripts/check_stats.py` を実行し、そのビルドが書いたデータファイルについて、
カタログの最小値・最大値を Parquet のフッター（行グループの統計）と比べる。違う列があると、公開せずにビルドを止める。
比べるのは最上位の整数・浮動小数点数・decimal・日付の列で、行は読まない。

止まったときは、`uv.lock` の DuckDB を別のバージョンにしてビルドし直す。前のバージョンから引き継いだファイルは
比べないので、差分更新の表の古いファイルは、表を最初から作り直して直す。

### 公開が止まったとき

Apply が失敗すると、その実行が Discord に知らせる。ジョブが始まらなかったとき、定期実行が止まったとき、
手元でビルドしているときは、知らせるものがない。`.github/workflows/freshness.yml` は毎日
`scripts/check_freshness.py` を実行し、data.queria.io に公開された最新のバージョンの日付を見て、
`freshness.txt` の日数を超えたデータセットを Discord に知らせる。

- `freshness.txt` は 1 行に `<データセット> <日数>` を書く。日数は定期実行の間隔に余裕を足した値にする
  （毎日 3、毎週 10、毎月 40）。定期実行を足したデータセットは、この一覧にも足す
- 知らせるのは、日数を超えた最初の日と、その後 7 日ごとである
- 一覧に書かないデータセットは、secret `FRESHNESS_EXTRA` に同じ形で入れる（`;` で区切る）
- キーが無いと読めないデータセットは、secret `QUERIA_API_KEY` を使って読む。読めないデータセットは
  ログに出すだけで、知らせない

### モデルを消したとき

ビルドは前のバージョンのカタログから始まるため、モデルを消す・改名する・`ephemeral` に変えると、
前のテーブルがカタログに残る。`scripts/build-fdl.sh` はビルドのあとに `scripts/drop_stale.py` を実行し、
dbt の `target/manifest.json` にあるモデル・seed・snapshot（`ephemeral` を除く）のどれにも当たらない
テーブルとビューをカタログから削除して、削除したものをログに出す。次のスキーマのテーブルは削除しない。

- dbt の source が読むスキーマ（パイプラインが取り込む `_source` など）
- 名前が `_` で始まるスキーマ（dlt の `_source_staging` など）

パイプラインがテーブルを書くときは、このどちらかのスキーマに書く。

メダリオン（Bronze / Silver / Gold）と dbt のレイヤ（staging / intermediate / marts）は
同じものの別名ではなく、直交する枠組み。メダリオンはストレージとデータフローの区切りで
各層が実体を持ち、dbt のレイヤはモデル責務の区切りで ephemeral にすれば実体を持たない。
層を数えるとき、前者は保管と再処理の単位を、後者はコードの保守単位を数えている。
上の `raw` / `stg` / `intermediate` / `mart` はディレクトリの区切りであって、materialization は
データセットごとに違ってよい。

## 冪等に作る

同じ入力から何度ビルドしても、同じテーブルができるように作る。途中で止まったビルドは、そのまま流し直せば続きから正しく作れる状態にする。

- 取得のスクリプトは、書き出すファイルを毎回上書きする。前回のファイルに追記しない。
  変わっていないファイルの取得を飛ばすのはよい（`shared.fetch.fetch_file`）
- 前回の状態を手元のファイルに持たない。取得を始める位置などが要るときは、公開中のバージョン（`FDL_WORKING`）から読む
- dbt のモデルは毎回作り直す（`table`・`view`・`ephemeral`）

### 差分更新

全件の作り直しが現実的でないときだけ、差分更新にする。現実的でないのは次のようなとき。差分更新にする理由をリポジトリの README に書く。

- 1 回の取得とビルドが、ワークフローの実行時間の上限に収まらない
- 配布元のシステムの都合で、毎回全件を取得できない。API のリクエスト数や頻度の制限がある、利用規約が大量の連続アクセスを禁じている、
  全件の取得が配布元のサーバーに負荷をかける、配布元が直近の分しか置いていない、など

差分更新も冪等に作る。

- `incremental` のモデルには `unique_key` を付けて `delete+insert` にするか、`append` なら `is_incremental()` の中で既にある行を除く。
  毎回すべての行を作るモデルで、変わった分割だけを書き直したいときは `incremental_strategy='replace_partitions'` にする（`macros/replace_partitions.sql`）。
  同じ期間を流し直しても、行が重複したり欠けたりしないようにする。`scripts/check_models.py` はどれも無いモデルで止まる。
  `materialized='incremental'` はモデルの `config()` に書く。`dbt_project.yml` や `.yml` に書くと検査が読めないので、`scripts/check_models.py` が止まる
- 遅れて登録される行や訂正を拾うために直近の期間を取り直すときは、`delete+insert` で置き換える。
  行の中身が後から変わらない前提で `append` にするときは、その前提をモデルのコメントに書く
- 公開中のバージョンにテーブルが無いときは、最初から全件を取得して作れるようにする。作り直しは初回と同じ手順で行う
- 前回の最後の日付から続きを取るときは、途中で欠けた日が次の実行で埋まるようにする

## 出典の URL 列

1 行が元のサイトの 1 ページ（条文・発言・議案・レビューシートなど）に対応する表には、
その行を元のサイトで開く URL の列を持たせる。利用者や AI がその行の値を元の文書で
確認できるようにするため。

- 列名は `source_url`、ほかの URL は `speech_url`・`text_url` のように何の URL かを付けて `*_url` にする
- ページの中の位置が分かるときはアンカーまで付ける（例 e-Gov 法令検索の条の id）
- 元のサイトに行ごとのページが無いときは、その行だけに絞った検索結果の URL にする
- URL を推測で組み立てない。元のサイトで開けることを確かめた形だけを使う。
  アンカーが決まらない行はページの URL まで、ページが決まらない行は NULL にする
- テーブルの説明に、その URL で何が開くかを書く

## 元のファイル

Excel・CSV・PDF・ZIP など、配布元がファイルで配るデータは、取得したファイルの一覧を `source_file` テーブルにして公開し、
各行に元のファイルの `source_sha256` を持たせる。どの行をどのファイルから、いつ、どこから取得したかを確認できるようにするため。
列の形は [docs.queria.io/publish/conventions](https://docs.queria.io/publish/conventions#元のファイル) にある。

ファイル本体は、配布元の規約が再配布を認めていれば FDL のアセットとして入れる。配布元が停止していても作り直せ、
同じファイルを何度も取得せずに済むようにするため。再配布を認めていない配布元のファイルは入れない。
決まりより前に作ったデータセットは、取得の処理を次に直すときに合わせる。

- 取得するのは、ファイルごとに 1 回の実行で 1 回だけにする。処理を並列に分けるときも、分けたそれぞれから配布元に取りに行かない
- 配布元のファイルを使うほかの処理は、配布元でなくアセットか公開済みのテーブルから読む
- 中身が変わらないファイルは、バージョンを重ねても 1 回だけ保存される。前の中身のファイルは、それを指す行が
  残っているバージョンが無くなると削除される。残したいときは `source_file` に前の行も残す

- アセットにするファイルは `data/assets/<sha256>.<拡張子>` に置く。アップロードするときのメディアタイプは拡張子から決まる
- アセットを指す列に、テーブルの `<model>.tabledoc.yml` で `asset: true` を付ける。付けないと `--assets` を渡しても何もアップロードされない。
  `fdl push` は、`asset: true` の列にリポジトリにも手元にも無い sha256 があると止まる。
  `source_file` に再配布できないファイルが混ざるときは `sha256` 列には付けず、アセットにしたファイルの sha256 だけを入れて
  ほかは NULL にした列（`asset_sha256`）に付ける
- `scripts/build.sh` で `mkdir -p data/assets` と `export FDL_ASSETS="${FDL_ASSETS:-$PWD/data/assets}"` を書く。
  `fdl commit --assets` はフォルダが無いと止まるので、アセットにするファイルが無い回もフォルダを作る。
  `build-fdl.sh` が `fdl commit --assets` に渡し、`fdl push` でリポジトリに無いファイルだけがアップロードされる
- 前のバージョンのファイルを読み直すときは、アセットにしたファイルのうち手元に無いものをリポジトリの `assets/<sha256>` から取得し、
  sha256 を確認してから使う。再配布できずアセットにしていないファイルだけを URL から取得し直す
- `source_file` も raw → stg → mart で作る。raw は取得の記録（Parquet）を読む
- 取得には `shared.fetch.fetch_file` を使う。`source_file` の 1 行（`url`・`sha256`・`bytes`・`media_type`・`retrieved_at`・`etag`・`last_modified`）を返し、
  前回の行を `previous` に渡すと条件付き GET で変わっていないファイルのダウンロードをスキップする。
  ファイルが手元に無くてもアセットにあるなら `stored=True` を渡す
- `fetch_file` の `check` に、期待した形式かを確かめる関数（ZIP なら `zipfile.is_zipfile`）を渡す。配布元が停止中に、
  ファイルの URL で状態コード 200 とお知らせのページを返すことがあり、確かめないと更新されたファイルとして保存してしまう
- 取得のときに応答の `ETag`・`Last-Modified` も記録する。次の取得で `ETag`・`Last-Modified`・サイズが前回と同じで、
  そのファイルが手元か（アセットなら）リポジトリにあるときだけダウンロードをスキップする。
  `ETag` と `Last-Modified` がどちらも無い応答は比較せずに取得する

## 時点の持ち方

調査や統計のように、提供元が定期的に公表し直すデータの過去の時点は、FDL のバージョンでは持たない。
バージョンは Queria がビルドした時刻で、調査の時点ではなく、利用者が探しにくいため。

- 回をまたいで同じ定義で比べられるもの（人口・施設一覧など）は、最新だけの表と、時点の列（`year` など）を持つ `<名前>_history` 表の 2 つにする。例は `municipalities` と `municipalities_history`
- 回ごとに定義や粒度が変わるもの（地域危険度など）は、回ごとに表を分ける（`<名前>_round_9`）。定義の違いは各表の説明に書く
- 同じ URL の中身を毎回上書きする提供元は、過去の回を取り戻せない。取得したファイルを [元のファイル](#元のファイル) のとおり `assets/` に残す。
  ファイルを残さない判断は、あとから取り返せない
- 取得が遅れて落とした過去の回は、取れた時点から残す。取れなかった回があることは、表の説明に書く

## 名前

データセット・スキーマ・テーブル・列の名前は、利用者の SQL に残る。公開した後は変えない。

- データセットは配布元の短い名前（`e_stat`・`mlit`）。複数の配布元を集めたものと Queria が作るものは用途の名前（`sanitation`・`area_profile`）。配信システムの製品名は使わない
- スキーマは話題の英語の名前。`main` は使わない
- テーブルは 1 行が表すものの複数形（`minutes.speeches`）。スキーマ名・データセット名・層を重ねない。
  `dbt_project.yml` に `vars: {public_names: true}` を書くと `macros/generate_alias_name.sql` が外す
- 名前は英語の一般名詞の `snake_case`。ローマ字（`kaigo`）や制度・システムの固有名は使わない
- 列名は [queria-io/ontology](https://github.com/queria-io/ontology) の `data_elements.csv` の正式名にする
  （`local_government_code`・`prefecture_code`・`latitude`・`longitude`・`legal_entity_number`）。別名（`lg_code`・`lat`・`corporate_number`）は使わない。
  一般のデータは schema.org、日本の公的データは GIF に揃え、列の `entity:` に書くコード体系の名前は実体の語彙に揃える
- vocabulary に無いもの: 形は `geometry`、その行のメッシュは `mesh_code`、上位のメッシュは大きさで `mesh_80km_code`・`mesh_10km_code`・`mesh_1km_code`・`mesh_500m_code`・`mesh_250m_code`、
  都道府県と市区町村が混ざる地域コードは `area_code`、取得した時刻は `retrieved_at`、日付と日時は `<何の>_date`・`<何の>_at`、
  年と年度は `year`・`fiscal_year`、真偽は `is_<形容>`・`has_<名詞>`、単位のある数は単位を末尾に（`_m`・`_m2`・`_yen`・`_count`）
- 配布の標準形式を写す表（GTFS の `stops`、Overture の型、自治体標準オープンデータセットの定義書の列）は標準の名前のまま。
  `dbt_project.yml` の `vars: {standard_tables: ["main.stops", "ods.*"]}`（スキーマ.テーブル、`*` は任意）に書く

`scripts/build-fdl.sh` はビルドのあとに `scripts/check_names.py` を実行し、この決まりに合わない名前をログに出す。
`NAMES_STRICT=1` のときは止まる。検査するのはスキーマ `main`、テーブル名の接頭辞、公開された raw・stg のテーブル（「層の切り方」のとおり出荷しない）、
`snake_case` でない名前、vocabulary の別名とここで決めた名前の別名（`fetched_at`・`mesh1` など、`office_lat` のような末尾も）。
複数形かどうかとローマ字かどうかは検査しない。

## 記述の規約

データセットについて分かったことを、カラム・テーブル・データセットのどの階層に
書くか、`topics` に何を入れるかは
[docs.queria.io/publish/writing-descriptions](https://docs.queria.io/publish/writing-descriptions)
にある。ここには置かない。このリポジトリを使うのは queria 自身の
データセットだけだが、規約はすべての発行者に等しく効くため。

`scripts/check_descriptions.py` は、`tabledoc.yml` と `*.tabledoc.yml`（[v2 だけの公開](#v2-だけの公開)のデータセットでは `datapackage.json`・`*.fdl.yml`・`*.fdl.md`）をその規約に照らし、合わない箇所を出す。
PR の検査（`check.yml`）は出すだけで止めない。`--strict` を付けると、1 件でもあれば失敗する。

```bash
uv run --with pyyaml python shared/scripts/check_descriptions.py .
```

- `title` と `description` に `ja` と `en` の両方がある（データセット・スキーマ・テーブル・列）
- データセットの説明は 200 字まで。「出典」で始まる段落は数えない
- テーブルの説明は、最初の段落が 120 字まで、箇条書きが 3 個まで
- 列には `title` がある。`title` は 20 字までで、括弧を使わない。列の説明は 100 字まで
- 説明に SQL・検証の結果・行数を書かない
- データセットとテーブルの説明の文は、です・ます調で終える

出典の表示と、利用規約が表示を求めるクレジットや「加工して作成」の文は、データセットの説明の「出典」で始まる段落に書く。
規約が決めた文言は、言い換えたり短くしたりせず、そのまま書く。スキーマやテーブルの一部だけに当てはまる表示は、そのスキーマ・テーブルの説明に書く。
README.md や `licenses` だけに書くと、データセットのページの説明の欄に表示されない。

クックブックの原稿だけは事情が違う。各リポジトリの `docs/*.md` に置いたものが
docs.queria.io のクックブックに取り込まれる。取り込みはカタログに登録済みの
リポジトリからしか行われないので、これは first-party 固有の話になる。

メタデータは `tabledoc.yml` と、テーブルごとの `<model>.tabledoc.yml`（モデルの `.sql` の隣、ガイドは同じ隣の `<model>.md`）にだけ書く。
1 つのテーブルの説明を 1 つのファイルにして、どのテーブルの説明かをファイル名で分かるようにするため。
dbt の yml にはテストなどビルドに要るものだけを書き、`description` と `meta` は書かない（`scripts/check_models.py` が止める）。
dbt はモデルのフォルダの yml をすべて構文解析するので、`.dbtignore` に `*.tabledoc.yml` を書く（無いと `tabledoc load` が止める）。
配布されるのは `tabledoc load` がカタログの `_tabledoc` スキーマに書くテーブルで、その入力はこれらのファイルだけ。
ビルドと保守の手順は README.md ではなく CONTRIBUTING.md に書く（README.md はデータセットの概要として Queria に表示される）。

## 指標の定義

テーブルから出せる指標（完全失業率・人口など）は、そのテーブルの `*.tabledoc.yml` に書く。値の式は `metrics` に、
見せ方は `annotations.queria.metrics` に、指標の名前をキーにして書く。

```yaml
metrics:
  - name: unemployment_rate
    expr: "avg(value) filter (where indicator_code = '08' and frequency = '月次')"
annotations:
  queria:
    metrics:
      unemployment_rate:
        title: {ja: 完全失業率, en: Unemployment rate}
        aliases: [失業率]
        unit: {ja: "%", en: "%"}
        time: {column: time, label: time_name}
        by: [{column: area_code, label: area_name}]
        default: {area_code: "00000"}
        chart: [trend]
        caveats: {ja: 原数値です。, en: Not seasonally adjusted.}
```

- 指標の条件は `metrics` の `expr` に全部書く（`avg(value) filter (where indicator_code = '08')`。`agg` は書かない）。`metrics` だけを読んでも同じ値になるようにするため。1 つの列から複数の指標が出る表は、指標ごとに `metrics` の名前を分ける
- `where`（省略可）: 読む行を減らすために、同じ条件をもう一度書く。`expr` に同じ条件が無いと `check` が失敗する
- `time`: 時点の順に並ぶ列（`column`）と、表示に使う列（`label`）。時点の列が無い表は `label: {ja, en}` に時点を書く
- `by`: 指標を分けられる列。列名か、コードと名前が別の列なら `{column, label}`
- `rollup`: 階層になっている列を広い順に書く（都道府県、市区町村）。列なし・1 列目まで・2 列目まで、の高さごとに値を計算する。割合は下の行から足し直せないので、高さごとに式を計算し直す。互いに独立な軸（性別・年齢）は `by` に書く
- `scale`（省略可）: 見せる単位に直す倍率。列が千人なら `scale: 1000` と書き、`unit` は見せる単位（人）にする。読む側が単位の文字を解釈しなくて済むようにするため
- 単位が行ごとに違う表は、`unit: {columns: {ja: unit_ja, en: unit_en}}` と単位の列を書く。値と一緒に単位の列の値が出る
- 軸の列の値が vocabulary の指標の名前（`unemployment_rate`）のときは、`by` の要素に `vocabulary: indicators` と書く。題と別名は vocabulary から取るので、ここには書かない
- `default`: 軸の値を指定しないときに見せる 1 つの値。全国の値のように 1 つに決まる指標だけに書く。書かない指標は順位で見せる
- `chart`: `trend`・`rank`・`map`・`breakdown`・`none`。先頭が既定
- 割合のように 2 つの集計から作る指標は、`agg` を書かず `expr` に式を書く（`sum(a) / sum(b)`）

`scripts/metric_values.py` は、表示指定のある指標だけを処理する。
Ossie では `datapackage.json` の `resources` に登録したローカルの `.ossie.yaml`、`.ossie.yml`、`.ossie.json` または `application/vnd.ossie+json` を読む。
`*.fdl.yml` または `*.fdl.md` の `table` と `annotations.queria.metrics` の名前を、モデルの `source.identifier`（スキーマ名と表名）と指標名に対応させる。
例えば `sum(src_revenue)` のフィールドが `"revenue"` を指す場合、実列に対して `sum(revenue)` を計算する。
対応するのは単一列の sum、max、min、count、avg、median。表示対象の定義が重複した場合や、未対応の式はエラーになる。
従来の表内の `metrics` も読み取れる。同じ指標はどちらか片方だけに定義する。

```bash
uv run --with pyyaml python shared/scripts/metric_values.py check .   # 定義の検査。問題があれば 1 行ずつ出して失敗する
uv run --with pyyaml python shared/scripts/metric_values.py sql .     # 指標ごとの SQL を出す
uv run --with pyyaml python shared/scripts/metric_values.py run .     # 公開中のデータで SQL を実行し、最新の時点の値を出す
```

`write` は、複数のリポジトリの指標と値を Parquet に書く（`duckdb` が要る）。

```bash
uv run --no-project --with pyyaml --with duckdb python shared/scripts/metric_values.py write out/ dataset-e-stat dataset-edinet
```

- `metrics.parquet`: 指標ごとに 1 行。キー（`<データセット>.<スキーマ>.<表>.<指標>`）、題、定義の JSON、既定の値を計算した SQL（`sql`）、計算した日（`computed_on`）
- `names.parquet`: 題と別名ごとに 1 行
- `values.parquet`: 指標と軸の値ごとに 1 行。キー（`<指標のキー>|<軸の値>|…`）、最新の時点の値、1 つ前の値、直近 120 時点の JSON
- 最新の時点の値が NULL の行は書かない
- `default` のある指標は、既定の行と、既定の列を 1 つずつ開いた行（既定の品目の全地域、既定の地域の全品目）だけを書く

`run` は `default` のある指標なら最新の時点の 1 行（値と 1 つ前の時点の値）、無い指標なら `by` の値ごとに最新の時点の 1 行を返す。`rollup` のある指標は、高さごとの行を返す（上の高さの行は下の列が NULL）。
定義を足したら、`run` の値を配布元の公表値と比べる。

## Apply の実行記録

dataset-municipalities、dataset-e-stat、dataset-houjin-bangou の main で共通の Apply を使うと、ジョブの対象一覧と各ディレクトリの開始、失敗、スキップ、ビルド完了を記録します。説明だけの反映や既存バージョンの再送はスキップです。ビルド完了だけでは、提供元の確認やデータの対象期間を判定しません。

取得処理からは、確認できた範囲を次の形で送れます。パスはリポジトリのルートからの相対パスです。

- 自治体の取得は `python3 "$GITHUB_WORKSPACE/shared/scripts/dataset_event.py" checked cities/<name>` を使います。一部しか確認できなかった場合は `partial` にします。
- 法人番号の取得は `python3 shared/scripts/dataset_event.py fetched . YYYY-MM-DD YYYY-MM-DD diff` で開始日と終了日を伝えます。全量を取得した場合は `full` にします。

送信には GitHub Actions の専用の OIDC トークンを使います。呼び出し側では送信時間を6秒以内に制限し、送信に失敗してもビルドを続けます。

## ライセンス

このリポジトリのコードのライセンスは [MIT](LICENSE) です。

## ステージングで GitHub Actions の公開を確認する

Calendar、Ontology、INSEE の各リポジトリで、Actions の「Verify staging publish」から
`main` を選んで手動実行する。通常の公開ジョブは実行しない。
`sync.yml@main` に `staging_check: true` を渡した場合だけ、共通の検証ジョブが動く。

検証用の CLI は scripts/fdl_versions.json の staging_versions で指定します。Calendar と Ontology は 0.55.0、それ以外は staging_check のバージョンを使います。通常の公開ジョブの既定は変わりません。
表のファイル一覧が目録にないバージョンでは、そのコミットの Iceberg カタログから
現在のスナップショットを開きます。削除用のファイルはデータファイル数に含めません。
全表の検証では、Parquet の SHA-256 を Iceberg の記録と照合します。旧目録にファイル一覧がある場合は、
一覧と Iceberg のパスが一致することも確かめ、旧目録だけに記録された SHA-256 も使います。
この検証は Parquet を直接比較するため、削除ファイルが必要な表は検証を中止します。

### 入力宣言の検証

Calendar と Ontology は Verify staging publish の `declared_inputs` を選択します。
郵便番号・IMI・全国地方公共団体コード・日本図書館協会は同じ手動ワークフローでこの検証だけを実行します。
呼び出し側では `staging_check: true` と `staging_inputs: true` を指定します。

1. main のチェックアウトに一時的なデータセット名を設定し、非公開で全表を公開します。
2. 同じランナーで公開版と R2 の HEAD を照合し、初回のストアと判定値を使って事前判定を再実行します。
   外部入力をすべて HTTP 304 または既知の強い ETag で確認できて、ビルドが省略された場合だけ成功します。Git のみなら外部通信はありません。
3. チェックアウト内の対象 SQL を変更し、再ビルドします。対象表が1行減り、初版を親に持つ新版が公開されることを確認します。

FDL のインストールはジョブ開始時の1回です。別ランナーへのキャッシュ復元は測りません。
入力の本文とステージング検証用の R2 読み戻しは別々に扱います。
検証版はステージングに残ります。Git の変更はプッシュしません。

#### ステージングの変更判定時間を比べる

同じ初回公開の実行 ID を使い、下記の `STG_INPUT_CACHE_RUN` を切り替えて毎回新しい実行を開始します。
例として初回の実行 ID が 123 の場合は次の値を使います。

| 値 | 入力照合と2種類の OIDC 認証 | R2 の読み取り |
| --- | --- | --- |
| `serial-123` | 逐次 | AWS CLI |
| `aws-123` | 並列 | AWS CLI |
| `123` | 並列 | curl の AWS SigV4 で逐次取得 |
| `prefetch-123` | 並列 | curl で3ファイルを並列取得（新形式を予測） |
| `fast-123` | 並列 | `prefetch-123` と同じ照合で、2つのリポジトリも同時取得 |

認証を伴うステージングの比較は Calendar・Ontology・郵便番号・IMI・全国地方公共団体コード・日本図書館協会に限定しています。
入力の宣言によってステージングの書き込み権限が増えることはありません。
Compare public checkouts の declared ジョブでは、固定した実データの例をランナー内の
一時ストアにビルドし、同一入力時の省略と SQL 変更時の判定を検証します。リモートには公開しません。

ログの `replay_ms` は処理名と経過ミリ秒です。並列区間は重なるので全体は `total` で比較します。
`storage` は一覧、目録、HEAD の順で検証します。curl 経路の認証情報は標準入力だけで渡します。
どの方式も組織の実行者、非公開設定、バケットとパス、公開版、目録のハッシュ、HEAD と入力を照合します。
ここでの指定はステージング専用です。本番のキャッシュキーには影響しません。

#### 別の Actions 実行でセットアップの省略を検証する

上記と同じ入力宣言の手動検証で、呼び出し側の staging 環境変数 `STG_INPUT_CACHE_RUN` を使います。
未設定なら従来のジョブ内検証を行います。

1. `seed` を指定して初回公開します。公開版の一致を確認した後、判定値と URL ごとの更新情報だけを Actions キャッシュに保存します。
2. 値を初回の実行 ID に変更し、同じ main から新規実行します。指定したリポジトリと実行 ID の完全一致を要求します。
3. 復元時には標準 Python とランナーの curl または AWS CLI で組織の認証、公開版、R2 の目録と HEAD、入力を確認します。
   一致すると uv のセットアップ、FDL の取得、依存関係のインストール、ビルド、公開を省略します。
   入力本文の転送量は判定ログで別に確認します。本文を取得しても SHA-256 が一致すればビルドは省略します。
   キャッシュがない場合や不一致は検証失敗です。通常の本番ビルドは従来どおり通常処理に進みます。
4. 検証後は変数を削除します。テスト用キャッシュは本番と別のキーを使います。

### 初回の準備

1. ステージングの組織で、対象リポジトリごとに GitHub Actions を登録する。
   ブランチは `main`、共通ワークフローは `queria-io/dataset-shared/.github/workflows/sync.yml`。
   組織のサービスアカウントによるトークン交換と、新規作成時の公開元の登録が必要。
2. 呼び出し側の各リポジトリに GitHub Environment `staging` を作り、
   デプロイ元を `main` に限定する。ステージングの API にだけアクセスできる
   Cloudflare Access のサービス用認証情報を、環境のシークレット
   `STG_ACCESS_CLIENT_ID` と `STG_ACCESS_CLIENT_SECRET` に設定する。
   通常の公開に使うキーは不要。
3. 検証用に `queria/calendar_staging`、`queria/vocabulary_staging`、`queria/insee` をステージングで空けておく。
   Calendar と Ontology は検証用の名前と FDL ID を使う。通常のデータセットは上書きしない。

### 別の実行で変更なしの判定を検証する

Calendar と Ontology の Verify staging publish で、両方の実行とも
`full_build` を選ぶ。ステージングのキャッシュは通常の Sync と別のキーに保存する。

1. 呼び出し側の Actions 変数 `STG_DBT_CACHE_RUN` を `seed` にして手動実行する。
   非公開の検証用データセットに初版を公開し、タイトルだけを変えた次の版を公開する。
   カタログと Parquet の再利用を確認し、更新後の判定用 JSON だけを保存する。
2. 変数をその実行 ID（数値）に変更し、同じ main で別の手動実行を開始する。
   前回のキャッシュ、API の公開版、R2 の目録・マニフェスト・HEAD を照合し、入力を取得し直す。
   キャッシュがない場合や dbt・FDL のビルドが省略されない場合は失敗する。再公開はしない。
3. 検証後は変数を削除する。通常の全表検証に戻る。

### Calendar と Ontology の全表を検証する

呼び出し側の Actions 変数 `STG_FULL_BUILD` を `true` にして、同じ手動ジョブを開始する。
確認後に変数を削除すると、次回は下記の少量データの検証に戻る。INSEE は対象外。
新しい実行ごとに非公開の `calendar_full_<run_id>` または `vocabulary_full_<run_id>` を作る。
同じ名前が既にあれば停止する。再度作成するときは新しい手動実行を開始する。

- 検証用コピーのパッケージ名、ID と dbt のカタログ名を合わせ、FDL CLI 0.55.0 と
  通常の `scripts/build.sh` で全表を作る。ビルドに認証情報は渡さない。
- `FDL_V2_STORE` に生成したファイルをステージング専用の一時認証情報で R2 に転送する。
  ファイルをすべて読み戻し、コミットを公開 API に登録して照合する。
- 読み戻した初版から再ビルドする。作業コピーのモデルで Calendar は 2027-12-31、
  Ontology は `ward` だけを除く。公開済みの初版を親としていることと、Iceberg のファイル一覧、
  Parquet のハッシュ、列名、型、重複を含む全行を確認する。検証結果は非公開のまま残る。

### 少量データで確認できること

- 組織のサービスアカウントで交換し、初回は非公開のデータセットを新規作成する。
  再実行では同名の作成エラーだけを許し、既存の非公開データセットを確認する。
- Calendar は内閣府の祝日 CSV の日付と名称、Ontology は data_elements.csv の名前とタイトルを使う。
  初回に全行、次に末尾の 1 行を除いた表を公開し、Parquet の値を全件照合する。
  INSEE は実行番号と試行番号を含む 1 行の表を 2 回書く。
- 毎回 OIDC から R2 の一時認証情報を取得し、FDL の commit、push、publish を実行する。
  バケットとデータセットの保存先が検証用の値と一致しない場合は書き込まない。
- R2 から最新コミットと Parquet を読み戻し、行数とハッシュを確認する。
  公開 API にコミットを登録した後、同じデータセット ID の `catalog_etag` と照合する。
  ログに `Verified service account` と異なる 2 つのコミット ID が残る。履歴は次の実行用に残す。

302 は Access の設定、403 はログにある API の登録条件とリポジトリ ID を確認する。
途中まで作成されたデータセットを削除する必要はない。公開済みの最新コミットがこの検証の
メッセージと FDL ID を持たないときは、管理者が内容を確認するまで更新しない。

## PR で v2 のビルドを検証する

`.github/workflows/verify-build.yml` を pull_request のジョブから SHA を指定して呼びます。
必要な権限は contents の read だけです。データセットが直下にない場合は
`with.directory` にリポジトリからの相対パスを指定します。秘密情報は渡しません。

固定した依存でモデルの規約と dbt の参照を検査し、Python テストがあれば実行します。
同じ仮想環境を一時プロジェクトから使い、2 行を DuckLake に書き、別環境の FDL で
ローカルに公開します。Iceberg の目録から Parquet をたどり、行数、DECIMAL、NULL を照合します。
原典のダウンロード、全件変換、リモートへの公開は検証範囲に含みません。
共通スクリプトを更新するときは、ワークフロー内の tools の SHA も更新してください。

### 上流の公開コミットを切り替えるステージング検証

Deflator、地域分類、世界地域プロファイルで Verify staging publish を main から手動実行します。
使い捨ての作業コピーで、e-Stat の公開カタログを変更判定と dbt の両方で同じ ID に固定します。
初回公開の後、同じ ID で判定と公開状態を照合し、次に別の公開 ID で全表を作り直します。
検証用の出力先は実行ごとに異なる非公開データセットです。
対象の指標に変化がなくても公開の検証を続けるため、隔離ストアでのビルドに限り
`FDL_ALLOW_EMPTY=1` を渡します。本番で出力が同じ場合は従来どおりコミットを省略できます。

PR の Replay published upstream versions では、同じ手順のうちローカルストアへの公開までを
GitHub Actions 上で実行します。ステージングの認証情報は使いません。
固定したカタログが失効した場合は公開中の ID を2つ選び直してください。
