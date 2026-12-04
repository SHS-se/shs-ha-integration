import {expect, test} from '@playwright/test';

// Synthetic room and sensors: an optional humidity sensor kept with the room's settings.
test('a heater offers the room\'s humidity sensor under Add a setting, and the room saves it', async ({page}) => {
  const room = 'guest_room';
  const probe = 'sensor.synthetic_guest_temperature';
  const humidity = 'sensor.synthetic_guest_humidity';
  const heater = 'sensor.synthetic_guest_heater_energy';
  const mapping = {room_area_id: room, control_type: 'setpoint', actuator_entity_ids: ['climate.synthetic_guest_heater'], temperature_entity_id: probe};
  const entity = (entity_id: string, name: string, more: Record<string, unknown>) =>
    ({entity_id, name, domain: 'sensor', area_id: room, state_class: 'measurement', ...more});
  let saved: Record<string, unknown> = {temperature_entity_id: probe};
  const requests: Record<string, unknown>[] = [];
  let base: Record<string, any>;
  const view = () => ({...base, rooms: {[room]: 'Guest Room', hall: 'Hall'},
    devices: [{key: heater, name: 'Guest bedroom heater', statistic_id: heater, category: 'heating', control_type: 'setpoint',
      load_type: 'fixed_full_load', room_name: 'Guest Room', included: true, planned: true, mapping_status: 'ready', mapping,
      fields: [
        {key: 'actuator_entity_ids', label: 'Control entity', kind: 'entities', required: true, domains: ['climate'], max_items: 1},
        {key: 'temperature_entity_id', label: 'Room temperature', kind: 'entity', required: true, domains: ['sensor', 'climate']},
        {key: 'setpoint_entity_id', label: 'Temperature target', kind: 'entity', domains: ['input_number']}],
      meter_room: {meters: [heater], area_id: room, editable: false}}],
    entities: [
      entity(probe, 'Guest probe', {device_class: 'temperature', unit: '°C'}),
      entity(humidity, 'Guest humidity', {device_class: 'humidity', unit: '%'}),
      // Not offered: a humidity sensor in another room, and one without statistics.
      entity('sensor.synthetic_hall_humidity', 'Hall humidity', {device_class: 'humidity', unit: '%', area_id: 'hall'}),
      entity('sensor.synthetic_guest_humidity_raw', 'Guest humidity raw', {device_class: 'humidity', unit: '%', state_class: null})],
    configuration: {...base.configuration, rooms: {[room]: saved}, device_control_mappings: {[heater]: mapping}},
    room_thermometers: {[room]: {entries: [{name: 'Guest probe', from: null, present: true}], moved_to: null, moved_at: null}}});
  await page.route('**/api/configuration/get', async route => {
    base ??= await (await route.fetch()).json();
    await route.fulfill({json: view()});
  });
  await page.route('**/api/configuration/save_room_humidity', async route => {
    const body = route.request().postDataJSON();
    requests.push(body);
    const {humidity_entity_id: _, ...rest} = saved;
    saved = body.humidity_entity_id ? {...rest, humidity_entity_id: body.humidity_entity_id} : rest;
    await route.fulfill({json: view()});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Devices', exact: true}).click();
  const card = editor.locator('details.device-card').filter({hasText: 'Guest bedroom heater'});
  if (await card.getAttribute('open') === null) await card.locator('summary').first().click();
  await card.locator('summary').filter({hasText: 'Add a setting'}).click();
  await card.getByRole('button', {name: 'Add room humidity sensor'}).click();

  const panel = editor.locator(`[data-room-humidity-panel="${room}"]`);
  await expect(panel.getByRole('heading', {name: 'Humidity'})).toBeVisible();
  await expect(panel.getByText('Optional.')).toBeVisible();
  const picker = panel.getByRole('combobox', {name: 'Room humidity sensor'});
  await expect(picker).toBeFocused();
  await expect(picker.locator('option')).toHaveText(['No humidity sensor', `Guest humidity · ${humidity}`]);
  const save = panel.getByRole('button', {name: 'Save humidity sensor'});
  await expect(save).toBeDisabled();
  await picker.selectOption(humidity);
  await save.click();
  await expect(save).toBeDisabled();
  expect(requests.at(-1)).toMatchObject({room_key: room, humidity_entity_id: humidity});
  expect(saved).toEqual({temperature_entity_id: probe, humidity_entity_id: humidity});
  await expect(picker).toHaveValue(humidity);

  // Once set, the heater offers to change it rather than add one.
  await editor.getByRole('button', {name: 'Devices', exact: true}).click();
  if (await card.getAttribute('open') === null) await card.locator('summary').first().click();
  const more = card.locator('summary').filter({hasText: 'Add a setting'});
  if (await more.locator('xpath=..').getAttribute('open') === null) await more.click();
  await expect(card.getByRole('button', {name: 'Change room humidity sensor'})).toBeVisible();
  await card.getByRole('button', {name: 'Change room humidity sensor'}).click();

  // Removing it keeps the room's thermometer.
  await picker.selectOption('');
  await save.click();
  expect(requests.at(-1)).toMatchObject({room_key: room, humidity_entity_id: ''});
  expect(saved).toEqual({temperature_entity_id: probe});
});
