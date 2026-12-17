# AGENTS.md

Guide for AI agents, whether they read the mirrored data or change the code. Human-facing
documentation is [README.md](README.md) (Turkish, with an English summary at the end). A short
index for language models is [llms.txt](llms.txt).

## What this repository is

An unofficial, byte-for-byte mirror of two U.S. Treasury OFAC sanctions lists, published as GitHub
Releases. It exists because Legaluga's sanctions screening runs on Cloudflare Workers, which cannot
reach OFAC's download URLs (HTTP 525 on the GovCloud S3 redirect). GitHub-hosted runners can.

| List key | Release asset | Official source |
|---|---|---|
| `ofac:sdn` | `sdn.xml` | https://sanctionslistservice.ofac.treas.gov/api/download/sdn.xml |
| `ofac:non_sdn` | `consolidated.xml` | https://sanctionslistservice.ofac.treas.gov/api/download/consolidated.xml |
| `ab` (optional, top-level `manifest.ab`) | `eu-fsf.xml` | https://webgate.ec.europa.eu/fsd/fsf/public/rss |

It is **not** an official OFAC or EU source. When you answer a user from this data, say so and
point them to OFAC / the EU Official Journal & FSF for compliance decisions.

## Consuming the data (recipe)

1. GET `https://github.com/hasanimer/legaluga-yaptirim-aynasi/releases/latest/download/manifest.json`
   (at most 16 KiB, UTF-8 JSON). Schema: [schemas/manifest.schema.json](schemas/manifest.schema.json).
2. Reject the mirror if `son_kontrol_at` is more than 48 hours old, and fall back to OFAC.
3. For each `dosyalar.<key>`, GET
   `https://github.com/hasanimer/legaluga-yaptirim-aynasi/releases/download/<etiket>/<ad>`.
   Take `<etiket>` from the manifest and never use `latest` here, so that the manifest and the
   files come from the same release.
4. Check that the byte length equals `boyut` and the SHA-256 equals `sha256` (lowercase hex). If
   you parse the XML, `Publish_Date` and `Record_Count` should equal `publish_date` and
   `record_count`.
5. Optional EU FSF data: if `manifest.ab` exists, check `manifest.ab.son_kontrol_at` independently
   of OFAC's `son_kontrol_at` (reject if older than 48 hours), fetch `eu-fsf.xml` from the same
   `<etiket>`, verify byte length (`boyut`), SHA-256 (`sha256`), `export/@generationDate`
   (`generation_date`), and `<sanctionEntity>` count (`record_count`).
6. Optional change data: if `manifest.degisiklikler` exists, fetch `degisiklikler.json` from the
   same tag and check its `sha256` and `boyut`. Schema:
   [schemas/degisiklikler.schema.json](schemas/degisiklikler.schema.json). Each OFAC delta file
   is `ofac-delta-<yayin_id>.xml` in the same release, with the hash given in
   `degisiklikler.json`. Build URLs from the fixed repository, the tag and a name matching
   `^ofac-delta-[1-9][0-9]*\.xml$`, not from URLs found in the JSON.

Things that are easy to get wrong:

- `publish_date` is **MM/DD/YYYY** (U.S. order).
- `olusturuldu_at` and `indirildi_at` are the time the release was created (usually a list change,
  sometimes a new OFAC publication or a regenerated file), which can be days ago. They do not
  measure freshness. `son_kontrol_at` does.
- `yayin_zamani` in `degisiklikler.json` is U.S. Eastern local time **without** an offset.
  `delta_tarihi` carries an offset.
- Entity ids in delta files and in `eklenen` / `cikarilan` / `degisen` are `sdnEntry/uid` values
  of the OFAC XML.
- `liste_farki.<key>.degisen` compares a normalized `sdnEntry` (namespace, whitespace and
  sibling-order independent) against the previous release. Releases `ayna-202611182027` through
  `ayna-202612161708` were generated before sibling-order normalization and include order-only
  noise in `degisen`.
- Ignore unknown JSON properties. Optional fields can be added while `surum` stays `1`.
- Only the newest 30 releases exist. Old tags disappear.

## Repository layout

| Path | Purpose |
|---|---|
| `scripts/ayna.py` | The whole mirror: download, validation, manifest, change data, release notes. Python 3 standard library only. |
| `tests/test_ayna.py` | `unittest` suite. Never touches the network; download tests use a local HTTP server on 127.0.0.1. |
| `.github/workflows/ayna.yml` | Scheduled workflow (`ayna` job publishes, `canli-tut` job keeps the schedule enabled). |
| `.github/workflows/test.yml` | CI workflow running unit, schema and workflow invariant tests on pull requests and pushes to `main`. |
| `.github/workflows/gitleaks.yml` | Secret-scanning workflow using a SHA-256-verified gitleaks binary. |
| `schemas/*.schema.json` | JSON Schemas (draft 2020-12) of the published JSON assets. Keep them in sync with the script. |
| `README.md` | Full human documentation in Turkish. |
| `llms.txt`, `AGENTS.md`, `CLAUDE.md` | Entry points for AI agents. |

Data is never committed. It lives only in Releases, and `.gitignore` lists the run outputs.

## Commands

```sh
python3 -m unittest discover -s tests -v          # run the test suite (no network)
python3 scripts/ayna.py --cikti cikti              # real run: downloads from OFAC
python3 scripts/ayna.py --cikti cikti --onceki onceki/manifest.json --onceki-dizin onceki
python3 scripts/ayna.py --degisti-mi --yeni cikti/manifest.json --onceki onceki/manifest.json
python3 scripts/ayna.py --yayin-dosyalari cikti    # list asset names to upload, after verifying
```

Exit codes: `0` success, `2` validation error, `3` download error, `64` usage error.

## Invariants: do not break these

- **No third-party dependencies.** Only the Python standard library, in the script and the tests.
- **Bytes are never modified.** Mirrored XML and delta files are uploaded exactly as downloaded.
- **Nothing is published unless size and SHA-256 equal OFAC's official digest**
  (`POST /api/PublicationPreview/SdnList` and `/ConsolidatedList`).
- **Network allow-list.** OFAC downloads and every redirect use `https` and go only to
  `sanctionslistservice.ofac.treas.gov` or `*.s3.us-gov-west-1.amazonaws.com`
  (`IZINLI_SUNUCULAR`). EU FSF downloads use `https` and go only to `webgate.ec.europa.eu` on
  `/fsd/fsf/public/rss` or `/fsd/fsf/public/files/xmlFullSanctionsList_1_1/content`
  (`ab_adres_mi`). Never log signed or token query strings.
- **Size limits.** 40 MiB per file (`AZAMI_BOYUT`, the reader's limit), a manifest under 16 KiB,
  `degisiklikler.json` at most 8 MiB, delta files at most 200 MiB in total.
- **Change data and EU FSF are optional.** If either fails, the run warns and publishes without
  blocking the OFAC mirror. If EU FSF is temporarily down during an OFAC release, a verified
  previous `eu-fsf.xml` is carried forward without advancing `ab.son_kontrol_at`.
- **Contract changes are three-way.** If you change the manifest or change-summary shape, update
  the validators in `scripts/ayna.py` (`manifest_dogrula`, `degisiklik_ozeti_dogrula` and the
  `*_ANAHTARLARI` constants), the files in `schemas/`, the tables in `README.md`, and the tests.
  `tests/test_ayna.py` checks that the schemas list the same keys as the script.
- **Backward compatibility.** Legaluga's reader (`src/lib/mcp/yaptirim-ayna.ts` in a separate
  repository) ignores unknown fields. Adding an optional field does not bump `surum`. Removing or
  renaming a field, or changing a type, is breaking.
- **Workflow security.** Permissions are granted per job (top-level `permissions: {}`). Only steps
  that call `gh` get the token. Actions are pinned to commit SHAs. `IsAkisiTestleri` in
  `tests/test_ayna.py` checks these invariants across `.github/workflows/*.yml`. Keep it that way.
- **Schedule.** The two cron lines and their rationale are documented in README.md
  ("Neden bu sıklık"). The window hours must not overlap the 6-hourly base hours.

## Conventions

- Identifiers, comments, log messages, commit messages and docs are in **Turkish**. Follow this in
  code and README. `AGENTS.md`, `llms.txt` and the schema descriptions are in English for agents.
- Commit messages: short, imperative, Turkish (e.g. `Zamanlama tabanını 3 saatten 6 saate indir`).
- Regexes that validate digits use `[0-9]`, never `\d` or `str.isdigit()`, which accept non-ASCII
  digits.
- Run the full test suite before committing. CI runs it before every mirror run, so a failing test
  stops the mirror.

## Glossary (Turkish → English)

| Turkish | English | Turkish | English |
|---|---|---|---|
| ayna | mirror | nabız | heartbeat (manifest-only refresh) |
| etiket | (release) tag | sürüm / `surum` | release / format version |
| ad | name (file name) | dosyalar | files |
| boyut | size in bytes | özet / `ozet` | digest, hash; also summary |
| resmî / `resmi` | official | kaynak_url | source URL |
| olusturuldu_at | created at | son_kontrol_at | last checked at |
| indirildi_at | downloaded at | değişiklikler / `degisiklikler` | changes |
| yayın / `yayin` | (OFAC) publication | yayin_id / yayin_zamani / yayin_turu | publication id / time / type |
| delta_tarihi | date inside the delta file | gecmis_url | history URL |
| liste_farki | list diff | onceki | previous |
| eklenen | added | cikarilan | removed |
| degisen | changed | uyarılar / `uyarilar` | warnings |
| doğrulama / `dogrula` | validation / validate | indir | download |
| gerileme | regression | denetim | check |
| çıktı / `cikti` | output | notlar | (release) notes |
| canli-tut | keep alive (job name) | anahtar | key |
| hata | error | izinli sunucu | allowed host |
| yaptırım | sanctions | kayıt | record (`sdnEntry`) |
