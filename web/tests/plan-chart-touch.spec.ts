import {test,expect} from '@playwright/test';
import type {Locator,Page,TestInfo} from '@playwright/test';
import type {State} from '../src/types';

// The schedule chart as a fixed window: reading it with a finger, zooming it
// with two, and the rooms and keys the website's chart has.
test.use({hasTouch:true});

const QUARTER=900_000;

/** Synthetic two-day plan with two driven rooms. Nothing here is measured. */
async function plan(page:Page){
  await page.route('**/api/state',async route=>{
    const response=await route.fetch();const state:State=await response.json();
    const schedule=state.snapshot!.entries[0].schedule!,first=schedule.household[1];
    const start=Math.floor((Date.now()-2*3_600_000)/QUARTER)*QUARTER;
    schedule.timezone='Europe/Stockholm';
    schedule.devices=[{key:'aircon',name:'Lounge heat pump',category:'heating'},{key:'radiator',name:'Study radiator',category:'heating'}];
    schedule.temperatures=[{key:'pool',name:'Pool',target_c:30.5}];
    schedule.rooms=[{key:'lounge',name:'Lounge',device_keys:['aircon']},{key:'study',name:'Study',device_keys:['radiator']}];
    schedule.household=Array.from({length:192},(_,i)=>{const heat=i%24<10;return {...first,
      start:new Date(start+i*QUARTER).toISOString(),duration_hours:.25,binding:i<110,
      shadow_import_sek_per_kwh:1.4+Math.sin(i/14),shadow_export_sek_per_kwh:.6+Math.sin(i/14)/2,
      pv_w:0,base_w:900,device_loads_w:{aircon:heat?1000:0,radiator:i%32<6?600:0},load_w:900+(heat?1000:0),
      grid_import_w:900+(heat?1000:0),grid_export_w:0,battery_charge_w:0,battery_discharge_w:0,battery_soc:.4,ev_soc:.7,
      temperatures_c:{pool:31-i*.004},
      // The last hour has no forecast for the study: a gap, not a guess.
      room_temperatures_c:{lounge:20+Math.sin(i/12),study:i>=188?null:18.5+Math.cos(i/20)/2},
      room_comfort_min_c:{lounge:19,study:17},import_cost_sek:.4,export_revenue_sek:0};});
    schedule.execution=null;
    await route.fulfill({json:state});
  });
  await page.goto('./#plan');
  const chart=page.getByRole('img',{name:/Price, power flows, consumption, storage and temperature/});
  await expect(chart).toBeVisible();
  await chart.scrollIntoViewIfNeeded();
  return chart;
}

type Point={x:number;y:number};
/** Real touch input: the browser decides what scrolls, as it does on a phone. */
async function fingers(page:Page){
  const session=await page.context().newCDPSession(page);
  const send=(type:'touchStart'|'touchMove'|'touchEnd',points:Point[])=>session.send('Input.dispatchTouchEvent',
    {type,touchPoints:points.map((point,id)=>({x:Math.round(point.x),y:Math.round(point.y),id}))});
  /** Move every finger from its first point to its last in small steps, then lift them unless held. */
  const drag=async(paths:Point[][],hold=false)=>{
    await send('touchStart',paths.map(path=>path[0]));
    for(let leg=1;leg<paths[0].length;leg++)for(let step=1;step<=8;step++){
      await send('touchMove',paths.map(path=>({x:path[leg-1].x+(path[leg].x-path[leg-1].x)*step/8,y:path[leg-1].y+(path[leg].y-path[leg-1].y)*step/8})));
      await page.waitForTimeout(16);
    }
    if(!hold)await send('touchEnd',[]);
  };
  return {send,drag,tap:async(point:Point)=>{await send('touchStart',[point]);await send('touchEnd',[]);}};
}
const windowOf=async(chart:Locator)=>({from:Number(await chart.getAttribute('data-window-from')),to:Number(await chart.getAttribute('data-window-to'))});
const reading=(chart:Locator)=>chart.locator('[data-reading]').getAttribute('data-reading').then(Number);
/** A point inside the chart, by share of its width and height, in viewport pixels. */
const at=async(chart:Locator,x:number,y:number):Promise<Point>=>{const box=(await chart.boundingBox())!;return {x:box.x+box.width*x,y:box.y+box.height*y};};
const mobile=(info:TestInfo)=>info.project.name==='mobile';

test('the chart fits its card and names every series inside the window',async({page},info)=>{
  const chart=await plan(page);
  // No sideways scrolling anywhere: the chart is a window, not a strip.
  expect(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth)).toBe(false);
  const frame=page.locator('.pc-frame');
  expect(await frame.evaluate(node=>node.scrollWidth<=node.clientWidth)).toBe(true);
  // Drawn at its own width, so text is not scaled down on a phone.
  expect(await chart.evaluate((svg:SVGSVGElement)=>svg.viewBox.baseVal.width===Math.round(svg.getBoundingClientRect().width))).toBe(true);
  for(const title of ['Price','Power flows','Consumption','Storage','Temperature','Room temperature'])
    await expect(chart.getByText(title,{exact:true})).toBeVisible();
  for(const key of ['price:buy','price:sell','flow:2','load:aircon','load:radiator','base','soc:home','soc:car','temperature:pool','room:lounge','room:study'])
    await expect(chart.locator(`[data-key="${key}"]`)).toBeVisible();
  // A flow the plan never uses has no band and no key.
  await expect(chart.locator('[data-key="flow:0"]')).toHaveCount(0);
  await expect(chart.locator('[data-key="load:aircon"]')).toContainText(/Lounge heat pump\d+\.\d kWh/);
  // Every label is inside the window, not cut off beside it.
  const box=(await chart.boundingBox())!;
  for(const text of await chart.locator('text').all()){
    const label=(await text.boundingBox())!;
    expect(label.x,await text.textContent()??'').toBeGreaterThanOrEqual(box.x-1);
    expect(label.x+label.width,await text.textContent()??'').toBeLessThanOrEqual(box.x+box.width+1);
  }
  await chart.screenshot({path:`test-results/${info.project.name}-chart-window.png`});
});

test('room forecasts are drawn dashed over their comfort minimum and read in the tooltip',async({page})=>{
  const chart=await plan(page);
  await expect(chart.locator('[data-room]')).toHaveCount(2);
  await expect(chart.locator('[data-room="lounge"] [data-room-source="forecast"]')).toHaveAttribute('stroke-dasharray','6 3');
  await expect(chart.locator('[data-room="lounge"] [data-room-source="comfort"]')).toHaveAttribute('d',/^M/);
  // The study's missing hour is a gap at the end of its line, and its key reads the last forecast.
  await expect(chart.locator('[data-key="room:study"]')).toContainText(/Study\d+\.\d °C/);
  await chart.focus();await page.keyboard.press('ArrowRight');
  const tooltip=page.getByRole('tooltip');
  await expect(tooltip.locator('[data-readings="rooms"]')).toContainText(/Lounge\d+\.\d °C/);
  await expect(tooltip.locator('[data-readings="rooms"]')).toContainText('Study');
  // The table carries the same forecasts, with the gap left as a gap.
  await page.getByRole('button',{name:'Show data table'}).click();
  await expect(page.getByRole('columnheader',{name:'Lounge °C'})).toBeVisible();
  await expect(page.getByRole('table').first().locator('tbody tr').last().locator('td').last()).toHaveText('Unavailable');
});

test('a tap pins the reading and a finger dragged along the chart moves it',async({page},info)=>{
  test.skip(!mobile(info),'touch input');
  const chart=await plan(page);const touch=await fingers(page);const tooltip=page.getByRole('tooltip');
  await touch.tap(await at(chart,.5,.3));
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toHaveAttribute('data-pinned','');
  const tapped=await reading(chart);
  await expect(page.getByLabel('Selected interval')).toHaveValue(String(tapped));
  // It stays up with no finger on the screen.
  await page.waitForTimeout(900);
  await expect(tooltip).toBeVisible();
  const title=await tooltip.locator('.pc-tooltip-title span').textContent();

  await touch.drag([[await at(chart,.5,.3),await at(chart,.8,.32)]]);
  await expect.poll(()=>reading(chart)).toBeGreaterThan(tapped+20);
  await expect(tooltip.locator('.pc-tooltip-title span')).not.toHaveText(title!);
  await expect(tooltip).toBeVisible();
  // The interval the drag ended on is the one the inspector below now explains.
  await expect(page.getByLabel('Selected interval')).toHaveValue(String(await reading(chart)));
  // Reading along the chart is not zooming or moving it.
  await expect(chart).not.toHaveAttribute('data-window-from',/^$/);
  expect(await page.locator('.plan-chart').getAttribute('data-zoomed')).toBeNull();
  await page.screenshot({path:`test-results/${info.project.name}-chart-pinned.png`});

  // A second tap on the interval being read puts the reading away, and so does its close button.
  const column=(await chart.locator('[data-reading] line').first().boundingBox())!;
  await touch.tap({x:column.x,y:(await at(chart,.5,.3)).y});
  await expect(tooltip).toHaveCount(0);
  await touch.tap(await at(chart,.4,.3));
  await expect(tooltip).toBeVisible();
  await tooltip.getByRole('button',{name:'Close reading'}).tap();
  await expect(tooltip).toHaveCount(0);
});

test('a finger dragged along the pinned tooltip moves the reading and leaves the tooltip where it is',async({page},info)=>{
  test.skip(!mobile(info),'touch input');
  const chart=await plan(page);const touch=await fingers(page);const tooltip=page.getByRole('tooltip');
  await touch.tap(await at(chart,.75,.3));
  await expect(tooltip).toBeVisible();
  const before=await reading(chart),card=(await tooltip.boundingBox())!;
  const held={x:card.x+card.width/2,y:card.y+card.height/2};
  await touch.drag([[held,{x:held.x-60,y:held.y+4}]]);
  // Sixty pixels of travel is the same sixty pixels of plan as on the chart itself.
  const shown=await windowOf(chart),plot=(await chart.boundingBox())!.width-42;
  const expected=Math.round(60/plot*(shown.to-shown.from)/QUARTER);
  await expect.poll(()=>reading(chart)).toBeLessThan(before-expected+3);
  expect(await reading(chart)).toBeGreaterThan(before-expected-3);
  const after=(await tooltip.boundingBox())!;
  expect(Math.abs(after.x-card.x)).toBeLessThan(1);
  await touch.drag([[held,{x:held.x+90,y:held.y}]]);
  await expect.poll(()=>reading(chart)).toBeGreaterThan(before);
});

test('a pinch zooms time, two fingers move the window, and labels stay in place',async({page},info)=>{
  test.skip(!mobile(info),'touch input');
  const chart=await plan(page);const touch=await fingers(page);
  const whole=await windowOf(chart);
  const heading=(await chart.getByText('Power flows',{exact:true}).boundingBox())!;
  const key=(await chart.locator('[data-key="room:lounge"]').boundingBox())!;
  const a=await at(chart,.45,.3),b={x:(await at(chart,.65,.3)).x,y:a.y};
  // Spread two fingers to three times their distance, around their middle.
  await touch.drag([[a,{x:a.x-64,y:a.y}],[b,{x:b.x+64,y:b.y}]]);
  await expect(page.locator('.plan-chart')).toHaveAttribute('data-zoomed','true');
  const zoomed=await windowOf(chart);
  const ratio=(whole.to-whole.from)/(zoomed.to-zoomed.from);
  expect(ratio).toBeGreaterThan(2.5);expect(ratio).toBeLessThan(3.5);
  // Around the fingers: the middle of the window has barely moved.
  expect(Math.abs((zoomed.from+zoomed.to)/2-(whole.from+whole.to)/2-.05*(whole.to-whole.from))).toBeLessThan(.06*(whole.to-whole.from));
  await expect(page.getByText('16 h shown')).toBeVisible();
  // Headings, keys and the value axes have not moved, on the page or in the chart; only the data under them has.
  expect((await chart.getByText('Power flows',{exact:true}).boundingBox())!).toEqual(heading);
  expect((await chart.locator('[data-key="room:lounge"]').boundingBox())!).toEqual(key);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth)).toBe(false);
  // A screenshot of a chart taller than the screen scrolls the page; put it back under the fingers.
  const held=await page.evaluate(()=>scrollY);
  await chart.screenshot({path:`test-results/${info.project.name}-chart-zoomed.png`});
  await page.evaluate(y=>scrollTo(0,y),held);

  // Two fingers moved together, even straight down the page, move the window and leave its length alone.
  const scroll=await page.evaluate(()=>scrollY);
  await touch.drag([[a,{x:a.x-80,y:a.y+30}],[b,{x:b.x-80,y:b.y+30}]]);
  await expect.poll(async()=>(await windowOf(chart)).from).toBeGreaterThan(zoomed.from+QUARTER);
  const moved=await windowOf(chart);
  expect(Math.abs((moved.to-moved.from)-(zoomed.to-zoomed.from))).toBeLessThan(QUARTER);
  expect(await page.evaluate(()=>scrollY)).toBe(scroll);
  await expect(page.getByRole('tooltip')).toHaveCount(0);

  // One finger still only reads: the window stays where two fingers left it.
  await touch.drag([[a,{x:a.x+70,y:a.y}]]);
  await expect(page.getByRole('tooltip')).toBeVisible();
  expect(await windowOf(chart)).toEqual(moved);

  // Pinching back out past the whole plan stops at the whole plan.
  await touch.drag([[{x:a.x-64,y:a.y},{x:a.x+20,y:a.y}],[{x:b.x+64,y:b.y},{x:b.x-20,y:b.y}]]);
  await touch.drag([[{x:a.x-64,y:a.y},{x:a.x+20,y:a.y}],[{x:b.x+64,y:b.y},{x:b.x-20,y:b.y}]]);
  await expect.poll(()=>windowOf(chart)).toEqual(whole);
  expect(await page.locator('.plan-chart').getAttribute('data-zoomed')).toBeNull();
});

test('a finger moving down the chart scrolls the page and reads nothing',async({page},info)=>{
  test.skip(!mobile(info),'touch input');
  const chart=await plan(page);const touch=await fingers(page);
  const from=await at(chart,.5,.5),scroll=await page.evaluate(()=>scrollY);
  await touch.drag([[from,{x:from.x+6,y:from.y-160}]]);
  await expect.poll(()=>page.evaluate(()=>scrollY)).toBeGreaterThan(scroll+80);
  await expect(page.getByRole('tooltip')).toHaveCount(0);
});

test('zoom works without touch: buttons, keys, a trackpad pinch and dragging',async({page},info)=>{
  test.skip(mobile(info),'mouse input');
  const chart=await plan(page);const whole=await windowOf(chart);
  const zoom=page.getByRole('group',{name:'Zoom'});
  await expect(zoom.getByRole('button',{name:'Zoom out'})).toBeDisabled();
  await expect(zoom.getByRole('button',{name:'Show all'})).toBeDisabled();
  await expect(zoom).toContainText('48 h shown');
  await zoom.getByRole('button',{name:'Zoom in'}).click();
  await expect.poll(async()=>{const shown=await windowOf(chart);return (shown.to-shown.from)/(whole.to-whole.from);}).toBeCloseTo(.5,2);
  await chart.focus();await page.keyboard.press('+');
  await expect.poll(async()=>{const shown=await windowOf(chart);return (shown.to-shown.from)/(whole.to-whole.from);}).toBeCloseTo(.25,2);
  // Stepping with the arrow keys past the edge takes the window along.
  const before=await windowOf(chart);
  for(let i=0;i<60;i++)await page.keyboard.press('ArrowRight');
  await expect(page.getByRole('tooltip')).toBeVisible();
  expect((await windowOf(chart)).from).toBeGreaterThan(before.from);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('tooltip')).toHaveCount(0);
  // Dragging a zoomed window with the mouse moves it and selects nothing.
  const selected=await page.getByLabel('Selected interval').inputValue();
  const grab=await at(chart,.6,.3),held=await windowOf(chart);
  await page.mouse.move(grab.x,grab.y);await page.mouse.down();await page.mouse.move(grab.x-200,grab.y,{steps:5});await page.mouse.up();
  await expect.poll(async()=>(await windowOf(chart)).from).not.toBe(held.from);
  await expect(page.getByLabel('Selected interval')).toHaveValue(selected);
  // A trackpad pinch is a wheel with the control key held.
  await page.keyboard.down('Control');await page.mouse.wheel(0,-120);await page.keyboard.up('Control');
  await expect.poll(async()=>{const shown=await windowOf(chart);return shown.to-shown.from;}).toBeLessThan(.2*(whole.to-whole.from));
  await zoom.getByRole('button',{name:'Show all'}).click();
  await expect.poll(()=>windowOf(chart)).toEqual(whole);
  // Picking a day starts from that whole day.
  await zoom.getByRole('button',{name:'Zoom in'}).click();
  await page.getByRole('group',{name:'Days shown'}).getByRole('button').nth(1).click();
  expect(await page.locator('.plan-chart').getAttribute('data-zoomed')).toBeNull();
  await chart.screenshot({path:`test-results/${info.project.name}-chart-window-day.png`});
});
