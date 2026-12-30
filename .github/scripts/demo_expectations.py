#!/usr/bin/env python3
"""Expected failures for each demo, shared by CI and the preflight script.

Print one demo's CHECK_EXPECT_FAIL or CHECK_MAY_FAIL value:

    python3 demo_expectations.py junit-assertj expect-fail
    python3 demo_expectations.py junit-pioneer may-fail
"""

import sys

# Each value is the CHECK_EXPECT_FAIL or CHECK_MAY_FAIL text for that demo.
# An empty string means the demo has no expected or tolerated failures.
EXPECTATIONS = {
    "junit-assertj": {
        "expect-fail": r"PersonRepositoryTest\.getPeopleBornIn::Smith",
        "may-fail": "",
    },
    "junit-awaitility": {"expect-fail": "", "may-fail": ""},
    "junit-datafaker": {"expect-fail": "", "may-fail": ""},
    "junit-instancio": {"expect-fail": "", "may-fail": ""},
    "junit-mockito": {"expect-fail": "", "may-fail": ""},
    "junit-mockserver": {"expect-fail": "", "may-fail": ""},
    "junit-parameterized": {"expect-fail": "", "may-fail": ""},
    "junit-pioneer": {
        "expect-fail": r"alpha = false \| numeric = false \| uppercase = false \| symbols = false::IllegalArgumentException",
        "may-fail": r"PasswordGeneratorTest::must contain|to contain at least one",
    },
    "junit-testcontainers-toxiproxy": {"expect-fail": "", "may-fail": ""},
    "jest-fail-on-console": {
        "expect-fail": r"should fail on error::console\.error",
        "may-fail": "",
    },
    "jest-msw": {"expect-fail": "", "may-fail": ""},
    "jest-parameterized": {"expect-fail": "", "may-fail": ""},
    "webdriverio": {
        "expect-fail": "should login with valid credentials failing",
        "may-fail": "should login with valid credentials sometimes::Random failure triggered",
    },
}


def expectation(demo, field):
    if demo not in EXPECTATIONS:
        raise SystemExit(f"unknown demo: {demo}")
    if field not in ("expect-fail", "may-fail"):
        raise SystemExit(f"unknown expectation field: {field}")
    return EXPECTATIONS[demo][field]


def main(argv):
    if len(argv) != 3:
        raise SystemExit("usage: demo_expectations.py DEMO expect-fail|may-fail")
    print(expectation(argv[1], argv[2]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
