#!/bin/bash
set -e

export ANDROID_HOME=/opt/android-sdk
export ANDROID_SDK_ROOT=/opt/android-sdk
export PATH="$PATH:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$ANDROID_HOME/cmdline-tools/latest/bin"

adb start-server || true

# Virtual display for the emulator window (x11vnc -> noVNC on :6080)
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 1080x2400x24 &
sleep 1
export DISPLAY=:99

emulator -avd prism -read-only \
    -no-metrics -crash-report-mode disabled \
    -memory 1024 -cores 2 \
    -gpu swiftshader_indirect \
    -no-audio -no-boot-anim \
    -port 5554 &

adb wait-for-device
until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; do
    sleep 3
done

VNC_SECRET_FILE=/run/secrets/vnc-password
if [ ! -r "$VNC_SECRET_FILE" ]; then
    echo "ERROR: missing VNC secret; refusing unauthenticated access" >&2
    exit 1
fi
VNC_PASSWORD="$(tr -d '\r\n' < "$VNC_SECRET_FILE")"
if [[ ! "$VNC_PASSWORD" =~ ^[A-Za-z0-9]{8}$ ]]; then
    echo "ERROR: VNC password must be exactly 8 alphanumeric characters" >&2
    exit 1
fi
x11vnc -storepasswd "$VNC_PASSWORD" /tmp/prism-vnc.pass >/dev/null
unset VNC_PASSWORD
chmod 600 /tmp/prism-vnc.pass
x11vnc -display :99 -localhost -forever -shared -rfbauth /tmp/prism-vnc.pass -rfbport 5900 &
websockify --web /usr/share/novnc 6080 localhost:5900 &
echo "prism-android ready — authenticated noVNC on container port 6080"
wait
