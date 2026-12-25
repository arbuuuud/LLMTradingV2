@echo off
setlocal EnableDelayedExpansion
REM ============================================================
REM One-Click MetaEditor EA Compiler for UnifiedPAC_PIV2_Live
REM Compiles bridge\mt5\UnifiedPAC_PIV2_Live.mq5 via CLI
REM ============================================================
cd /d "%~dp0"

set "EA_NAME=UnifiedPAC_PIV2_Live"
set "SOURCE_FILE=%CD%\bridge\mt5\%EA_NAME%.mq5"
set "LOG_FILE=%CD%\bridge\mt5\compile_piv2_live.log"
set "TARGET_EX5=%CD%\bridge\mt5\%EA_NAME%.ex5"
set "EDITOR_EXE="

echo ============================================================
echo COMPILING %EA_NAME%.mq5 VIA CLI (WINDOWS)
echo Source: %SOURCE_FILE%
echo ============================================================

if not exist "%SOURCE_FILE%" (
    echo [ERROR] File sumber tidak ditemukan: "%SOURCE_FILE%"
    pause
    exit /b 1
)

REM 1. Periksa argumen command line jika diberikan
if not "%~1"=="" (
    if exist "%~1" (
        set "EDITOR_EXE=%~1"
        goto :FOUND_EDITOR
    )
)

REM 2. Cari dari proses MT5 (terminal64.exe) yang SEDANG BERJALAN di RAM
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "Get-Process -Name '*terminal*' -ErrorAction SilentlyContinue | ForEach-Object { $_.Path } | Select-Object -Unique"`) do (
    if exist "%%~dpPmetaeditor64.exe" (
        set "EDITOR_EXE=%%~dpPmetaeditor64.exe"
        echo [OK] Ditemukan dari proses MT5 yang aktif: "!EDITOR_EXE!"
        goto :FOUND_EDITOR
    )
    if exist "%%~dpPMetaEditor64.exe" (
        set "EDITOR_EXE=%%~dpPMetaEditor64.exe"
        echo [OK] Ditemukan dari proses MT5 yang aktif: "!EDITOR_EXE!"
        goto :FOUND_EDITOR
    )
    if exist "%%~dpPmetaeditor.exe" (
        set "EDITOR_EXE=%%~dpPmetaeditor.exe"
        echo [OK] Ditemukan dari proses MT5 yang aktif: "!EDITOR_EXE!"
        goto :FOUND_EDITOR
    )
)

REM 3. Cari otomatis via origin.txt pada semua instance MetaQuotes Terminal
set "TERMINAL_ROOT=%APPDATA%\MetaQuotes\Terminal"
if exist "%TERMINAL_ROOT%" (
    for /d %%D in ("%TERMINAL_ROOT%\*") do (
        if exist "%%D\origin.txt" (
            set /p ORIGIN_DIR=<"%%D\origin.txt"
            if defined ORIGIN_DIR (
                if "!ORIGIN_DIR:~-1!"=="\" set "ORIGIN_DIR=!ORIGIN_DIR:~0,-1!"
                if exist "!ORIGIN_DIR!\metaeditor64.exe" (
                    set "EDITOR_EXE=!ORIGIN_DIR!\metaeditor64.exe"
                    goto :FOUND_EDITOR
                )
                if exist "!ORIGIN_DIR!\metaeditor.exe" (
                    set "EDITOR_EXE=!ORIGIN_DIR!\metaeditor.exe"
                    goto :FOUND_EDITOR
                )
            )
        )
    )
)

REM 4. Cari dari Windows Registry Uninstall keys
for /f "tokens=2*" %%A in ('reg query "HKLM\Software\Microsoft\Windows\CurrentVersion\Uninstall" /s /f "MetaTrader 5" 2^>nul ^| findstr /i "InstallLocation"') do (
    if exist "%%B\metaeditor64.exe" (
        set "EDITOR_EXE=%%B\metaeditor64.exe"
        goto :FOUND_EDITOR
    )
    if exist "%%B\metaeditor.exe" (
        set "EDITOR_EXE=%%B\metaeditor.exe"
        goto :FOUND_EDITOR
    )
)
for /f "tokens=2*" %%A in ('reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall" /s /f "MetaTrader 5" 2^>nul ^| findstr /i "InstallLocation"') do (
    if exist "%%B\metaeditor64.exe" (
        set "EDITOR_EXE=%%B\metaeditor64.exe"
        goto :FOUND_EDITOR
    )
    if exist "%%B\metaeditor.exe" (
        set "EDITOR_EXE=%%B\metaeditor.exe"
        goto :FOUND_EDITOR
    )
)

REM 5. Cari di berbagai folder program & drive lokal
for %%D in (
    "C:\Program Files\MetaTrader 5"
    "C:\Program Files\PU Prime MetaTrader 5"
    "C:\Program Files\ICMarkets MetaTrader 5"
    "C:\Program Files\XM Global MT5"
    "C:\Program Files\Exness MetaTrader 5"
    "C:\Program Files\FTMO MetaTrader 5"
    "C:\Program Files\Pepperstone MetaTrader 5"
    "C:\Program Files (x86)\MetaTrader 5"
    "C:\MT5"
    "C:\MetaTrader 5"
    "C:\MetaTrader"
    "D:\MT5"
    "D:\MetaTrader 5"
    "%LOCALAPPDATA%\Programs\MetaTrader 5"
) do (
    if exist "%%~fD\metaeditor64.exe" (
        set "EDITOR_EXE=%%~fD\metaeditor64.exe"
        goto :FOUND_EDITOR
    )
    if exist "%%~fD\metaeditor.exe" (
        set "EDITOR_EXE=%%~fD\metaeditor.exe"
        goto :FOUND_EDITOR
    )
)

REM 6. Wildcard search di root Program Files & C:
for /d %%D in ("C:\Program Files\*MetaTrader*" "C:\Program Files (x86)\*MetaTrader*" "C:\Program Files\*MT5*" "C:\*MT5*" "C:\*MetaTrader*") do (
    if exist "%%~fD\metaeditor64.exe" (
        set "EDITOR_EXE=%%~fD\metaeditor64.exe"
        goto :FOUND_EDITOR
    )
    if exist "%%~fD\metaeditor.exe" (
        set "EDITOR_EXE=%%~fD\metaeditor.exe"
        goto :FOUND_EDITOR
    )
)

REM 7. Cek system PATH
for /f "delims=" %%I in ('where metaeditor64.exe 2^>nul') do (
    if exist "%%~fI" (
        set "EDITOR_EXE=%%~fI"
        goto :FOUND_EDITOR
    )
)
for /f "delims=" %%I in ('where metaeditor.exe 2^>nul') do (
    if exist "%%~fI" (
        set "EDITOR_EXE=%%~fI"
        goto :FOUND_EDITOR
    )
)

REM 8. Quick search via PowerShell
for /f "usebackq delims=" %%F in (`powershell -NoProfile -Command "Get-ChildItem -Path 'C:\Program Files*', 'C:\Users', 'C:\' -Filter 'metaeditor*.exe' -Recurse -Depth 4 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName -First 1"`) do (
    if exist "%%F" (
        set "EDITOR_EXE=%%F"
        goto :FOUND_EDITOR
    )
)

:FOUND_EDITOR
if "%EDITOR_EXE%"=="" (
    echo [ERROR] metaeditor64.exe tidak ditemukan otomatis di VPS.
    echo.
    echo Jalankan manual dengan path metaeditor64.exe:
    echo   compile_piv2_live.bat "C:\Lokasi\MT5\metaeditor64.exe"
    echo.
    pause
    exit /b 1
)

echo [OK] Ditemukan MetaEditor: "%EDITOR_EXE%"

REM Pastikan junction MQL5\Experts\LLMTradingV2 tersedia pada instance terminal
set "COMPILE_FILE=%SOURCE_FILE%"
if exist "%TERMINAL_ROOT%" (
    for /d %%D in ("%TERMINAL_ROOT%\*") do (
        if exist "%%D\MQL5\Include\Trade\Trade.mqh" (
            if not exist "%%D\MQL5\Experts\LLMTradingV2" (
                mklink /J "%%D\MQL5\Experts\LLMTradingV2" "%CD%\bridge\mt5" >nul 2>&1
            )
            if exist "%%D\MQL5\Experts\LLMTradingV2\%EA_NAME%.mq5" (
                set "COMPILE_FILE=%%D\MQL5\Experts\LLMTradingV2\%EA_NAME%.mq5"
                echo [OK] Target Kompilasi MQL5: "!COMPILE_FILE!"
                goto :START_COMPILE
            )
        )
    )
)

:START_COMPILE
if exist "%LOG_FILE%" del "%LOG_FILE%" >nul 2>&1
if exist "%TARGET_EX5%" del "%TARGET_EX5%" >nul 2>&1

echo.
echo Sedang meng-compile %EA_NAME%.mq5... Mohon tunggu beberapa detik...
"%EDITOR_EXE%" /compile:"!COMPILE_FILE!" /log:"%LOG_FILE%"

set /a WAIT_COUNT=0
:WAIT_COMPILE_LOOP
if exist "%LOG_FILE%" (
    findstr /i "Result:" "%LOG_FILE%" >nul 2>&1
    if not errorlevel 1 goto :AFTER_COMPILE
)
timeout /t 1 /nobreak >nul 2>&1
set /a WAIT_COUNT+=1
if !WAIT_COUNT! lss 15 goto :WAIT_COMPILE_LOOP

:AFTER_COMPILE
echo.
echo ============================================================
echo HASIL COMPILE:
echo ============================================================
if exist "%LOG_FILE%" (
    type "%LOG_FILE%"
) else (
    echo [PERINGATAN] File log compile tidak ditemukan.
)

if not exist "%TARGET_EX5%" goto :COMPILE_FAILED

REM Distribusikan .ex5 ke seluruh instance terminal MT5
if exist "%TERMINAL_ROOT%" (
    for /d %%D in ("%TERMINAL_ROOT%\*") do (
        if exist "%%D\MQL5\Experts" (
            copy /y "%TARGET_EX5%" "%%D\MQL5\Experts\%EA_NAME%.ex5" >nul 2>&1
            if exist "%%D\MQL5\Experts\LLMTradingV2" (
                copy /y "%TARGET_EX5%" "%%D\MQL5\Experts\LLMTradingV2\%EA_NAME%.ex5" >nul 2>&1
            )
        )
    )
)

echo.
echo ============================================================
echo SUKSES! File binary ter-generate:
echo    %TARGET_EX5%
echo.
echo Binary baru sudah disalin ke seluruh instance terminal MT5.
echo.
echo LANGKAH TERAKHIR DI MT5:
echo 1. Navigator -^> klik kanan 'Experts' -^> Refresh.
echo 2. Buka 5 chart M15: XAUUSD, US500, USDJPY, US30, DE40.
echo 3. Drag 'LLMTradingV2\UnifiedPAC_PIV2_Live' ke tiap chart (default input).
echo 4. Pastikan Algo Trading ON (hijau) dan HUD tampil 'Magic 2006'.
echo ============================================================
goto :END_SCRIPT

:COMPILE_FAILED
echo.
echo ============================================================
echo GAGAL: File %EA_NAME%.ex5 tidak berhasil dibuat.
echo Pastikan tidak ada error di log di atas.
echo ============================================================
pause
exit /b 1

:END_SCRIPT
echo.
pause
exit /b 0
