@echo off

set "cdir=%cd%"
set "image=ubuntu.qcow2"
set "media=ubuntu-20.04.5-live-server-arm64.iso"
set "qroot=B:\Install\qemu"
set "exec=qemu-system-aarch64"

echo %media%

echo ==================ARM emulation environment=======================

if "%1"=="clean" (
    echo Cleaning up...
    del "%image%" 2>NUL       
    del "%logf%"  2>NUL  
    exit /B
)


if not exist "%image%" (
    echo Image not found. Creating new...
    "%qroot%\qemu-img" create -f qcow2 %image% 50G
) else (
    echo ^|         Found existing image. Displaying additional info.          ^|
    echo ======================================================================
    "%qroot%\qemu-img" info "%image%"   
    echo ======================================================================
)


rem ── HPC platform modes (hwmon emulation via virtio-serial + sensor_bridge.py) ──
if "%1"=="run-neoverse"  set "hpc_profile=neoverse"
if "%1"=="run-thunderx2" set "hpc_profile=thunderx2"
if "%1"=="run-a64fx"     set "hpc_profile=a64fx"
if defined hpc_profile   goto :hpc_boot

if "%1"=="install" (

    if not exist "%media%" (
        echo Boot media %media% not found. Terminating.
        echo ======================================================================
        exit /B
    )    

    echo ^|                        Booting from media.                       ^|
    echo ======================================================================
    "%qroot%\%exec%"                                                                    ^
    -M virt                                                                             ^
    -cpu cortex-a72                                                                     ^
    -smp 8                                                                              ^
    -accel tcg,thread=multi                                                             ^
    -m 8G                                                                               ^
    -drive if=pflash,format=raw,readonly=on,file=%qroot%\share\edk2-aarch64-code.fd     ^
    -drive if=pflash,format=raw,file=%qroot%\share\edk2-arm-vars.fd                     ^
    -drive if=none,id=cd0,file="%media%",format=raw,readonly=on,media=cdrom             ^
    -device virtio-scsi-pci,id=scsi0                                                    ^
    -device scsi-cd,bus=scsi0.0,drive=cd0,bootindex=0                                   ^
    -drive if=none,id=hd0,file="%image%",format=qcow2                                   ^
    -device virtio-blk-pci,drive=hd0,bootindex=1                                        ^
    -device virtio-gpu-pci                                                              ^
    -device virtio-keyboard-pci                                                         ^
    -device virtio-mouse-pci                                                            ^
    -boot d                                                                             ^
    -serial mon:stdio
    
) else (

    echo ^|                        Booting from disk.                        ^|
    echo ======================================================================
    "%qroot%\%exec%"                                                                    ^
    -M virt                                                                             ^
    -cpu cortex-a72                                                                     ^
    -smp 8                                                                              ^
    -accel tcg,thread=multi                                                             ^
    -m 8G                                                                               ^
    -drive if=pflash,format=raw,readonly=on,file=%qroot%\share\edk2-aarch64-code.fd     ^
    -drive if=pflash,format=raw,file=%qroot%\share\edk2-arm-vars.fd                     ^
    -drive if=none,id=hd0,file="%image%",format=qcow2                                   ^
    -device virtio-blk-pci,drive=hd0,bootindex=0                                        ^
    -device virtio-gpu-pci                                                              ^
    -device virtio-keyboard-pci                                                         ^
    -device virtio-mouse-pci                                                            ^
    -device virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56                            ^
    -netdev user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp::8080-:80
)
goto :eof

rem ════════════════════════════════════════════════════════════════════════════
rem  HPC ARM hwmon emulation modes
rem  Profiles: neoverse | thunderx2 | a64fx
rem  Requires: Python on PATH  +  LibreHardwareMonitor on port 8085 (optional)
rem
rem  First boot setup (run once after guest is up):
rem    python sensor_bridge.py --profile neoverse --guest-setup
rem ════════════════════════════════════════════════════════════════════════════
:hpc_boot

echo ^|        HPC ARM hwmon emulation — profile: %hpc_profile%
echo ======================================================================

rem  Start sensor bridge in a separate window; it will wait for QEMU socket.
rem  Use python from project venv if present, fall back to PATH python.
set "py_exe=%cdir%\..\.venv\Scripts\python.exe"
if not exist "%py_exe%" set "py_exe=python"

start "SensorBridge[%hpc_profile%]" cmd /k "%py_exe% "%cdir%\sensor_bridge.py" --profile %hpc_profile% --verify --log-level INFO"

echo ^|  sensor_bridge.py started (profile=%hpc_profile%, port=9001)
echo ^|  Waiting 2 s for bridge to initialise before QEMU starts...
timeout /t 2 /nobreak >nul

echo ^|                  Booting QEMU with virtio-serial sensor channel.
echo ======================================================================
"%qroot%\%exec%"                                                                    ^
-M virt                                                                             ^
-cpu cortex-a72                                                                     ^
-smp 8                                                                              ^
-accel tcg,thread=multi                                                             ^
-m 8G                                                                               ^
-drive if=pflash,format=raw,readonly=on,file=%qroot%\share\edk2-aarch64-code.fd     ^
-drive if=pflash,format=raw,file=%qroot%\share\edk2-arm-vars.fd                     ^
-drive if=none,id=hd0,file="%image%",format=qcow2                                   ^
-device virtio-blk-pci,drive=hd0,bootindex=0                                        ^
-device virtio-gpu-pci                                                              ^
-device virtio-keyboard-pci                                                         ^
-device virtio-mouse-pci                                                            ^
-device virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56                            ^
-netdev user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp::8080-:80                    ^
-device virtio-serial-pci                                                           ^
-chardev socket,id=sensorpipe,host=127.0.0.1,port=9001,server=on,wait=off          ^
-device virtserialport,chardev=sensorpipe,name=org.sensor.0