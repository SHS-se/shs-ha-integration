import {expect, test} from '@playwright/test';

test('chooses which push notifications to get and which phones receive them', async ({page}) => {
  const [mine, other] = ['notify.synthetic_phone', 'notify.synthetic_other_phone'];
  const saves: Record<string, unknown>[] = [];
  const configuration: Record<string, unknown> = {};
  await page.route('**/api/configuration/get', async route => {
    const data = await (await route.fetch()).json();
    expect(data.configuration.notify_heat_pump_protection).toBe(true);
    Object.assign(data.configuration, configuration);
    data.entities = [{entity_id: mine, name: 'My phone', domain: 'notify', phone: true},
      {entity_id: other, name: 'Other phone', domain: 'notify', phone: true},
      {entity_id: 'notify.synthetic_service', name: 'Some service', domain: 'notify'}];
    await route.fulfill({json: data});
  });
  await page.route('**/api/configuration/save', async route => {
    const body = route.request().postDataJSON();
    saves.push(body.configuration);
    Object.assign(configuration, body.configuration);
    await route.fulfill({json: {}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  const open = () => editor.getByRole('button', {name: 'Notifications', exact: true}).click();
  await expect(editor.getByRole('button', {name: 'Notifications', exact: true})).toBeInViewport({ratio: 1});
  await open();
  const protection = editor.getByRole('checkbox', {name: /^Heat pump protection/});
  const phone = editor.getByRole('checkbox', {name: 'My phone', exact: true});
  await expect(protection).toBeChecked();
  await expect(editor).toContainText('stops starting a heat pump');
  await expect(editor.getByRole('checkbox')).toHaveCount(3);
  await expect(editor).toContainText('No phone is chosen');
  await phone.check();
  await expect(editor).not.toContainText('No phone is chosen');
  if (process.env.SHOT) await page.screenshot({path: process.env.SHOT + test.info().project.name + '.png', fullPage: true});
  await editor.getByRole('button', {name: 'Save changes', exact: true}).click();
  await expect.poll(() => saves).toEqual([{notification_entities: [mine]}]);

  await page.reload();
  await open();
  await expect(phone).toBeChecked();
  await expect(editor.getByRole('checkbox', {name: 'Other phone', exact: true})).not.toBeChecked();
  await protection.uncheck();
  await phone.uncheck();
  await editor.getByRole('button', {name: 'Save changes', exact: true}).click();
  await expect.poll(() => saves[1]).toEqual({notify_heat_pump_protection: false, notification_entities: null});
});
