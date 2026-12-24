#!/bin/sh
# Swarm.app을 만든다.  ./build.sh        -> build/Swarm.app
#                      ./build.sh install -> /Applications 에도 설치
set -e
if ! command -v swiftc >/dev/null 2>&1; then
  echo 'Xcode 명령줄 도구가 필요해: xcode-select --install'
  exit 1
fi
cd "$(dirname "$0")"
APP="build/Swarm.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp mac/Info.plist "$APP/Contents/"
swiftc -O -o "$APP/Contents/MacOS/Swarm" mac/Swarm.swift -framework AppKit -framework WebKit
cp swarm.py swarm_ui.py swarm_ui.html accounts.py quota.py selfcheck.py mac/swarm.icns "$APP/Contents/Resources/"
echo "만듦: $APP"
if [ "$1" = install ]; then
  rm -rf "/Applications/Swarm.app"
  cp -R "$APP" /Applications/
  echo "설치함: /Applications/Swarm.app"
fi
