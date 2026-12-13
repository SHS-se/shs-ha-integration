import {expect, test} from '@playwright/test';

// Synthetic room and sensors: the room's further thermometers in its settings.
test('adds, redates and removes a further thermometer and says what each source is doing', async ({page}) => {
  const probe = 'sensor.synthetic_hall_temperature';
  const alarm = 'sensor.synthetic_hall_alarm_temperature';
  const second = 'sensor.synthetic_hall_second_temperature';
  const sensor = (entity_id: string, name: string, area_id = 'hall', more = {}) =>
    ({entity_id, name, domain: 'sensor', area_id, device_class: 'temperature', state_class: 'measurement', unit: '°C', ...more});
  let data: Record<string, unknown>;
  const requests: Record<string, unknown>[] = [];
  let more: Record<string, unknown>[] = [];
  const thermometers = () => ({hall: {entries: [{name: 'Hall probe', from: null, present: true}], moved_to: null, moved_at: null,
    ...(more.length ? {more, own: {state: 'measuring', step_c: 0.5}, reading: {at: '2026-03-10T10:00:00+00:00', value: 19.4, reason: null}} : {})}});
  await page.route('**/api/configuration/get', async route => {
    if (!data) {
      const base = await (await route.fetch()).json();
      data = {...base, rooms: {hall: 'Hall', office: 'Office'}, devices: [],
        entities: [sensor(probe, 'Hall probe', 'hall', {device_id: 'device-probe'}),
          sensor(alarm, 'Hall smoke alarm', 'hall', {device_id: 'device-alarm'}), sensor(second, 'Hall second sensor'),
          // The probe's own chip temperature, under the probe's own name, and a plug's internal temperature.
          sensor('sensor.synthetic_hall_device_temperature', 'Hall probe', 'hall', {device_id: 'device-probe', diagnostic: true}),
          sensor('sensor.synthetic_hall_humidity_temperature', 'Hall probe', 'hall', {device_id: 'device-probe'}),
          sensor('sensor.synthetic_hall_plug_temperature', 'Hall plug', 'hall', {device_id: 'device-plug', diagnostic: true}),
          sensor('sensor.synthetic_office_temperature', 'Office probe', 'office')],
        configuration: {...base.configuration, rooms: {hall: {temperature_entity_id: probe}}}};
    }
    await route.fulfill({json: {...data, room_thermometers: thermometers()}});
  });
  await page.route('**/api/configuration/*_room_group_thermometer', async route => {
    const body = {...route.request().postDataJSON(), action: new URL(route.request().url()).pathname.split('/').pop()};
    requests.push(body);
    if (body.action === 'add_room_group_thermometer' && body.entity_id === second) {
      await route.fulfill({status: 409, json: {message: 'Not saved', field_errors: {room_group_thermometer: ['Choose a Celsius temperature sensor in this room with recorder statistics.']}}});
      return;
    }
    if (body.action === 'add_room_group_thermometer') {
      more = [{entity_id: alarm, name: 'Hall smoke alarm', from: '2026-03-01T08:00:00.000Z',
        state: 'ready', step_c: 1, offset_c: -0.4, spread_c: 0.3, hours: 168}];
    } else if (body.action === 'redate_room_group_thermometer') {
      more = [{...more[0], from: body.since, state: 'stuck'}];
    } else {
      more = [];
    }
    await route.fulfill({json: {...data, room_thermometers: thermometers()}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Rooms', exact: true}).click();
  await editor.getByRole('button', {name: 'Hall', exact: true}).click();
  const group = editor.locator('.thermometer-group');
  await expect(group.getByRole('heading', {name: 'More thermometers in this room'})).toBeVisible();
  await expect(group.getByText('such as the one in a smoke alarm')).toBeVisible();

  // Only the room's other thermometers are offered: not its probe, not another room's, not another
  // reading from the probe's own device, and not a device's internal temperature. Each is named with its entity.
  const picker = group.getByRole('combobox', {name: 'Add a thermometer'});
  const offered = [`Hall smoke alarm · ${alarm}`, `Hall second sensor · ${second}`];
  await expect(picker.locator('option')).toHaveText(['Choose a sensor', ...offered]);
  await group.getByRole('button', {name: 'Add thermometer'}).click();
  await expect(group.getByRole('alert')).toHaveText('Choose a sensor to add.');
  expect(requests).toHaveLength(0);
  await picker.selectOption(second);
  await group.getByRole('button', {name: 'Add thermometer'}).click();
  await expect(group.getByRole('alert')).toHaveText('Choose a Celsius temperature sensor in this room with recorder statistics.');
  await picker.selectOption(alarm);
  await group.getByRole('button', {name: 'Add thermometer'}).click();
  await expect(group.getByRole('listitem')).toHaveCount(1);
  expect(requests.at(-1)).toMatchObject({action: 'add_room_group_thermometer', room_key: 'hall', entity_id: alarm});
  const member = group.getByRole('listitem');
  await expect(member.getByText('Hall smoke alarm')).toBeVisible();
  await expect(member.locator('[data-group-entity]')).toHaveText(alarm);
  await expect(member.locator('[data-group-state]')).toHaveText(
    'Checks the probe, and takes over if the probe stops. Reads 0.4 °C lower than the probe, which is allowed for. Reports in steps of about 1.0 °C.');
  await expect(picker.locator('option')).toHaveText(['Choose a sensor', offered[1]]);

  // The time it has really been in the room.
  await member.getByLabel('In this room since').fill('2026-02-01T09:30');
  await member.getByRole('button', {name: 'Save date'}).click();
  await expect(member.locator('[data-group-state]')).toContainText('Has stopped changing.');
  expect(requests.at(-1)).toMatchObject({action: 'redate_room_group_thermometer', room_key: 'hall', index: 0});
  expect(new Date(String(requests.at(-1)!.since)).getTime()).toBe(new Date('2026-02-01T09:30').getTime());

  await member.getByRole('button', {name: 'Remove'}).click();
  await expect(group.getByRole('listitem')).toHaveCount(0);
  expect(requests.at(-1)).toMatchObject({action: 'remove_room_group_thermometer', room_key: 'hall', index: 0});
  await expect(picker.locator('option')).toHaveText(['Choose a sensor', ...offered]);

  // A room without a probe has nothing to check further thermometers against.
  await editor.getByRole('button', {name: 'Office', exact: true}).click();
  await expect(editor.locator('.thermometer-group')).toHaveCount(0);
});

test('says when a thermometer is not following the room', async ({page}) => {
  const probe = 'sensor.synthetic_hall_temperature';
  await page.route('**/api/configuration/get', async route => {
    const base = await (await route.fetch()).json();
    await route.fulfill({json: {...base, rooms: {hall: 'Hall'}, devices: [],
      entities: [{entity_id: probe, name: 'Hall probe', domain: 'sensor', area_id: 'hall', device_class: 'temperature', state_class: 'measurement', unit: '°C'}],
      configuration: {...base.configuration, rooms: {hall: {temperature_entity_id: probe}}},
      room_thermometers: {hall: {entries: [{name: 'Hall probe', from: null, present: true}], moved_to: null, moved_at: null,
        more: [{entity_id: 'sensor.synthetic_floor', name: 'Hall floor sensor', from: '2026-03-01T08:00:00.000Z', state: 'lagging', step_c: 0.5, offset_c: 0, spread_c: 0.3, hours: 168}],
        own: {state: 'measuring', step_c: 0.1}, reading: {at: '2026-03-10T10:00:00+00:00', value: 19.4, reason: null}}}}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Rooms', exact: true}).click();
  await expect(editor.locator('.thermometer-group [data-group-state]')).toHaveText(
    "Not following the room: it still shows one temperature while the room's other thermometers have moved on. " +
    'Its readings are left out while that lasts. Reads the same as the probe. Reports in steps of about 0.5 °C.');
});

test('says when none of a room\'s thermometers gives a usable reading', async ({page}) => {
  const probe = 'sensor.synthetic_hall_temperature';
  await page.route('**/api/configuration/get', async route => {
    const base = await (await route.fetch()).json();
    await route.fulfill({json: {...base, rooms: {hall: 'Hall'}, devices: [],
      entities: [{entity_id: probe, name: 'Hall probe', domain: 'sensor', area_id: 'hall', device_class: 'temperature', state_class: 'measurement', unit: '°C'}],
      configuration: {...base.configuration, rooms: {hall: {temperature_entity_id: probe}}},
      room_thermometers: {hall: {entries: [{name: 'Hall probe', from: null, present: true}], moved_to: null, moved_at: null,
        more: [{entity_id: 'sensor.synthetic_ceiling', name: 'Hall ceiling sensor', from: '2026-03-01T08:00:00.000Z', state: 'watching', step_c: 1, offset_c: 0.2, spread_c: 2.9, hours: 168}],
        own: {state: 'stuck', step_c: 0.5}, reading: {at: '2026-03-10T10:00:00+00:00', value: null, reason: 'no_source'}}}}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Rooms', exact: true}).click();
  const group = editor.locator('.thermometer-group');
  await expect(group.locator('[data-group-trouble]')).toHaveText(
    "None of the room's thermometers is giving a usable reading, so no temperature is recorded for the room.");
  await expect(group.locator('[data-group-own]')).toContainText('The probe has stopped changing.');
  await expect(group.locator('[data-group-state]')).toHaveText(
    'Only checks whether the probe has stopped. It strays 2.9 °C from the probe, too far to stand in for it. Reports in steps of about 1.0 °C.');
  await expect(group.getByText('Every other room thermometer Home Assistant has in this room is already listed.')).toBeVisible();
});

test('a heater offers the room\'s further thermometers under Add a setting', async ({page}) => {
  const probe = 'sensor.synthetic_guest_temperature';
  const alarm = 'sensor.synthetic_guest_alarm_temperature';
  const sensor = (entity_id: string, name: string) =>
    ({entity_id, name, domain: 'sensor', area_id: 'guest_room', device_class: 'temperature', state_class: 'measurement', unit: '°C'});
  const room = 'guest_room';
  const heater = 'sensor.synthetic_guest_heater_energy';
  const mapping = {room_area_id: room, control_type: 'setpoint', actuator_entity_ids: ['climate.synthetic_guest_heater'], temperature_entity_id: probe};
  await page.route('**/api/configuration/get', async route => {
    const base = await (await route.fetch()).json();
    await route.fulfill({json: {...base, rooms: {[room]: 'Guest Room'},
      devices: [{key: heater, name: 'Guest bedroom heater', statistic_id: heater, category: 'heating', control_type: 'setpoint',
        load_type: 'fixed_full_load', room_name: 'Guest Room', included: true, planned: true, mapping_status: 'ready', mapping,
        fields: [
          {key: 'actuator_entity_ids', label: 'Control entity', kind: 'entities', required: true, domains: ['climate'], max_items: 1},
          {key: 'temperature_entity_id', label: 'Room temperature', kind: 'entity', required: true, domains: ['sensor', 'climate']},
          {key: 'setpoint_entity_id', label: 'Temperature target', kind: 'entity', domains: ['input_number']}],
        meter_room: {meters: [heater], area_id: room, editable: false}}],
      entities: [sensor(probe, 'Guest probe'), sensor(alarm, 'Guest smoke alarm')],
      configuration: {...base.configuration, rooms: {[room]: {temperature_entity_id: probe}},
        device_control_mappings: {[heater]: mapping}},
      room_thermometers: {[room]: {entries: [{name: 'Guest probe', from: null, present: true}], moved_to: null, moved_at: null}}}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Devices', exact: true}).click();
  const card = editor.locator('details.device-card').filter({hasText: 'Guest bedroom heater'});
  if (await card.getAttribute('open') === null) await card.locator('summary').first().click();
  await card.locator('summary').filter({hasText: 'Add a setting'}).click();
  await card.getByRole('button', {name: 'Add another room thermometer'}).click();
  const group = editor.locator('.thermometer-group');
  await expect(group.getByRole('heading', {name: 'More thermometers in this room'})).toBeVisible();
  const picker = group.getByRole('combobox', {name: 'Add a thermometer'});
  await expect(picker).toBeFocused();
  await expect(picker.locator('option')).toHaveText(['Choose a sensor', `Guest smoke alarm · ${alarm}`]);
});

test('a room\'s probe picker names each sensor and leaves out a device\'s internal temperature', async ({page}) => {
  const probe = 'sensor.synthetic_store_temperature';
  const chip = 'sensor.synthetic_store_device_temperature';
  const sensor = (entity_id: string, more = {}) => ({entity_id, name: 'Store TH Temperature', domain: 'sensor', area_id: 'store',
    device_class: 'temperature', state_class: 'measurement', unit: '°C', device_id: 'device-store', ...more});
  let current: string | null = null;
  await page.route('**/api/configuration/get', async route => {
    const base = await (await route.fetch()).json();
    await route.fulfill({json: {...base, rooms: {store: 'Store'}, devices: [],
      entities: [sensor(probe), sensor(chip, {diagnostic: true})],
      configuration: {...base.configuration, rooms: current ? {store: {temperature_entity_id: current}} : {}}}});
  });
  await page.goto('./#settings');
  const editor = page.locator('shs-configuration-editor');
  await editor.getByRole('button', {name: 'Rooms', exact: true}).click();
  const picker = editor.getByRole('combobox', {name: 'Room temperature probe'});
  // Two sensors share a name in Home Assistant; only the one that measures the room is offered.
  await expect(picker.locator('option')).toHaveText(['No probe', `Store TH Temperature · ${probe}`]);
  // A probe already set to the chip temperature is shown for what it is, so it can be changed.
  current = chip;
  await page.reload();
  await editor.getByRole('button', {name: 'Rooms', exact: true}).click();
  await expect(picker.locator('option')).toHaveText(['No probe', `Store TH Temperature · ${probe}`,
    `Store TH Temperature · ${chip} · Device's internal temperature`]);
  await expect(picker).toHaveValue(chip);
});
