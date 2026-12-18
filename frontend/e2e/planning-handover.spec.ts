import { test, expect } from '@playwright/test'
import { execFile } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { promisify } from 'node:util'

test('Plan Baselines compares a saved round with the current plan', async ({ page }) => {
  await promisify(execFile)('uv', [
    '--directory', '../backend', 'run', '--frozen', '--no-dev', 'python',
    '-m', 'tests.e2e_server', 'reset',
  ])
  const { owned, start, end } = JSON.parse(await readFile('.e2e-state.json', 'utf8')) as {
    owned: string; start: string; end: string
  }
  await page.addInitScript(() => localStorage.setItem('user-preferences', JSON.stringify({
    locale: 'en', colorScheme: 'light', navCollapsed: false,
  })))
  await page.goto('/login')
  await page.getByLabel(/^Email/).fill('admin@example.test')
  await page.getByLabel(/^Password/).fill('browser-tests-only')
  const response = page.waitForResponse(r => r.url().endsWith('/api/auth/login') && r.request().method() === 'POST')
  await page.getByRole('button', { name: 'Sign In', exact: true }).click()
  const login = await response
  expect(login.ok()).toBeTruthy()
  const { access_token } = await login.json() as { access_token: string }
  const headers = { Authorization: 'Bearer ' + access_token }
  await expect(page).toHaveURL('/')
  const projectPath = '/api/projects/' + owned
  const packages = await page.request.get(projectPath + '/work-packages', { headers })
  expect(packages.ok()).toBeTruthy()
  const { items: jobs } = await packages.json() as { items: { id: string; name: string }[] }
  const job = jobs.find(row => row.name === 'Owned package')
  expect(job).toBeDefined()
  expect((await page.request.put(projectPath, { headers, data: { committed_delivery_date: end } })).ok()).toBeTruthy()

  const people = await page.request.get('/api/resources/personal', { headers })
  expect(people.ok()).toBeTruthy()
  const { items: resources } = await people.json() as { items: { id: string; name: string }[] }
  const person = resources.find(row => row.name === 'Browser Person')
  expect(person).toBeDefined()
  const second = jobs.find(row => row.name === 'Second package')
  expect(second).toBeDefined()
  const booking = {
    resource_id: person!.id, resource_type: 'personal', start_date: start, end_date: start,
    allocation_percent: 100,
  }
  const firstBooking = await page.request.post('/api/assignments', {
    headers, data: { ...booking, work_package_id: job!.id },
  })
  expect(firstBooking.ok(), await firstBooking.text()).toBeTruthy()
  const { assignment } = await firstBooking.json() as { assignment: { id: string } }
  const secondBooking = await page.request.post('/api/assignments', {
    headers, data: { ...booking, work_package_id: second!.id },
  })
  expect(secondBooking.ok(), await secondBooking.text()).toBeTruthy()

  await page.getByRole('navigation').getByText('Baselines', { exact: true }).click()
  await page.getByRole('button', { name: 'Freeze plan', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel(/^Name/).fill('Round A')
  await dialog.getByRole('button', { name: 'Freeze plan', exact: true }).click()
  const baseline = page.getByRole('row', { name: /Round A/ })
  await expect(baseline).toBeVisible()

  expect((await page.request.delete('/api/assignments/' + assignment.id, { headers })).ok()).toBeTruthy()
  const tomorrow = new Date(Date.parse(end) + 86_400_000).toISOString().slice(0, 10)
  const laterStart = new Date(Date.parse(start) + 86_400_000).toISOString().slice(0, 10)
  expect((await page.request.put(projectPath, { headers, data: { end_date: tomorrow } })).ok()).toBeTruthy()
  expect((await page.request.put(projectPath + '/work-packages/' + job!.id, {
    headers, data: { start_date: laterStart },
  })).ok()).toBeTruthy()

  await baseline.getByRole('button', { name: 'Compare', exact: true }).click()
  const handover = page.getByRole('region', { name: 'What changed since the planning round?' })
  await expect(handover).toBeVisible()
  await expect(handover.getByText('Owned project', { exact: true })).toBeVisible()
  await expect(handover.getByText('Owned package', { exact: true })).toBeVisible()
  await expect(handover.getByText('Browser Person', { exact: true })).toBeVisible()
})
