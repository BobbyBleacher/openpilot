#!/bin/bash

cd /data/openpilot || exit 1
git pull --ff-only || exit 1
rm -f prebuilt || exit 1
./selfdrive/manager/build.py && touch prebuilt && sudo reboot