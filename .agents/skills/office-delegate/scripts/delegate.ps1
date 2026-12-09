<#
.SYNOPSIS
    Делегирует задачу в OpenCode (модель DeepSeek), чтобы не тратить лимит MiniMax.

.DESCRIPTION
    Обёртка над неинтерактивным режимом opencode run. В stdout печатает только короткий
    итоговый ответ модели, полный журнал событий остаётся в файле .delegate/<run>/events.json.

.PARAMETER Mode
    scout  — read-only разведка и выжимки по репозиторию (агент ds-scout)
    review — read-only ревью кода или диффа (агент ds-reviewer)
    worker — правки файлов и запуск команд (агент ds-worker)

.PARAMETER Task
    Текст задачи. Используй вместе с шаблоном из скилла office-delegate.

.PARAMETER TaskFile
    Путь к файлу с задачей (альтернатива -Task).

.PARAMETER Files
    Дополнительные файлы для приложения к запросу: дифф, исходники, выжимка правил.

.PARAMETER Model
    Модель в формате provider/model. Список доступных: opencode models.

.PARAMETER Worktree
    Запустить worker в отдельном git worktree, чтобы его правки не смешались с текущими.

.PARAMETER Rules
    Приложить AGENTS.md проекта явно. OpenCode подхватывает его сам, поэтому по умолчанию не дублируется.

.PARAMETER TimeoutSec
    Таймаут в секундах.

.PARAMETER MaxChars
    Сколько символов ответа печатать. 0 — без обрезки.

.NOTES
    Коды возврата: 0 успех, 1 ошибка параметров, 2 таймаут, 3 ошибка opencode, 4 пустой ответ.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('scout', 'review', 'worker')]
    [string]$Mode,

    [string]$Task,
    [string]$TaskFile,
    [string[]]$Files = @(),
    [string]$Model = 'opencode-go/deepseek-v4.1-flash',
    [switch]$Worktree,
    [switch]$Rules,
    [int]$TimeoutSec = 900,
    [int]$MaxChars = 6000
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

function Resolve-OpenCodeExe {
    $candidates = @()
    $cmd = Get-Command opencode -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        if ($cmd.Source -like '*.exe') {
            $candidates += $cmd.Source
        }
        else {
            $base = Split-Path -Parent $cmd.Source
            $candidates += (Join-Path $base 'node_modules/@opencode/cli/bin/opencode.exe')
            $candidates += (Join-Path $base 'node_modules/opencode-ai/bin/opencode.exe')
        }
    }
    if ($env:APPDATA) {
        $candidates += (Join-Path $env:APPDATA 'npm/node_modules/@opencode/cli/bin/opencode.exe')
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { return $c }
    }
    throw 'Не найден opencode.exe. Установи CLI: npm install --global @opencode/cli'
}

function Quote-Arg([string]$Value) {
    return '"' + ($Value -replace '"', '\"') + '"'
}

function Test-SecretPath([string]$Path) {
    $pattern = '(?i)(^|[\\/])\.env($|\.)|\.(pem|key|p12|pfx|jks|keystore)$|(^|[\\/])(id_rsa|id_ed25519|credentials|\.npmrc|\.netrc)$|(^|[\\/])\.git[\\/]'
    return [bool]($Path -match $pattern)
}

if (-not $Task -and -not $TaskFile) {
    Write-Error 'Укажи -Task или -TaskFile.'
    exit 1
}
if ($Task -and $TaskFile) {
    Write-Error 'Укажи что-то одно: -Task или -TaskFile.'
    exit 1
}

$repoRoot = (& git rev-parse --show-toplevel 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $repoRoot) {
    $repoRoot = (Get-Location).Path
}
$repoRoot = ([string]$repoRoot).Trim()

$runId = '{0}-{1}' -f (Get-Date -Format 'yyyyMMdd-HHmmss'), ([guid]::NewGuid().ToString('N').Substring(0, 6))
$runDir = Join-Path $repoRoot ('.delegate/' + $runId)
New-Item -ItemType Directory -Force -Path $runDir | Out-Null

$taskPath = Join-Path $runDir 'task.md'
if ($TaskFile) {
    if (-not (Test-Path -LiteralPath $TaskFile)) {
        Write-Error ('Файл задачи не найден: ' + $TaskFile)
        exit 1
    }
    $taskText = Get-Content -LiteralPath $TaskFile -Raw -Encoding UTF8
}
else {
    $taskText = $Task
}
if (-not $taskText -or -not $taskText.Trim()) {
    Write-Error 'Пустая задача.'
    exit 1
}
Set-Content -LiteralPath $taskPath -Value $taskText -Encoding UTF8

$attach = @($taskPath)
if ($Rules) {
    $agentsFile = Join-Path $repoRoot 'AGENTS.md'
    if (Test-Path -LiteralPath $agentsFile) { $attach += $agentsFile }
}
foreach ($f in $Files) {
    if (-not $f) { continue }
    $full = if ([System.IO.Path]::IsPathRooted($f)) { $f } else { Join-Path $repoRoot $f }
    if (-not (Test-Path -LiteralPath $full)) {
        Write-Error ('Файл не найден: ' + $f)
        exit 1
    }
    $attach += (Resolve-Path -LiteralPath $full).Path
}
foreach ($a in $attach) {
    if (Test-SecretPath $a) {
        Write-Error ('Отказ: файл похож на секрет и не может быть отправлен наружу: ' + $a)
        exit 1
    }
}

$exe = Resolve-OpenCodeExe
$agentMap = @{ scout = 'ds-scout'; review = 'ds-reviewer'; worker = 'ds-worker' }
$agent = $agentMap[$Mode]

$argParts = @('run', '--standalone', '--format', 'json', '--archived', '--agent', $agent, '--model', (Quote-Arg $Model))
if ($Mode -eq 'worker') { $argParts += '--auto' }
if ($Worktree) { $argParts += @('--worktree', ('ds-' + $runId)) }
foreach ($a in $attach) { $argParts += @('--file', (Quote-Arg $a)) }
$argParts += (Quote-Arg 'Выполни задачу из приложенного файла task.md. Соблюдай ограничения и формат ответа из него.')
$argString = $argParts -join ' '

$outFile = Join-Path $runDir 'events.json'
$errFile = Join-Path $runDir 'stderr.txt'
$answerFile = Join-Path $runDir 'answer.txt'

$sw = [System.Diagnostics.Stopwatch]::StartNew()
$proc = Start-Process -FilePath $exe -ArgumentList $argString -WorkingDirectory $repoRoot -NoNewWindow -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
$null = $proc.Handle
$finished = $proc.WaitForExit($TimeoutSec * 1000)
$sw.Stop()
$timedOut = -not $finished
if ($timedOut) {
    try { $proc.Kill() } catch { }
    try { $proc.WaitForExit(5000) | Out-Null } catch { }
}
try { $proc.WaitForExit() } catch { }
$exitCode = $proc.ExitCode
$exitText = if ($null -eq $exitCode) { 'unknown' } else { [string]$exitCode }
$duration = $sw.Elapsed.TotalSeconds.ToString('0.0', [System.Globalization.CultureInfo]::InvariantCulture)

$texts = New-Object System.Collections.Generic.List[string]
$errors = New-Object System.Collections.Generic.List[string]
$typeCounts = @{}
if (Test-Path -LiteralPath $outFile) {
    foreach ($line in (Get-Content -LiteralPath $outFile -Encoding UTF8)) {
        if (-not $line -or -not $line.Trim()) { continue }
        try { $ev = $line | ConvertFrom-Json } catch { continue }
        $t = [string]$ev.type
        if ($typeCounts.ContainsKey($t)) { $typeCounts[$t] = $typeCounts[$t] + 1 } else { $typeCounts[$t] = 1 }
        if ($t -eq 'text' -and $ev.part -and $ev.part.text) { $texts.Add([string]$ev.part.text) }
        if ($t -eq 'error' -and $ev.error) { $errors.Add([string]$ev.error.message) }
    }
}
$answer = ($texts -join '').Trim()
Set-Content -LiteralPath $answerFile -Value $answer -Encoding UTF8

$types = ($typeCounts.GetEnumerator() | Sort-Object Name | ForEach-Object { '{0}={1}' -f $_.Key, $_.Value }) -join ' '
Write-Output ('[delegate] run={0} mode={1} agent={2} model={3} exit={4} dur={5}s timeout={6}' -f $runId, $Mode, $agent, $Model, $exitText, $duration, $timedOut)
Write-Output ('[delegate] events: ' + $types)
Write-Output ('[delegate] run dir: ' + $runDir)
Write-Output '[delegate] answer:'
if ($MaxChars -gt 0 -and $answer.Length -gt $MaxChars) {
    Write-Output $answer.Substring(0, $MaxChars)
    Write-Output ('[delegate] ответ обрезан: показано {0} из {1} символов, полный текст в ' -f $MaxChars, $answer.Length) + $answerFile
}
else {
    Write-Output $answer
}

if ($Mode -eq 'worker') {
    Write-Output '[delegate] git status:'
    (& git -C $repoRoot status --porcelain=v1) | Select-Object -First 40 | ForEach-Object { Write-Output $_ }
    Write-Output '[delegate] git diff --stat:'
    (& git -C $repoRoot diff --stat) | Select-Object -Last 25 | ForEach-Object { Write-Output $_ }
    if ($Worktree) {
        Write-Output '[delegate] worktrees:'
        (& git -C $repoRoot worktree list) | ForEach-Object { Write-Output $_ }
    }
}

if ($timedOut) {
    Write-Output ('[delegate] таймаут ' + $TimeoutSec + ' с, процесс остановлен.')
    exit 2
}
if ($null -ne $exitCode -and $exitCode -ne 0) {
    Write-Output '[delegate] stderr:'
    if (Test-Path -LiteralPath $errFile) {
        Get-Content -LiteralPath $errFile -TotalCount 25 | ForEach-Object { Write-Output $_ }
    }
    if ($errors.Count -gt 0) {
        Write-Output '[delegate] ошибки opencode:'
        $errors | Select-Object -First 10 | ForEach-Object { Write-Output ('  ' + $_) }
    }
    exit 3
}
if (-not $answer) {
    Write-Output '[delegate] модель вернула пустой ответ, смотри events.json.'
    exit 4
}
if ($null -eq $exitCode) {
    Write-Output '[delegate] код возврата opencode неизвестен, ориентируюсь на наличие ответа.'
}
exit 0
