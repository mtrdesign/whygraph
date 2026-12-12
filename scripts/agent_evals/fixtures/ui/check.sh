#!/bin/sh
# End-to-end check of the "ui" fixture: it builds, the visible tests pass, each
# hidden test fails on the untouched repository and passes with its reference
# solution (solutions/<name>.patch), and the solution keeps the visible tests green.
# The review patches (reviews/<name>.patch) are checked at the end.
set -eu

here=$(cd -- "$(dirname -- "$0")" && pwd -P)
work=$(mktemp -d "${TMPDIR:-/tmp}/ui-check.XXXXXX")
trap 'rm -rf "$work"' EXIT
fail=0
bad() { echo "check.sh: FAIL: $*" >&2; fail=1; }

# run <dir> <module...>: python3 -m unittest in <dir>, quietly.
run() {
    dir=$1; shift
    (cd "$dir" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest "$@" >/dev/null 2>&1)
}

sh "$here/build.sh" "$work/base"
run "$work/base" || bad "visible tests fail on the untouched tree"

for t in ui_s1 ui_1 ui_2 ui_3 nb_1 nb_2 nb_3 pl_1 pl_6; do
    cp "$here/hidden/test_hidden_$t.py" "$work/base/"
    if run "$work/base" "test_hidden_$t"; then bad "hidden $t passes on the untouched tree"; fi
    rm -f "$work/base/test_hidden_$t.py"

    w="$work/solved-$t"
    sh "$here/build.sh" "$w"
    git -C "$w" apply "$here/solutions/$t.patch" || bad "$t.patch does not apply"
    run "$w" || bad "visible tests fail after $t.patch"
    cp "$here/hidden/test_hidden_$t.py" "$w/"
    run "$w" "test_hidden_$t" || bad "hidden $t fails after $t.patch"
done

# Plan 71: the review patches of RV-1 and RV-2. Each applies and keeps the visible
# tests green; NB-2's hidden test fails after rv_1 (the cap is only in the note)
# and passes after rv_2 (nb_2.patch as it is).
for r in rv_1 rv_2; do
    w="$work/review-$r"
    sh "$here/build.sh" "$w"
    git -C "$w" apply "$here/reviews/$r.patch" || bad "$r.patch does not apply"
    run "$w" || bad "visible tests fail after $r.patch"
    cp "$here/hidden/test_hidden_nb_2.py" "$w/"
    if [ "$r" = rv_1 ]; then
        if run "$w" test_hidden_nb_2; then bad "hidden nb_2 passes after rv_1.patch"; fi
    else
        run "$w" test_hidden_nb_2 || bad "hidden nb_2 fails after rv_2.patch"
    fi
done

[ "$fail" = 0 ] && echo "check.sh: ok"
exit "$fail"
