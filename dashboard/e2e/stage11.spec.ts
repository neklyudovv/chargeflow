import { test, expect } from '@playwright/test';

test('connects to analytics, changes filters and exports without retaining credentials', async ({ page }) => {
  await page.goto('/');
  await page.getByLabel('API key or token').fill(process.env.DASHBOARD_TEST_TOKEN || 'fixture');
  await page.getByLabel('Organization ID').fill(process.env.DASHBOARD_TEST_ORG || '11');
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Billing analytics' })).toBeVisible();
  await expect(page.getByText('Monthly recurring revenue', { exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: 'Currency', exact: true }).selectOption('EUR');
  await expect(page.getByText('Monthly recurring revenue', { exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: 'Currency', exact: true }).selectOption('USD');
  await page.getByLabel('From', { exact: true }).fill('2026-01-01');
  await page.getByLabel('To', { exact: true }).fill('2026-02-01');
  await page.getByRole('button', { name: 'Apply filters', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Cohort retention' })).toBeVisible();
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Export CSV', exact: true }).click();
  expect((await download).suggestedFilename()).toMatch(/\.csv$/);
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  await page.getByRole('button', { name: 'Disconnect', exact: true }).click();
  await expect(page.getByLabel('API key or token')).toBeVisible();
});
