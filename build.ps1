param(
    [ValidatePattern('^3\.(10|11|12|13|14|15)$')]
    [string]$PythonVersion,
    [switch]$PrepareWheels,
    [switch]$Offline,
    [ValidatePattern('^[0-9A-Fa-f]{40}$')]
    [string]$SigningCertificateThumbprint,
    [string]$SigningTimestampUrl,
    [string]$SignToolPath
)

$ErrorActionPreference = 'Stop'

$minimumMinor = 10
$maximumMinor = 15
$installerVersion = '3.14.11'
$installerHash = '6151191bc5710e215e92edd214056313415330105e563c8028b78054539dabae'
$venvRoot = Join-Path $PSScriptRoot '.venv-build'
$wheelRoot = Join-Path $PSScriptRoot 'wheelhouse'
$packageIndex = 'https://pypi.tuna.tsinghua.edu.cn/simple'

function Sign-BuildExecutable {
    param([string]$Path)

    if (-not $SigningCertificateThumbprint) {
        return
    }
    Write-Host "Signing $Path"
    & $SignToolPath sign /sha1 $SigningCertificateThumbprint /fd SHA256 /tr $SigningTimestampUrl /td SHA256 $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode signing failed for $Path."
    }
    & $SignToolPath verify /pa /tw $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode verification failed for $Path."
    }
}

function Get-WheelDirectory {
    param([version]$Version)
    Join-Path $wheelRoot "win-amd64-py$($Version.Major).$($Version.Minor)"
}

function Get-PythonRuntime {
    param([string]$Executable)

    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        return
    }

    # SQLite 3.35 introduced RETURNING, FTS5 serves the local keyword index.
    $probe = "import ensurepip, sqlite3, sys, sysconfig, tkinter, venv; assert sys.implementation.name == 'cpython' and sysconfig.get_platform() == 'win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED'); assert sys.version_info.releaselevel == 'final' and sqlite3.sqlite_version_info >= (3, 35, 0); sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(text)'); print('.'.join(map(str, sys.version_info[:3])))"
    $ErrorActionPreference = 'SilentlyContinue'
    $output = & $Executable -I -c $probe 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $output) {
        return
    }

    $parsed = $null
    if (-not [version]::TryParse([string]($output | Select-Object -Last 1), [ref]$parsed)) {
        return
    }
    if ($parsed.Major -eq 3 -and $parsed.Minor -ge $minimumMinor -and $parsed.Minor -le $maximumMinor) {
        if ($PythonVersion -and $parsed.ToString(2) -ne $PythonVersion) {
            return
        }
        if ($Offline -and -not (Test-Path -LiteralPath (Get-WheelDirectory $parsed) -PathType Container)) {
            return
        }
        [pscustomobject]@{ Executable = $Executable; Version = $parsed }
    }
}

function Find-InstalledPython {
    $registryRoots = @(
        'HKCU:\Software\Python\PythonCore',
        'HKLM:\Software\Python\PythonCore'
    )
    $executables = @(
        foreach ($registryRoot in $registryRoots) {
            foreach ($tag in Get-ChildItem -LiteralPath $registryRoot -ErrorAction SilentlyContinue) {
                $key = Get-Item -LiteralPath "$($tag.PSPath)\InstallPath" -ErrorAction SilentlyContinue
                if ($key) {
                    $executable = $key.GetValue('ExecutablePath')
                    if ($executable) {
                        $executable
                    } elseif ($key.GetValue('')) {
                        Join-Path ($key.GetValue('')) 'python.exe'
                    }
                }
            }
        }

        $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($launcher) {
            # This is a list-only command on both the legacy launcher and Python Install Manager.
            $installed = & {
                $ErrorActionPreference = 'SilentlyContinue'
                & $launcher.Source -0p 2>$null
            }
            foreach ($line in $installed) {
                if ($line -match '(?<path>[A-Z]:\\.*\\python(?:3(?:\.\d+)?)?\.exe)"?\s*$') {
                    $Matches.path
                }
            }
        }

        foreach ($command in Get-Command python.exe, python3.exe -CommandType Application -All -ErrorAction SilentlyContinue) {
            # Skip Store placeholder aliases so a probe cannot start an installation.
            if ($command.Source -notmatch '\\Microsoft\\WindowsApps\\') {
                $command.Source
            }
        }

        foreach ($folder in Get-ChildItem -LiteralPath (Join-Path $env:LOCALAPPDATA 'Programs\Python') -Directory -ErrorAction SilentlyContinue) {
            Join-Path $folder.FullName 'python.exe'
        }
    )

    $runtimes = foreach ($path in ($executables | Sort-Object -Unique)) {
        Get-PythonRuntime -Executable $path
    }
    $runtimes | Sort-Object Version -Descending | Select-Object -First 1
}

function Install-FindPython {
    $file = "python-$installerVersion-amd64.exe"
    $download = Join-Path ([IO.Path]::GetTempPath()) ("find-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $download | Out-Null
    $installer = Join-Path $download $file
    try {
        Write-Host "Downloading $file from python.org..."
        $progressPreference = 'SilentlyContinue'
        Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/$installerVersion/$file" -OutFile $installer
        if ((Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash -ne $installerHash) {
            throw 'The Python download did not match the SHA-256 published by python.org.'
        }
        $process = Start-Process -FilePath $installer -ArgumentList @(
            '/quiet', 'InstallAllUsers=0', 'PrependPath=0', 'Include_launcher=0',
            'Include_pip=1', 'Include_tcltk=1', 'Include_test=0'
        ) -Wait -PassThru
        if ($process.ExitCode -eq 3010) {
            throw 'Python was installed. Restart Windows and run build.bat again.'
        }
        if ($process.ExitCode -ne 0) {
            throw "The Python installer exited with code $($process.ExitCode)."
        }
    } finally {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $download -ErrorAction SilentlyContinue
    }
}

function Get-BuildPython {
    $legacyRuntime = Get-PythonRuntime -Executable (Join-Path $venvRoot 'Scripts\python.exe')
    if ($legacyRuntime) {
        return $legacyRuntime
    }

    foreach ($environment in (Get-ChildItem -LiteralPath $venvRoot -Directory -ErrorAction SilentlyContinue |
            Where-Object Name -Like 'python-*' | Sort-Object LastWriteTime -Descending)) {
        $runtime = Get-PythonRuntime -Executable (Join-Path $environment.FullName 'Scripts\python.exe')
        if ($runtime) {
            return $runtime
        }
    }

    $base = Find-InstalledPython
    if (-not $base) {
        if ($Offline) {
            throw 'Offline build needs an installed compatible Python and its matching wheelhouse folder.'
        }
        if ($PythonVersion -and $PythonVersion -ne ([version]$installerVersion).ToString(2)) {
            throw "Python $PythonVersion x64 was not found. Install that version or run without -PythonVersion."
        }
        Write-Host "No compatible Python found (CPython 3.$minimumMinor-3.$maximumMinor, Windows x64, with Tk and SQLite FTS5)."
        $answer = Read-Host "Download and install Python $installerVersion x64 from python.org for the current user? [y/N]"
        if ($answer.Trim() -notmatch '^(y|yes)$') {
            throw 'Setup cancelled. Python was not installed.'
        }
        Install-FindPython
        $base = Find-InstalledPython
        if (-not $base) {
            throw 'The installer completed, but setup could not locate a compatible Python runtime.'
        }
    }

    Write-Host "Creating build environment with Python $($base.Version)..."
    $name = "python-$($base.Version.Major).$($base.Version.Minor)"
    $environmentPath = Join-Path $venvRoot $name
    if (Test-Path -LiteralPath $environmentPath) {
        $environmentPath = Join-Path $venvRoot "$name-$([guid]::NewGuid().ToString('N'))"
    }
    & $base.Executable -I -m venv $environmentPath | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the Python environment at $environmentPath."
    }
    $runtime = Get-PythonRuntime -Executable (Join-Path $environmentPath 'Scripts\python.exe')
    if (-not $runtime) {
        throw 'The newly created Python environment could not be used.'
    }
    return $runtime
}

function Invoke-BuildPython {
    param([string]$Executable, [string]$Step, [string[]]$Arguments)
    Write-Host $Step
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE."
    }
}

function Save-BuildWheels {
    param([string]$Executable, [string]$Destination, [string[]]$Requirements)

    New-Item -ItemType Directory -Path $wheelRoot -Force | Out-Null
    $staging = Join-Path $wheelRoot ('.download-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $staging | Out-Null
    try {
        Invoke-BuildPython -Executable $Executable -Step "Downloading Windows wheels from $packageIndex" -Arguments (
            @('-m', 'pip', 'download', '--index-url', $packageIndex, '--only-binary=:all:', '--dest', $staging) + $Requirements
        )
        if (Test-Path -LiteralPath $Destination) {
            foreach ($wheel in Get-ChildItem -LiteralPath $staging -File -Filter '*.whl') {
                Copy-Item -LiteralPath $wheel.FullName -Destination $Destination -Force
            }
        } else {
            Move-Item -LiteralPath $staging -Destination $Destination
        }
        Write-Host "Saved wheels to $Destination"
    } finally {
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force
        }
    }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    if ($PrepareWheels -and $Offline) {
        throw 'Wheel preparation requires network access. Run it without -Offline.'
    }
    $python = Get-BuildPython
    Write-Host "Using Python $($python.Version) at $($python.Executable)"
    $minimumPyInstaller = if ($python.Version.Minor -eq 15) { '6.22.3' } else { '6.12' }
    $requirements = @('-r', 'requirements.txt', "pyinstaller>=$minimumPyInstaller,<7")
    $wheelDirectory = Get-WheelDirectory $python.Version
    if ($PrepareWheels) {
        Save-BuildWheels -Executable $python.Executable -Destination $wheelDirectory -Requirements $requirements
        exit 0
    }
    $installArguments = @('-m', 'pip', 'install', '--only-binary=:all:')
    if (Test-Path -LiteralPath $wheelDirectory -PathType Container) {
        Write-Host "Using local wheels from $wheelDirectory"
        $installArguments += @('--no-index', '--find-links', $wheelDirectory)
    } else {
        $installArguments += @('--index-url', $packageIndex)
    }
    Invoke-BuildPython -Executable $python.Executable -Step 'Installing build dependencies' -Arguments (
        $installArguments + $requirements
    )
    if ($SigningCertificateThumbprint -and -not $PrepareWheels) {
        if (-not $SigningTimestampUrl) {
            throw 'Supply -SigningTimestampUrl with the RFC 3161 timestamp URL for your code-signing provider.'
        }
        if (-not $SignToolPath) {
            $signTool = Get-Command signtool.exe -CommandType Application -ErrorAction SilentlyContinue
            if (-not $signTool) {
                throw 'Install Windows SDK SignTool or specify -SignToolPath.'
            }
            $SignToolPath = $signTool.Source
        }
        $SignToolPath = (Get-Item -LiteralPath $SignToolPath).FullName
    }
    Invoke-BuildPython -Executable $python.Executable -Step 'Preparing MFind icon' -Arguments @('installer\icon.py')
    Invoke-BuildPython -Executable $python.Executable -Step 'Running tests' -Arguments @(
        '-m', 'unittest', 'discover', '-s', 'tests'
    )
    Invoke-BuildPython -Executable $python.Executable -Step 'Building MFind.exe' -Arguments @(
        '-m', 'PyInstaller', '--clean', '--noconfirm', '--onefile', '--windowed', '--name', 'MFind', '--icon', 'find_app\MFind.ico', '--manifest', 'installer\MFind.manifest',
        '--add-data', 'find_app\MFind.ico;find_app',
        '--add-data', 'vendor\everything\es.exe;vendor\everything', '--add-data', 'vendor\everything\ES-LICENSE.txt;vendor\everything',
        '--hidden-import', 'ziamath.fonts', '--hidden-import', 'ziafont.fonts',
        '--collect-data', 'ziamath', '--collect-data', 'ziafont', '--collect-data', 'latex2mathml',
        '--copy-metadata', 'latex2mathml', '--collect-all', 'pypdfium2_raw', 'main.py'
    )
    if (-not (Test-Path -LiteralPath 'dist\MFind.exe' -PathType Leaf)) {
        throw 'PyInstaller did not produce dist\MFind.exe.'
    }
    Sign-BuildExecutable -Path 'dist\MFind.exe'
    Write-Host "Built $(Join-Path $PSScriptRoot 'dist\MFind.exe')"
    Invoke-BuildPython -Executable $python.Executable -Step 'Building offline setup wizard' -Arguments @(
        '-m', 'PyInstaller', '--clean', '--noconfirm', '--onefile', '--windowed',
        '--name', 'MFindSetup', '--icon', 'find_app\MFind.ico', '--manifest', 'installer\MFind.manifest',
        '--add-data', 'find_app\MFind.ico;find_app', '--paths', $PSScriptRoot, '--add-data', 'dist\MFind.exe;payload',
        '--add-data', 'vendor\everything;vendor\everything',
        'installer\wizard.py'
    )
    if (-not (Test-Path -LiteralPath 'dist\MFindSetup.exe' -PathType Leaf)) {
        throw 'PyInstaller did not produce dist\MFindSetup.exe.'
    }
    Sign-BuildExecutable -Path 'dist\MFindSetup.exe'
    Write-Host "Installer: $(Join-Path $PSScriptRoot 'dist\MFindSetup.exe')"
    $portable = Join-Path $PSScriptRoot 'dist\MFind-Portable'
    New-Item -ItemType Directory -Force -Path $portable | Out-Null
    Copy-Item -LiteralPath 'dist\MFind.exe' -Destination (Join-Path $portable 'MFind.exe') -Force
    Set-Content -LiteralPath (Join-Path $portable 'portable.flag') -Value 'portable'
    $portableZip = Join-Path $PSScriptRoot 'dist\MFind-Portable.zip'
    Compress-Archive -LiteralPath $portable -DestinationPath $portableZip -Force
    Write-Host "Portable: $portableZip"
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    Pop-Location
}
