/* Run against a local server with the practice fixture: node classroom_browser_checks.cjs */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

const address = process.argv[2] || 'http://127.0.0.1:8000';
const screenshotDir = path.resolve(process.argv[3] || 'classroom_screenshots');

async function focusInfo(page) {
    return page.evaluate(() => {
        const node = document.activeElement;
        const css = getComputedStyle(node);
        return {
            id: node.id,
            text: node.textContent.trim(),
            target: node.getAttribute('href'),
            visible: node.matches(':focus-visible') && css.outlineStyle !== 'none',
        };
    });
}

async function assertLayout(page, width, columns) {
    const values = await page.evaluate(() => {
        const grid = document.querySelector('.room-grid');
        return {
            viewport: innerWidth,
            visible: document.documentElement.clientWidth,
            scrollWidth: document.documentElement.scrollWidth,
            columns: grid ? getComputedStyle(grid).gridTemplateColumns.split(/\s+/).length : null,
        };
    });
    assert.equal(values.viewport, width);
    assert.ok(values.scrollWidth <= values.visible, 'Horizontal overflow');
    assert.equal(values.columns, columns);
}

async function run() {
    const channel = process.env.CLASSROOM_BROWSER_CHANNEL;
    const browser = await chromium.launch(channel ? { channel } : {});
    try {
        await fs.mkdir(screenshotDir, { recursive: true });
        for (const [width, columns] of [[360, 1], [768, 2], [1280, 3]]) {
            const page = await browser.newPage({ viewport: { width, height: 900 }, deviceScaleFactor: 1 });
            try {
                const calendar = new URL('/classrooms/?date=2027-03-10', address).href;
                const list = await page.goto(calendar);
                assert.equal(list.status(), 200);
                await assertLayout(page, width, columns);
                assert.equal(await page.getByLabel('Дата', { exact: true }).count(), 1);
                assert.equal(await page.getByLabel('Корпус', { exact: true }).count(), 1);
                const open = page.getByRole('link', { name: 'Открыть А-101' });
                assert.ok(await open.isVisible());
                await page.screenshot({path: path.join(screenshotDir, 'calendar-' + width + '.png'), fullPage: true});

                await page.keyboard.press('Tab');
                const skip = await focusInfo(page);
                assert.equal(skip.target, '#main');
                assert.equal(skip.visible, true);
                const seen = new Set();
                for (let i = 0; i < 24; i++) {
                    await page.keyboard.press('Tab');
                    const control = await focusInfo(page);
                    if (control.id === 'schedule-date' || control.id === 'building' || control.text === 'Показать') {
                        assert.equal(control.visible, true);
                        seen.add(control.id || control.text);
                    }
                    if (control.text === 'Открыть А-101') {
                        assert.equal(control.visible, true);
                        break;
                    }
                }
                assert.equal((await focusInfo(page)).text, 'Открыть А-101');
                assert.deepEqual(seen, new Set(['schedule-date', 'building', 'Показать']));
                const [card] = await Promise.all([
                    page.waitForResponse(response => new URL(response.url()).pathname === '/classrooms/1/'),
                    page.keyboard.press('Enter'),
                ]);
                assert.equal(card.status(), 200);
                await page.getByRole('heading', { name: 'Аудитория А-101', exact: true }).waitFor();
                await assertLayout(page, width, null);
                await page.screenshot({path: path.join(screenshotDir, 'detail-' + width + '.png'), fullPage: true});

                const back = page.getByRole('link', { name: 'К календарю', exact: true });
                assert.ok(await back.isVisible());
                let backFound = false;
                for (let i = 0; i < 8; i++) {
                    await page.keyboard.press('Tab');
                    const control = await focusInfo(page);
                    if (control.text === 'К календарю') {
                        assert.equal(control.visible, true);
                        backFound = true;
                        break;
                    }
                }
                assert.ok(backFound, 'The return link must be reachable by keyboard');
                await Promise.all([page.waitForURL(calendar), page.keyboard.press('Enter')]);
                console.log('PASS ' + width + ' px: ' + columns + ' columns, no horizontal overflow, keyboard links, 2 PNGs');
            } finally {
                await page.close();
            }
        }
        console.log('Browser: ' + browser.version());
    } finally {
        await browser.close();
    }
}

run().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

