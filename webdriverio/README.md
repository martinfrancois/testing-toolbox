# WebdriverIO & Allure Reporting

## Requirements

- Node.js v26 LTS
- pnpm
- Java for Allure
- [FFmpeg](https://ffmpeg.org/download.html) with the VP9 encoder `libvpx-vp9`. Put `ffmpeg` on your PATH or set `FFMPEG_PATH` to the absolute path of the executable.

## Documentation

- https://webdriver.io/docs/gettingstarted
- https://webdriver.io/docs/allure-reporter/

## How to run

Initial setup:

```bash
pnpm install
```

Run tests:

```bash
pnpm run test
```

Open report:

```bash
pnpm run report
```

Example report is available in the `allure-report-reference` folder.
Open that checked-in fallback without running the tests:

```bash
pnpm run report allure-report-reference
```

## CI report

The latest report is published at
[martinfrancois.github.io/testing-toolbox](https://martinfrancois.github.io/testing-toolbox/).
Each CI run also provides a downloadable `allure-report` artifact for 90 days. The weekly run
restores the previous report's history before generating and publishing the next report. Allure 2
retains its supported history window of 20 launches.

Before a presentation, open the repository's **Actions** tab, select **CI**, choose **Run workflow**,
and enable **Repeat the random test until Allure marks it flaky with representative history**. The
workflow reruns the naturally random example until its history contains at least three passes and
three failures and verifies that Allure applied its Flaky mark. The resulting report is published
at the URL above. The **Publish Allure report** job also displays a direct report link in its job
summary.
