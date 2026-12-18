{{/* Inlined via {{ includeTemplate "refresh-path.ps1" . }}. winget writes a new tool's directory
to the registry PATH only, and chezmoi starts each script with the PATH it had at launch, so
without this merge a tool winget installed earlier in the same apply is not found. */ -}}
$known = $env:Path -split ';'
foreach ($scope in 'Machine', 'User') {
    foreach ($d in [Environment]::GetEnvironmentVariable('Path', $scope) -split ';') {
        if ($d -and $known -notcontains $d) { $env:Path += ";$d"; $known += $d }
    }
}
