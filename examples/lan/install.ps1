# Run from the verified extracted Windows bundle. Never reuse a runtime root.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$Root,
    [string]$Jdk,
    [string]$Comsol63 = "$env:ProgramFiles\COMSOL\COMSOL63\Multiphysics",
    [string]$Comsol64 = "$env:ProgramFiles\COMSOL\COMSOL64\Multiphysics",
    [switch]$PrivateTemp,
    [string]$Comsol2027,
    [string]$Jdk2027
)
$ErrorActionPreference = 'Stop'
$bundle = (Get-Item -LiteralPath $PSScriptRoot).Parent.Parent.FullName
if ($Root -notmatch '^[a-zA-Z]:\\[a-zA-Z0-9_-]+(\\[a-zA-Z0-9_-]+)*$' -or (Test-Path -LiteralPath $Root)) {
    throw 'Choose a fresh short absolute path with simple components, under a private parent.'
}
function Resolve-LanJava([string]$HomePath, [int]$Major) {
    if (!$HomePath -or !(Test-Path -LiteralPath "$HomePath\bin\java.exe" -PathType Leaf) -or
        !(Test-Path -LiteralPath "$HomePath\bin\javac.exe" -PathType Leaf) -or
        !(Select-String -LiteralPath "$HomePath\release" -Pattern "^JAVA_VERSION=""$Major\." -Quiet)) {
        throw "A complete JDK $Major is required"
    }
    return (Get-Item -LiteralPath $HomePath).FullName
}
$installs = @{}
$jdks = @{}
if ($Jdk2027 -and !$Comsol2027) { throw 'Specify -Comsol2027 with -Jdk2027' }
foreach ($item in @{'63'=$Comsol63;'64'=$Comsol64;'2027'=$Comsol2027}.GetEnumerator()) {
    if (!$item.Value) { continue }
    $explicit = $PSBoundParameters.ContainsKey("Comsol$($item.Key)")
    if (!(Test-Path -LiteralPath "$($item.Value)\bin\win64\comsolmphserver.exe" -PathType Leaf)) {
        if ($explicit) { throw "Missing server for COMSOL $($item.Key)" }
        continue
    }
    if ($item.Key -eq '2027') {
        if (!$Jdk2027) { $Jdk2027 = "$Comsol2027\java\win64\jre" }
        $jdks['2027'] = Resolve-LanJava $Jdk2027 21
    } else {
        if (!$Jdk -and !$explicit -and $Comsol2027) { continue }
        $jdks[$item.Key] = Resolve-LanJava $Jdk 11
    }
    $installs[$item.Key] = (Get-Item -LiteralPath $item.Value).FullName
}
if (!$installs.Count) { throw 'No COMSOL Multiphysics Server installation' }
py.exe -3.12 -I -B -c "import sys;sys.exit(0 if sys.maxsize>2**32 else 1)"
if ($LASTEXITCODE) { throw 'Install 64-bit Python 3.12 first' }
$null = New-Item -ItemType Directory -Path $Root
py.exe -3.12 -I -B -m venv "$Root\venv"
if ($LASTEXITCODE) { throw 'venv creation failed' }
$py = "$Root\venv\Scripts\python.exe"
& $py -I -B -m pip --isolated install --no-index --no-cache-dir --no-input --only-binary=:all: --disable-pip-version-check --require-hashes --find-links "$bundle\wheelhouse" -r "$bundle\locks\requirements.lock"
if ($LASTEXITCODE) { throw 'offline installation failed' }
& $py -I -B -m pip check
if ($LASTEXITCODE) { throw 'dependency check failed' }
# The user profile itself may be owned by SYSTEM. Seed the application
# directory with the current token and require the original ACL checks.
& $py -I -B -c "from pathlib import Path; from comsol_mcp._control_privacy import prepare_home; from comsol_mcp._lock_coordination import prepare_lock_root; d=Path.home()/'.comsol-mcp'; d.mkdir(mode=0o750,exist_ok=True); prepare_home(d,create=False); prepare_lock_root(d/'locks')"
if ($LASTEXITCODE) { throw 'The user-wide COMSOL lock root failed private ACL admission' }
foreach ($version in $installs.Keys) {
    foreach ($prefix in @('p','r')) {
        $null = New-Item -ItemType Directory -Path "$Root\$prefix$version"
    }
}
$config = @{jdks=$jdks;installations=$installs}
if ($PrivateTemp) {
    $inventory = & $py -I -B -c "import json; from comsol_mcp._lan_legacy import snapshot; print(json.dumps(snapshot()))"
    if ($LASTEXITCODE) { throw 'Original legacy locks are busy or unrecognized. No files have been moved.' }
    $config.private_temp = $inventory | ConvertFrom-Json
}
$config | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath "$Root\lan.json" -Encoding UTF8
foreach ($version in $installs.Keys) {
    & $py -I -B -X utf8 -m comsol_mcp._lan_host $version status
    if ($LASTEXITCODE) { throw 'Private admission or runtime check failed' }
}
