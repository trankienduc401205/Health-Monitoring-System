Set-StrictMode -Version Latest

$script:StagingSecretsDirectory = [System.IO.Path]::GetFullPath(
    'D:\HealthMonitor-Staging\secrets'
)
$script:SecretFormatVersion = 2
$script:EntropyDomain = 'HealthMonitor:StagingSecrets:v2'
$script:ManifestIdentity = 'MANIFEST'
$script:ManifestFileName = 'staging_secret_set.manifest.dpapi'
$script:MaxProtectedFileBytes = 4096
$script:ManagedSecretNames = @(
    'HEALTH_MONITOR_SECRET_KEY'
    'HEALTH_MONITOR_OTP_SECRET'
    'TELEGRAM_WEBHOOK_SECRET'
)
$script:SecretFileNames = [ordered]@{
    HEALTH_MONITOR_SECRET_KEY = 'health_monitor_secret_key.dpapi'
    HEALTH_MONITOR_OTP_SECRET = 'health_monitor_otp_secret.dpapi'
    TELEGRAM_WEBHOOK_SECRET = 'telegram_webhook_secret.dpapi'
}

Add-Type -AssemblyName System.Security -ErrorAction Stop

function Get-CurrentOperatorSid {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    if ($null -eq $identity.User) {
        throw 'Unable to determine the current Windows operator SID.'
    }
    return $identity.User
}

function Get-DpapiEntropyForIdentity {
    param([Parameter(Mandatory)][string] $Identity)

    $allowedIdentities = @($script:ManagedSecretNames) + $script:ManifestIdentity
    if ($Identity -cnotin $allowedIdentities) {
        throw 'Unknown Staging secret identity.'
    }
    [byte[]] $domainBytes = [System.Text.Encoding]::UTF8.GetBytes(
        $script:EntropyDomain + "`0" + $Identity
    )
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        return $sha256.ComputeHash($domainBytes)
    }
    finally {
        $sha256.Dispose()
        [Array]::Clear($domainBytes, 0, $domainBytes.Length)
    }
}

function Assert-AbsolutePathWithoutReparsePoint {
    param(
        [Parameter(Mandatory)][string] $Path,
        [switch] $RequireLeaf
    )

    if (-not [System.IO.Path]::IsPathRooted($Path)) {
        throw 'The secret path must be absolute.'
    }
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    if ($RequireLeaf -and -not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
        throw 'The required secret artifact does not exist.'
    }
    $probe = if (Test-Path -LiteralPath $fullPath) {
        Get-Item -LiteralPath $fullPath -Force -ErrorAction Stop
    }
    else {
        Get-Item -LiteralPath ([System.IO.Path]::GetDirectoryName($fullPath)) `
            -Force -ErrorAction Stop
    }
    while ($null -ne $probe) {
        if (($probe.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'Reparse points are not allowed in the secret path.'
        }
        if ($probe -is [System.IO.FileInfo]) {
            $probe = $probe.Directory
        }
        else {
            $probe = $probe.Parent
        }
    }
    return $fullPath
}

function Assert-OperatorOnlyAcl {
    param([Parameter(Mandatory)][string] $Path)

    $operatorSid = Get-CurrentOperatorSid
    $acl = Get-Acl -LiteralPath $Path -ErrorAction Stop
    $ownerSid = ([System.Security.Principal.NTAccount] $acl.Owner).Translate(
        [System.Security.Principal.SecurityIdentifier]
    )
    if ($ownerSid -ne $operatorSid) {
        throw 'The secret path is not owned by the current Windows operator.'
    }
    if (-not $acl.AreAccessRulesProtected) {
        throw 'The secret path must have inheritance disabled.'
    }
    $rules = $acl.GetAccessRules(
        $true, $true, [System.Security.Principal.SecurityIdentifier]
    )
    $operatorAllows = @()
    foreach ($rule in $rules) {
        if ($rule.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow) {
            if ($rule.IdentityReference -ne $operatorSid) {
                throw 'The secret path grants access to a non-operator identity.'
            }
            $operatorAllows += $rule
        }
    }
    if ($operatorAllows.Count -eq 0) {
        throw 'The secret path does not grant access to the current operator.'
    }
    $hasFullControl = $false
    foreach ($rule in $operatorAllows) {
        if (
            ($rule.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -eq
            [System.Security.AccessControl.FileSystemRights]::FullControl
        ) {
            $hasFullControl = $true
            break
        }
    }
    if (-not $hasFullControl) {
        throw 'The current operator does not have FullControl on the secret path.'
    }
}

function Set-OperatorOnlyAcl {
    param(
        [Parameter(Mandatory)][string] $Path,
        [switch] $Directory
    )

    $operatorSid = Get-CurrentOperatorSid
    $acl = if ($Directory) {
        New-Object System.Security.AccessControl.DirectorySecurity
    }
    else {
        New-Object System.Security.AccessControl.FileSecurity
    }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($operatorSid)
    $inheritance = if ($Directory) {
        [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
        [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    }
    else {
        [System.Security.AccessControl.InheritanceFlags]::None
    }
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $operatorSid,
        [System.Security.AccessControl.FileSystemRights]::FullControl,
        $inheritance,
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Allow
    )
    $acl.SetAccessRule($rule)
    Set-Acl -LiteralPath $Path -AclObject $acl -ErrorAction Stop
    Assert-OperatorOnlyAcl -Path $Path
}

function Assert-SafeSecretsDirectory {
    param(
        [Parameter(Mandatory)][string] $SecretsDirectory,
        [switch] $AllowTestDirectory
    )

    $fullPath = Assert-AbsolutePathWithoutReparsePoint -Path $SecretsDirectory
    if (
        -not $AllowTestDirectory -and
        -not $fullPath.Equals(
            $script:StagingSecretsDirectory,
            [System.StringComparison]::OrdinalIgnoreCase
        )
    ) {
        throw 'Refusing to use a secret directory outside Staging.'
    }
    if (-not (Test-Path -LiteralPath $fullPath -PathType Container)) {
        throw 'The Staging secret directory must already exist.'
    }
    Assert-OperatorOnlyAcl -Path $fullPath
    return $fullPath
}

function Get-ManagedArtifactPaths {
    param([Parameter(Mandatory)][string] $SecretsDirectory)

    $paths = [ordered]@{}
    foreach ($name in $script:ManagedSecretNames) {
        $paths[$name] = Join-Path $SecretsDirectory $script:SecretFileNames[$name]
    }
    $paths[$script:ManifestIdentity] = Join-Path `
        $SecretsDirectory $script:ManifestFileName
    foreach ($path in $paths.Values) {
        $fullPath = [System.IO.Path]::GetFullPath($path)
        $parent = [System.IO.Path]::GetDirectoryName($fullPath)
        if (-not $parent.Equals(
            $SecretsDirectory,
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
            throw 'A managed artifact path escaped the Staging directory.'
        }
    }
    return $paths
}

function New-Base64UrlSecret {
    [byte[]] $randomBytes = New-Object byte[] 48
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $generator.GetBytes($randomBytes)
        $secret = [Convert]::ToBase64String($randomBytes).TrimEnd('=')
        $secret = $secret.Replace('+', '-').Replace('/', '_')
    }
    finally {
        $generator.Dispose()
        [Array]::Clear($randomBytes, 0, $randomBytes.Length)
    }
    if ($secret.Length -ne 64 -or $secret -cnotmatch '^[A-Za-z0-9_-]{64}$') {
        throw 'Generated value failed the Base64URL policy.'
    }
    return $secret
}

function Protect-DpapiText {
    param(
        [Parameter(Mandatory)][string] $Identity,
        [Parameter(Mandatory)][string] $Text
    )

    [byte[]] $entropy = Get-DpapiEntropyForIdentity -Identity $Identity
    [byte[]] $plainBytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
    try {
        return [System.Security.Cryptography.ProtectedData]::Protect(
            $plainBytes,
            $entropy,
            [System.Security.Cryptography.DataProtectionScope]::CurrentUser
        )
    }
    finally {
        [Array]::Clear($plainBytes, 0, $plainBytes.Length)
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
}

function Unprotect-DpapiText {
    param(
        [Parameter(Mandatory)][string] $Identity,
        [Parameter(Mandatory)][byte[]] $ProtectedBytes
    )

    [byte[]] $entropy = Get-DpapiEntropyForIdentity -Identity $Identity
    try {
        [byte[]] $plainBytes = [System.Security.Cryptography.ProtectedData]::Unprotect(
            $ProtectedBytes,
            $entropy,
            [System.Security.Cryptography.DataProtectionScope]::CurrentUser
        )
    }
    finally {
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
    try {
        return [System.Text.Encoding]::UTF8.GetString($plainBytes)
    }
    finally {
        [Array]::Clear($plainBytes, 0, $plainBytes.Length)
    }
}

function Get-ByteArraySha256Hex {
    param([Parameter(Mandatory)][byte[]] $Bytes)

    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        [byte[]] $digest = $sha256.ComputeHash($Bytes)
        try {
            return ([System.BitConverter]::ToString($digest)).Replace('-', '').ToLowerInvariant()
        }
        finally {
            [Array]::Clear($digest, 0, $digest.Length)
        }
    }
    finally {
        $sha256.Dispose()
    }
}

function Read-BoundedProtectedFile {
    param([Parameter(Mandatory)][string] $Path)

    [void] (Assert-AbsolutePathWithoutReparsePoint -Path $Path -RequireLeaf)
    Assert-OperatorOnlyAcl -Path $Path
    $stream = $null
    $bytes = $null
    try {
        $stream = New-Object System.IO.FileStream(
            $Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::None,
            4096,
            [System.IO.FileOptions]::SequentialScan
        )
        $length = $stream.Length
        if ($length -le 0 -or $length -gt $script:MaxProtectedFileBytes) {
            throw 'Protected artifact size is outside the permitted range.'
        }
        $bytes = New-Object byte[] ([int] $length)
        $offset = 0
        while ($offset -lt $bytes.Length) {
            $read = $stream.Read($bytes, $offset, $bytes.Length - $offset)
            if ($read -le 0) {
                throw 'Protected artifact was truncated while reading.'
            }
            $offset += $read
            if ($offset -gt $script:MaxProtectedFileBytes) {
                throw 'Protected artifact exceeded the permitted size.'
            }
        }
        if (
            $offset -ne $length -or
            $stream.Length -ne $length -or
            $stream.ReadByte() -ne -1
        ) {
            throw 'Protected artifact changed while reading.'
        }
        return $bytes
    }
    catch {
        if ($null -ne $bytes) {
            [Array]::Clear($bytes, 0, $bytes.Length)
        }
        throw
    }
    finally {
        if ($null -ne $stream) {
            $stream.Dispose()
        }
    }
}

function Remove-CreatedArtifactsBestEffort {
    param(
        [Parameter(Mandatory)][string[]] $Paths,
        [Parameter(Mandatory)][string] $ExpectedDirectory,
        [string] $TestOnlyFailFileName
    )

    $pathList = @($Paths)
    $failureCount = 0
    $attemptCount = 0
    for ($index = $pathList.Count - 1; $index -ge 0; $index--) {
        $path = $pathList[$index]
        $attemptCount += 1
        try {
            $fullPath = [System.IO.Path]::GetFullPath($path)
            $parent = [System.IO.Path]::GetDirectoryName($fullPath)
            if (-not $parent.Equals(
                $ExpectedDirectory,
                [System.StringComparison]::OrdinalIgnoreCase
            )) {
                throw 'Cleanup target escaped the expected directory.'
            }
            if (
                $TestOnlyFailFileName -and
                [System.IO.Path]::GetFileName($fullPath) -ceq $TestOnlyFailFileName
            ) {
                throw 'Simulated test-only cleanup failure.'
            }
            if (Test-Path -LiteralPath $fullPath -PathType Leaf) {
                $item = Get-Item -LiteralPath $fullPath -Force -ErrorAction Stop
                if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    throw 'Refusing to clean a reparse point.'
                }
                Remove-Item -LiteralPath $fullPath -Force -ErrorAction Stop
            }
        }
        catch {
            $failureCount += 1
        }
    }
    return [pscustomobject]@{
        Attempted = $attemptCount
        Failures = $failureCount
        Succeeded = $failureCount -eq 0
    }
}

function Write-ExclusiveProtectedFile {
    param(
        [Parameter(Mandatory)][string] $Path,
        [Parameter(Mandatory)][byte[]] $ProtectedBytes,
        [switch] $TestOnlyFailAfterCreate
    )

    if (
        $ProtectedBytes.Length -le 0 -or
        $ProtectedBytes.Length -gt $script:MaxProtectedFileBytes
    ) {
        throw 'Protected artifact size is outside the permitted range.'
    }
    $stream = $null
    $created = $false
    try {
        $stream = New-Object System.IO.FileStream(
            $Path,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::None,
            4096,
            [System.IO.FileOptions]::WriteThrough
        )
        $created = $true
        if ($TestOnlyFailAfterCreate) {
            throw 'Simulated test-only protected-file write failure.'
        }
        $stream.Write($ProtectedBytes, 0, $ProtectedBytes.Length)
        $stream.Flush($true)
        $stream.Dispose()
        $stream = $null
        Set-OperatorOnlyAcl -Path $Path
    }
    catch {
        if ($null -ne $stream) {
            $stream.Dispose()
            $stream = $null
        }
        if ($created) {
            $directory = [System.IO.Path]::GetDirectoryName(
                [System.IO.Path]::GetFullPath($Path)
            )
            $cleanup = Remove-CreatedArtifactsBestEffort `
                -Paths @($Path) -ExpectedDirectory $directory
            if (-not $cleanup.Succeeded) {
                throw 'Protected-file creation failed and cleanup was incomplete.'
            }
        }
        throw
    }
    finally {
        if ($null -ne $stream) {
            $stream.Dispose()
        }
    }
}

function Assert-ExactJsonProperties {
    param(
        [Parameter(Mandatory)][object] $Object,
        [Parameter(Mandatory)][string[]] $Expected
    )

    $actual = @($Object.PSObject.Properties.Name | Sort-Object)
    $wanted = @($Expected | Sort-Object)
    if (@(Compare-Object $actual $wanted -CaseSensitive).Count -ne 0) {
        throw 'Completion manifest has unexpected properties.'
    }
}

function New-CompletionManifestBytes {
    param([Parameter(Mandatory)][System.Collections.IDictionary] $CiphertextDigests)

    $entries = @()
    foreach ($name in $script:ManagedSecretNames) {
        if (-not $CiphertextDigests.Contains($name)) {
            throw 'Completion manifest is missing a ciphertext digest.'
        }
        $entries += [pscustomobject] [ordered]@{
            name = $name
            file = $script:SecretFileNames[$name]
            sha256 = $CiphertextDigests[$name]
        }
    }
    $setId = New-Base64UrlSecret
    try {
        $manifest = [pscustomobject] [ordered]@{
            format_version = $script:SecretFormatVersion
            set_id = $setId
            secrets = $entries
        }
        $manifestText = ConvertTo-Json -InputObject $manifest -Depth 4 -Compress
        try {
            return Protect-DpapiText `
                -Identity $script:ManifestIdentity -Text $manifestText
        }
        finally {
            $manifestText = $null
        }
    }
    finally {
        $setId = $null
    }
}

function Read-StrictCompletionManifest {
    param([Parameter(Mandatory)][string] $ManifestPath)

    [byte[]] $protectedBytes = Read-BoundedProtectedFile -Path $ManifestPath
    try {
        $manifestText = Unprotect-DpapiText `
            -Identity $script:ManifestIdentity -ProtectedBytes $protectedBytes
    }
    finally {
        [Array]::Clear($protectedBytes, 0, $protectedBytes.Length)
    }
    try {
        $manifest = ConvertFrom-Json -InputObject $manifestText -ErrorAction Stop
    }
    finally {
        $manifestText = $null
    }

    Assert-ExactJsonProperties `
        -Object $manifest -Expected @('format_version', 'set_id', 'secrets')
    if (
        $manifest.format_version -isnot [int] -or
        $manifest.format_version -ne $script:SecretFormatVersion
    ) {
        throw 'Completion manifest format version is invalid.'
    }
    if (
        $manifest.set_id -isnot [string] -or
        $manifest.set_id -cnotmatch '^[A-Za-z0-9_-]{64}$'
    ) {
        throw 'Completion manifest set identifier is invalid.'
    }
    $rawEntries = @($manifest.secrets)
    if ($rawEntries.Count -ne $script:ManagedSecretNames.Count) {
        throw 'Completion manifest secret count is invalid.'
    }
    $entries = [ordered]@{}
    foreach ($entry in $rawEntries) {
        Assert-ExactJsonProperties `
            -Object $entry -Expected @('name', 'file', 'sha256')
        if ($entry.name -isnot [string] -or $entry.name -cnotin $script:ManagedSecretNames) {
            throw 'Completion manifest contains an unknown secret identity.'
        }
        if ($entries.Contains($entry.name)) {
            throw 'Completion manifest contains a duplicate secret identity.'
        }
        if (
            $entry.file -isnot [string] -or
            $entry.file -cne $script:SecretFileNames[$entry.name]
        ) {
            throw 'Completion manifest contains an invalid secret filename.'
        }
        if (
            $entry.sha256 -isnot [string] -or
            $entry.sha256 -cnotmatch '^[a-f0-9]{64}$'
        ) {
            throw 'Completion manifest contains an invalid ciphertext digest.'
        }
        $entries[$entry.name] = [pscustomobject]@{
            File = $entry.file
            Sha256 = $entry.sha256
        }
    }
    foreach ($name in $script:ManagedSecretNames) {
        if (-not $entries.Contains($name)) {
            throw 'Completion manifest is missing a secret identity.'
        }
    }
    return [pscustomobject]@{
        SetId = $manifest.set_id
        Entries = $entries
    }
}

function Get-ValidatedSecretValues {
    param([Parameter(Mandatory)][string] $SecretsDirectory)

    $paths = Get-ManagedArtifactPaths -SecretsDirectory $SecretsDirectory
    $manifest = Read-StrictCompletionManifest `
        -ManifestPath $paths[$script:ManifestIdentity]
    $values = [ordered]@{}
    try {
        foreach ($name in $script:ManagedSecretNames) {
            [byte[]] $protectedBytes = Read-BoundedProtectedFile -Path $paths[$name]
            try {
                $digest = Get-ByteArraySha256Hex -Bytes $protectedBytes
                if (-not $digest.Equals(
                    $manifest.Entries[$name].Sha256,
                    [System.StringComparison]::Ordinal
                )) {
                    throw 'Protected secret does not match the committed manifest.'
                }
                $secret = Unprotect-DpapiText `
                    -Identity $name -ProtectedBytes $protectedBytes
            }
            finally {
                [Array]::Clear($protectedBytes, 0, $protectedBytes.Length)
            }
            if (
                $secret.Length -ne 64 -or
                $secret -cnotmatch '^[A-Za-z0-9_-]{64}$'
            ) {
                throw 'Decrypted secret failed the Base64URL policy.'
            }
            $values[$name] = $secret
            $secret = $null
        }
        if ((@($values.Values | Select-Object -Unique)).Count -ne 3) {
            throw 'Managed Staging secrets must be distinct.'
        }
        return $values
    }
    catch {
        foreach ($name in @($values.Keys)) {
            $values[$name] = $null
        }
        throw
    }
}

function Invoke-StagingSecretProvisioningCore {
    param(
        [Parameter(Mandatory)][string] $SecretsDirectory,
        [switch] $AllowTestDirectory,
        [int] $TestOnlyFailAfterFileCount = -1,
        [switch] $TestOnlyFailDuringFirstWrite,
        [switch] $TestOnlyFailFinalValidation
    )

    $directory = Assert-SafeSecretsDirectory `
        -SecretsDirectory $SecretsDirectory `
        -AllowTestDirectory:$AllowTestDirectory
    $paths = Get-ManagedArtifactPaths -SecretsDirectory $directory
    foreach ($path in $paths.Values) {
        if (Test-Path -LiteralPath $path) {
            throw 'Refusing to overwrite an existing Staging secret artifact.'
        }
    }

    $createdPaths = New-Object System.Collections.Generic.List[string]
    $ciphertextDigests = [ordered]@{}
    try {
        foreach ($name in $script:ManagedSecretNames) {
            $secret = New-Base64UrlSecret
            try {
                [byte[]] $protectedBytes = Protect-DpapiText `
                    -Identity $name -Text $secret
            }
            finally {
                $secret = $null
            }
            try {
                Write-ExclusiveProtectedFile `
                    -Path $paths[$name] `
                    -ProtectedBytes $protectedBytes `
                    -TestOnlyFailAfterCreate:(
                        $TestOnlyFailDuringFirstWrite -and
                        $createdPaths.Count -eq 0
                    )
                [void] $createdPaths.Add($paths[$name])
                $ciphertextDigests[$name] = Get-ByteArraySha256Hex `
                    -Bytes $protectedBytes
            }
            finally {
                [Array]::Clear($protectedBytes, 0, $protectedBytes.Length)
            }
            if (
                $TestOnlyFailAfterFileCount -ge 0 -and
                $createdPaths.Count -ge $TestOnlyFailAfterFileCount
            ) {
                throw 'Simulated test-only provisioning failure.'
            }
        }

        [byte[]] $manifestBytes = New-CompletionManifestBytes `
            -CiphertextDigests $ciphertextDigests
        try {
            Write-ExclusiveProtectedFile `
                -Path $paths[$script:ManifestIdentity] `
                -ProtectedBytes $manifestBytes
            [void] $createdPaths.Add($paths[$script:ManifestIdentity])
        }
        finally {
            [Array]::Clear($manifestBytes, 0, $manifestBytes.Length)
        }
        if ($TestOnlyFailFinalValidation) {
            throw 'Simulated test-only final validation failure.'
        }
        $validated = Get-ValidatedSecretValues -SecretsDirectory $directory
        foreach ($name in @($validated.Keys)) {
            $validated[$name] = $null
        }
    }
    catch {
        $originalError = $_
        $cleanup = Remove-CreatedArtifactsBestEffort `
            -Paths $createdPaths -ExpectedDirectory $directory
        if (-not $cleanup.Succeeded) {
            throw 'Staging secret provisioning failed and cleanup was incomplete.'
        }
        throw $originalError
    }

    return [pscustomobject]@{
        Status = 'STAGING_SECRETS_PROVISIONED'
        Created = $true
        FileCount = $script:ManagedSecretNames.Count
        ManifestCommitted = $true
        AclVerified = $true
    }
}

function Invoke-StagingSecretImportCore {
    param(
        [Parameter(Mandatory)][string] $SecretsDirectory,
        [switch] $AllowTestDirectory
    )

    $directory = Assert-SafeSecretsDirectory `
        -SecretsDirectory $SecretsDirectory `
        -AllowTestDirectory:$AllowTestDirectory
    $loaded = Get-ValidatedSecretValues -SecretsDirectory $directory
    $previous = [ordered]@{}
    try {
        foreach ($name in $script:ManagedSecretNames) {
            $previous[$name] = [Environment]::GetEnvironmentVariable(
                $name, 'Process'
            )
        }
        try {
            foreach ($name in $script:ManagedSecretNames) {
                [Environment]::SetEnvironmentVariable(
                    $name, $loaded[$name], 'Process'
                )
            }
        }
        catch {
            $originalError = $_
            $restoreFailures = 0
            foreach ($name in $script:ManagedSecretNames) {
                try {
                    [Environment]::SetEnvironmentVariable(
                        $name, $previous[$name], 'Process'
                    )
                }
                catch {
                    $restoreFailures += 1
                }
            }
            if ($restoreFailures -ne 0) {
                throw 'Process environment update failed and rollback was incomplete.'
            }
            throw $originalError
        }
    }
    finally {
        foreach ($name in @($loaded.Keys)) {
            $loaded[$name] = $null
        }
        foreach ($name in @($previous.Keys)) {
            $previous[$name] = $null
        }
    }

    $status = [ordered]@{}
    foreach ($name in $script:ManagedSecretNames) {
        $status[$name] = -not [string]::IsNullOrWhiteSpace(
            [Environment]::GetEnvironmentVariable($name, 'Process')
        )
    }
    return [pscustomobject]@{
        Status = 'STAGING_SECRETS_LOADED'
        Loaded = $status
        Scope = 'Process'
    }
}

function New-StagingSecrets {
    [CmdletBinding()]
    param()
    Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $script:StagingSecretsDirectory
}

function Import-StagingSecrets {
    [CmdletBinding()]
    param()
    Invoke-StagingSecretImportCore `
        -SecretsDirectory $script:StagingSecretsDirectory
}

Export-ModuleMember -Function New-StagingSecrets, Import-StagingSecrets
