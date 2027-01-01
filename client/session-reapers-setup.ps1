<#
.SYNOPSIS
  session-reapers-setup for Windows: run on the PC you connect FROM.

.DESCRIPTION
  Same job as client/session-reapers-setup (bash): read a hosts file, write the
  ssh config entries, and in key mode make one ed25519 key, put it in the
  Windows ssh-agent and install the public half on each host. Uses Windows'
  own OpenSSH (ssh.exe), so a FIDO2 token works here without usbipd-win.

  Hosts file, one per line (# starts a comment):   alias[,alias2] address user [port]

  Windows OpenSSH SERVER note: if an administrator logs in to a Windows
  machine, sshd reads C:\ProgramData\ssh\administrators_authorized_keys and
  IGNORES ~\.ssh\authorized_keys. -InstallAdminKey adds a public key to that
  file with the permissions sshd insists on. Run it in an elevated PowerShell
  ON the Windows server.

.EXAMPLE
  .\session-reapers-setup.ps1 -HostsFile .\hosts -DryRun
  .\session-reapers-setup.ps1 -HostsFile .\hosts -Fido2
  .\session-reapers-setup.ps1 -InstallAdminKey .\id_ed25519_reapers.pub
#>
[CmdletBinding()]
param(
    [string]$HostsFile,
    [ValidateSet('key', 'password')][string]$Auth = 'key',
    [ValidatePattern('^[A-Za-z0-9._-]+$')][string]$KeyName = 'id_ed25519_reapers',
    [switch]$Fido2,
    [switch]$NoPassphrase,
    [switch]$NoCopy,
    [switch]$NoAgent,
    [switch]$Check,
    [switch]$DryRun,
    [string]$SshDir = (Join-Path $HOME '.ssh'),
    [string]$InstallAdminKey
)

$ErrorActionPreference = 'Stop'
$BeginMark = '# >>> session-reapers (managed; edit the hosts file, not this block) >>>'
$EndMark = '# <<< session-reapers <<<'

function Fail([string]$m) { Write-Error "session-reapers-setup: $m"; exit 1 }

function Test-Admin {
    # The built-in role, not its name: the group is renamed on non-English Windows.
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# --- Windows server side: administrators_authorized_keys ------------------
if ($InstallAdminKey) {
    $pub = (Get-Content -LiteralPath $InstallAdminKey -Raw).Trim()
    if ($pub -notmatch '^(ssh-ed25519|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]*)?$') {
        Fail 'that file is not a single ed25519 public key line'
    }
    $f = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
    if ($DryRun) {
        Write-Output "[dry-run] would append the key to $f and set it to Administrators + SYSTEM only"
        exit 0
    }
    if (-not (Test-Admin)) { Fail 'run this in an elevated PowerShell (Run as administrator)' }
    if (-not (Test-Path -LiteralPath $f)) { New-Item -ItemType File -Path $f -Force | Out-Null }
    $existing = @(Get-Content -LiteralPath $f -ErrorAction SilentlyContinue)
    if ($existing -notcontains $pub) {
        # A last line with no newline would otherwise be joined to the new key.
        $text = [System.IO.File]::ReadAllText($f)
        $gap = if ($text -and -not $text.EndsWith("`n")) { "`r`n" } else { '' }
        [System.IO.File]::AppendAllText($f, "$gap$pub`r`n", [System.Text.Encoding]::ASCII)
    }
    # sshd refuses the file unless only Administrators and SYSTEM can touch it.
    # SIDs, because the names differ by Windows language.
    icacls.exe $f /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "the key is in $f but its permissions could not be set, so sshd will refuse it" }
    Write-Output "key is in $f (permissions set)"
    exit 0
}

if (-not $HostsFile) { Fail 'give -HostsFile, or -InstallAdminKey' }
if (-not (Test-Path -LiteralPath $HostsFile)) { Fail "cannot read hosts file: $HostsFile" }
if ($Auth -eq 'password' -and $Fido2) { Fail '-Fido2 needs -Auth key' }

# --- parse and validate (values go into ssh_config, so reject, never escape)
$hosts = @()
$n = 0
foreach ($raw in Get-Content -LiteralPath $HostsFile) {
    $n++
    $line = ($raw -replace '#.*$', '').Trim()
    if (-not $line) { continue }
    $f = $line -split '\s+'
    if ($f.Count -lt 3 -or $f.Count -gt 4) { Fail "${HostsFile}:${n}: want 'alias address user [port]'" }
    if ($f[0] -notmatch '^[A-Za-z0-9._-]+(,[A-Za-z0-9._-]+)*$') { Fail "${HostsFile}:${n}: bad alias" }
    if ($f[1] -notmatch '^[A-Za-z0-9._:-]+$') { Fail "${HostsFile}:${n}: bad address" }
    if ($f[2] -cnotmatch '^[a-z_][a-z0-9_-]*$') { Fail "${HostsFile}:${n}: bad user" }
    $port = 22
    if ($f.Count -eq 4) {
        if ($f[3] -notmatch '^\d{1,5}$' -or [int]$f[3] -lt 1 -or [int]$f[3] -gt 65535) { Fail "${HostsFile}:${n}: bad port" }
        $port = [int]$f[3]
    }
    $hosts += [pscustomobject]@{ Aliases = $f[0] -split ','; Address = $f[1]; User = $f[2]; Port = $port }
}
if ($hosts.Count -eq 0) { Fail "no hosts in $HostsFile" }

$keyPath = Join-Path $SshDir $KeyName

# --- --check: post-quantum key exchange per host. No key is offered.
if ($Check) {
    $rc = 0
    # ssh -v writes its debug lines to stderr; under 'Stop' PowerShell would turn
    # that into a terminating error, so relax it for this loop only.
    $ErrorActionPreference = 'Continue'
    foreach ($h in $hosts) {
        # Start-Process with a hard 20 s limit, so a stuck connection cannot hang the check.
        $errFile = [System.IO.Path]::GetTempFileName()
        $argList = @('-v', '-p', $h.Port, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                     '-o', 'PreferredAuthentications=none', '-o', 'StrictHostKeyChecking=no',
                     '-o', 'UserKnownHostsFile=NUL', "$($h.User)@$($h.Address)", 'exit')
        $proc = Start-Process -FilePath 'ssh.exe' -ArgumentList $argList -NoNewWindow -PassThru `
            -RedirectStandardError $errFile -RedirectStandardInput ([System.IO.Path]::GetTempFileName())
        if (-not $proc.WaitForExit(20000)) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
        $out = Get-Content -LiteralPath $errFile -Raw -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $errFile -ErrorAction SilentlyContinue
        $m = [regex]::Match($out, 'kex: algorithm: (\S+)')
        $name = $h.Aliases[0]
        if (-not $m.Success) { Write-Output "${name}: could not connect"; $rc = 1 }
        elseif ($m.Groups[1].Value -match 'mlkem|sntrup') { Write-Output "${name}: post-quantum key exchange ($($m.Groups[1].Value))" }
        else { Write-Output "${name}: NOT post-quantum ($($m.Groups[1].Value)); the host or this PC's ssh.exe is too old (ssh -V)"; $rc = 1 }
    }
    exit $rc
}

function Render-Block {
    $b = New-Object System.Collections.Generic.List[string]
    $b.Add($BeginMark)
    foreach ($h in $hosts) {
        $b.Add("Host $($h.Aliases -join ' ')")
        $b.Add("    HostName $($h.Address)")
        $b.Add("    User $($h.User)")
        if ($h.Port -ne 22) { $b.Add("    Port $($h.Port)") }
        if ($Auth -eq 'key') {
            $b.Add("    IdentityFile `"$(($keyPath -replace '\\', '/') -replace '%', '%%')`"")
            $b.Add('    IdentitiesOnly yes')
        }
        $b.Add('    ServerAliveInterval 30')
        $b.Add('    ServerAliveCountMax 6')
        $b.Add('')
    }
    $b.Add($EndMark)
    return $b
}

function Read-Lines([string]$file) {
    # Strict UTF-8: PowerShell 5.1 would otherwise read accented letters as ANSI
    # and write them back damaged.
    try { return , [System.IO.File]::ReadAllLines($file, (New-Object System.Text.UTF8Encoding($false, $true))) }
    catch { Fail "$file is not UTF-8 text; save it as UTF-8 first. Nothing was written to it" }
}

function Assert-Markers([string]$file, [string]$begin, [string]$end) {
    # Everything after a lone start marker would be lost, so refuse instead.
    $open = $false; $seen = $false; $bad = $false
    foreach ($l in (Read-Lines $file)) {
        if ($l -ceq $begin) { if ($open -or $seen) { $bad = $true }; $open = $true; $seen = $true }
        elseif ($l -ceq $end) { if (-not $open) { $bad = $true }; $open = $false }
    }
    if ($bad -or $open) { Fail "$file has a damaged session-reapers block (its start and end marker lines do not pair up). Put that right by hand; nothing was written to it" }
}

function Write-Block([string]$file, [string[]]$block, [string]$begin, [string]$end) {
    if (Test-Path -LiteralPath $file) { Assert-Markers $file $begin $end }
    if ($DryRun) { Write-Output "[dry-run] would write to ${file}:"; $block | ForEach-Object { Write-Output $_ }; return }
    New-Item -ItemType Directory -Path (Split-Path $file) -Force | Out-Null
    $kept = New-Object System.Collections.Generic.List[string]
    if (Test-Path -LiteralPath $file) {
        Copy-Item -LiteralPath $file -Destination "$file.bak-$(Get-Date -Format yyyyMMddHHmmss)"
        $skip = $false
        foreach ($l in (Read-Lines $file)) {
            if ($l -eq $begin) { $skip = $true; continue }
            if ($l -eq $end) { $skip = $false; continue }
            if (-not $skip) { $kept.Add($l) }
        }
        while ($kept.Count -gt 0 -and $kept[$kept.Count - 1] -eq '') { $kept.RemoveAt($kept.Count - 1) }
        if ($kept.Count -gt 0) { $kept.Add('') }
    }
    foreach ($l in $block) { $kept.Add($l) }
    # UTF-8 WITHOUT a byte-order mark: OpenSSH can choke on a BOM in its config.
    [System.IO.File]::WriteAllText($file, (($kept -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
}

# --- key
if ($Auth -eq 'key') {
    if (Test-Path -LiteralPath $keyPath) { Write-Output "key $keyPath exists; reusing it (never overwritten)" }
    elseif ($DryRun) { Write-Output "[dry-run] would create key $keyPath" }
    else {
        New-Item -ItemType Directory -Path $SshDir -Force | Out-Null
        $comment = "session-reapers-$env:COMPUTERNAME"
        if ($Fido2) {
            & ssh-keygen.exe -t ed25519-sk -O resident -O verify-required -C $comment -f $keyPath
        } elseif ($NoPassphrase) {
            Write-Warning 'key has no passphrase; anyone who copies the file can use it'
            # '""' is how Windows PowerShell 5.1 passes an empty argument to a native program.
            & ssh-keygen.exe -t ed25519 -a 100 -N '""' -C $comment -f $keyPath
        } else {
            & ssh-keygen.exe -t ed25519 -a 100 -C $comment -f $keyPath
        }
        if ($LASTEXITCODE -ne 0) { Fail 'ssh-keygen failed' }
    }
}

# --- ssh-agent (not for FIDO2: the token is the second factor)
if ($Auth -eq 'key' -and -not $Fido2 -and -not $NoAgent) {
    $svc = Get-Service ssh-agent -ErrorAction SilentlyContinue
    if (-not $svc) { Write-Warning 'the ssh-agent service is not installed (Settings > Optional features > OpenSSH Client)' }
    elseif ($DryRun) { Write-Output "[dry-run] ssh-agent is $($svc.Status)/$($svc.StartType); would enable it if needed and ssh-add the key" }
    else {
        if ($svc.StartType -eq 'Disabled' -or $svc.Status -ne 'Running') {
            if (Test-Admin) { Set-Service ssh-agent -StartupType Automatic; Start-Service ssh-agent }
            else { Write-Warning 'ssh-agent is not running. In an ELEVATED PowerShell run:  Set-Service ssh-agent -StartupType Automatic; Start-Service ssh-agent   then re-run this script.' }
        }
        if ((Get-Service ssh-agent).Status -eq 'Running') {
            & ssh-add.exe $keyPath
            if ($LASTEXITCODE -ne 0) { Write-Warning "ssh-add failed; add the key later with: ssh-add $keyPath" }
        }
    }
}

# --- config
Write-Block (Join-Path $SshDir 'config') (Render-Block) $BeginMark $EndMark
if (-not $DryRun) { Write-Output "wrote host entries to $(Join-Path $SshDir 'config')" }

# --- install the public key (script on stdin to a POSIX shell; no quoting games)
if ($Auth -eq 'key' -and -not $NoCopy) {
    foreach ($h in $hosts) {
        $target = "$($h.User)@$($h.Address)"
        if ($DryRun) { Write-Output "[dry-run] would install the public key on $target"; continue }
        $pub = (Get-Content -LiteralPath "$keyPath.pub" -Raw).Trim()
        if ($pub -notmatch '^(ssh-ed25519|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]*)?$') {
            Write-Warning 'public key line is not in the expected shape'; continue
        }
        # The second line ends a last key that has no newline. The closing '#'
        # takes the carriage return PowerShell adds when it pipes to a program.
        $script = "umask 077`nmkdir -p `"`$HOME/.ssh`"`ntouch `"`$HOME/.ssh/authorized_keys`"`nk='$pub'`n" +
                  "[ -z `"`$(tail -c 1 `"`$HOME/.ssh/authorized_keys`")`" ] || echo >> `"`$HOME/.ssh/authorized_keys`"`n" +
                  "grep -qxF -- `"`$k`" `"`$HOME/.ssh/authorized_keys`" || printf '%s\n' `"`$k`" >> `"`$HOME/.ssh/authorized_keys`"`n#"
        $script | & ssh.exe -p $h.Port $target 'sh -s'
        if ($LASTEXITCODE -ne 0) { Write-Warning "could not install the key on $($h.Aliases[0]); fix access and re-run" }
    }
}

if ($DryRun) { Write-Output 'dry-run: nothing written'; exit 0 }
Write-Output "done. try: ssh $($hosts[0].Aliases[0])"
if ($Auth -eq 'password') { Write-Output 'password mode: logins use each host''s password; no key was made or installed' }
