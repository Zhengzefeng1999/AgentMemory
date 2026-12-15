@echo off
rem AgentMemory daemon autostart launcher (for scheduled task, every 10 min)
rem   v3 (2026-12-15): script-mtime aware.
rem     Old behaviour compared only "is port 8123 listening" and skipped when it
rem     was, so a git pull / code edit never took effect until someone killed the
rem     process by hand. Now every run also compares scripts\*.py mtime against
rem     the daemon process start time, and restarts when the code is newer.
rem   v2 (2026-10-16): logging + pythonw (no console window) + idempotent guard
rem Safe to run repeatedly: FRESH -> skip, STALE -> restart, DOWN -> start.
setlocal
cd /d D:\AgentMemory
set LOG=D:\AgentMemory\daemon.log
set STATE=

for /f %%s in ('powershell -NoProfile -ExecutionPolicy Bypass -File "D:\AgentMemory\scripts\daemon-state.ps1" 2^>nul') do set STATE=%%s

if /i "%STATE%"=="FRESH" (
    echo [%date% %time%] daemon running, scripts unchanged, skip >> "%LOG%"
    exit /b 0
)

if /i "%STATE%"=="STALE" (
    echo [%date% %time%] scripts newer than daemon process, restarting >> "%LOG%"
    call :killport
) else (
    echo [%date% %time%] daemon not running, starting >> "%LOG%"
)

where pythonw > nul 2>&1
if %errorlevel%==0 (
    start "" /min cmd /c "pythonw scripts\daemon.py --once-preload >> daemon-output.log 2>&1"
) else (
    echo [%date% %time%] pythonw not on PATH, fallback to Anaconda >> "%LOG%"
    start "" /min cmd /c "F:\Anaconda3\pythonw.exe scripts\daemon.py --once-preload >> daemon-output.log 2>&1"
)

rem Record the code baseline this process was started from, so the next probe
rem can tell "same code" from "code changed after this start".
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\AgentMemory\scripts\daemon-state.ps1" -WriteStamp > nul 2>&1

exit /b 0

:killport
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8123" ^| findstr "LISTENING"') do (
    echo [%date% %time%] stopping stale daemon PID %%p >> "%LOG%"
    taskkill /PID %%p /F > nul 2>&1
)
rem give the socket a moment to be released before rebinding
ping -n 3 127.0.0.1 > nul 2>&1
exit /b 0
