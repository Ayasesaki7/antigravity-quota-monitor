# Antigravity Ultra 拼车额度本地采集脚本 (原生 Stop Hook + 单步账号锁死版 · Windows PowerShell)
# 架构：挂载 ~/.gemini/config/hooks.json 的 Stop 钩子（零常驻进程）
# 1. 每次对话结束时读取 state.vscdb 当前实时登录邮箱，以 (conversation_id, step_index) 为唯一主键锁死归属账号；
# 2. 即使在同一个对话中途切换谷歌号，切号前的步骤永久记为账号 A、切号后的步骤永久记为账号 B，绝不串号；
# 3. Hook 同步阶段仅做毫秒级本地增量落盘并立即输出 {"decision":"allow"} 放行，网络上报走独立后台无窗进程，绝不卡对话。

param(
    [string]$Server = "",
    [string]$Key = "",
    [string]$Name = "",
    [string]$CarpoolEmail = "",
    [switch]$Hook,
    [switch]$UploadOnly,
    [switch]$Install,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
try {
    $proto = [Net.SecurityProtocolType]::Tls12
    if ([Enum]::IsDefined([Net.SecurityProtocolType], 'Tls13')) {
        $proto = $proto -bor [Net.SecurityProtocolType]::Tls13
    }
    [Net.ServicePointManager]::SecurityProtocol = $proto
} catch {}

$InstallDir = Join-Path $HOME ".gemini\ultra-quota-sync"
$ConfigPath = Join-Path $InstallDir "config.json"
$ScriptPath = Join-Path $InstallDir "sync.ps1"
$LedgerPath = Join-Path $InstallDir "ledger.jsonl"
$IndexPath  = Join-Path $InstallDir "seen_steps.txt"
$LogPath    = Join-Path $InstallDir "sync.log"
$QuotaCachePath = Join-Path $InstallDir "official_quota_cache.json"
$HooksJsonPath = Join-Path $HOME ".gemini\config\hooks.json"
$T3ProvidersDir = Join-Path $HOME ".t3\userdata\providers\antigravity"
$OldTaskName = "AntigravityUltraQuotaSync"

function Get-T3ProviderDirs {
    $dirs = @()
    if (Test-Path $T3ProvidersDir) {
        $dirs = @(Get-ChildItem -Path $T3ProvidersDir -Directory -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    }
    return ,$dirs
}

$ProductBrainRoots = @(
    (Join-Path $HOME ".gemini\antigravity\brain"),
    (Join-Path $HOME ".gemini\antigravity-ide\brain"),
    (Join-Path $HOME ".gemini\antigravity-cli\brain")
)
foreach ($t3Dir in (Get-T3ProviderDirs)) {
    $t3Brain = Join-Path $t3Dir "antigravity-acp\brain"
    if (Test-Path $t3Brain) {
        $ProductBrainRoots += $t3Brain
    }
}

$RxStep  = [regex]::new('"step_index"\s*:\s*(\d+)', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$RxTime  = [regex]::new('"created_at"\s*:\s*"([^"]+)"', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$RxModel = [regex]::new('"model"\s*:\s*"([^"]+)"', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$RxIn    = [regex]::new('"input_tokens"\s*:\s*(\d+)', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$RxCache = [regex]::new('"cache_read_tokens"\s*:\s*(\d+)', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$RxOut   = [regex]::new('"output_tokens"\s*:\s*(\d+)', [System.Text.RegularExpressions.RegexOptions]::Compiled)

function Write-SyncLog([string]$Msg) {
    try {
        New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
        $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Msg"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllLines($LogPath, [string[]]@($line), $utf8NoBom)
        $all = [System.IO.File]::ReadAllLines($LogPath, $utf8NoBom)
        if ($all.Length -gt 150) {
            $tail = $all[($all.Length - 100)..($all.Length - 1)]
            [System.IO.File]::WriteAllLines($LogPath, [string[]]$tail, $utf8NoBom)
        }
    } catch {}
}

function Get-TokenFileEmail([string]$TokenFile) {
    if (-not $TokenFile -or -not (Test-Path $TokenFile)) { return "" }
    try {
        $fs = [System.IO.File]::Open($TokenFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
            $raw = $sr.ReadToEnd()
        } finally {
            $fs.Close()
        }
        if ($raw) {
            $parsed = $raw | ConvertFrom-Json
            $em = [string]$parsed.id_token_email
            if ($em -and $em.Contains("@")) {
                return $em.Trim().ToLowerInvariant()
            }
        }
    } catch {}
    return ""
}

function Get-T3ProviderEmail([string]$T3Dir) {
    if (-not $T3Dir) { return "" }
    foreach ($rel in @("antigravity-acp\antigravity-oauth-token", "usage-home\.gemini\antigravity-cli\antigravity-oauth-token")) {
        $em = Get-TokenFileEmail (Join-Path $T3Dir $rel)
        if ($em) { return $em }
    }
    return ""
}

function Get-CurrentT3EnvEmail {
    if ($env:ANTIGRAVITY_APP_DATA_DIR) {
        $em = Get-TokenFileEmail (Join-Path $env:ANTIGRAVITY_APP_DATA_DIR "antigravity-oauth-token")
        if ($em) { return $em }
    }
    if ($env:GEMINI_HOME) {
        $em = Get-TokenFileEmail (Join-Path $env:GEMINI_HOME "antigravity-acp\antigravity-oauth-token")
        if ($em) { return $em }
    }
    return ""
}

function Get-T3ProviderDirForPath([string]$TargetPath) {
    if (-not $TargetPath) { return "" }
    try { $normTarget = [System.IO.Path]::GetFullPath($TargetPath).TrimEnd('\') } catch { $normTarget = $TargetPath.Replace('/', '\').TrimEnd('\') }
    foreach ($t3Dir in (Get-T3ProviderDirs)) {
        try { $normDir = [System.IO.Path]::GetFullPath($t3Dir).TrimEnd('\') } catch { $normDir = $t3Dir.Replace('/', '\').TrimEnd('\') }
        if ($normTarget.Equals($normDir, [System.StringComparison]::OrdinalIgnoreCase) -or
            $normTarget.StartsWith("$normDir\", [System.StringComparison]::OrdinalIgnoreCase)) {
            return $t3Dir
        }
    }
    return ""
}

function Get-DesktopAntigravityEmail {
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $appJson = Join-Path $env:APPDATA "Antigravity\app_storage.json"
    if (Test-Path $appJson) {
        try {
            $mtime = (Get-Item $appJson).LastWriteTimeUtc
            $fs = [System.IO.File]::Open($appJson, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
            try {
                $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
                $rawJson = $sr.ReadToEnd()
            } finally {
                $fs.Close()
            }
            if ($rawJson) {
                $parsed = $rawJson | ConvertFrom-Json
                $em = [string]$parsed.'agy.onboarding.lastLoginUsername'
                if ($em -and $em.Contains("@")) {
                    $candidates.Add([PSCustomObject]@{ mtime = $mtime; email = $em.Trim().ToLowerInvariant() })
                }
            }
        } catch {}
    }
    $vdb = Join-Path $env:APPDATA "Antigravity\User\globalStorage\state.vscdb"
    if (Test-Path $vdb) {
        try {
            $vdbItem = Get-Item $vdb
            if ($vdbItem.LastWriteTimeUtc -ge (Get-Date).ToUniversalTime().AddDays(-30)) {
                $fs = [System.IO.File]::Open($vdb, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
                try {
                    $buf = New-Object byte[] $fs.Length
                    [void]$fs.Read($buf, 0, $buf.Length)
                } finally {
                    $fs.Close()
                }
                $txt = [System.Text.Encoding]::UTF8.GetString($buf)
                $m = [regex]::Match($txt, 'antigravityAuthStatus[\s\S]{0,600}?"email"\s*:\s*"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"')
                if ($m.Success) {
                    $candidates.Add([PSCustomObject]@{ mtime = $vdbItem.LastWriteTimeUtc; email = $m.Groups[1].Value.Trim().ToLowerInvariant() })
                }
            }
        } catch {}
    }
    if ($candidates.Count -gt 0) {
        $best = $candidates | Sort-Object -Property mtime -Descending | Select-Object -First 1
        return [string]$best.email
    }
    return ""
}

function Get-ActiveAntigravityEmail {
    # 1. 若当前由 T3 Code 隔离实例触发，直接以该实例的 antigravity-oauth-token 邮箱为准
    $t3EnvEmail = Get-CurrentT3EnvEmail
    if ($t3EnvEmail) { return $t3EnvEmail }

    # 2. 否则综合比较桌面端 Antigravity 与各 T3 Code 实例的最近活跃凭证时间
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $appJson = Join-Path $env:APPDATA "Antigravity\app_storage.json"
    if (Test-Path $appJson) {
        try {
            $mtime = (Get-Item $appJson).LastWriteTimeUtc
            $fs = [System.IO.File]::Open($appJson, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
            try {
                $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
                $rawJson = $sr.ReadToEnd()
            } finally {
                $fs.Close()
            }
            if ($rawJson) {
                $parsed = $rawJson | ConvertFrom-Json
                $em = [string]$parsed.'agy.onboarding.lastLoginUsername'
                if ($em -and $em.Contains("@")) {
                    $candidates.Add([PSCustomObject]@{ mtime = $mtime; email = $em.Trim().ToLowerInvariant() })
                }
            }
        } catch {}
    }
    $vdb = Join-Path $env:APPDATA "Antigravity\User\globalStorage\state.vscdb"
    if (Test-Path $vdb) {
        try {
            $vdbItem = Get-Item $vdb
            if ($vdbItem.LastWriteTimeUtc -ge (Get-Date).ToUniversalTime().AddDays(-30)) {
                $fs = [System.IO.File]::Open($vdb, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
                try {
                    $buf = New-Object byte[] $fs.Length
                    [void]$fs.Read($buf, 0, $buf.Length)
                } finally {
                    $fs.Close()
                }
                $txt = [System.Text.Encoding]::UTF8.GetString($buf)
                $m = [regex]::Match($txt, 'antigravityAuthStatus[\s\S]{0,600}?"email"\s*:\s*"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"')
                if ($m.Success) {
                    $candidates.Add([PSCustomObject]@{ mtime = $vdbItem.LastWriteTimeUtc; email = $m.Groups[1].Value.Trim().ToLowerInvariant() })
                }
            }
        } catch {}
    }
    foreach ($t3Dir in (Get-T3ProviderDirs)) {
        foreach ($rel in @("antigravity-acp\antigravity-oauth-token", "usage-home\.gemini\antigravity-cli\antigravity-oauth-token")) {
            $tok = Join-Path $t3Dir $rel
            if (Test-Path $tok) {
                $em = Get-TokenFileEmail $tok
                if ($em) {
                    try {
                        $candidates.Add([PSCustomObject]@{ mtime = (Get-Item $tok).LastWriteTimeUtc; email = $em })
                    } catch {}
                    break
                }
            }
        }
    }
    if ($candidates.Count -gt 0) {
        $best = $candidates | Sort-Object -Property mtime -Descending | Select-Object -First 1
        return [string]$best.email
    }
    return ""
}

function Mask-Email([string]$em) {
    if (-not $em -or -not $em.Contains("@")) { return "" }
    $parts = $em.Split("@", 2)
    $u = $parts[0]
    $prefix = if ($u.Length -le 2) { $u.Substring(0, 1) } else { $u.Substring(0, 2) }
    return "$prefix***@$($parts[1])"
}

function Find-AgyExecutable {
    try {
        $cmd = Get-Command agy -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) { return [string]$cmd.Source }
    } catch {}
    $cands = @(
        (Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"),
        (Join-Path $HOME ".agy\bin\agy.exe")
    )
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return ""
}

function Invoke-AgyUsageJson([string]$AgyExe, [string]$OverrideHome = "", [bool]$ForceFileStorage = $false) {
    if (-not $AgyExe -or -not (Test-Path $AgyExe)) { return $null }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $AgyExe
        $psi.Arguments = "usage --output-format json"
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        $hadT3FileStorage = $psi.EnvironmentVariables.ContainsKey("AGY_ACP_FORCE_FILE_STORAGE")
        $sshConnVal = if ($psi.EnvironmentVariables.ContainsKey("SSH_CONNECTION")) { [string]$psi.EnvironmentVariables["SSH_CONNECTION"] } else { "" }
        foreach ($k in @("GEMINI_HOME", "ANTIGRAVITY_APP_DATA_DIR", "AGY_ACP_FORCE_FILE_STORAGE")) {
            if ($psi.EnvironmentVariables.ContainsKey($k)) {
                [void]$psi.EnvironmentVariables.Remove($k)
            }
        }
        if ($OverrideHome) {
            $psi.EnvironmentVariables["USERPROFILE"] = $OverrideHome
            $psi.EnvironmentVariables["HOME"] = $OverrideHome
            $psi.EnvironmentVariables["GEMINI_HOME"] = (Join-Path $OverrideHome ".gemini")
            if ($ForceFileStorage) {
                $psi.EnvironmentVariables["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 0"
            }
        } elseif ($hadT3FileStorage -or $sshConnVal -eq "127.0.0.1 0 127.0.0.1 0") {
            # T3 Code 启动 agy acp 时会注入伪造的 SSH_CONNECTION，导致 agy usage 跳过系统凭据管理器
            foreach ($k in @("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")) {
                if ($psi.EnvironmentVariables.ContainsKey($k)) {
                    [void]$psi.EnvironmentVariables.Remove($k)
                }
            }
        }
        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        if (-not $proc.Start()) { return $null }
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit(12000)) {
            try { $proc.Kill() } catch {}
            return $null
        }
        $stdout = $outTask.GetAwaiter().GetResult()
        [void]$errTask.GetAwaiter().GetResult()
        if ($proc.ExitCode -ne 0 -or -not $stdout) { return $null }
        $parsed = $stdout | ConvertFrom-Json
        if ([string]$parsed.status -ne "SUCCESS" -or $null -eq $parsed.command -or $null -eq $parsed.command.data -or $null -eq $parsed.command.data.groups) {
            return $null
        }
        $groups = New-Object 'System.Collections.Generic.List[object]'
        foreach ($g in $parsed.command.data.groups) {
            $gName = [string]$g.name
            if (-not $gName) { continue }
            $rem5h = $null; $rst5h = ""
            $rem7d = $null; $rst7d = ""
            foreach ($b in $g.buckets) {
                $win = ([string]$b.window).ToLowerInvariant()
                $bid = ([string]$b.id).ToLowerInvariant()
                if ($null -eq $b.remaining_fraction) { continue }
                $pct = [Math]::Round([Math]::Max(0.0, [Math]::Min(100.0, ([double]$b.remaining_fraction) * 100.0)), 1)
                $rt = [string]$b.reset_time
                if (-not $rt -or $rt.StartsWith("1970-01-01")) { $rt = "" }
                if ($win -eq "5h" -or $bid.EndsWith("-5h")) {
                    $rem5h = $pct
                    $rst5h = $rt
                } elseif ($win -eq "weekly" -or $win -eq "7d" -or $bid.EndsWith("-weekly")) {
                    $rem7d = $pct
                    $rst7d = $rt
                }
            }
            if ($null -ne $rem5h -or $null -ne $rem7d) {
                $groups.Add(@{
                    name = $gName
                    remaining_5h_pct = $rem5h
                    reset_5h = $rst5h
                    remaining_7d_pct = $rem7d
                    reset_7d = $rst7d
                })
            }
        }
        if ($groups.Count -eq 0) { return $null }
        $nowUnix = [int64](([DateTime]::UtcNow - (New-Object DateTime(1970, 1, 1, 0, 0, 0, [DateTimeKind]::Utc))).TotalSeconds)
        return @{
            source = "agy-cli"
            fetched_at = $nowUnix
            groups = [object[]]$groups.ToArray()
        }
    } catch {
        return $null
    }
}

function Invoke-AgyUsageWithTokenFile([string]$AgyExe, [string]$TokenFile) {
    if (-not $AgyExe -or -not $TokenFile -or -not (Test-Path $TokenFile)) { return $null }
    $tmpHome = Join-Path ([System.IO.Path]::GetTempPath()) ("agy-quota-" + [System.Guid]::NewGuid().ToString("N"))
    try {
        $tmpCliDir = Join-Path $tmpHome ".gemini\antigravity-cli"
        New-Item -ItemType Directory -Force -Path $tmpCliDir | Out-Null
        $fs = [System.IO.File]::Open($TokenFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $buf = New-Object byte[] $fs.Length
            [void]$fs.Read($buf, 0, $buf.Length)
        } finally {
            $fs.Close()
        }
        if ($buf.Length -eq 0) { return $null }
        [System.IO.File]::WriteAllBytes((Join-Path $tmpCliDir "antigravity-oauth-token"), $buf)
        return (Invoke-AgyUsageJson -AgyExe $AgyExe -OverrideHome $tmpHome -ForceFileStorage $true)
    } catch {
        return $null
    } finally {
        try {
            if (Test-Path $tmpHome) { Remove-Item -Recurse -Force $tmpHome -ErrorAction SilentlyContinue }
        } catch {}
    }
}

function Get-OfficialQuota([bool]$ForceRefresh = $false) {
    $nowUnix = [int64](([DateTime]::UtcNow - (New-Object DateTime(1970, 1, 1, 0, 0, 0, [DateTimeKind]::Utc))).TotalSeconds)
    if (-not $ForceRefresh -and (Test-Path $QuotaCachePath)) {
        try {
            $cached = Get-Content $QuotaCachePath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cached -and $cached.failed_at -and ($nowUnix - [int64]$cached.failed_at) -lt 300) {
                return $null
            }
            if ($cached -and $cached.fetched_at -and ($nowUnix - [int64]$cached.fetched_at) -lt 180 -and $cached.groups) {
                $cGroups = New-Object 'System.Collections.Generic.List[object]'
                foreach ($cg in $cached.groups) {
                    $cGroups.Add(@{
                        name = [string]$cg.name
                        remaining_5h_pct = $cg.remaining_5h_pct
                        reset_5h = [string]$cg.reset_5h
                        remaining_7d_pct = $cg.remaining_7d_pct
                        reset_7d = [string]$cg.reset_7d
                    })
                }
                if ($cGroups.Count -gt 0) {
                    return @{
                        source = "agy-cli"
                        fetched_at = [int64]$cached.fetched_at
                        groups = [object[]]$cGroups.ToArray()
                    }
                }
            }
        } catch {}
    }

    $agyExe = Find-AgyExecutable
    if (-not $agyExe) { return $null }

    $res = $null
    $triedTokens = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)

    # 1. 若当前由 T3 Code 隔离实例触发，优先读取该实例自身的 antigravity-oauth-token（且必须命中拼车邮箱白名单）
    $activeT3Tokens = New-Object 'System.Collections.Generic.List[string]'
    if ($env:ANTIGRAVITY_APP_DATA_DIR) {
        $cand = Join-Path $env:ANTIGRAVITY_APP_DATA_DIR "antigravity-oauth-token"
        if (Test-Path $cand) { $activeT3Tokens.Add($cand) }
    }
    if ($env:GEMINI_HOME) {
        $cand2 = Join-Path $env:GEMINI_HOME "antigravity-acp\antigravity-oauth-token"
        if (Test-Path $cand2) { $activeT3Tokens.Add($cand2) }
    }
    foreach ($tokPath in $activeT3Tokens) {
        try { $fullTok = [System.IO.Path]::GetFullPath($tokPath) } catch { $fullTok = $tokPath }
        if ($triedTokens.Add($fullTok)) {
            $tokEmail = Get-TokenFileEmail $fullTok
            if ($tokEmail -and (-not (Test-IsCarpool $tokEmail))) { continue }
            $res = Invoke-AgyUsageWithTokenFile -AgyExe $agyExe -TokenFile $fullTok
            if ($null -ne $res) { break }
        }
    }

    # 2. 若已配置拼车邮箱白名单，优先匹配显式属于拼车邮箱的 T3 Code 实例 token，避免误读系统全局私人号
    $tokenCands = New-Object 'System.Collections.Generic.List[object]'
    if ($null -eq $res) {
        foreach ($t3Dir in (Get-T3ProviderDirs)) {
            foreach ($rel in @("antigravity-acp\antigravity-oauth-token", "usage-home\.gemini\antigravity-cli\antigravity-oauth-token")) {
                $tok = Join-Path $t3Dir $rel
                if (Test-Path $tok) {
                    try {
                        $fullTok = [System.IO.Path]::GetFullPath($tok)
                        $tokEmail = Get-TokenFileEmail $fullTok
                        if ($tokEmail -and (-not (Test-IsCarpool $tokEmail))) { continue }
                        $tokenCands.Add([PSCustomObject]@{ path = $fullTok; email = $tokEmail; mtime = (Get-Item $fullTok).LastWriteTimeUtc })
                    } catch {}
                }
            }
        }
        if ($allowedEmails.Count -gt 0) {
            foreach ($item in @($tokenCands | Where-Object { $_.email } | Sort-Object -Property mtime -Descending)) {
                if ($triedTokens.Add($item.path)) {
                    $res = Invoke-AgyUsageWithTokenFile -AgyExe $agyExe -TokenFile $item.path
                    if ($null -ne $res) { break }
                }
            }
        }
    }

    # 3. 默认调用系统 agy CLI（自动剥离 T3 注入的隔离环境变量；若桌面端已知为非拼车号则跳过）
    if ($null -eq $res) {
        $desktopEmail = Get-DesktopAntigravityEmail
        if ((-not $desktopEmail) -or (Test-IsCarpool $desktopEmail)) {
            $res = Invoke-AgyUsageJson -AgyExe $agyExe
        }
    }

    # 4. 兜底尝试其余未排除的 T3 Code 实例 token（优先 antigravity-acp，再兼容旧版 usage-home）
    if ($null -eq $res) {
        foreach ($item in @($tokenCands | Sort-Object -Property mtime -Descending)) {
            if ($triedTokens.Add($item.path)) {
                $res = Invoke-AgyUsageWithTokenFile -AgyExe $agyExe -TokenFile $item.path
                if ($null -ne $res) { break }
            }
        }
    }

    try {
        New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        if ($null -ne $res) {
            [System.IO.File]::WriteAllText($QuotaCachePath, ($res | ConvertTo-Json -Depth 6 -Compress), $utf8NoBom)
        } else {
            [System.IO.File]::WriteAllText($QuotaCachePath, (@{ failed_at = $nowUnix } | ConvertTo-Json -Compress), $utf8NoBom)
        }
    } catch {}
    return $res
}

function Update-HooksJsonFile([string]$TargetHooksPath, [bool]$Enable) {
    $cfgDir = Split-Path -Parent $TargetHooksPath
    if (-not (Test-Path $cfgDir)) {
        if (-not $Enable) { return }
        New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    }
    $hooksObj = @{}
    if (Test-Path $TargetHooksPath) {
        try {
            $raw = Get-Content $TargetHooksPath -Raw -Encoding UTF8
            if ($raw -and $raw.Trim()) {
                $parsed = $raw | ConvertFrom-Json
                foreach ($p in $parsed.PSObject.Properties) { $hooksObj[$p.Name] = $p.Value }
            }
        } catch {}
    } elseif (-not $Enable) {
        return
    }
    if ($Enable) {
        $cmdStr = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$ScriptPath`" -Hook"
        $hooksObj["ultra-quota-tracker"] = @{
            Stop = @(
                @{
                    type = "command"
                    command = $cmdStr
                    timeout = 15
                }
            )
        }
    } else {
        [void]$hooksObj.Remove("ultra-quota-tracker")
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($TargetHooksPath, ($hooksObj | ConvertTo-Json -Depth 8), $utf8NoBom)
}

function Set-NativeHook([bool]$Enable) {
    Update-HooksJsonFile -TargetHooksPath $HooksJsonPath -Enable $Enable
    $t3Count = 0
    foreach ($t3Dir in (Get-T3ProviderDirs)) {
        $t3CfgDir = Join-Path $t3Dir "config"
        $t3AcpDir = Join-Path $t3Dir "antigravity-acp"
        if ((Test-Path $t3CfgDir) -or (Test-Path $t3AcpDir)) {
            Update-HooksJsonFile -TargetHooksPath (Join-Path $t3CfgDir "hooks.json") -Enable $Enable
            $t3Count++
        }
    }
    return $t3Count
}

if ($Uninstall) {
    if (Test-Path $ConfigPath) {
        try {
            $oldCfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($oldCfg.server -and $oldCfg.key -and $oldCfg.member_id) {
                $delBody = @{ member_id = [string]$oldCfg.member_id } | ConvertTo-Json -Compress
                [void](Invoke-RestMethod -Method Post -Uri "$($oldCfg.server.TrimEnd('/'))/api/member/delete" -Headers @{ "Authorization" = "Bearer $($oldCfg.key)" } -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($delBody)) -TimeoutSec 5)
            }
        } catch {}
    }
    Unregister-ScheduledTask -TaskName $OldTaskName -Confirm:$false -ErrorAction SilentlyContinue
    [void](Set-NativeHook -Enable $false)
    if (Test-Path $InstallDir) { Remove-Item -Recurse -Force $InstallDir }
    Write-Host "[OK] 已移除 ~/.gemini/config/hooks.json 中的 ultra-quota-tracker 钩子并清理本地账本及服务端成员。" -ForegroundColor Green
    exit 0
}

$InstalledAtStr = ""
if (Test-Path $ConfigPath) {
    $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $Server)       { $Server = $cfg.server }
    if (-not $Key)          { $Key = $cfg.key }
    if (-not $Name)         { $Name = $cfg.name }
    if (-not $CarpoolEmail) { $CarpoolEmail = $cfg.carpool_email }
    if ($cfg.installed_at)  { $InstalledAtStr = [string]$cfg.installed_at }
}

$allowedEmails = @()
if ($CarpoolEmail) {
    $allowedEmails = @($CarpoolEmail.Split(@(',', ';', ' '), [System.StringSplitOptions]::RemoveEmptyEntries) | ForEach-Object { $_.Trim().ToLowerInvariant() })
}

function Test-IsCarpool([string]$em) {
    if ($allowedEmails.Count -eq 0) { return $true }
    if (-not $em) { return $true }
    return ($allowedEmails -contains $em)
}

function Resolve-TranscriptPath([string]$ConvId, [string]$RawPath) {
    if ($RawPath -and (Test-Path $RawPath)) { return $RawPath }
    if (-not $ConvId) { return "" }
    foreach ($root in $ProductBrainRoots) {
        $cand = Join-Path $root "$ConvId\.system_generated\logs\transcript.jsonl"
        if (Test-Path $cand) { return $cand }
    }
    return ""
}

function Load-SeenSteps {
    $seen = New-Object 'System.Collections.Generic.HashSet[string]'
    if (Test-Path $IndexPath) {
        $fs = [System.IO.File]::Open($IndexPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
            while ($null -ne ($s = $sr.ReadLine())) {
                if ($s) { [void]$seen.Add($s) }
            }
        } finally {
            $fs.Close()
        }
    }
    return ,$seen
}

function Sync-TranscriptToLedger([string]$ConvId, [string]$TranscriptFile, [string]$CurEmail, [int]$CutoffHours = 2, $SeenSet = $null) {
    if (-not $TranscriptFile -or -not (Test-Path $TranscriptFile)) { return 0 }
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    if ($null -ne $SeenSet) {
        $seen = $SeenSet
    } else {
        $seen = Load-SeenSteps
    }
    $cutoff = (Get-Date).ToUniversalTime().AddHours(-$CutoffHours)
    if ($InstalledAtStr) {
        try {
            $instDt = [DateTime]::Parse($InstalledAtStr).ToUniversalTime()
            if ($instDt -gt $cutoff) { $cutoff = $instDt }
        } catch {}
    }
    $isCarpool = Test-IsCarpool $CurEmail
    $newLines = New-Object 'System.Collections.Generic.List[string]'
    $newKeys  = New-Object 'System.Collections.Generic.List[string]'

    $fs = [System.IO.File]::Open($TranscriptFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
        while ($null -ne ($line = $sr.ReadLine())) {
            if (-not $line.Contains('"model":') -or -not $line.Contains('"step_index":')) { continue }
            $hdr = $line
            $cIdx = $line.IndexOf(',"content":', [System.StringComparison]::Ordinal)
            if ($cIdx -gt 0) {
                $prefix = $line.Substring(0, $cIdx)
                if ($prefix.Contains('"model":') -and $prefix.Contains('"step_index":')) {
                    $hdr = $prefix
                }
            }
            $mStep  = $RxStep.Match($hdr)
            $mTime  = $RxTime.Match($hdr)
            $mModel = $RxModel.Match($hdr)
            if (-not $mStep.Success -or -not $mTime.Success -or -not $mModel.Success) { continue }
            $sidx = $mStep.Groups[1].Value
            $ukey = "$ConvId`:$sidx"
            if ($seen.Contains($ukey)) { continue }
            try {
                $dtUtc = [DateTime]::Parse($mTime.Groups[1].Value, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AdjustToUniversal)
            } catch { continue }
            if ($dtUtc -lt $cutoff) { continue }
            $mIn    = $RxIn.Match($hdr)
            $mCache = $RxCache.Match($hdr)
            $mOut   = $RxOut.Match($hdr)
            $iVal = if ($mIn.Success) { [int64]$mIn.Groups[1].Value } else { [int64]0 }
            $cVal = if ($mCache.Success) { [int64]$mCache.Groups[1].Value } else { [int64]0 }
            $oVal = if ($mOut.Success) { [int64]$mOut.Groups[1].Value } else { [int64]0 }
            $rec = @{
                k = $ukey
                h = $dtUtc.ToString("yyyy-MM-ddTHH:00:00Z")
                m = $mModel.Groups[1].Value
                i = $iVal
                c = $cVal
                o = $oVal
                em = [string]$CurEmail
                cp = [bool]$isCarpool
            } | ConvertTo-Json -Compress
            [void]$seen.Add($ukey)
            $newLines.Add($rec)
            $newKeys.Add($ukey)
        }
    } finally {
        $fs.Close()
    }
    if ($newLines.Count -gt 0) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllLines($LedgerPath, $newLines, $utf8NoBom)
        [System.IO.File]::AppendAllLines($IndexPath, $newKeys, $utf8NoBom)
    }
    return $newLines.Count
}

function Sync-RecentTranscripts([string]$CurEmail, [int]$CutoffHours = 6) {
    $added = 0
    $cutoffUtc = (Get-Date).ToUniversalTime().AddHours(-$CutoffHours)
    $seen = Load-SeenSteps
    $desktopEmail = Get-DesktopAntigravityEmail
    foreach ($root in $ProductBrainRoots) {
        if (-not (Test-Path $root)) { continue }
        $t3Owner = Get-T3ProviderDirForPath $root
        $rootEmail = if ($t3Owner) {
            $emT3 = Get-T3ProviderEmail $t3Owner
            if ($emT3) { $emT3 } else { $CurEmail }
        } else {
            if ($desktopEmail) { $desktopEmail } else { $CurEmail }
        }
        try {
            $dirs = Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue
            foreach ($d in $dirs) {
                $tp = Join-Path $d.FullName ".system_generated\logs\transcript.jsonl"
                if (Test-Path $tp) {
                    $tItem = Get-Item $tp -ErrorAction SilentlyContinue
                    if ($tItem -and $tItem.LastWriteTimeUtc -ge $cutoffUtc) {
                        $added += (Sync-TranscriptToLedger -ConvId $d.Name -TranscriptFile $tp -CurEmail $rootEmail -CutoffHours $CutoffHours -SeenSet $seen)
                    }
                }
            }
        } catch {
            Write-SyncLog "Sync-RecentTranscripts($root): $($_.Exception.Message)"
        }
    }
    return $added
}

# 模式 1：由 Antigravity Stop Hook 同步调用（共享读 + 正则高速落盘 -> 派生无窗异步上传 -> 立即向 stdout 返回 JSON 放行）
if ($Hook) {
    $curEmail = Get-ActiveAntigravityEmail
    try {
        $inStream = [Console]::OpenStandardInput()
        $srIn = New-Object System.IO.StreamReader($inStream, [System.Text.Encoding]::UTF8)
        $stdinText = $srIn.ReadToEnd()
        if ($stdinText) {
            $cid = ""
            $tpath = ""
            try {
                $hookIn = $stdinText | ConvertFrom-Json
                $cid = [string]$hookIn.conversationId
                $tpath = [string]$hookIn.transcriptPath
            } catch {
                $mCid = [regex]::Match($stdinText, '"conversationId"\s*:\s*"([^"]+)"')
                if ($mCid.Success) { $cid = $mCid.Groups[1].Value }
                $mTp = [regex]::Match($stdinText, '"transcriptPath"\s*:\s*"([^"]+)"')
                if ($mTp.Success) { $tpath = $mTp.Groups[1].Value.Replace('\\', '\') }
            }
            $tpath = Resolve-TranscriptPath -ConvId $cid -RawPath $tpath
            if ($cid -and $tpath) {
                $t3Owner = Get-T3ProviderDirForPath $tpath
                $stepEmail = if ($t3Owner) {
                    $emT3 = Get-T3ProviderEmail $t3Owner
                    if ($emT3) { $emT3 } else { $curEmail }
                } else {
                    $emDesk = Get-DesktopAntigravityEmail
                    if ($emDesk) { $emDesk } else { $curEmail }
                }
                [void](Sync-TranscriptToLedger -ConvId $cid -TranscriptFile $tpath -CurEmail $stepEmail -CutoffHours 2)
            }
        }
    } catch {
        Write-SyncLog "Hook parse/sync error: $($_.Exception.Message)"
    }
    try {
        # 派生独立隐藏进程异步上报服务器，绝不阻塞对话结束
        Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$ScriptPath`" -UploadOnly" -WindowStyle Hidden | Out-Null
    } catch {
        Write-SyncLog "Hook spawn error: $($_.Exception.Message)"
    }
    [Console]::Out.Write('{"decision":"allow"}')
    exit 0
}

if (-not $Server -or -not $Key -or -not $Name) {
    Write-Error "请提供 -Server, -Key, -Name 参数，或从网页看板复制一键安装命令。"
    exit 1
}
$Server = $Server.TrimEnd('/')

$syncedSteps = 0

# 模式 2：首次/重装接入（清理旧计划任务，挂载原生 Stop Hook，并立即回补近期遗漏消费）
if ($Install) {
    Unregister-ScheduledTask -TaskName $OldTaskName -Confirm:$false -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $machineSeed = "$env:COMPUTERNAME-$env:USERNAME-$Name"
    if (-not $InstalledAtStr) {
        $InstalledAtStr = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $cfgJson = @{
        server = $Server
        key = $Key
        name = $Name
        carpool_email = $CarpoolEmail
        member_id = $machineSeed
        installed_at = $InstalledAtStr
    } | ConvertTo-Json
    [System.IO.File]::WriteAllText($ConfigPath, $cfgJson, $utf8NoBom)

    if ($MyInvocation.MyCommand.Path -and (Test-Path $MyInvocation.MyCommand.Path)) {
        Copy-Item -Force $MyInvocation.MyCommand.Path $ScriptPath
    } else {
        Invoke-RestMethod -Uri "$Server/sync.ps1" -OutFile $ScriptPath -TimeoutSec 20
    }
    $t3Hooks = Set-NativeHook -Enable $true
    $t3Note = if ($t3Hooks -gt 0) { "（含 $t3Hooks 个 T3 Code 隔离实例）" } else { "" }

    Write-Host "[OK] 已挂载 Antigravity 原生全局 Stop Hook (~/.gemini/config/hooks.json)$t3Note，零后台进程驻留！" -ForegroundColor Green
}

# 汇总本地单步账本并上报服务器看板（-UploadOnly 自愈近 3 小时，手动/-Install 回补近 6 小时）
$curEmailNow = Get-ActiveAntigravityEmail
$isCarpoolNow = Test-IsCarpool $curEmailNow
$catchupHours = if ($UploadOnly) { 3 } else { 6 }
$syncedSteps = Sync-RecentTranscripts -CurEmail $curEmailNow -CutoffHours $catchupHours

$Buckets = @{}
$CutoffStr = (Get-Date).ToUniversalTime().AddDays(-12).ToString("yyyy-MM-ddTHH:00:00Z")
$keptLines = New-Object 'System.Collections.Generic.List[string]'
$prunedCount = 0

if (Test-Path $LedgerPath) {
    $fs = [System.IO.File]::Open($LedgerPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
        while ($null -ne ($line = $sr.ReadLine())) {
            if (-not $line) { continue }
            try {
                $r = $line | ConvertFrom-Json
                if ($r.h -lt $CutoffStr) { $prunedCount++; continue }
                $keptLines.Add($line)
                $bKey = "$($r.h)|$($r.m)"
                if (-not $Buckets.ContainsKey($bKey)) {
                    $Buckets[$bKey] = @{
                        hour_utc = [string]$r.h
                        model = [string]$r.m
                        steps = 0
                        exempt_steps = 0
                        input_tokens = [int64]0
                        cache_read_tokens = [int64]0
                        output_tokens = [int64]0
                        max_ctx_tokens = [int64]0
                    }
                }
                $b = $Buckets[$bKey]
                $stepIsCarpool = if ($null -ne $r.em -and [string]$r.em -ne "") { Test-IsCarpool ([string]$r.em) } else { [bool]$r.cp }
                if ($stepIsCarpool) {
                    $b.steps += 1
                    $b.input_tokens += [int64]$r.i
                    $b.cache_read_tokens += [int64]$r.c
                    $b.output_tokens += [int64]$r.o
                    $ctx = ([int64]$r.i) + ([int64]$r.c)
                    if ($ctx -gt $b.max_ctx_tokens) { $b.max_ctx_tokens = $ctx }
                } else {
                    $b.exempt_steps += 1
                }
            } catch {}
        }
    } finally {
        $fs.Close()
    }
    if ($prunedCount -gt 0) {
        try {
            $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
            [System.IO.File]::WriteAllLines($LedgerPath, $keptLines, $utf8NoBom)
        } catch {}
    }
}

$hasEmailFilter = ($allowedEmails.Count -gt 0)
$memberSeed = if (Test-Path $ConfigPath) { ((Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json).member_id) } else { "$env:COMPUTERNAME-$env:USERNAME-$Name" }
$officialQuota = $null
if ($isCarpoolNow) {
    $officialQuota = Get-OfficialQuota -ForceRefresh (-not [bool]$UploadOnly)
}
$payloadObj = @{
    member_id = $memberSeed
    member_name = $Name
    client_os = "Windows (Hook)"
    account_hint = (Mask-Email $curEmailNow)
    exact_filtered = $hasEmailFilter
    pause = if ($hasEmailFilter) { (-not $isCarpoolNow) } else { $null }
    active_convs = 0
    buckets = [object[]]@($Buckets.Values)
}
if ($null -ne $officialQuota) {
    $payloadObj["official_quota"] = $officialQuota
}
$payload = $payloadObj | ConvertTo-Json -Depth 6 -Compress

try {
    $resp = Invoke-RestMethod -Method Post -Uri "$Server/api/report" -Headers @{ "Authorization" = "Bearer $Key" } -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($payload)) -TimeoutSec 20
    if (-not $UploadOnly) {
        $acctInfo = if ($curEmailNow) { "当前账号: $(Mask-Email $curEmailNow)" } else { "未检测到邮箱" }
        $stNote = if (-not $hasEmailFilter) { " [未设邮箱过滤·全量统计]" } elseif (-not $isCarpoolNow) { " [非拼车号·单步自动豁免]" } else { " [拼车号·单步锁死记账]" }
        $syncNote = if ($syncedSteps -gt 0) { " | 新补录 $syncedSteps 步" } else { "" }
        $oqNote = ""
        if ($null -ne $officialQuota -and $officialQuota.groups.Count -gt 0) {
            $pg = ($officialQuota.groups | Where-Object { ([string]$_.name).ToLowerInvariant().Contains("gemini") } | Select-Object -First 1)
            if ($null -eq $pg) { $pg = $officialQuota.groups[0] }
            $parts = @()
            if ($null -ne $pg.remaining_5h_pct) { $parts += "5h $($pg.remaining_5h_pct)%" }
            if ($null -ne $pg.remaining_7d_pct) { $parts += "周 $($pg.remaining_7d_pct)%" }
            if ($parts.Count -gt 0) { $oqNote = " | 官方余量: $($parts -join ' / ')" }
        }
        Write-Host "[OK] 同步成功 ($Name) | $acctInfo$stNote$syncNote$oqNote | 已上报 $($resp.upserted) 块" -ForegroundColor Cyan
    }
} catch {
    Write-SyncLog "Upload failed: $($_.Exception.Message)"
    if (-not $UploadOnly) { throw }
}
