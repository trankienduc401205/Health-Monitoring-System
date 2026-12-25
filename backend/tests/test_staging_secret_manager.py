import json
import subprocess
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = PROJECT_ROOT / "staging_secret_manager.psm1"


class StagingSecretManagerTest(unittest.TestCase):
    maxDiff = None

    def run_powershell(self, body, *, expect_success=True):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            script_path = root / "test-harness.ps1"
            script = f"""
$ErrorActionPreference = 'Stop'
$module = Import-Module -Name '{MODULE_PATH}' -Force -PassThru
$fixtureSecretNames = @(
    'HEALTH_MONITOR_SECRET_KEY',
    'HEALTH_MONITOR_OTP_SECRET',
    'TELEGRAM_WEBHOOK_SECRET'
)
foreach ($fixtureSecretName in $fixtureSecretNames) {{
    [Environment]::SetEnvironmentVariable($fixtureSecretName, $null, 'Process')
}}
$testDirectory = '{root / 'secrets'}'
New-Item -ItemType Directory -Path $testDirectory -ErrorAction Stop | Out-Null
& $module {{
    param($directory)
    Set-OperatorOnlyAcl -Path $directory -Directory
}} $testDirectory
{body}
"""
            script_path.write_text(script, encoding="utf-8")
            completed = subprocess.run(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if expect_success and completed.returncode != 0:
                self.fail(
                    f"PowerShell failed with {completed.returncode}: "
                    f"{completed.stderr}"
                )
            return completed

    def parse_last_json_line(self, completed):
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertTrue(lines, completed.stdout)
        return json.loads(lines[-1])

    def test_dpapi_round_trip_generates_three_distinct_base64url_secrets(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $provisioned = Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $directory -AllowTestDirectory
    $loaded = Invoke-StagingSecretImportCore `
        -SecretsDirectory $directory -AllowTestDirectory
    $values = @(
        [Environment]::GetEnvironmentVariable('HEALTH_MONITOR_SECRET_KEY', 'Process'),
        [Environment]::GetEnvironmentVariable('HEALTH_MONITOR_OTP_SECRET', 'Process'),
        [Environment]::GetEnvironmentVariable('TELEGRAM_WEBHOOK_SECRET', 'Process')
    )
    $valid = @($values | Where-Object {
        $_.Length -eq 64 -and $_ -cmatch '^[A-Za-z0-9_-]{64}$'
    }).Count -eq 3
    $distinct = @($values | Select-Object -Unique).Count -eq 3
    foreach ($name in $script:ManagedSecretNames) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    [ordered]@{
        Provisioned = $provisioned.Created
        FileCount = $provisioned.FileCount
        ManifestCommitted = $provisioned.ManifestCommitted
        ArtifactCount = @(Get-ChildItem -LiteralPath $directory -File).Count
        Loaded = -not ($loaded.Loaded.Values -contains $false)
        FormatValid = $valid
        Distinct = $distinct
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertEqual(report["FileCount"], 3)
        self.assertEqual(report["ArtifactCount"], 4)
        for key in (
            "Provisioned",
            "ManifestCommitted",
            "Loaded",
            "FormatValid",
            "Distinct",
        ):
            self.assertTrue(report[key], key)

    def test_existing_secret_file_is_never_overwritten(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    $before = @(Get-ChildItem -LiteralPath $directory -File | ForEach-Object {
        [pscustomobject]@{ Name = $_.Name; Hash = (Get-FileHash $_.FullName).Hash }
    })
    $rejected = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch {
        $rejected = $true
    }
    $after = @(Get-ChildItem -LiteralPath $directory -File | ForEach-Object {
        [pscustomobject]@{ Name = $_.Name; Hash = (Get-FileHash $_.FullName).Hash }
    })
    [ordered]@{
        Rejected = $rejected
        ArtifactCountUnchanged = $before.Count -eq 4 -and $after.Count -eq 4
        HashesUnchanged = @(
            Compare-Object $before $after -Property Name, Hash
        ).Count -eq 0
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_simulated_failure_removes_every_file_created_by_the_attempt(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $failed = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory `
            -AllowTestDirectory `
            -TestOnlyFailAfterFileCount 1 | Out-Null
    }
    catch {
        $failed = $true
    }
    [ordered]@{
        Failed = $failed
        DirectoryEmpty = @(Get-ChildItem -LiteralPath $directory -Force).Count -eq 0
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_write_failure_removes_the_exclusively_created_partial_file(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $failed = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory `
            -AllowTestDirectory `
            -TestOnlyFailDuringFirstWrite | Out-Null
    }
    catch {
        $failed = $true
    }
    [ordered]@{
        Failed = $failed
        DirectoryEmpty = @(Get-ChildItem -LiteralPath $directory -Force).Count -eq 0
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_import_failure_preserves_existing_process_environment(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    $corruptPath = Join-Path $directory 'health_monitor_otp_secret.dpapi'
    [System.IO.File]::WriteAllBytes($corruptPath, [byte[]](1, 2, 3, 4))
    $sentinels = [ordered]@{
        HEALTH_MONITOR_SECRET_KEY = 'existing-flask-value'
        HEALTH_MONITOR_OTP_SECRET = 'existing-otp-value'
        TELEGRAM_WEBHOOK_SECRET = 'existing-webhook-value'
    }
    foreach ($name in $sentinels.Keys) {
        [Environment]::SetEnvironmentVariable($name, $sentinels[$name], 'Process')
    }
    $rejected = $false
    try {
        Invoke-StagingSecretImportCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch {
        $rejected = $true
    }
    $preserved = $true
    foreach ($name in $sentinels.Keys) {
        if ([Environment]::GetEnvironmentVariable($name, 'Process') -ne $sentinels[$name]) {
            $preserved = $false
        }
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    [ordered]@{ Rejected = $rejected; ExistingEnvironmentPreserved = $preserved }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_acl_violation_is_rejected_without_creating_files(self):
        completed = self.run_powershell(r"""
$operatorSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner($operatorSid)
$operatorInheritance = (
    [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
    [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
)
$operatorRule = New-Object System.Security.AccessControl.FileSystemAccessRule(
    $operatorSid, [System.Security.AccessControl.FileSystemRights]::FullControl,
    $operatorInheritance, [System.Security.AccessControl.PropagationFlags]::None,
    [System.Security.AccessControl.AccessControlType]::Allow
)
$acl.AddAccessRule($operatorRule)
$everyone = New-Object System.Security.Principal.SecurityIdentifier('S-1-1-0')
$rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
    $everyone, [System.Security.AccessControl.FileSystemRights]::Read,
    [System.Security.AccessControl.InheritanceFlags]::ContainerInherit,
    [System.Security.AccessControl.PropagationFlags]::None,
    [System.Security.AccessControl.AccessControlType]::Allow
)
$acl.AddAccessRule($rule)
[System.IO.Directory]::SetAccessControl($testDirectory, $acl)
$result = & $module {
    param($directory)
    $rejected = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch { $rejected = $true }
    [ordered]@{
        Rejected = $rejected
        DirectoryEmpty = @(Get-ChildItem -LiteralPath $directory -Force).Count -eq 0
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_reparse_directory_is_rejected_before_any_write(self):
        completed = self.run_powershell(r"""
$realDirectory = Join-Path (Split-Path $testDirectory -Parent) 'real-secrets'
New-Item -ItemType Directory -Path $realDirectory | Out-Null
$junction = Join-Path (Split-Path $testDirectory -Parent) 'junction-secrets'
New-Item -ItemType Junction -Path $junction -Target $realDirectory | Out-Null
$result = & $module {
    param($directory, $realDirectory)
    $rejected = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch { $rejected = $true }
    [ordered]@{
        Rejected = $rejected
        TargetDirectoryEmpty = @(Get-ChildItem -LiteralPath $realDirectory -Force).Count -eq 0
    }
} $junction $realDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_public_surface_does_not_expose_test_directory_override(self):
        completed = self.run_powershell(r"""
$commands = Get-Command -Module $module.Name
$result = [ordered]@{
    ExportCount = $commands.Count
    HasProvision = $null -ne ($commands | Where-Object Name -eq 'New-StagingSecrets')
    HasImport = $null -ne ($commands | Where-Object Name -eq 'Import-StagingSecrets')
    NoDirectoryParameter = -not ($commands.Parameters.Keys -contains 'SecretsDirectory')
}
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertEqual(report["ExportCount"], 2)
        self.assertTrue(report["HasProvision"])
        self.assertTrue(report["HasImport"])
        self.assertTrue(report["NoDirectoryParameter"])

    def test_module_contains_no_flask_database_or_telegram_api_dependency(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        forbidden = (
            "server.py",
            "staging_server",
            "sqlite",
            "health_monitor.db",
            "api.telegram.org",
            "TELEGRAM_BOT_TOKEN",
        )
        for value in forbidden:
            with self.subTest(value=value):
                self.assertNotIn(value, source)

    def test_swapped_secret_blobs_are_rejected_without_environment_changes(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    $firstPath = Join-Path $directory 'health_monitor_secret_key.dpapi'
    $secondPath = Join-Path $directory 'health_monitor_otp_secret.dpapi'
    [byte[]] $first = [System.IO.File]::ReadAllBytes($firstPath)
    [byte[]] $second = [System.IO.File]::ReadAllBytes($secondPath)
    $identityRejected = $false
    try {
        Unprotect-DpapiText `
            -Identity 'HEALTH_MONITOR_SECRET_KEY' `
            -ProtectedBytes $second | Out-Null
    }
    catch { $identityRejected = $true }
    [System.IO.File]::WriteAllBytes($firstPath, $second)
    [System.IO.File]::WriteAllBytes($secondPath, $first)
    [Array]::Clear($first, 0, $first.Length)
    [Array]::Clear($second, 0, $second.Length)
    $importRejected = $false
    try {
        Invoke-StagingSecretImportCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch { $importRejected = $true }
    $environmentUntouched = $true
    foreach ($name in $script:ManagedSecretNames) {
        if ($null -ne [Environment]::GetEnvironmentVariable($name, 'Process')) {
            $environmentUntouched = $false
        }
    }
    [ordered]@{
        IdentityBindingRejected = $identityRejected
        ImportRejected = $importRejected
        EnvironmentUntouched = $environmentUntouched
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_final_validation_failure_rolls_back_all_created_artifacts(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $failed = $false
    try {
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory `
            -AllowTestDirectory `
            -TestOnlyFailFinalValidation | Out-Null
    }
    catch { $failed = $true }
    [ordered]@{
        Failed = $failed
        DirectoryEmpty = @(Get-ChildItem -LiteralPath $directory -Force).Count -eq 0
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_import_rejects_partial_set_without_completion_manifest(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    Invoke-StagingSecretProvisioningCore `
        -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    Remove-Item -LiteralPath (Join-Path $directory $script:ManifestFileName) -Force
    $rejected = $false
    try {
        Invoke-StagingSecretImportCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
    }
    catch { $rejected = $true }
    [ordered]@{
        Rejected = $rejected
        PartialArtifactCount = @(Get-ChildItem -LiteralPath $directory -File).Count
        EnvironmentUntouched = $null -eq [Environment]::GetEnvironmentVariable(
            'HEALTH_MONITOR_SECRET_KEY', 'Process'
        )
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(report["Rejected"])
        self.assertEqual(report["PartialArtifactCount"], 3)
        self.assertTrue(report["EnvironmentUntouched"])

    def test_completion_manifest_rejects_invalid_version_filename_and_digest(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($rootDirectory)
    $outcomes = [ordered]@{}
    foreach ($case in @('version', 'filename', 'digest')) {
        $directory = Join-Path `
            (Split-Path $rootDirectory -Parent) `
            ('manifest-' + $case)
        New-Item -ItemType Directory -Path $directory | Out-Null
        Set-OperatorOnlyAcl -Path $directory -Directory
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $directory -AllowTestDirectory | Out-Null
        $paths = Get-ManagedArtifactPaths -SecretsDirectory $directory
        [byte[]] $manifestBytes = Read-BoundedProtectedFile `
            -Path $paths[$script:ManifestIdentity]
        try {
            $text = Unprotect-DpapiText `
                -Identity $script:ManifestIdentity `
                -ProtectedBytes $manifestBytes
        }
        finally { [Array]::Clear($manifestBytes, 0, $manifestBytes.Length) }
        $manifest = ConvertFrom-Json $text
        $text = $null
        if ($case -eq 'version') { $manifest.format_version = 99 }
        if ($case -eq 'filename') { $manifest.secrets[0].file = 'wrong.dpapi' }
        if ($case -eq 'digest') { $manifest.secrets[0].sha256 = ('0' * 64) }
        $mutatedText = ConvertTo-Json $manifest -Depth 4 -Compress
        [byte[]] $mutatedBytes = Protect-DpapiText `
            -Identity $script:ManifestIdentity -Text $mutatedText
        $mutatedText = $null
        [System.IO.File]::WriteAllBytes(
            $paths[$script:ManifestIdentity], $mutatedBytes
        )
        [Array]::Clear($mutatedBytes, 0, $mutatedBytes.Length)
        $rejected = $false
        try {
            Invoke-StagingSecretImportCore `
                -SecretsDirectory $directory -AllowTestDirectory | Out-Null
        }
        catch { $rejected = $true }
        $outcomes[$case] = $rejected
    }
    return $outcomes
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertEqual(set(report), {"version", "filename", "digest"})
        self.assertTrue(all(report.values()))

    def test_cleanup_attempts_every_created_artifact_when_one_delete_fails(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $paths = @(
        (Join-Path $directory 'first.tmp'),
        (Join-Path $directory 'second.tmp'),
        (Join-Path $directory 'third.tmp')
    )
    foreach ($path in $paths) {
        [System.IO.File]::WriteAllBytes($path, [byte[]](1))
    }
    $cleanup = Remove-CreatedArtifactsBestEffort `
        -Paths $paths `
        -ExpectedDirectory $directory `
        -TestOnlyFailFileName 'second.tmp'
    [ordered]@{
        AttemptedAll = $cleanup.Attempted -eq 3
        OneFailure = $cleanup.Failures -eq 1
        ReportedFailure = -not $cleanup.Succeeded
        FirstRemoved = -not (Test-Path -LiteralPath $paths[0])
        FailedPathPreserved = Test-Path -LiteralPath $paths[1]
        ThirdRemoved = -not (Test-Path -LiteralPath $paths[2])
    }
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(all(report.values()))

    def test_import_rejects_empty_and_oversized_protected_files(self):
        completed = self.run_powershell(r"""
$result = & $module {
    param($directory)
    $outcomes = [ordered]@{}
    foreach ($case in @('empty', 'oversized')) {
        $caseDirectory = Join-Path (Split-Path $directory -Parent) ('size-' + $case)
        New-Item -ItemType Directory -Path $caseDirectory | Out-Null
        Set-OperatorOnlyAcl -Path $caseDirectory -Directory
        Invoke-StagingSecretProvisioningCore `
            -SecretsDirectory $caseDirectory -AllowTestDirectory | Out-Null
        $target = Join-Path $caseDirectory 'health_monitor_secret_key.dpapi'
        if ($case -eq 'empty') {
            [System.IO.File]::WriteAllBytes($target, [byte[]]@())
        }
        else {
            [System.IO.File]::WriteAllBytes($target, (New-Object byte[] 4097))
        }
        $rejected = $false
        try {
            Invoke-StagingSecretImportCore `
                -SecretsDirectory $caseDirectory -AllowTestDirectory | Out-Null
        }
        catch { $rejected = $true }
        $outcomes[$case] = $rejected
    }
    $outcomes['environment_untouched'] = (
        $null -eq [Environment]::GetEnvironmentVariable(
            'HEALTH_MONITOR_SECRET_KEY', 'Process'
        )
    )
    return $outcomes
} $testDirectory
$result | ConvertTo-Json -Compress
""")
        report = self.parse_last_json_line(completed)
        self.assertTrue(report["empty"])
        self.assertTrue(report["oversized"])
        self.assertTrue(report["environment_untouched"])


if __name__ == "__main__":
    unittest.main()
