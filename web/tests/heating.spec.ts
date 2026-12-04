import {expect, test} from '@playwright/test';

test('show equipment separately from an explicit room override', async ({page}) => {
  const room = 'device:living-room';
  const zone = {
    name: 'Living room', target_c:18, override_target_c: null as number | null, planned_target_c:18, applied_c: 20.5,
    equipment_states: {[room]: 'off'}, scheduled_heating: {[room]: false}, equipment_targets: {[room]: 20.5}, equipment_names: {[room]: 'Thermostat'},
    min_c: 5, max_c: 35, step: .5, expires_at: null as string | null,
    minutes: 60, controlling: true,
  };
  const controls = {zones: {[room]: zone}, loads: {ev: 'Car', pool: 'Pool'}, order: ['pool', 'ev']};
  const edits: unknown[] = [];
  await page.route('**/api/heating', async route => {
    if (route.request().method() === 'POST') {
      const edit = route.request().postDataJSON();
      edits.push(edit);
      if (edit.field === 'target') {
        zone.override_target_c = edit.value;
        zone.target_c = edit.value;
        zone.expires_at = new Date(Date.now() + 60 * 60000).toISOString();
      } else if (edit.field === 'minutes') {
        zone.expires_at = new Date(Date.now() + edit.value * 60000).toISOString();
      } else if (edit.field === 'resume') {
        zone.expires_at = null;
        zone.override_target_c = null;
        zone.target_c = zone.planned_target_c;
      } else if (edit.field === 'order') {
        controls.order = edit.value;
      }
    }
    await route.fulfill({json: controls});
  });
  await page.goto('./#controller');
  const temperature = page.getByRole('spinbutton', {name: 'Room temperature target (°C)'});
  await expect(temperature).toHaveValue('18');
  await expect(page.getByText('Thermostat thermostat setting: 20.5 °C (off)')).toBeVisible();
  await expect(page.getByText('Thermostat: Scheduled not to heat')).toBeVisible();
  await temperature.fill('22');
  await temperature.press('Enter');
  await expect(page.getByRole('spinbutton', {name: 'Remaining minutes'})).toHaveValue('60');
  await expect(temperature).toHaveValue('22');
  const remaining = page.getByRole('spinbutton', {name: 'Remaining minutes'});
  await remaining.fill('25');
  await remaining.press('Enter');
  await expect(remaining).toHaveValue('25');
  await page.getByRole('button', {name: 'Move Car earlier'}).click();
  await expect(page.getByRole('button', {name: 'Move Car earlier'})).toBeDisabled();
  await page.getByRole('button', {name: 'Return to plan'}).click();
  await expect(temperature).toHaveValue('18');
  await expect(page.getByRole('spinbutton', {name: 'Override duration (minutes)'})).toHaveValue('60');
  expect(edits).toEqual([
    {owner: room, field: 'target', value: 22},
    {owner: room, field: 'minutes', value: 25},
    {owner: null, field: 'order', value: ['ev', 'pool']},
    {owner: room, field: 'resume', value: null},
  ]);
});

test('a relay room accepts a setpoint while following an on/off plan', async ({page}) => {
  const room = 'room:bathroom';
  const zone = {name: 'Bathroom', target_c:18, planned_target_c:18, applied_c: null, override_target_c: null as number | null,
    equipment_states: {'device:wall-heater': 'off'}, scheduled_heating: {'device:wall-heater': false}, equipment_targets: {}, equipment_names: {'device:wall-heater': 'Wall heater'},
    min_c: null, max_c: null, step: .1, expires_at: null as string | null, minutes: 60,
    controlling: true, relay_states: {'device:wall-heater': 'off'}};
  await page.route('**/api/heating', async route => {
    if (route.request().method() === 'POST') {
      const edit = route.request().postDataJSON();
      expect(edit).toEqual({owner: room, field: 'target', value: 22});
      zone.override_target_c = edit.value;
        zone.target_c = edit.value;
      zone.expires_at = new Date(Date.now() + 3600000).toISOString();
    }
    await route.fulfill({json: {zones: {[room]: zone}, loads: {}, order: []}});
  });
  await page.goto('./#controller');
  const temperature = page.getByRole('spinbutton', {name: 'Room temperature target (°C)'});
  await expect(temperature).toHaveValue('18');
  await expect(page.getByText('The scheduled room temperature is maintained', {exact: false})).toBeVisible();
  await temperature.fill('22');
  await temperature.press('Enter');
  await expect(temperature).toHaveValue('22');
});

test('a mixed room shows distinct equipment facts with one shared override', async ({page}) => {
  await page.route('**/api/heating', route => route.fulfill({json: {zones: {'room:bathroom': {
    name: 'Bathroom', target_c:22, planned_target_c:18, override_target_c: 22, applied_c: 20,
    equipment_states: {floor: 'heat', towel: 'off'}, scheduled_heating: {floor: true, towel: false}, equipment_names: {floor: 'Floor', towel: 'Towel rack'},
    equipment_targets: {floor: 20}, relay_states: {towel: 'off'},
    min_c: 5, max_c: 35, step: .1, expires_at: new Date(Date.now() + 3600000).toISOString(),
    minutes: 60, controlling: true,
  }}, loads: {}, order: []}}));
  await page.goto('./#controller');
  await expect(page.getByRole('spinbutton', {name: 'Room temperature target (°C)'})).toHaveValue('22');
  await expect(page.getByText('Floor thermostat setting: 20 °C (heat)')).toBeVisible();
  await expect(page.getByText('Towel rack relay: off')).toBeVisible();
  await expect(page.getByText('Floor: Scheduled to heat')).toBeVisible();
  await expect(page.getByText('Towel rack: Scheduled not to heat')).toBeVisible();
});
