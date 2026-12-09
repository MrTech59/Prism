#!/bin/bash
set -e

export ANDROID_HOME=/opt/android-sdk
export ANDROID_SDK_ROOT=/opt/android-sdk
export PATH="$PATH:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$ANDROID_HOME/cmdline-tools/latest/bin"

adb start-server || true

# Virtual display for the emulator window (x11vnc -> noVNC on :6080)
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 2400x1080x24 &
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

x11vnc -display :99 -forever -shared -nopw -rfbport 5900 &
websockify --web /usr/share/novnc 6080 localhost:5900 &

echo "prism-android ready — noVNC on :6080"
wait
