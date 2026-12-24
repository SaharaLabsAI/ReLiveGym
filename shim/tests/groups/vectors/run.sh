# The vector tests are pure arithmetic: they are not run under the shim.
set -e
python3 flatten.py "$VT_TESTS/../../src/rgym/clock/testdata/wire_vectors.json" | "$VT_GROUP_BUILD/vectors"
"$VT_GROUP_BUILD/proc_times"
