@echo off
title Kellex Minecraft - Create Shortcuts
color 0A

echo ============================================
echo   Kellex Minecraft - Create Shortcuts
echo ============================================
echo.
echo This creates a Desktop shortcut and a Start
echo Menu entry, both using the Kellex Minecraft
echo icon.
echo.
echo Windows 11 no longer lets a script pin things
echo to the taskbar - Microsoft removed that API -
echo so the last step is one right-click by you.
echo Instructions are shown at the end.
echo.

set SCRIPT_DIR=%~dp0
set ICO=%SCRIPT_DIR%assets\kellex_minecraft.ico
set TARGET=%SCRIPT_DIR%START.bat
set DESKTOP=%USERPROFILE%\Desktop\Kellex Minecraft.lnk
set STARTMENU=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Kellex Minecraft.lnk

if not exist "%ICO%" (
    echo ERROR: Icon not found:
    echo   %ICO%
    echo Run this from the Kellex Minecraft folder.
    echo.
    pause
    exit /b 1
)

:: Build both shortcuts with one VBScript.
set VBS=%TEMP%\kellex_mkshortcut.vbs
echo Set oWS = WScript.CreateObject("WScript.Shell") > "%VBS%"

echo Set oLink = oWS.CreateShortcut("%DESKTOP%") >> "%VBS%"
echo oLink.TargetPath = "%TARGET%" >> "%VBS%"
echo oLink.WorkingDirectory = "%SCRIPT_DIR%" >> "%VBS%"
echo oLink.IconLocation = "%ICO%" >> "%VBS%"
echo oLink.Description = "Kellex Minecraft" >> "%VBS%"
echo oLink.Save >> "%VBS%"

echo Set oLink2 = oWS.CreateShortcut("%STARTMENU%") >> "%VBS%"
echo oLink2.TargetPath = "%TARGET%" >> "%VBS%"
echo oLink2.WorkingDirectory = "%SCRIPT_DIR%" >> "%VBS%"
echo oLink2.IconLocation = "%ICO%" >> "%VBS%"
echo oLink2.Description = "Kellex Minecraft" >> "%VBS%"
echo oLink2.Save >> "%VBS%"

cscript //nologo "%VBS%"
del "%VBS%"

echo   [+] Desktop shortcut:    %DESKTOP%
echo   [+] Start Menu entry:    %STARTMENU%
echo.

:: Nudge Windows to redraw icons from the new .ico.
if exist "%SystemRoot%\System32\ie4uinit.exe" (
    "%SystemRoot%\System32\ie4uinit.exe" -show >nul 2>&1
)

echo ============================================
echo   To put it on the taskbar
echo ============================================
echo.
echo   1. Press the Windows key and type: Kellex
echo   2. Right-click "Kellex Minecraft" in the results
echo   3. Choose "Pin to taskbar"
echo.
echo   (If you don't see that option, right-click the
echo    Desktop shortcut instead and pick "Show more
echo    options" first - it's in the classic menu.)
echo.
pause
