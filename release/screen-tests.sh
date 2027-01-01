#!/bin/sh
# Runs the terminal tests several at a time:
#   release/screen-tests.sh PROGRAM LOG_FOLDER [HOW_MANY]
# Each test writes its own log; the ones that fail are named at the end.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
program=$1
logs=$2
export here program logs
mkdir -p "$logs"
rm -f "$logs"/*.log "$logs"/*.failed
python3 "$here/app/ui_pty_test.py" "$program" --list > "$logs/names"
xargs -P "${3:-4}" -n 1 sh -c '
  python3 "$here/app/ui_pty_test.py" "$program" "$1" > "$logs/$1.log" 2>&1 || : > "$logs/$1.failed"
' sh < "$logs/names"
failed=$(ls "$logs" | sed -n 's/\.failed$//p')
if [ -n "$failed" ]; then
  echo "These terminal tests failed. Their logs are in $logs:" >&2
  echo "$failed" >&2
  exit 1
fi
echo "$(wc -l < "$logs/names" | tr -d ' ') terminal tests passed"
