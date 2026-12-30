import {spawnSync} from 'node:child_process'
import {copyAllureHistory} from './copy-allure-history.mjs'

function runScript(name) {
    const result = spawnSync('pnpm', ['run', name], {
        stdio: 'inherit',
        env: process.env,
        // Windows needs the shell to launch pnpm.cmd. The script name is fixed.
        shell: process.platform === 'win32',
    })
    if (result.error) {
        console.error(result.error.message)
        return 1
    }
    return result.status ?? 1
}

const cleanStatus = runScript('clean:allure-results')
if (cleanStatus !== 0) {
    process.exit(cleanStatus)
}

// Deliberate demo failures must not skip the Allure report.
runScript('test:without-report')

try {
    await copyAllureHistory()
} catch (error) {
    console.error(error instanceof Error ? error.message : error)
    process.exit(1)
}

process.exit(runScript('generate:allure-report'))
