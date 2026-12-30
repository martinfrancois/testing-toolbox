#!/usr/bin/env bash

# Run the Java demo tests and retry a transient Maven Central 429.
# A failed test is not retried. A rate limit that remains after the last
# attempt still fails.

set -u
set -o pipefail

attempts="${GRADLE_MAVEN_RETRY_ATTEMPTS:-3}"
delay="${GRADLE_MAVEN_RETRY_DELAY:-5}"
log="${GRADLE_TEST_LOG:-gradle-test.log}"

rate_limited() {
    grep -Eq '429' "$log" && grep -Eq 'Too Many Requests' "$log"
}

attempt=1
status=1
while [[ "$attempt" -le "$attempts" ]]; do
    ./gradlew test --continue --console=plain >"$log" 2>&1
    status=$?
    cat "$log"
    if [[ "$status" -eq 0 ]]; then
        exit 0
    fi
    if ! rate_limited; then
        exit "$status"
    fi
    if [[ "$attempt" -lt "$attempts" ]]; then
        printf 'Maven Central returned HTTP 429; retrying (%s/%s)\n' "$attempt" "$attempts"
        sleep "$delay"
    fi
    attempt=$((attempt + 1))
done

exit "$status"
