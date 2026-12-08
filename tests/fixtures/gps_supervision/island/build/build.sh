#!/usr/bin/bash
# Run in a clean disposable build guest with the recorded inputs.
set -euo pipefail
revision=9b0f339b19057f4731bf3b48293307d7ef241671
cd -- "${1:?build input directory}"
test "$(cat /etc/os-release)" = 'ID=gps-quickshell-build-fixture'
sha256sum -c notification-registration.sha256
printf '%s  %s\n' 7e66adbf57dc0d52348eb516cffd304505b5ebd07648ce1af968cc21c07268bd quickshell-source.tar | sha256sum -c -
mkdir source build installed
tar -xf quickshell-source.tar -C source
patch --batch --fuzz=0 -p1 -d source -i "$PWD/notification-registration.patch"
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH=1793690986
cmake -G Ninja -S source -B build \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_FLAGS_RELEASE='-O1 -DNDEBUG' \
    -DCMAKE_INSTALL_PREFIX=/usr -DINSTALL_QML_PREFIX=lib/qt6/qml \
    '-DDISTRIBUTOR=GPS disposable guest' -DGIT_REVISION="$revision"
cmake --build build --parallel "${GPS_BUILD_JOBS:-4}"
DESTDIR="$PWD/installed" cmake --install build
installed/usr/bin/quickshell --version
sha256sum installed/usr/bin/quickshell
tar --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner \
    -C installed -cf quickshell-gps-guest.tar .
sha256sum quickshell-gps-guest.tar
