#!/usr/bin/env python3
"""Check the WebdriverIO Allure report and the deliberate failure video.

verify-flaky requires the random login test to be marked flaky and to carry at
least 3 passes and 3 failures in extra.history.items.

check-video requires that deliberate failure to have a non-empty WebM
attachment that FFmpeg can decode.
"""

import argparse
import glob
import json
import os
import subprocess
import sys

FLAKY_TEST = "should login with valid credentials sometimes"
FAILING_TEST = "should login with valid credentials failing"
REQUIRED_EACH = 3


def load_test_case(report_dir, name):
    pattern = os.path.join(report_dir, "data", "test-cases", "*.json")
    for path in glob.glob(pattern):
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
        if result.get("name") == name:
            return result
    return None


def verify_flaky_report(report_dir):
    test_case = load_test_case(report_dir, FLAKY_TEST)
    if test_case is None:
        raise SystemExit("the random flaky test is missing from the report")
    # Read the history the test case itself carries. Allure 2.46 leaves its
    # historyId null and keys history.json by a test hash plus a parameter hash,
    # so a lookup by historyId finds nothing.
    history_items = test_case.get("extra", {}).get("history", {}).get("items", [])
    statuses = [item.get("status") for item in history_items]
    passes = statuses.count("passed")
    failures = statuses.count("failed")
    if passes < REQUIRED_EACH or failures < REQUIRED_EACH:
        raise SystemExit(
            f"the random test history has {passes} passes and {failures} failures; "
            f"expected at least {REQUIRED_EACH} of each"
        )
    if test_case.get("flaky") is not True:
        raise SystemExit("Allure did not mark the random test as flaky")
    print(f"Verified Allure Flaky mark with history: {passes} passed, {failures} failed")


def failed_video_source(results_dir):
    for path in glob.glob(os.path.join(results_dir, "*-result.json")):
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
        if result.get("name") != FAILING_TEST:
            continue
        attachments = list(result.get("attachments", []))
        for step in result.get("steps", []):
            attachments.extend(step.get("attachments", []))
        for attachment in attachments:
            if attachment.get("type") == "video/webm" and attachment.get("source"):
                return attachment["source"]
    return ""


def check_failure_video(results_dir, ffmpeg):
    source = failed_video_source(results_dir)
    video = os.path.join(results_dir, source) if source else ""
    if not source or not os.path.isfile(video) or os.path.getsize(video) == 0:
        raise SystemExit("the deliberate WebDriverIO failure has no video attachment")
    completed = subprocess.run(
        [ffmpeg, "-v", "error", "-xerror", "-i", video, "-f", "null", "-"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()
        message = "the deliberate failure's video is not playable"
        if detail:
            message = f"{message}: {detail}"
        raise SystemExit(message)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    flaky = commands.add_parser("verify-flaky")
    flaky.add_argument("--report", required=True)
    video = commands.add_parser("check-video")
    video.add_argument("--results", required=True)
    video.add_argument("--ffmpeg", default=os.environ.get("FFMPEG_PATH") or "ffmpeg")
    args = parser.parse_args(argv)
    if args.command == "verify-flaky":
        verify_flaky_report(args.report)
    else:
        check_failure_video(args.results, args.ffmpeg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
