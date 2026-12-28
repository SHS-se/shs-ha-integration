import {expect, test} from '@playwright/test';

const [mine, other] = ['notify.synthetic_phone', 'notify.synthetic_other_phone'];
const phones = [{entity_id: mine, name: 'My phone', domain: 'notify', phone: true},
  {entity_id: other, name: 'Other phone', domain: 'notify', phone: true},
  {entity_id: 'notify.synthetic_service', name: 'Some service', domain: 'notify'}];
const car = () => ({key: '$ev', name: 'Synthetic vehicle', system: 'ev', category: 'ev_charging',
  included: true, planned: true, mapping: {}, fields: [], planning_fields: [], mapping_status: 'ready', permission: {enabled: false},
  system_fields: [{key: 'ev_location_entity', label: 'Vehicle location', kind: 'entity', domains: ['device_tracker'], help: '', required: false}]});

test('chooses the phones for each notification separately', async ({page}) => {
  const saves: Record<string, unknown>[] = [];
  const configuration: Record<string, unknown> = {ev_location_entity: 'device_tracker.synthetic_vehicle'};
  await page.route('**/api/configuration/get', async route => {
    const data = await (await route.fetch()).json();
    Object.assign(data.configuration, configuration);
    data.entities = phones;
    data.devices = [car()];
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
  const box = (notice: string, phone: string) => editor.getByRole('group', {name: notice}).getByRole('checkbox', {name: phone, exact: true});
  await expect(editor.getByRole('checkbox')).toHaveCount(6);
  await expect(editor.getByRole('group', {name: 'Plug in the car'})).toContainText('at home and not plugged in');
  await expect(editor.getByRole('group', {name: 'Plug in the car'})).not.toContainText('SHS cannot send this');
  await box('Heat pump protection', 'My phone').check();
  await box('Heat pump protection', 'Other phone').check();
  await box('Plug in the car', 'My phone').check();
  await box('Planning has stopped', 'My phone').check();
  await expect(box('Planning has stopped', 'My phone')).toBeFocused();
  await expect(box('Plug in the car', 'Other phone')).not.toBeChecked();
  if (process.env.SHOT) await page.screenshot({path: process.env.SHOT + test.info().project.name + '.png', fullPage: true});
  await editor.getByRole('button', {name: 'Save changes', exact: true}).click();
  await expect.poll(() => saves).toEqual([{notify_phones_heat_pump_protection: [other, mine], notify_phones_car_plug: [mine], notify_phones_planning_failed: [mine]}]);

  await page.reload();
  await open();
  await expect(box('Heat pump protection', 'Other phone')).toBeChecked();
  await box('Heat pump protection', 'Other phone').uncheck();
  await box('Plug in the car', 'My phone').uncheck();
  await editor.getByRole('button', {name: 'Save changes', exact: true}).click();
  await expect.poll(() => saves[1]).toEqual({notify_phones_heat_pump_protection: [mine], notify_phones_car_plug: null});
});

test('links to the car setting that the plug-in reminder needs', async ({page}) => {
  await page.route('**/api/configuration/get', async route => {
    const data = await (await route.fetch()).json();
    data.entities = phones;
    data.devices = [car()];
    await route.fulfill({json: data});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Notifications', exact: true}).click();
  await editor.getByRole('button', {name: 'Add vehicle location', exact: true}).click();
  await expect(editor.getByRole('combobox', {name: 'Vehicle location', exact: true})).toBeFocused();
});
