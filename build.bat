@echo off
rem Builds build\NqTicker.dll (32-bit, for AmiBroker x86) and runs the tests.
rem Needs Visual Studio Build Tools with the C++ workload.
setlocal

set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -products * -latest -property installationPath`) do set "VSDIR=%%i"
if not defined VSDIR (
    echo Visual Studio Build Tools not found.
    exit /b 1
)
call "%VSDIR%\VC\Auxiliary\Build\vcvarsall.bat" x86 >nul 2>&1 || exit /b 1

cd /d "%~dp0"
if not exist build\obj mkdir build\obj

set FLAGS=/nologo /std:c++17 /O2 /MT /EHsc /W4 /WX /DWIN32_LEAN_AND_MEAN /DNOMINMAX /D_CRT_SECURE_NO_WARNINGS /Fobuild\obj\
set LOGIC=plugin\bars.cpp plugin\protocol.cpp plugin\quotes.cpp

echo --- tests
cl %FLAGS% tests\test_logic.cpp %LOGIC% /Febuild\test_logic.exe || exit /b 1
build\test_logic.exe || exit /b 1

echo --- plugin
cl %FLAGS% /D_USRDLL /LD plugin\plugin.cpp plugin\feed_client.cpp plugin\log.cpp %LOGIC% ^
    /Febuild\NqTicker.dll /link ws2_32.lib user32.lib || exit /b 1

echo --- host
cl %FLAGS% tests\host.cpp /Febuild\host.exe /link user32.lib || exit /b 1

echo Built build\NqTicker.dll
