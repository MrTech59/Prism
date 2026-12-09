FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    openjdk-17-jre-headless \
    curl wget unzip \
    xvfb x11vnc python3-websockify novnc \
    libpulse0 libgl1 libxcb1 libx11-6 libxcomposite1 libxcursor1 \
    libxdamage1 libxi6 libxtst6 libnss3 libxrandr2 libasound2t64 \
    libxcb-cursor0 \
    && rm -rf /var/lib/apt/lists/*

ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk

# Android cmdline-tools + platform-tools + emulator + system image
RUN mkdir -p "$ANDROID_HOME/cmdline-tools" && cd "$ANDROID_HOME/cmdline-tools" \
    && curl -fsSL -o tools.zip \
       https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip \
    && unzip -q tools.zip && mv cmdline-tools latest && rm tools.zip

ENV PATH="$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator"

RUN yes | sdkmanager --licenses > /dev/null \
    && sdkmanager "platform-tools" "emulator" \
       "system-images;android-34;google_apis;x86_64" \
    && echo no | avdmanager create avd -n prism \
       -k "system-images;android-34;google_apis;x86_64" \
       -d pixel_6 --force \
    # landscape panel-friendly resolution (pixel_6 defaults to portrait)
    && sed -i 's/hw.lcd.width = 1080/hw.lcd.width = 2400/; s/hw.lcd.height = 2400/hw.lcd.height = 1080/' \
       /root/.android/avd/prism.avd/config.ini

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 6080
ENTRYPOINT ["/entrypoint.sh"]
