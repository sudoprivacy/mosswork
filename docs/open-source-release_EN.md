# mosswork source release notes

[中文](open-source-release.md)

This document is for maintainers and describes source export, verification and release requirements for [mosswork](https://github.com/sudoprivacy/mosswork). The current source version is `0.0.18`; the main project and own communication module use MIT.

This repository provides source code; server images and Windows/macOS enterprise clients are generated according to the corresponding build documents. Release material is distributed through [this repository's Releases](https://github.com/sudoprivacy/mosswork/releases); binary installers require separate target-platform verification and records of signing and notarization status.

## Source scope

- Use Chinese for the default homepage and retain the English edition, English and Chinese employee guides, contribution guide, security policy, and deployment and build instructions.
- Keep the original MIT license and contributor notices in the root and the communication service. See [NOTICE](../NOTICE_EN.md) for third-party sources and distribution scope.
- This distribution disables server/Python-package online update CLI/API, upstream one-click installers and `make publish` / `publish-test`. Native company clients use the official complete-client stable update channel; server upgrades use this repository's release images or source.
- The public copy excludes Git history, local tool configuration, runtime environment files, browser sessions, deployment records and build artifacts.
- The `office-automation` expert and its avatars are excluded because bundled document skills restrict redistribution. Tests and examples use experts included publicly; independent document-processing libraries and local tools are unaffected.
- Employee quick start uses [Markdown](user-guide_EN.md); the source release excludes generated `docs/user-guide.html` and the upstream personal-edition introduction `docs/mosswork-introduction.html`.
- The source release excludes FnOS packaging tools and the upstream release-asset download-table generator.
- Upstream workflows remain inactive in `.github/upstream-workflows/` with the `.disabled` extension. The `PROJECT_WORKFLOWS` inventory in `tools/export_public_source.py` controls which project workflows remain active in public exports.

## Tag releases

Push a tag exactly matching `v<pyproject.toml version>` after exporting, checking and committing the complete public source. The current version corresponds to `v0.0.18`. Select the matching tag when running formal publication manually.

To build a single-host offline installer from a branch, select the branch under **Actions → mosswork release → Run workflow** and leave all inputs at their defaults. Download the required `moss-server-{scripts,deploy,images,postgres,clients}-<tag>-linux-amd64-run-<run ID>` artifacts. Extract them into one directory. For a complete first installation, download all five and run `sudo bash install-moss-server.sh --offline`. The scripts artifact contains the installer and SHA256SUMS.txt. Artifacts are retained for seven days. Whenever CI builds a DMG, it signs the macOS app and DMG with Developer ID, notarizes both with Apple and verifies Gatekeeper acceptance before uploading the installer.

On `feature/event-prd-complete` or `codex/dev-cos-bundle`, a run with default inputs also provides a single ZIP under `mosswork/dev/` in Beijing COS. Download it from the run summary. The filename includes the Beijing date, run ID and attempt number. Extract it and run `sha256sum -c SHA256SUMS.txt` in that directory to verify the script, deployment archive, server images, PostgreSQL image and client installers. Then run `sudo bash install-moss-server.sh --offline`.

For native package qualification before merging or tagging, dispatch the workflow with `qualify_clients_only` enabled. It accepts a current branch, builds both native clients from the complete exported source and invokes the actual executable's full-runtime verification. This mode skips server images and GitHub and COS publication and never creates or changes tags. Normal publication still requires the matching release tag.

The release includes two client installers, a macOS 13+ ARM64 DMG and a Windows amd64 EXE. Both include the offline local runtime, document tools and checksum-pinned FFmpeg from the public Sudowork mirror. Windows includes Microsoft's signed offline WebView2 installer. For a release with the SudoCode bootstrap, qualify the macOS installer on the default branch with both `qualify_clients_only` and `sign_bootstrap_candidate`. The release environment needs read access to the pinned Stack input. Verify the Developer ID signature, Apple notarization ticket and Gatekeeper result from that build. Select its release tag with `MOSSWORK_SIGNED_BOOTSTRAP_RELEASE_TAG` for publication. The Windows client is unsigned.

Server images are distributed as `moss-server-images-<tag>-linux-amd64.tar.gz`. The archive includes moss-server, moss-enterprise and moss-server-im. The matching moss-server-postgres archive supplies PostgreSQL. moss-server supports Linux amd64 only. The installer verifies checksums and imports the images with Docker, and Compose uses only local images. The separate `mosswork-client-updates-<tag>.tar.gz` carries one Windows EXE and one macOS DMG. The login page serves the native installers with the company origin encoded in their filenames. GitHub Release publication waits for both clients and the amd64 server image. Prereleases do not update `latest`, and published releases cannot be overwritten. Public source, deployment assets, build records, image IDs and SHA-256 checksums are attached to the same release.

`moss-harness` is maintained in `packages/moss-harness` and built into both server and client runtimes. Its `moss_harness-<version>-py3-none-any.whl` is also attached to the release.

Allow `GITHUB_TOKEN` to write Releases. Packages permissions and registry credentials are not needed. Publication checks that each asset is below GitHub's 2 GiB limit and generates SHA-256 checksums. See the [deployment guide](../docker/enterprise/INSTALL.md) (Chinese) for installation, persistent data and upgrades.

## Export and verification

Native automatic updates require a complete Mac application ZIP and a Windows executable with its matching runtime embedded, named `-update.zip` and `-update.exe`. Never use the NSIS installer as a replacement application executable. `tools/desktop_update_manifest.py` derives `desktop-update.json` from the actual files before the final `SHA256SUMS.txt` is written. The generator and native client share `desktop/src/internal/desktopupdate/targets.json`. Prereleases do not generate a stable feed.

CI publishes to GitHub Releases and Tencent COS. Release macOS apps and DMGs require Developer ID signing, Apple notarization, stapled tickets and Gatekeeper verification. Both COS workflows use the same concurrency group. They publish the immutable release and installer aliases before updating `latest/desktop-update.json`. An older mirror run cannot roll back the stable feed. The server reads this feed and serves complete updates through `/api/update/desktop/`.

All changes between formal releases accumulate in the enterprise repository and share one current pending-release entry point. Export candidate source from the complete worktree, including uncommitted changes and new tests from earlier fixes. Record verification status separately instead of splitting fixes into parallel pending releases. Keep older snapshots only for traceability.

Run in the development repository; the output must be a new directory outside the repository that does not already exist:

```sh
python3 tools/export_public_source.py --output /absolute/new-directory/mosswork-Enterprise
python3 tools/check_public_source.py --root /absolute/new-directory/mosswork-Enterprise
```

The export tool uses Git-tracked and unignored files as candidates and copies the current worktree, including uncommitted changes. It does not modify the Git index, branches or remotes. Use a new output directory for each source snapshot.

Exports normalize CRLF to LF in Git-classified text, including dirty and untracked source, regardless of the host's checkout settings. Files marked `-text`, binary data and symbolic-link targets keep their original bytes. The manifest hashes the exported bytes after normalization. POSIX shell scripts and `.command` launchers also require LF in `.gitattributes`, including templates copied into runtime payloads.

To refresh the pending-release entry point, export to a new temporary directory and verify it first, then update the source, archive, change list and checksums at that entry point. Retain the previous snapshot as history. Subsequent changes still belong to the same pending release. Before the final build, compare the complete worktree with the candidate manifest again to confirm that nothing is missing; build installers and runtime payloads from that final source together.

`PUBLIC_SOURCE.json` records the source HEAD, `source_worktree_dirty`, export scope and per-file SHA-256. `source_worktree_dirty=true` means the snapshot includes uncommitted changes and must be identified by the per-file manifest and source archive SHA-256. Formal releases export from a clean worktree at a specified commit and keep the corresponding tag, manifest and checksums.

The verification tool checks manifest digests, local links, anchors and images in the main documents, expert prompt files and experts referenced by command examples, and blocks upstream images, download entry points and packaging identity leakage. Archived inactive upstream workflows, provenance acknowledgments and old installers with valid entry guards are not treated as usable distribution entry points. Symbolic links may only point to relative paths inside the release scope; digests cover link text. Built-in credential pattern screening is limited and is not a complete security or license audit.

## Build prerequisites

The server supports Linux + Docker Engine + Compose; commands are in [Enterprise deployment and recovery](../docker/enterprise/README_EN.md). Builds must reach base images and dependencies. The image archives include the application, communication service and PostgreSQL. The destination host only needs Docker Engine, Compose v2 and shell tools; it can then import the downloaded archives and start the stack offline.

Client builds are in [Desktop builds](../desktop/README.md). Release CI targets Windows amd64 and macOS 13+ ARM64. `desktop/package-company.py` reads provenance from `PUBLIC_SOURCE.json` for exports, or Git HEAD/worktree state in a checkout. Exported sources do not need a new Git commit.

Login bundles, `company-dashboard.zip` and generated manifests are not distributed with the source. The full desktop packager builds these from source; building the shell alone requires generating the resources according to the desktop documentation.

## Repository and security entry points

- Issues and suggestions: [this repository's Issues](https://github.com/sudoprivacy/mosswork/issues).
- Security reports: follow [SECURITY](../SECURITY_EN.md) for the private channel; do not post vulnerability details in an issue.
- Contribution branches: open pull requests from a working branch against this repository's `main`; see [Contributing](../CONTRIBUTING_EN.md).
- When creating a new distribution repository, use a verified source snapshot; retain provenance through NOTICE and PUBLIC_SOURCE.

## Release checklist

- Identity of the corresponding commit or candidate snapshot, source archive and SHA-256; directory and archive contents match file by file.
- Version, Harness version, main and communication schema, and device/company-runtime protocol requirements.
- Build platforms and architectures, dependency versions, build commands, server deployment and client installation instructions.
- Platforms and architectures actually verified, plus unverified installation, signing, notarization, capacity, upgrade and recovery items.
- Known limitations, data boundaries, pre-upgrade backup and rollback steps; planned capabilities such as group bots are not listed as delivered.
- LICENSE, NOTICE, communication service and third-party licenses. When distributing installers, include the licenses for FFmpeg, WebView2, Python and other components actually shipped; a source-package check does not replace a binary distribution check.
- If images or installers are provided, publish the unique tag/digest, architectures, SHA-256, signing and notarization status; do not reuse the same formal tag for different source.

Desktop bundles and the Windows assembly use `io.github.sudoprivacy.mosswork`; Docker image metadata points to this repository. Binary releases must specify image addresses, signing identity and upgrade steps; keep employee working folders, account configuration and task receipts before upgrading. Python import paths, CLI commands, environment variables and database names keep the `mosswork` convention.
