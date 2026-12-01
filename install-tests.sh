#!/bin/bash
# 10 test install cycles with debug output, to prove the Flatpak installs
# reliably and repeatedly (not just once). Reports per-run exit code and any
# error/warning lines from the verbose output.
#
# Run from the directory containing the .flatpak bundle.

APP=io.github.anvilripper.AnvilCDRipper
REPO=/tmp/ripper-flatpak/repo
LOG=/tmp/ripper-flatpak/install-tests.log

: > "$LOG"
fail=0

for i in $(seq 1 10); do
    {
        echo "================================================================"
        echo "TEST RUN $i of 10   $(date +%H:%M:%S)"
        echo "================================================================"
    } >> "$LOG"

    # start from a clean slate so each run is a genuine fresh install
    flatpak uninstall --user -y "$APP" >> "$LOG" 2>&1

    # debug enabled: -v for flatpak's own verbose trace, plus GLib debug
    out=$(G_MESSAGES_DEBUG=all flatpak install --user -y -v "$REPO" "$APP" 2>&1)
    rc=$?

    echo "$out" >> "$LOG"

    errs=$(printf '%s\n' "$out" | grep -icE "^\s*(error|fatal)|failed to|not found")
    warns=$(printf '%s\n' "$out" | grep -icE "warning")

    if [ "$rc" -eq 0 ]; then
        installed=$(flatpak list --user 2>/dev/null | grep -c "$APP")
        printf 'run %2d: rc=%s  installed=%s  errors=%s  warnings=%s\n' \
               "$i" "$rc" "$installed" "$errs" "$warns"
    else
        fail=$((fail + 1))
        printf 'run %2d: rc=%s  *** FAILED ***  errors=%s\n' "$i" "$rc" "$errs"
        printf '%s\n' "$out" | tail -20
    fi
done

echo
echo "---------------------------------------------------------------"
echo "RESULT: $((10 - fail))/10 installs succeeded, $fail failed"
echo "Full verbose log: $LOG"
echo "---------------------------------------------------------------"
