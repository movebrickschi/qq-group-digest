# 第三方构建依赖

## NapCatQQ

Windows 安装包使用 NapCatQQ `v4.18.13`。请单独取得适用许可下的源码快照，然后在仓库根目录用 PowerShell 执行以下命令。下载地址和校验值来自 [napcat.lock.json](napcat.lock.json)。源码校验需要 Python 3.12。

```powershell
$lock = Get-Content third_party/napcat.lock.json -Raw | ConvertFrom-Json
if (Test-Path third_party/napcat) { throw "third_party/napcat already exists" }
$archive = New-TemporaryFile
try {
    Invoke-WebRequest -Uri $lock.upstream.source_archive -OutFile $archive.FullName
    if ((Get-FileHash $archive.FullName -Algorithm SHA256).Hash -ine $lock.upstream.archive_sha256) {
        throw "NapCatQQ archive checksum mismatch"
    }
    New-Item -ItemType Directory third_party/napcat | Out-Null
    tar.exe -xzf $archive.FullName -C third_party/napcat --strip-components 1
    if ($LASTEXITCODE -ne 0) { throw "NapCatQQ archive extraction failed" }
} finally {
    Remove-Item -LiteralPath $archive.FullName
}
python scripts/verify_napcat_source.py
```

也可以将已取得的完整快照解压到 `third_party/napcat/`，保留其中的 `pnpm-lock.yaml` 和 `LICENSE`，再运行相同的校验命令。若解压失败，请清理本次产生的目录后重试。

该本地目录已加入 `.gitignore`。NapCatQQ 受其自身的 Limited Redistribution License 约束，限非商业用途。具体内容见依赖源码中的 `napcat/LICENSE` 和 [第三方声明](../THIRD_PARTY_NOTICES.md)。
