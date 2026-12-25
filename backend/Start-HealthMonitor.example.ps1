$ErrorActionPreference = 'Stop'

$expectedOperator = '<COMPUTER\USERNAME>'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$operatorSid = $identity.User

if ($identity.Name -ne $expectedOperator) {
    throw 'UNEXPECTED_WINDOWS_OPERATOR'
}

$runtimeRoot = 'D:\HealthMonitor-Local'
$dataDirectory = Join-Path $runtimeRoot 'data'
$secretsDirectory = Join-Path $runtimeRoot 'secrets'
$secretStore = Join-Path $secretsDirectory 'local_runtime_secrets.clixml'
$databasePath = Join-Path $dataDirectory 'health_monitor_local.db'

function Get-SafeExistingItem {
    param(
        [Parameter(Mandatory)]
        [string]$LiteralPath
    )

    $fullPath = [IO.Path]::GetFullPath($LiteralPath)
    $root = [IO.Path]::GetPathRoot($fullPath)
    $currentPath = $root

    $rootItem = Get-Item -LiteralPath $root -Force -ErrorAction Stop
    if (
        ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0
    ) {
        throw 'PATH_COMPONENT_IS_REPARSE_POINT'
    }

    $relativePath = $fullPath.Substring($root.Length)
    $parts = $relativePath.Split(
        [char[]]@('\', '/'),
        [StringSplitOptions]::RemoveEmptyEntries
    )

    foreach ($part in $parts) {
        $currentPath = Join-Path $currentPath $part
        $item = Get-Item -LiteralPath $currentPath -Force -ErrorAction Stop

        if (
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0
        ) {
            throw 'PATH_COMPONENT_IS_REPARSE_POINT'
        }
    }

    return $item
}

function Assert-OperatorOnlyAcl {
    param(
        [Parameter(Mandatory)]
        [string]$LiteralPath,

        [bool]$RequireProtected = $false
    )

    $acl = Get-Acl -LiteralPath $LiteralPath -ErrorAction Stop
    $owner = $acl.GetOwner(
        [Security.Principal.SecurityIdentifier]
    )

    if ($owner -ne $operatorSid) {
        throw "OWNER_MISMATCH: $LiteralPath"
    }

    if ($RequireProtected -and -not $acl.AreAccessRulesProtected) {
        throw "ACL_INHERITANCE_NOT_PROTECTED: $LiteralPath"
    }

    $rules = @($acl.GetAccessRules(
        $true,
        $true,
        [Security.Principal.SecurityIdentifier]
    ))

    if ($rules.Count -eq 0) {
        throw "ACL_HAS_NO_ACCESS_RULES: $LiteralPath"
    }

    foreach ($rule in $rules) {
        if ($rule.IdentityReference -ne $operatorSid) {
            throw "ACL_CONTAINS_NON_OPERATOR_RULE: $LiteralPath"
        }

        if (
            $rule.AccessControlType -ne
            [Security.AccessControl.AccessControlType]::Allow
        ) {
            throw "ACL_CONTAINS_DENY_RULE: $LiteralPath"
        }

        $fullControl = [Security.AccessControl.FileSystemRights]::FullControl
        if (($rule.FileSystemRights -band $fullControl) -ne $fullControl) {
            throw "OPERATOR_FULL_CONTROL_MISSING: $LiteralPath"
        }
    }
}

function Convert-SecureStringToProcessValue {
    param(
        [Parameter(Mandatory)]
        [Security.SecureString]$Value
    )

    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
}

# Validate existing directories and Local Runtime secrets without changing ACLs.
$rootItem = Get-SafeExistingItem -LiteralPath $runtimeRoot
$dataItem = Get-SafeExistingItem -LiteralPath $dataDirectory
$secretsItem = Get-SafeExistingItem -LiteralPath $secretsDirectory
$secretItem = Get-SafeExistingItem -LiteralPath $secretStore

if (
    -not $rootItem.PSIsContainer -or
    -not $dataItem.PSIsContainer -or
    -not $secretsItem.PSIsContainer
) {
    throw 'LOCAL_RUNTIME_DIRECTORY_INVALID'
}

if ($secretItem.PSIsContainer) {
    throw 'LOCAL_RUNTIME_SECRET_STORE_INVALID'
}

Assert-OperatorOnlyAcl -LiteralPath $runtimeRoot -RequireProtected $true
Assert-OperatorOnlyAcl -LiteralPath $dataDirectory
Assert-OperatorOnlyAcl -LiteralPath $secretsDirectory
Assert-OperatorOnlyAcl -LiteralPath $secretStore

# On first run the database must remain absent so the Python launcher can
# create it exclusively. Validate file metadata and ACL only after it exists.
if (Test-Path -LiteralPath $databasePath -PathType Any) {
    $databaseItem = Get-SafeExistingItem -LiteralPath $databasePath
    if ($databaseItem.PSIsContainer) {
        throw 'LOCAL_RUNTIME_DATABASE_NOT_A_REGULAR_FILE'
    }
    Assert-OperatorOnlyAcl -LiteralPath $databasePath
}

$localSecrets = Import-Clixml -LiteralPath $secretStore

$expectedSecretNames = @(
    'HEALTH_MONITOR_SECRET_KEY',
    'HEALTH_MONITOR_OTP_SECRET',
    'TELEGRAM_WEBHOOK_SECRET'
)
$actualSecretNames = @(
    $localSecrets.PSObject.Properties.Name | Sort-Object
)
$secretNameDifference = @(
    Compare-Object `
        -ReferenceObject ($expectedSecretNames | Sort-Object) `
        -DifferenceObject $actualSecretNames
)

if ($secretNameDifference.Count -ne 0) {
    throw 'LOCAL_RUNTIME_SECRET_STORE_FORMAT_INVALID'
}

foreach ($name in $expectedSecretNames) {
    if ($localSecrets.$name -isnot [Security.SecureString]) {
        throw 'LOCAL_RUNTIME_SECRET_STORE_FORMAT_INVALID'
    }
}

$secureBotToken = Read-Host 'Telegram Bot Token' -AsSecureString
$botUsername = Read-Host 'Telegram Bot username without @'
$lanIp = Read-Host 'Laptop private LAN IPv4'
$deviceId = Read-Host 'Existing ESP32 Device ID'
$googleCredentials = Read-Host 'Absolute Service Account JSON path'
$googleSheetId = Read-Host 'Dedicated persistent Spreadsheet ID'
$claimUsername = Read-Host 'Username to claim device, or leave blank'

$credentialItem = Get-SafeExistingItem -LiteralPath $googleCredentials
if ($credentialItem.PSIsContainer) {
    throw 'GOOGLE_CREDENTIALS_NOT_A_REGULAR_FILE'
}

$credentialParent = Split-Path -Parent $credentialItem.FullName
[void](Get-SafeExistingItem -LiteralPath $credentialParent)
Assert-OperatorOnlyAcl `
    -LiteralPath $credentialParent `
    -RequireProtected $true
Assert-OperatorOnlyAcl -LiteralPath $credentialItem.FullName

$runtimeExitCode = 1

try {
    $env:HEALTH_MONITOR_SECRET_KEY =
        Convert-SecureStringToProcessValue `
            $localSecrets.HEALTH_MONITOR_SECRET_KEY

    $env:HEALTH_MONITOR_OTP_SECRET =
        Convert-SecureStringToProcessValue `
            $localSecrets.HEALTH_MONITOR_OTP_SECRET

    $env:TELEGRAM_WEBHOOK_SECRET =
        Convert-SecureStringToProcessValue `
            $localSecrets.TELEGRAM_WEBHOOK_SECRET

    $env:TELEGRAM_BOT_TOKEN =
        Convert-SecureStringToProcessValue $secureBotToken

    $env:TELEGRAM_BOT_USERNAME = $botUsername

    $runtimeArguments = @(
        '-u',
        '-B',
        (Join-Path $PSScriptRoot 'local_health_monitor_runtime.py'),
        '--host', $lanIp,
        '--database', $databasePath,
        '--device-id', $deviceId,
        '--enable-telegram-polling',
        '--enable-google-sheets',
        '--google-credentials', $credentialItem.FullName,
        '--google-sheet-id', $googleSheetId
    )

    if (-not [string]::IsNullOrWhiteSpace($claimUsername)) {
        $runtimeArguments += @(
            '--claim-username',
            $claimUsername
        )
    }

    & (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') `
        @runtimeArguments

    $runtimeExitCode = $LASTEXITCODE
}
finally {
    foreach ($name in @(
        'HEALTH_MONITOR_SECRET_KEY',
        'HEALTH_MONITOR_OTP_SECRET',
        'TELEGRAM_WEBHOOK_SECRET',
        'TELEGRAM_BOT_TOKEN',
        'TELEGRAM_BOT_USERNAME'
    )) {
        [Environment]::SetEnvironmentVariable(
            $name,
            $null,
            'Process'
        )
    }

    $secureBotToken = $null
    $localSecrets = $null
}

[pscustomobject]@{
    RuntimeExitCode = $runtimeExitCode
} | Format-List
