#!/bin/sh
# Build against the exact dispatcher in the target distribution, without downloading dependencies.
set -eu
src=$(cd "$(dirname "$0")" && pwd)
lib=${1:?Usage: build.sh /path/to/opentcs-kernel/lib output.jar}
output=${2:?Missing output jar}
[ -f "$lib/opentcs-strategies-default-7.5.0.jar" ] || {
  echo 'RCS dispatch extension requires openTCS 7.5.0 default strategies' >&2
  exit 1
}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/main" "$work/test" "$(dirname "$output")"
javac --release 21 -proc:none -encoding UTF-8 -cp "$lib/*" -d "$work/main" \
  "$src"/src/main/java/org/rcsweb/dispatch/*.java
cp -R "$src/src/main/resources/." "$work/main/"
javac --release 21 -proc:none -encoding UTF-8 -cp "$lib/*:$work/main" -d "$work/test" \
  "$src"/src/test/java/org/rcsweb/dispatch/*.java
for suite in FilterTest AdmissionServerTest; do
  java -ea -cp "$work/main:$work/test:$lib/*" "org.rcsweb.dispatch.$suite"
done
jar --create --file "$work/extension.jar" -C "$work/main" .
mv "$work/extension.jar" "$output"
