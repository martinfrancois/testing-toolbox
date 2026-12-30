import {access, cp, mkdir} from 'node:fs/promises'
import {constants} from 'node:fs'

const source = 'allure-report/history'
const destination = '_results_/allure-raw/history'

export async function copyAllureHistory() {
    try {
        await access(source, constants.R_OK)
    } catch (error) {
        // A fresh checkout has no previous report. The tests can still run.
        if (error.code === 'ENOENT') return
        throw error
    }
    await mkdir('_results_/allure-raw', {recursive: true})
    await cp(source, destination, {recursive: true})
}

if (import.meta.main) {
    try {
        await copyAllureHistory()
    } catch (error) {
        console.error(error instanceof Error ? error.message : error)
        process.exit(1)
    }
}
