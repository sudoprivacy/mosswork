# 在 GitHub 发布多机部署包

本手册供 mosswork 发行维护者使用。全容器安装交付一个 Linux amd64 归档和整包 SHA-256，包内附[架构说明](../docker/enterprise/offline/架构说明.md)和[离线部署操作手册](../docker/enterprise/offline/README-运维.md)，涵盖单机首装、多机首装与上线后扩容。

## 从分支构建离线 Compose 候选包

将改动推到待验收分支，在联网构建或交付机执行下列命令。将 `REF` 和 `RUN_ID` 换成本次分支与对应的运行编号。候选工作流将归档、摘要和下载脚本保存在 Actions artifact 中，保留七天。

```bash
REPO=sudoprivacy/mosswork
REF=codex/web-control-worker
gh workflow run mosswork-release.yml --repo "$REPO" --ref "$REF" -f offline_bundle_only=true
gh run list --repo "$REPO" --workflow mosswork-release.yml --branch "$REF" --limit 5
gh run watch "$RUN_ID" --repo "$REPO" --exit-status
ARTIFACT=$(gh api "repos/$REPO/actions/runs/$RUN_ID/artifacts" --jq '.artifacts[].name | select(startswith("offline-compose-"))')
gh run download "$RUN_ID" --repo "$REPO" --name "$ARTIFACT" --dir ./candidate
(cd ./candidate && sha256sum -c *.tar.gz.sha256)
```

正式标签按下节流程发布。在联网交付机从同一 Release 取下载脚本并合包，再把完整归档和可信摘要上传至目标机。

```bash
gh release download "$TAG" --repo "$REPO" --pattern fetch-bundle.sh --dir ./release-tools
bash ./release-tools/fetch-bundle.sh --tag "$TAG" --output ./delivery
(cd ./delivery && sha256sum -c "moss-server-$TAG-linux-amd64.tar.gz.sha256")
```

下面的 `MULTIHOST.md` 命令用于分开领取配置包和镜像的交付方式。

## 准备发行提交

把已验收的源码、部署文件、`tools/package_multihost.py` 和 `.github/workflows/mosswork-release.yml` 纳入发行提交并合入 `main`。确认维护者指定的版本、提交和签名环境。完整发行还会构建桌面客户端并附在 GitHub Release 上。Apple 签名要求见[发行说明](open-source-release.md)。

在干净目录预演公开源码导出、部署包生成和解包校验。以下命令在仓库根目录用 Bash 执行，构建目录由 `mktemp` 创建。

```bash
set -euo pipefail
OUT=$(mktemp -d)
python3 tools/export_public_source.py --output "$OUT/source"
python3 tools/check_public_source.py --root "$OUT/source"
python3 "$OUT/source/tools/package_multihost.py" "$OUT/multihost.tar.gz"
tar -xzf "$OUT/multihost.tar.gz" -C "$OUT"
(cd "$OUT/moss-server-multihost" && sha256sum -c SHA256SUMS)
```

## 触发 GitHub Actions

维护者在已批准的发行提交上执行下列命令。`TAG` 使用 `pyproject.toml` 中版本加前缀 `v`。先核对 GitHub 远端和提交哈希，再创建新标签。已有同名正式 Release 时，保留原发行，按维护者确定的新版本重新准备。

```bash
set -euo pipefail
REPO=sudoprivacy/mosswork
TAG=v$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
git remote get-url origin
git rev-parse HEAD
git tag -a "$TAG" -m "mosswork $TAG"
git push origin "refs/tags/$TAG"
gh run list --repo "$REPO" --workflow mosswork-release.yml --commit "$(git rev-parse HEAD)"
```

用 `gh run watch RUN_ID --repo "$REPO" --exit-status` 跟踪上一步对应的运行。工作流导出公开源码，从同一份归档构建 Linux amd64 镜像，把源码归档 SHA-256 写进应用和通信镜像标签，生成多机配置包及配套镜像清单。在所有构建任务成功后，发布任务上传到草稿并公开 Release。若运行失败，从 Actions 查看失败步骤。修正源码需使用新的发行提交和标签。针对相同标签、相同提交的临时 CI 故障可以重跑失败的工作流。

## 给运维交付和验收

```bash
mkdir "delivery-$TAG"
gh release download "$TAG" --repo "$REPO" --dir "delivery-$TAG" \
  --pattern "moss-server-multihost-${TAG}.tar.gz" \
  --pattern "moss-server-multihost-images-${TAG}.env" \
  --pattern "moss-server-images-${TAG}-linux-amd64.tar.gz*" \
  --pattern "moss-server-postgres-${TAG}-linux-amd64.tar.gz" \
  --pattern "moss-server-linux-amd64-images.json" --pattern SHA256SUMS.txt
gh release view "$TAG" --repo "$REPO" --json tagName,isDraft,assets
```

确认 `isDraft` 为 `false`。镜像归档达到 2 GiB 时，工作流按 1 GiB 分片并在构建机逐字节比对重组结果。交付时保留 `.parts` 与每片的原文件名。清单包含每片的 SHA-256。将下载的目录连同可信来源的校验清单交给运维。运维在三台主机上核验文件与镜像，安装时分别执行 `preflight control` 和 `preflight worker`，确认节点就绪。最后让两个员工各完成一笔任务，保存节点、任务号和工作区读回结果。站点凭据在安装时生成。
