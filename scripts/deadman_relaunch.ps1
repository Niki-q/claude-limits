# Dead-man relaunch — one-shot, fired ~3 min after the 5h reset by a
# 'claude-<profile>-deadman' task that limit_guard.py armed at >=90%. Resumes the
# given session under the given profile ONLY if it actually died (no claude
# running). Profile-agnostic via params. Self-cleans on every path. If the
# relaunched agent later nears the limit again, its own guard re-arms the next.
param(
  [Parameter(Mandatory)][string]$Config,
  [Parameter(Mandatory)][string]$Sid,
  [Parameter(Mandatory)][string]$Task,
  [string]$Flag = ''
)
$ErrorActionPreference = 'Continue'
# Пути выводим из окружения, а не хардкодим: скилл лежит в публичном репозитории и должен
# работать у любого пользователя. Раньше здесь стоял путь конкретной машины.
$claude = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
if (-not (Test-Path $claude)) {
  $found = (Get-Command claude -ErrorAction SilentlyContinue).Source
  if ($found) { $claude = $found }
}
$log = Join-Path $env:USERPROFILE '.claude-shared\deadman.log'
$logDir = Split-Path $log -Parent
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }
function Log($m) { "[{0}] {1}: {2}" -f (Get-Date -Format s), $Task, $m | Out-File -Append -Encoding utf8 $log }
function Cleanup { Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue; if ($Flag) { Remove-Item $Flag -ErrorAction SilentlyContinue } }

# A running claude = session alive (waiting/continuing) or user active -> never
# open the same session twice.
if (@(Get-Process claude -ErrorAction SilentlyContinue).Count -gt 0) { Log 'claude running -> alive, no relaunch'; Cleanup; exit 0 }

Log "no claude -> relaunching $Sid under $Config"
$env:CLAUDE_CONFIG_DIR = $Config
Set-Location $env:USERPROFILE
$prompt = 'Тебя перезапустил dead-man после вероятной смерти по 5h-лимиту. Окно 5h теперь свежее. Продолжи ровно то, над чем работал в этом чате (контекст восстановлен из сессии). Следуй скиллу claude-limits: на 85%+ PreToolUse-хук сам поставит тебя на паузу до сброса — не мешай ему, просто заверши ход. Работай молча и по делу.'
& $claude --resume $Sid -p $prompt --dangerously-skip-permissions *>> $log 2>> $log
Log ("claude exited code {0}" -f $LASTEXITCODE)
Cleanup
