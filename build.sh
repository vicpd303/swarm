#!/bin/sh
# 스웜.app을 만든다.  ./build.sh        -> build/스웜.app
#                      ./build.sh install -> /Applications 에도 설치
set -e
cd "$(dirname "$0")"
APP="build/스웜.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp mac/Info.plist "$APP/Contents/"
cp mac/swarm "$APP/Contents/MacOS/" && chmod +x "$APP/Contents/MacOS/swarm"
cp swarm.py swarm_ui.py swarm_ui.html accounts.py quota.py mac/swarm.icns "$APP/Contents/Resources/"
echo "만듦: $APP"
if [ "$1" = install ]; then
  rm -rf "/Applications/스웜.app"
  cp -R "$APP" /Applications/
  echo "설치함: /Applications/스웜.app"
fi
