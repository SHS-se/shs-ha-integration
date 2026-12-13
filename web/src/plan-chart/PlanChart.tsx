// One chart, a stack of panels, one shared time axis.
//
// The app's counterpart of the website's EnergyChart: the same hand-drawn SVG,
// the same panels in the same order, the same palette and the same tooltip,
// over the plan horizon only. Each quantity gets its own strip and its own
// axis, stacked over the same intervals, so reading a moment in time is reading
// a column: what it cost, where the power came from, what used it, what was
// left in store, and how warm the pool and the rooms are expected to be.
//
// The chart is a fixed window onto the plan, drawn at the width it is given, so
// its text is the same size on a phone as on a desk. Looking closer zooms time
// and nothing else (view-window.ts): headings, keys and value axes stay where
// they are, inside the window, and only the plotted data moves under them.
//
// The geometry, price, power flow and consumption ordering modules are shared
// with the website. Only the chart's wire types come from the rest of the app.

import {useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import type {KeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode} from 'react';
import {
  linearScale, midpointBandPath, midpointLinePath, niceTicks, placeBandLabels, stackBands,
  stepAreaPath, stepBandPath, stepLinePath, type Band, type BandLabelPlacement, type Scale,
} from './geometry';
import {PRICE_RAMP_STEPS, priceBands, priceGradientStops} from './price-bands';
import {powerFlowMagnitudes} from './power-flows';
import {orderConsumptionStack} from './consumption-stack-order';
import {
  KEY_ROW, headingLines, layoutKey, shortenKeyName, titleWidth, type KeyItem, type PlacedKeyItem,
} from './chart-key';
import {
  clampWindow, isWholeWindow, panWindow, revealWindow, tickStepMinutes, zoomWindow, type TimeWindow,
} from './view-window';
import type {Plan, Slot, Temperature} from '../types';
import './plan-chart.css';

const HOUR_MS = 3_600_000;
/** Below this the chart is on a phone: narrower margins and shorter panels. */
const COMPACT_BELOW = 640;
/** Blank space under one panel before the next one's heading. */
const GAP = 20;
/** How far a finger travels before a touch is a drag rather than a tap. */
const TOUCH_SLOP = 6;
const TAP_MS = 600;

const COLOURS = {
  solar: 'var(--plan-solar)', grid: 'var(--plan-grid)', battery: 'var(--plan-battery)',
  ev: 'var(--plan-ev)', base: 'var(--plan-base)', buy: 'var(--plan-price-5)', sell: 'var(--pc-muted)',
} as const;
const temperatureColour = (index: number): string => `var(--plan-load-${(index + 2) % 9})`;
const loadColour = (slot: number): string => `var(--plan-load-${slot})`;
const FLOW_NAMES = ['Solar', 'Battery out', 'Grid in', 'Battery in', 'Grid out'];
const FLOW_KEY_NAMES = ['Solar to house', 'Battery out', 'Grid in', 'Battery in', 'Grid out'];

const kw = (watts: number | null): number | null =>
  watts === null || !Number.isFinite(watts) ? null : watts / 1_000;
/** Percentage points of estimated car use below which nothing is drawn or listed. */
const EV_USAGE_SHOWN = 0.5;
const EV_USAGE_HATCH = 'plan-ev-usage-hatch';
const PLOT_CLIP = 'plan-plot-clip';
/** The HTML counterpart of the chart's hatch, for the interval details. */
const hatchBackground = (colour: string) =>
  `repeating-linear-gradient(135deg, ${colour} 0 1.5px, transparent 1.5px 3.5px)`;
const dashBackground = (colour: string) =>
  `repeating-linear-gradient(90deg, ${colour} 0 4px, transparent 4px 6px)`;
const percent = (fraction: number | null): number | null =>
  fraction === null || !Number.isFinite(fraction) ? null : fraction * 100;
const startOf = (slot: Slot): number => new Date(slot.start).getTime();
const endOf = (slot: Slot): number => startOf(slot) + slot.duration_hours * HOUR_MS;
const known = (value: number | null | undefined): value is number =>
  value !== null && value !== undefined && Number.isFinite(value);
const lastKnown = (values: readonly (number | null)[]): number | null => {
  for (let index = values.length - 1; index >= 0; index -= 1) if (known(values[index])) return values[index];
  return null;
};

/** A device the plan names only by its key still deserves a readable label. */
const displayName = (key: string, name: string | undefined): string => {
  const text = (name && name !== key ? name : key.replaceAll('_', ' ')).trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
};
const INLINE_NAME_MAX = 20;
const shorten = (name: string): string =>
  name.length <= INLINE_NAME_MAX ? name : `${name.slice(0, INLINE_NAME_MAX - 1)}…`;

/** Clock and calendar readings in the home's zone, never the browser's. */
const homeClock = (zone: string) => {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: zone, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit',
  });
  const read = (ms: number) => {
    const found: Record<string, string> = {};
    for (const part of parts.formatToParts(ms)) found[part.type] = part.value;
    return found;
  };
  return {
    hourMinute: (ms: number) => { const p = read(ms); return {hour: Number(p.hour), minute: Number(p.minute)}; },
    time: (ms: number) => { const p = read(ms); return `${p.hour}:${p.minute}`; },
    dayMonth: (ms: number) => { const p = read(ms); return `${p.month}/${p.day}`; },
    dayKey: (ms: number) => { const p = read(ms); return `${p.year}-${p.month}-${p.day}`; },
  };
};

/** The interval holding `ms`, or the nearest one when it is outside them all. */
const indexAtTime = (edges: readonly number[], ms: number): number => {
  let low = 0;
  let high = edges.length - 2;
  while (low < high) {
    const middle = (low + high + 1) >> 1;
    if (edges[middle] <= ms) low = middle;
    else high = middle - 1;
  }
  return Math.max(0, low);
};

interface Block {
  headingY: number; lines: string[]; keyTop: number; key: PlacedKeyItem[]; top: number; height: number;
}
interface LoadSeries { key: string; name: string; slot: number; values: (number | null)[] }

function PanelHeading({title, block, left}: {title: string; block: Block; left: number}) {
  return <>
    <text x={left} y={block.headingY} className="pc-heading">{title}</text>
    {block.lines.map((line, index) => line && <text key={index} className="pc-axis"
      x={index === 0 ? left + titleWidth(title) : left} y={block.headingY + index * 12}>{line}</text>)}
  </>;
}

/** Every series in the panel, named in the colour and the mark it is drawn in. */
function PanelKey({block, left, ramp}: {block: Block; left: number; ramp?: {min: string; max: string}}) {
  return <g className="pc-key">{block.key.map(item => {
    const x = left + item.x;
    const y = block.keyTop + item.row * KEY_ROW + KEY_ROW / 2;
    if (item.mark === 'ramp') return <g key={item.id} data-key={item.id}>
      <text x={x} y={y + 3.5} className="pc-axis">{ramp?.min}</text>
      {Array.from({length: PRICE_RAMP_STEPS}, (_, step) => <rect key={step} x={x + 30 + step * 13} y={y - 4.5}
        width={12} height={9} fill={`var(--plan-price-${step + 1})`}/>)}
      <text x={x + 34 + PRICE_RAMP_STEPS * 13} y={y + 3.5} className="pc-axis">{ramp?.max}</text>
    </g>;
    const band = item.mark === 'area' || item.mark === 'faint' || item.mark === 'hatch';
    return <g key={item.id} data-key={item.id}>
      {band
        ? <rect x={x} y={y - 4} width={10} height={8} rx={1.5}
          fill={item.mark === 'hatch' ? `url(#${EV_USAGE_HATCH})` : item.colour}
          fillOpacity={item.mark === 'faint' ? 0.42 : item.mark === 'hatch' ? 1 : 0.92}/>
        : <line x1={x} x2={x + 11} y1={y} y2={y} stroke={item.colour} strokeWidth={2}
          strokeLinecap={item.mark === 'dotted' ? 'round' : undefined}
          strokeDasharray={item.mark === 'dashed' ? '4 2' : item.mark === 'dotted' ? '1 3' : undefined}/>}
      {/* One run of text, so the value follows its name however wide the font draws it. */}
      <text x={x + 15} y={y + 3.5} className="pc-key-name">{shortenKeyName(item.name)}
        {item.value && <tspan dx={5} className="pc-axis">{item.value}</tspan>}</text>
    </g>;
  })}</g>;
}

function Gridlines({ticks, y, left, right, format}: {
  ticks: number[]; y: Scale; left: number; right: number; format: (tick: number) => string;
}) {
  return <>{ticks.map(tick => <g key={tick}>
    <line x1={left} x2={right} y1={y(tick)} y2={y(tick)} className="pc-grid"/>
    <text x={left - 6} y={y(tick) + 3} textAnchor="end" className="pc-axis">{format(tick)}</text>
  </g>)}</>;
}

/** A band's own name, written inside it where there is room. */
function InlineLabel({placement, children}: {placement: BandLabelPlacement; children: ReactNode}) {
  return <g>
    <rect x={placement.x - placement.width / 2} y={placement.y - placement.height / 2}
      width={placement.width} height={placement.height} rx={3} className="pc-inline-box"/>
    <text x={placement.x} y={placement.y + 4} textAnchor="middle" className="pc-inline-text">{children}</text>
  </g>;
}

/** A swatch carries the identity; the text stays in ink. */
function Reading({name, value, colour, swatch, line}: {
  name: string; value: string; colour?: string; swatch?: string; line?: boolean;
}) {
  return <div className="pc-reading">
    <span><i className={line ? 'pc-line' : undefined} aria-hidden="true"
      style={swatch ? {background: swatch} : {backgroundColor: colour ?? 'transparent'}}/><b>{name}</b></span>
    <span>{value}</span>
  </div>;
}

/** What a touch on the chart is turning out to be. */
type Gesture =
  | {kind: 'pending'; area: 'plot' | 'tooltip'; id: number; x: number; y: number; at: number; anchorMs: number | null}
  | {kind: 'scrub'; area: 'plot' | 'tooltip'; id: number; x: number; anchorMs: number | null}
  | {kind: 'pinch'; distance: number; middle: number; view: TimeWindow}
  /** The page is scrolling, or a pinch has lost a finger: nothing more until every finger lifts. */
  | {kind: 'spent'};

export function PlanChart({slots, plan, selectedIndex = -1, onSelect}: {
  slots: Slot[]; plan: Plan; selectedIndex?: number; onSelect?: (index: number) => void;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const frameRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(1160);
  const [hover, setHover] = useState<number | null>(null);
  /** A tapped interval stays read until it is dismissed; a pointed-at one only while pointed at. */
  const [pinned, setPinned] = useState(false);
  /** Where the reading was asked for, and whether by a finger, which a card must stay clear of. */
  const [pointer, setPointer] = useState<{left: number; top: number; touch?: boolean} | null>(null);
  const [day, setDay] = useState<string | null>(null);
  const [zoom, setZoom] = useState<TimeWindow | null>(null);
  const clock = useMemo(() => homeClock(plan.timezone), [plan.timezone]);
  // To the minute, so the drawing is redone when now has visibly moved and not on every render.
  const now = Math.floor(Date.now() / 60_000) * 60_000;

  // --- What the whole plan holds, before any day is picked ------------------
  const whole = useMemo(() => {
    const days: {key: string; label: string; from: number; to: number}[] = [];
    slots.forEach((slot, index) => {
      const key = clock.dayKey(startOf(slot));
      const current = days.at(-1);
      if (current?.key === key) current.to = index + 1;
      else days.push({key, label: clock.dayMonth(startOf(slot)), from: index, to: index + 1});
    });

    // Colours follow the plan's device list, not the ones running today, so a
    // meter keeps its colour from one plan to the next.
    const listed = plan.devices.map(device => device.key);
    const seen = [...new Set(slots.flatMap(slot => Object.keys(slot.device_loads_w ?? {})))];
    const order = [...listed.filter(key => seen.includes(key)), ...seen.filter(key => !listed.includes(key))];
    const running = order.filter(key => slots.some(slot => (slot.device_loads_w?.[key] ?? 0) > 0));
    const series = orderConsumptionStack<LoadSeries>(running.map(key => ({
      key, slot: order.indexOf(key) % 9,
      name: displayName(key, plan.devices.find(device => device.key === key)?.name),
      values: slots.map(slot => slot.device_loads_w?.[key] ?? null),
    })));
    const base = slots.map(slot => slot.base_w);

    // A room is drawn in its heater's band colour, as on the website, so the
    // line and the energy that moves it read as one thing.
    const rooms = (plan.rooms ?? []).map((room, index) => {
      const heater = room.device_keys.map(key => order.indexOf(key)).find(at => at >= 0);
      return {key: room.key, name: room.name, colour: loadColour((heater ?? index + 4) % 9)};
    });

    return {days, series, base, rooms};
  }, [clock, plan.devices, plan.rooms, slots]);

  const picked = whole.days.find(entry => entry.key === day);
  const from = picked?.from ?? 0;
  const to = picked?.to ?? slots.length;
  const n = to - from;

  // --- The drawn intervals as numbers: nothing here depends on the window ---
  const model = useMemo(() => {
    const rows = slots.slice(from, to);
    const cut = <T,>(values: readonly T[]): T[] => values.slice(from, to);
    const edges = rows.length ? [...rows.map(startOf), endOf(rows[rows.length - 1])] : [0, 1];
    const energy = (watts: readonly (number | null)[]): string => `${(watts.reduce<number>((sum, value, index) =>
      sum + (known(value) ? Math.abs(value) * rows[index].duration_hours : 0), 0) / 1_000).toFixed(1)} kWh`;

    const homeSoc = rows.map(row => percent(row.battery_soc));
    const evSoc = rows.map(row => percent(row.ev_soc));
    // The car without the driving the planner estimated, where it estimated any.
    const evWithoutUse = rows.map((row, index) => evSoc[index] === null ? null : percent(row.ev_soc_from_charging ?? null));
    const showHome = homeSoc.some(value => value !== null);
    const showEv = evSoc.some(value => value !== null);
    const showEvUsage = showEv && evWithoutUse.some((value, index) => value !== null && value - evSoc[index]! >= EV_USAGE_SHOWN);

    // --- Price: published and estimated intervals as separate runs ----------
    const buy = rows.map(row => row.shadow_import_sek_per_kwh);
    const sell = rows.map(row => row.shadow_export_sek_per_kwh);
    const quotedBuy = rows.map(row => row.binding ? row.shadow_import_sek_per_kwh : null);
    const modelledBuy = rows.map(row => row.binding ? null : row.shadow_import_sek_per_kwh);
    const bands = priceBands(buy);
    const priceMax = Math.max(0.5, ...buy.filter(known)) * 1.15;

    // --- Flows: into the house above zero, out of it below ------------------
    const flows = powerFlowMagnitudes(rows.map(row => ({
      solarW: row.pv_w, gridImportW: row.grid_import_w, gridExportW: row.grid_export_w,
      batteryChargeW: row.battery_charge_w, batteryDischargeW: row.battery_discharge_w,
    })));
    const toKw = (values: number[]) => values.map(watts => watts / 1_000);
    const toNegativeKw = (values: number[]) => values.map(watts => -watts / 1_000);
    const supply = stackBands([toKw(flows.solarDirect), toKw(flows.batteryOut), toKw(flows.gridIn)]);
    const disposal = stackBands([toNegativeKw(flows.batteryIn), toNegativeKw(flows.gridOut)]);
    const flowMax = Math.max(0.5, ...supply[2].map(pair => pair[1])) * 1.12;
    // The outer edge of a band stacked downwards is its second value.
    const flowMin = Math.min(-0.5, ...disposal[1].map(pair => Math.min(...pair)).filter(Number.isFinite)) * 1.1;
    const flowEnergy = [flows.solarDirect, flows.batteryOut, flows.gridIn, flows.batteryIn, flows.gridOut];

    // --- Consumption: base at the floor, movable loads riding on top --------
    const series = whole.series.map(entry => ({...entry, values: cut(entry.values)}));
    const base = cut(whole.base);
    const inKw = (values: (number | null)[]) => values.map(watts => watts === null ? NaN : watts / 1_000);
    const loadBands = stackBands([inKw(base), ...series.map(entry => inKw(entry.values))]);
    const solar = rows.map(row => row.pv_w);
    const loadMax = Math.max(
      0.5,
      ...loadBands.flatMap(band => band.map(pair => pair[1])).filter(Number.isFinite),
      ...solar.map(watts => (watts ?? 0) / 1_000),
    ) * 1.1;

    // Half a degree of air around the readings and the target, on whole half degrees.
    const domain = (values: number[]): [number, number] => values.length
      ? [Math.floor((Math.min(...values) - 0.3) * 2) / 2, Math.ceil((Math.max(...values) + 0.3) * 2) / 2] : [0, 1];
    const temperatures = plan.temperatures.map((entry, index) => ({
      ...entry, colour: temperatureColour(index),
      values: rows.map(row => row.temperatures_c[entry.key] ?? null),
    }));
    const knownTemperatures = temperatures.flatMap(entry => entry.values).filter(known);
    const temperatureDomain = domain([...knownTemperatures, ...temperatures.flatMap(entry =>
      entry.target_c === null ? [] : [entry.target_c])]);

    // Rooms get their own axis: on the pool's a degree of room air is a few pixels.
    const rooms = whole.rooms.map(room => ({
      ...room,
      values: rows.map(row => row.room_temperatures_c?.[room.key] ?? null),
      comfortMin: rows.map(row => row.room_comfort_min_c?.[room.key] ?? null),
    })).filter(room => room.values.some(known));
    const roomDomain = domain(rooms.flatMap(room => [...room.values, ...room.comfortMin]).filter(known));

    return {
      rows, edges, energy, homeSoc, evSoc, evWithoutUse, showHome, showEv, showSoc: showHome || showEv, showEvUsage,
      buy, sell, quotedBuy, modelledBuy, bands, priceMax, hasModelledPrice: modelledBuy.some(value => value !== null),
      flows, supply, disposal, flowMin, flowMax, flowEnergy, series, base, loadBands, solar, loadMax,
      temperatures, knownTemperatures, temperatureDomain, rooms, roomDomain,
    };
  }, [from, plan.temperatures, slots, to, whole]);

  // --- Where everything sits at this width ----------------------------------
  const layout = useMemo(() => {
    const m = model;
    const compact = width < COMPACT_BELOW;
    const left = compact ? 34 : 58;
    const right = width - (compact ? 8 : 16);
    const textWidth = width - left - 4;
    const tall = (height: number) => compact ? Math.round(height * 0.86) : height;
    // Room above the first heading for the NOW flag.
    let cursor = 24;
    const block = (title: string, note: string, items: KeyItem[], height: number): Block => {
      const lines = headingLines(title, note, textWidth);
      const key = layoutKey(items, textWidth);
      const headingY = cursor + 10;
      const keyTop = headingY + (lines.length - 1) * 12 + 7;
      const top = keyTop + key.rows * KEY_ROW + 5;
      cursor = top + height + GAP;
      return {headingY, lines, keyTop, key: key.placed, top, height};
    };
    const money = (value: number | null) => value === null ? '—' : value.toFixed(2);
    const degrees = (value: number | null) => value === null ? '—' : `${value.toFixed(1)} °C`;
    const share = (value: number | null) => value === null ? '—' : `${Math.round(value)}%`;

    const price = block('Price', m.hasModelledPrice
      ? `${plan.currency}/kWh · buy, fixed colour scale · dashed = estimated, not a market price`
      : `${plan.currency}/kWh · buy, fixed colour scale`, [
      {id: 'price:buy', name: 'Buy', value: money(lastKnown(m.buy)), colour: COLOURS.buy, mark: 'line'},
      {id: 'price:sell', name: 'Sell', value: money(lastKnown(m.sell)), colour: COLOURS.sell, mark: 'line'},
      ...(m.bands ? [{id: 'price:ramp', name: '', colour: '', mark: 'ramp'} as KeyItem] : []),
    ], tall(68));

    const flowKey: KeyItem[] = ([
      [COLOURS.solar, 'area'], [COLOURS.battery, 'area'], [COLOURS.grid, 'area'],
      [COLOURS.battery, 'faint'], [COLOURS.grid, 'faint'],
    ] as const).map(([colour, mark], index) => ({
      id: `flow:${index}`, name: FLOW_KEY_NAMES[index], value: m.energy(m.flowEnergy[index]), colour, mark,
    }));
    // A flow the plan never uses has no band, so it has no key either.
    const flow = block('Power flows', 'kW · above zero = into the house, below = out of it',
      flowKey.filter((_, index) => m.flowEnergy[index].some(watts => watts > 0)), tall(126));

    const load = block('Consumption', 'kW · schedulable devices individually, the rest in base load', [
      // Top band first, as the eye meets them.
      ...[...m.series].reverse().map((entry): KeyItem => ({
        id: `load:${entry.key}`, name: entry.name, value: m.energy(entry.values), colour: loadColour(entry.slot), mark: 'area',
      })),
      {id: 'base', name: 'Base load', value: m.energy(m.base), colour: COLOURS.base, mark: 'area'},
      ...(m.solar.some(watts => (watts ?? 0) > 0) ? [{
        id: 'solar:outline', name: 'Solar production', value: m.energy(m.solar), colour: COLOURS.solar, mark: 'dotted',
      } as KeyItem] : []),
    ], tall(150));

    const lastHome = lastKnown(m.homeSoc);
    const lastEv = lastKnown(m.evSoc);
    const lastWithoutUse = lastKnown(m.evWithoutUse);
    const soc = m.showSoc ? block('Storage', m.showEvUsage ? '% · hatched = estimated driving' : '%', [
      ...(m.showHome ? [{id: 'soc:home', name: 'Home battery', value: share(lastHome), colour: COLOURS.battery, mark: 'line'} as KeyItem] : []),
      ...(m.showEv ? [{id: 'soc:car', name: 'Car battery', value: share(lastEv), colour: COLOURS.ev, mark: 'line'} as KeyItem] : []),
      ...(m.showEvUsage ? [{
        id: 'soc:car-usage', name: 'Estimated driving', colour: COLOURS.ev, mark: 'hatch',
        value: lastEv === null || lastWithoutUse === null ? '—' : `−${Math.max(0, Math.round(lastWithoutUse - lastEv))}%`,
      } as KeyItem] : []),
    ], tall(62)) : null;

    const showRooms = m.rooms.length > 0;
    // With rooms to draw and nothing else, an empty panel would only say what the rooms disprove.
    const temperature = m.knownTemperatures.length > 0 || !showRooms
      ? block('Temperature', '°C · planned', m.knownTemperatures.length > 0 ? m.temperatures.map((entry): KeyItem => ({
        id: `temperature:${entry.key}`, name: entry.name, value: degrees(lastKnown(entry.values)), colour: entry.colour, mark: 'line',
      })) : [], tall(96)) : null;
    const room = showRooms ? block('Room temperature', '°C · dashed = forecast · dotted = comfort',
      m.rooms.map((entry): KeyItem => ({
        id: `room:${entry.key}`, name: entry.name, value: degrees(lastKnown(entry.values)), colour: entry.colour, mark: 'dashed',
      // Many rooms cross each other; more height keeps them apart.
      })), tall(Math.max(110, Math.min(190, 60 + m.rooms.length * 12)))) : null;

    const axisY = cursor - GAP;
    const span = (panel: Block): [number, number] => [panel.top + panel.height, panel.top];
    return {
      compact, left, right, plotWidth: right - left, price, flow, load, soc, temperature, room, axisY,
      height: axisY + 38,
      // Marks that run down a column are drawn on the plots and not across the headings and keys between them.
      plots: [price, flow, load, soc, temperature, room].filter((panel): panel is Block => panel !== null),
      priceY: linearScale([0, m.priceMax], span(price)),
      flowY: linearScale([m.flowMin, m.flowMax], span(flow)),
      loadY: linearScale([0, m.loadMax], span(load)),
      socY: soc ? linearScale([0, 100], span(soc)) : null,
      temperatureY: temperature ? linearScale(m.temperatureDomain, span(temperature)) : null,
      roomY: room ? linearScale(m.roomDomain, span(room)) : null,
    };
  }, [model, plan.currency, width]);

  const {rows, edges} = model;
  const {left, right, plotWidth} = layout;
  const full = useMemo<TimeWindow>(() => ({from: edges[0], to: edges[edges.length - 1]}), [edges]);
  const view = useMemo(() => zoom ? clampWindow(zoom, full) : full, [zoom, full]);
  const zoomed = !isWholeWindow(view, full);
  const viewSpan = view.to - view.from || 1;

  // --- The window's drawing: redone when the window moves, not when a finger does
  const drawing = useMemo(() => {
    if (n === 0) return null;
    const m = model;
    const position = (ms: number): number => left + (ms - view.from) / (view.to - view.from || 1) * plotWidth;
    /**
     * Interval edges on the x axis. The website indexes x in quarters because
     * every interval there is one. A plan's first interval is whatever is left
     * of the current quarter, so here the edges sit at their real times and a
     * fractional index interpolates between them, which keeps every path
     * function in geometry.ts usable as is.
     */
    const x: Scale = Object.assign((index: number) => {
      const clamped = Math.max(0, Math.min(n, index));
      const lower = Math.min(n - 1, Math.floor(clamped));
      return position(edges[lower] + (edges[lower + 1] - edges[lower]) * (clamped - lower));
    }, {domain: [0, n] as const, range: [left, right] as const});
    /** Lines through each interval's end, where a room's forecast state is. */
    const atEnds: Scale = Object.assign((index: number) => x(index + 0.5), {domain: x.domain, range: x.range});

    // The intervals the window holds any part of.
    const first = indexAtTime(edges, view.from);
    const last = Math.min(n, indexAtTime(edges, view.to - 1) + 1);
    // A band is named where the window shows it, so a label never sits out of sight.
    const inWindow: Scale = Object.assign(
      (index: number) => Math.max(left, Math.min(right, x(index + first))), {domain: x.domain, range: x.range});
    // On a phone the key under the heading does this job without covering a third of the plot.
    const labels = (bands: readonly Band[], names: readonly string[], y: Scale) => layout.compact ? []
      : placeBandLabels(bands.map(band => band.slice(first, last)), names, inWindow, y);
    const flowLabels = labels([...m.supply, ...m.disposal], FLOW_NAMES, layout.flowY);
    const loadLabels = labels(m.loadBands, ['', ...m.series.map(entry => shorten(entry.name))], layout.loadY);

    const step = tickStepMinutes(view.to - view.from, plotWidth, layout.compact ? 42 : 52);
    const marks = rows.map((row, index) => ({index, ms: startOf(row), ...clock.hourMinute(startOf(row))}))
      .filter(({ms}) => ms >= view.from - 1 && ms <= view.to + 1);
    const hourTicks = marks.filter(({hour, minute, ms}) =>
      (hour * 60 + minute) % step === 0 && position(ms) >= 14 && position(ms) <= width - 15);
    // The divider marks the home's midnight, not the browser's.
    const dayTicks = marks.filter(({hour, minute, ms}) => hour === 0 && minute === 0 && ms > full.from);
    // A window with no midnight in it still says which day it is looking at.
    const leadingDay = dayTicks.some(({ms}) => position(ms) < left + 46) ? null : clock.dayMonth(view.from);

    const gradientId = 'plan-price-ramp';
    const priceStroke = m.bands ? `url(#${gradientId})` : 'var(--plan-price-4)';
    const fixed = (value: number) => value.toFixed(Math.abs(value) >= 10 ? 0 : 1);
    const {price, flow, load, soc, temperature, room, priceY, flowY, loadY, socY, temperatureY, roomY, axisY, plots} = layout;
    const grid = {left, right};

    // Where "now" falls in the window: left of it the forecast has already
    // elapsed, right of it is still to come.
    const nowAt = position(Math.max(now, full.from));
    const nowX = now >= full.to || nowAt < left - 0.5 || nowAt > right + 0.5 ? null : Math.max(left, nowAt);
    const washFrom = now >= full.to ? null : Math.max(left, Math.min(right, nowAt));
    const flag = nowX === null ? 0 : nowX + 98 > width ? nowX - 94 : nowX + 4;

    const body = <>
      <defs>
        <clipPath id={PLOT_CLIP}><rect x={left} y={0} width={plotWidth} height={layout.height}/></clipPath>
        {/* Estimated car use: a hatch, because dashes already mean modelled prices. */}
        <pattern id={EV_USAGE_HATCH} patternUnits="userSpaceOnUse" width={5} height={5} patternTransform="rotate(45)">
          <rect width={5} height={5} fill={COLOURS.ev} fillOpacity={0.08}/>
          <line x1={0} y1={0} x2={0} y2={5} stroke={COLOURS.ev} strokeWidth={2} strokeOpacity={0.55}/>
        </pattern>
        {m.bands && <linearGradient id={gradientId} gradientUnits="userSpaceOnUse" x1={x(0)} y1={0} x2={x(n)} y2={0}>
          {priceGradientStops(
            // The ramp is laid out in time, so an interval of uneven length
            // still changes colour exactly at its own edges.
            m.buy, m.bands,
          ).map((stop, index, stops) => {
            const offset = (x(Number.parseFloat(stop.offset) / 100 * n) - x(0)) / (x(n) - x(0) || 1) * 100;
            return <stop key={`${index}-${stops.length}`} offset={`${offset.toFixed(3)}%`} stopColor={`var(--plan-price-${stop.step})`}/>;
          })}
        </linearGradient>}
      </defs>

      {/* Everything right of now is still to come. Said once, across every
          panel, rather than as a faint tint inside one of them. */}
      {washFrom !== null && plots.map(plot => <rect key={plot.top} x={washFrom} y={plot.top} width={right - washFrom}
        height={plot.height} fill="var(--plan-wash)"/>)}

      {/* ---------------------------------------------------- Price --- */}
      <Gridlines {...grid} ticks={niceTicks(0, m.priceMax, 3)} y={priceY} format={tick => tick.toFixed(1)}/>
      <g clipPath={`url(#${PLOT_CLIP})`}>
        <path d={stepAreaPath(m.quotedBuy, x, priceY, 0)} fill={priceStroke} fillOpacity={0.2}/>
        <path d={stepAreaPath(m.modelledBuy, x, priceY, 0)} fill={priceStroke} fillOpacity={0.08}/>
        <path d={stepLinePath(m.sell, x, priceY)} fill="none" className="pc-sell"/>
        <path d={stepLinePath(m.quotedBuy, x, priceY)} fill="none" stroke={priceStroke} strokeWidth={3} strokeLinejoin="round"/>
        {/* Same colour and same position — only the continuity differs, so a
            forecast never masquerades as a price the market has published. */}
        <path d={stepLinePath(m.modelledBuy, x, priceY)} fill="none" stroke={priceStroke} strokeWidth={2}
          strokeLinejoin="round" strokeDasharray="5 4"/>
      </g>
      <PanelHeading title="Price" block={price} left={left}/>
      <PanelKey block={price} left={left} ramp={m.bands ? {min: m.bands.min.toFixed(2), max: `${m.bands.max.toFixed(2)}+`} : undefined}/>

      {/* ---------------------------------------------------- Flows --- */}
      <Gridlines {...grid} ticks={niceTicks(m.flowMin, m.flowMax, 4)} y={flowY} format={fixed}/>
      <g clipPath={`url(#${PLOT_CLIP})`}>
        {[COLOURS.solar, COLOURS.battery, COLOURS.grid].map((colour, index) =>
          <path key={`supply-${index}`} d={stepBandPath(m.supply[index], x, flowY)} fill={colour} fillOpacity={0.9}/>)}
        {[COLOURS.battery, COLOURS.grid].map((colour, index) =>
          <path key={`disposal-${index}`} d={stepBandPath(m.disposal[index], x, flowY)} fill={colour} fillOpacity={0.42}/>)}
        {/* A two-pixel gap of card colour keeps the stack from fusing. */}
        {[m.supply[0], m.supply[1]].map((band, index) =>
          <path key={`flow-sep-${index}`} d={stepLinePath(band.map(pair => pair[1]), x, flowY)} fill="none" className="pc-separator"/>)}
      </g>
      <line x1={left} x2={right} y1={flowY(0)} y2={flowY(0)} className="pc-zero"/>
      {flowLabels.map(placement => <InlineLabel key={placement.band} placement={placement}>{FLOW_NAMES[placement.band]}</InlineLabel>)}
      <PanelHeading title="Power flows" block={flow} left={left}/>
      <PanelKey block={flow} left={left}/>

      {/* ---------------------------------------------- Consumption --- */}
      <Gridlines {...grid} ticks={niceTicks(0, m.loadMax, 3)} y={loadY} format={fixed}/>
      <g clipPath={`url(#${PLOT_CLIP})`}>
        {m.loadBands.map((band, index) => <path key={index === 0 ? 'base' : m.series[index - 1].key}
          data-load-band={index === 0 ? 'base' : m.series[index - 1].key}
          d={stepBandPath(band, x, loadY)} fillOpacity={0.92}
          fill={index === 0 ? COLOURS.base : loadColour(m.series[index - 1].slot)}/>)}
        {m.loadBands.slice(0, -1).map((band, index) =>
          <path key={`load-sep-${index}`} d={stepLinePath(band.map(pair => pair[1]), x, loadY)} fill="none" className="pc-separator"/>)}
        {/* Solar as an outline over the stack, so "did the sun cover it?" is
            one comparison between two edges rather than a hunt through fills. */}
        <path d={stepLinePath(m.solar.map(kw), x, loadY)} fill="none" stroke={COLOURS.solar}
          strokeWidth={2} strokeDasharray="1 3" strokeLinecap="round"/>
      </g>
      {loadLabels.filter(placement => placement.band > 0).map(placement =>
        <InlineLabel key={m.series[placement.band - 1].key} placement={placement}>{shorten(m.series[placement.band - 1].name)}</InlineLabel>)}
      <PanelHeading title="Consumption" block={load} left={left}/>
      <PanelKey block={load} left={left}/>

      {/* -------------------------------------------------- Storage --- */}
      {soc && socY && <g id="plan-storage">
        <Gridlines {...grid} ticks={[0, 50, 100]} y={socY} format={tick => String(tick)}/>
        <g clipPath={`url(#${PLOT_CLIP})`}>
          {m.showHome && <>
            <path d={stepAreaPath(m.homeSoc, x, socY, 0)} fill={COLOURS.battery} fillOpacity={0.2}/>
            <path d={stepLinePath(m.homeSoc, x, socY)} fill="none" stroke={COLOURS.battery} strokeWidth={2}/>
          </>}
          {m.showEvUsage && <g data-ev-usage="">
            <title>Estimated driving: the car without driving above, the plan below</title>
            <path d={midpointBandPath(m.evSoc, m.evWithoutUse, x, socY)} fill={`url(#${EV_USAGE_HATCH})`}/>
            <path d={midpointLinePath(m.evWithoutUse, x, socY)} fill="none" stroke={COLOURS.ev} strokeWidth={1} strokeOpacity={0.45}/>
          </g>}
          {m.showEv && <path d={midpointLinePath(m.evSoc, x, socY)} fill="none" stroke={COLOURS.ev} strokeWidth={2}/>}
        </g>
        <PanelHeading title="Storage" block={soc} left={left}/>
        <PanelKey block={soc} left={left}/>
      </g>}

      {/* ---------------------------------------------- Temperature --- */}
      {temperature && temperatureY && <g id="plan-temperature">
        {m.knownTemperatures.length > 0 ? <>
          <Gridlines {...grid} ticks={niceTicks(m.temperatureDomain[0], m.temperatureDomain[1], 4)} y={temperatureY} format={tick => tick.toFixed(1)}/>
          {m.temperatures.map(entry => <g key={entry.key} data-temperature={entry.key}>
            {entry.target_c !== null && <>
              <line x1={left} x2={right} y1={temperatureY(entry.target_c)} y2={temperatureY(entry.target_c)}
                stroke={entry.colour} strokeWidth={1} strokeDasharray="2 3"/>
              <text x={left + 4} y={temperatureY(entry.target_c) - 3} className="pc-axis">
                {`${entry.name} · ${entry.target_c.toFixed(1)} °C target`}
              </text>
            </>}
            <path d={midpointLinePath(entry.values, x, temperatureY)} fill="none" clipPath={`url(#${PLOT_CLIP})`}
              stroke={entry.colour} strokeWidth={2} strokeLinejoin="round">
              <title>{`${entry.name} · planned temperature`}</title>
            </path>
          </g>)}
        </> : <text x={left} y={temperature.top + 30} className="pc-axis">No temperature forecast in this plan.</text>}
        <PanelHeading title="Temperature" block={temperature} left={left}/>
        <PanelKey block={temperature} left={left}/>
      </g>}

      {/* ----------------------------------------- Room temperature --- */}
      {room && roomY && <g id="plan-room-temperature">
        <Gridlines {...grid} ticks={niceTicks(m.roomDomain[0], m.roomDomain[1], 4)} y={roomY} format={tick => tick.toFixed(1)}/>
        <g clipPath={`url(#${PLOT_CLIP})`}>
          {m.rooms.map(entry => <g key={entry.key} data-room={entry.key}>
            <path data-room-source="comfort" d={stepLinePath(entry.comfortMin, x, roomY)} fill="none"
              stroke={entry.colour} strokeWidth={1} strokeOpacity={0.7} strokeDasharray="2 3"/>
            <path data-room-source="forecast" d={midpointLinePath(entry.values, atEnds, roomY)} fill="none"
              stroke={entry.colour} strokeWidth={2} strokeLinejoin="round" strokeDasharray="6 3">
              <title>{`${entry.name} · planned temperature`}</title>
            </path>
          </g>)}
        </g>
        <PanelHeading title="Room temperature" block={room} left={left}/>
        <PanelKey block={room} left={left}/>
      </g>}

      {/* ------------------------------------------------- Chrome ----- */}
      {nowX !== null && <g>
        <line x1={nowX} x2={nowX} y1={6} y2={plots[0].top - 4} className="pc-now-stem"/>
        {plots.map(plot => <line key={plot.top} x1={nowX} x2={nowX} y1={plot.top} y2={plot.top + plot.height} className="pc-now"/>)}
        <rect x={flag} y={4} width={90} height={15} rx={3} className="pc-now-flag"/>
        <text x={flag + 5} y={15} className="pc-now-text">NOW · PLAN →</text>
      </g>}

      {/* ------------------------------------------------- X axis ----- */}
      <line x1={left} x2={right} y1={axisY} y2={axisY} className="pc-grid"/>
      {hourTicks.map(({index, ms}) => <g key={index}>
        <line x1={position(ms)} x2={position(ms)} y1={axisY} y2={axisY + 3} className="pc-grid"/>
        <text x={position(ms)} y={axisY + 14} textAnchor="middle" className="pc-axis">{clock.time(ms)}</text>
      </g>)}
      {leadingDay && <text x={left} y={axisY + 28} className="pc-day">{leadingDay}</text>}
      {dayTicks.map(({index, ms}) => <g key={`day-${index}`}>
        <line x1={position(ms)} x2={position(ms)} y1={axisY - 4} y2={axisY + 4} className="pc-grid"/>
        <text x={Math.max(14, Math.min(width - 15, position(ms)))} y={axisY + 28} textAnchor="middle" className="pc-day">{clock.dayMonth(ms)}</text>
      </g>)}
    </>;
    return {x, body};
  }, [clock, edges, full, layout, left, model, n, now, plotWidth, right, rows, view, width]);

  // --- Reading the window with a pointer, a finger or the keyboard -----------
  /** The latest of everything a native listener needs, without re-attaching it. */
  const live = useRef({view, full, edges, n, left, plotWidth, hover, pinned, from, onSelect, zoomed});
  live.current = {view, full, edges, n, left, plotWidth, hover, pinned, from, onSelect, zoomed};
  const queued = useRef<{view: TimeWindow; frame: number} | null>(null);
  const lastTouch = useRef(-Infinity);
  const drag = useRef<{x: number; view: TimeWindow; moved: boolean} | null>(null);
  const lastDrag = useRef(-Infinity);

  /** The window as of the last gesture step, drawn or not. */
  const currentView = (): TimeWindow => queued.current?.view ?? live.current.view;
  /** At most one redraw a frame, however fast the fingers report. */
  const showWindow = (next: TimeWindow) => {
    const whole = live.current.full;
    if (queued.current) { queued.current.view = next; return; }
    queued.current = {view: next, frame: requestAnimationFrame(() => {
      const settled = queued.current!.view;
      queued.current = null;
      setZoom(isWholeWindow(settled, whole) ? null : settled);
    })};
  };
  useEffect(() => () => { if (queued.current) cancelAnimationFrame(queued.current.frame); }, []);

  const timeAt = (clientX: number): number | null => {
    const box = svgRef.current?.getBoundingClientRect();
    if (!box || box.width === 0) return null;
    const {left: plotLeft, plotWidth: plot} = live.current;
    const shown = currentView();
    return shown.from + ((clientX - box.left) * (width / box.width) - plotLeft) / plot * (shown.to - shown.from);
  };
  /**
   * Which interval a pointer is over, straight from its position. Read at
   * click time as well as on move: a tap has no preceding pointermove, so the
   * interval under the finger would otherwise be unreachable.
   */
  const intervalAt = (clientX: number): number | null => {
    const ms = timeAt(clientX);
    const shown = currentView();
    return ms === null || ms < shown.from || ms > shown.to ? null : indexAtTime(live.current.edges, ms);
  };
  const place = (clientX: number, clientY: number, touch = false) => {
    const box = wrapRef.current?.getBoundingClientRect();
    if (box) setPointer({left: clientX - box.left, top: clientY - box.top, touch});
  };
  const dismiss = () => { setHover(null); setPointer(null); setPinned(false); };
  const zoomBy = (factor: number, focal?: number) => {
    const shown = currentView();
    const {hover: at, edges: all, full: whole} = live.current;
    const centre = focal ?? (at !== null && at < all.length - 1 ? (all[at] + all[at + 1]) / 2 : (shown.from + shown.to) / 2);
    const inside = centre >= shown.from && centre <= shown.to ? centre : (shown.from + shown.to) / 2;
    showWindow(zoomWindow(shown, whole, factor, inside));
  };

  // Touch is handled natively: React listens passively, and a passive listener
  // can neither keep the page still under a horizontal drag nor claim a pinch.
  const empty = n === 0;
  useEffect(() => {
    const wrap = wrapRef.current;
    const svg = svgRef.current;
    if (!wrap || !svg) return;
    let gesture: Gesture | null = null;
    const areaOf = (target: EventTarget | null): 'plot' | 'tooltip' | null => {
      if (!(target instanceof Element)) return null;
      if (target.closest('button')) return null;
      return target.closest('.pc-tooltip') ? 'tooltip' : svg.contains(target) ? 'plot' : null;
    };
    const touchOf = (event: TouchEvent, id: number): Touch | undefined => [...event.touches].find(touch => touch.identifier === id);
    const separation = (a: Touch, b: Touch) => Math.max(24, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY));
    const middleOf = (a: Touch, b: Touch) => (a.clientX + b.clientX) / 2;
    const scrub = (step: Extract<Gesture, {kind: 'scrub'}>, touch: Touch) => {
      const {edges: all, view: shown, plotWidth: plot} = live.current;
      // On the plot the finger is on the interval. On the tooltip it is not,
      // so the same travel moves the reading from where it was.
      const ms = step.area === 'plot' || step.anchorMs === null ? timeAt(touch.clientX)
        : step.anchorMs + (touch.clientX - step.x) * (shown.to - shown.from) / plot;
      if (ms === null) return;
      const index = indexAtTime(all, Math.max(shown.from, Math.min(shown.to - 1, ms)));
      setHover(index);
      setPinned(true);
      if (step.area === 'plot') {
        const box = wrap.getBoundingClientRect();
        // Along with the finger, and no higher or lower than where it began.
        setPointer(previous => ({left: touch.clientX - box.left, top: previous?.touch ? previous.top : touch.clientY - box.top, touch: true}));
      }
    };

    const start = (event: TouchEvent) => {
      const touches = [...event.touches];
      if (touches.length === 1) {
        const area = areaOf(touches[0].target);
        if (!area) { gesture = null; return; }
        const {hover: at, edges: all} = live.current;
        gesture = {kind: 'pending', area, id: touches[0].identifier, x: touches[0].clientX, y: touches[0].clientY,
          at: performance.now(), anchorMs: area === 'tooltip' && at !== null && at < all.length - 1 ? (all[at] + all[at + 1]) / 2 : null};
        return;
      }
      if (touches.length === 2 && touches.every(touch => areaOf(touch.target))) {
        event.preventDefault();
        gesture = {kind: 'pinch', distance: separation(touches[0], touches[1]), middle: middleOf(touches[0], touches[1]), view: currentView()};
        return;
      }
      gesture = gesture ? {kind: 'spent'} : null;
    };
    const move = (event: TouchEvent) => {
      if (!gesture || gesture.kind === 'spent') return;
      if (gesture.kind === 'pinch') {
        if (event.touches.length < 2) return;
        if (event.cancelable) event.preventDefault();
        const box = svg.getBoundingClientRect();
        const {left: plotLeft, plotWidth: plot, full: whole} = live.current;
        const scale = width / (box.width || width);
        const share = (px: number) => ((px - box.left) * scale - plotLeft) / plot;
        const base = gesture.view;
        // The time that was under the fingers stays under them, so one gesture
        // both zooms and pans.
        const focal = base.from + share(gesture.middle) * (base.to - base.from);
        showWindow(zoomWindow(base, whole, separation(event.touches[0], event.touches[1]) / gesture.distance,
          focal, share(middleOf(event.touches[0], event.touches[1]))));
        return;
      }
      const touch = touchOf(event, gesture.id);
      if (!touch) return;
      if (gesture.kind === 'pending') {
        const dx = touch.clientX - gesture.x;
        const dy = touch.clientY - gesture.y;
        if (Math.hypot(dx, dy) < TOUCH_SLOP) return;
        // Along the plan reads it; up or down is the page scrolling.
        if (Math.abs(dx) <= Math.abs(dy)) { gesture = {kind: 'spent'}; return; }
        gesture = {kind: 'scrub', area: gesture.area, id: gesture.id, x: gesture.x, anchorMs: gesture.anchorMs};
      }
      if (event.cancelable) event.preventDefault();
      scrub(gesture, touch);
    };
    const end = (event: TouchEvent) => {
      lastTouch.current = performance.now();
      const finished = gesture;
      gesture = event.touches.length === 0 ? null : {kind: 'spent'};
      // The interval a drag ends on is the one being read, so it is the one inspected below.
      if (finished?.kind === 'scrub' && live.current.hover !== null) live.current.onSelect?.(live.current.from + live.current.hover);
      if (finished?.kind !== 'pending' || event.touches.length > 0 || finished.area !== 'plot') return;
      const touch = [...event.changedTouches].find(changed => changed.identifier === finished.id);
      if (!touch || performance.now() - finished.at > TAP_MS) return;
      const index = intervalAt(touch.clientX);
      if (index === null) return;
      // A second tap on the interval being read puts the reading away.
      if (live.current.pinned && live.current.hover === index) { dismiss(); return; }
      setHover(index);
      setPinned(true);
      place(touch.clientX, touch.clientY, true);
      live.current.onSelect?.(live.current.from + index);
    };
    const cancel = () => { lastTouch.current = performance.now(); gesture = null; };
    // Safari reports a pinch as a gesture of its own, and zooms the page unless it is declined.
    const decline = (event: Event) => { if (areaOf(event.target)) event.preventDefault(); };

    // A trackpad pinch arrives as a wheel with the control key down.
    const wheel = (event: WheelEvent) => {
      const {view: shown, full: whole, plotWidth: plot, zoomed: closer} = live.current;
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault();
        zoomBy(Math.exp(-event.deltaY * (event.deltaMode === 1 ? 0.05 : 0.01)), timeAt(event.clientX) ?? undefined);
        return;
      }
      const along = event.shiftKey && event.deltaX === 0 ? event.deltaY : event.deltaX;
      if (!closer || Math.abs(along) <= Math.abs(event.shiftKey ? 0 : event.deltaY)) return;
      event.preventDefault();
      showWindow(panWindow(currentView(), whole, along * (shown.to - shown.from) / plot));
    };

    wrap.addEventListener('touchstart', start, {passive: false});
    wrap.addEventListener('touchmove', move, {passive: false});
    wrap.addEventListener('touchend', end);
    wrap.addEventListener('touchcancel', cancel);
    wrap.addEventListener('gesturestart', decline);
    svg.addEventListener('wheel', wheel, {passive: false});
    return () => {
      wrap.removeEventListener('touchstart', start);
      wrap.removeEventListener('touchmove', move);
      wrap.removeEventListener('touchend', end);
      wrap.removeEventListener('touchcancel', cancel);
      wrap.removeEventListener('gesturestart', decline);
      svg.removeEventListener('wheel', wheel);
    };
    // The listeners read `live`, so they are attached once per chart and width.
  }, [empty, width]);

  // The chart is drawn at the width it is given, so its text is never scaled.
  useLayoutEffect(() => {
    const frame = frameRef.current;
    if (!frame) return;
    const measure = () => { const measured = Math.round(frame.getBoundingClientRect().width); if (measured > 0) setWidth(Math.max(280, measured)); };
    const observer = new ResizeObserver(measure);
    observer.observe(frame);
    measure();
    return () => observer.disconnect();
  }, [empty]);

  if (n === 0 || !drawing) return <p className="muted">This plan has no intervals to draw.</p>;
  const {x, body} = drawing;
  const {height, plots} = layout;

  const isTouch = (event: ReactPointerEvent) => event.pointerType === 'touch';
  const handleMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (isTouch(event)) return;
    const held = drag.current;
    if (held && event.buttons & 1) {
      const dx = event.clientX - held.x;
      if (Math.abs(dx) > 4) held.moved = true;
      if (held.moved) { showWindow(panWindow(held.view, full, -dx * (held.view.to - held.view.from) / plotWidth)); return; }
    }
    if (pinned) return;
    const index = intervalAt(event.clientX);
    if (index === null) { setHover(null); setPointer(null); return; }
    setHover(index);
    place(event.clientX, event.clientY);
  };
  const handleDown = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (isTouch(event)) return;
    // A mouse moves a zoomed window by dragging it; a click still selects.
    if (zoomed && event.button === 0) {
      drag.current = {x: event.clientX, view, moved: false};
      event.currentTarget.setPointerCapture(event.pointerId);
    }
    handleMove(event);
  };
  const handleLeave = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (isTouch(event) || pinned) return;
    setHover(null); setPointer(null);
  };

  const handleKey = (event: KeyboardEvent<SVGSVGElement>) => {
    if (event.key === 'Escape') { dismiss(); return; }
    if (event.key === '+' || event.key === '=') { event.preventDefault(); zoomBy(2); return; }
    if (event.key === '-') { event.preventDefault(); zoomBy(0.5); return; }
    if (event.key === '0') { event.preventDefault(); setZoom(null); return; }
    if (event.key === 'Enter' || event.key === ' ') {
      if (hover === null) return;
      event.preventDefault();
      onSelect?.(from + hover);
      return;
    }
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const chosen = Math.max(0, Math.min(n - 1, selectedIndex - from));
    // With nothing being read, start from the chosen interval, or from the
    // window's first when the chosen one is somewhere the window is not.
    const outside = hover === null && (edges[chosen + 1] <= view.from || edges[chosen] >= view.to);
    const next = outside ? indexAtTime(edges, view.from)
      : Math.max(0, Math.min(n - 1, (hover ?? chosen) + (event.key === 'ArrowLeft' ? -1 : 1)));
    const box = svgRef.current?.getBoundingClientRect();
    const wrap = wrapRef.current?.getBoundingClientRect();
    if (!box || !wrap) return;
    // Stepping past the edge of a zoomed window takes the window along.
    const shown = revealWindow(view, full, edges[next], edges[next + 1]);
    if (shown !== view) setZoom(isWholeWindow(shown, full) ? null : shown);
    const middle = left + ((edges[next] + edges[next + 1]) / 2 - shown.from) / (shown.to - shown.from) * plotWidth;
    setHover(next);
    setPointer({left: box.left - wrap.left + middle * (box.width / width), top: box.top - wrap.top + layout.flow.top});
  };

  const selected = selectedIndex - from;
  const hovered = hover === null || hover >= n ? null : rows[hover];
  const today = clock.dayKey(now);
  const pickDay = (key: string | null) => { setDay(key); setZoom(null); dismiss(); };
  const spanHours = viewSpan / HOUR_MS;

  return <div ref={wrapRef} className="plan-chart" data-zoomed={zoomed || undefined}>
    <div className="pc-toolbar">
      <div className="pc-zoom" role="group" aria-label="Zoom">
        <button type="button" aria-label="Zoom out" disabled={!zoomed} onClick={() => zoomBy(0.5)}>−</button>
        <button type="button" aria-label="Zoom in" disabled={viewSpan <= Math.min(2 * HOUR_MS, full.to - full.from) + 1} onClick={() => zoomBy(2)}>+</button>
        {/* Always there, so the chart does not jump under two fingers when a pinch begins. */}
        <button type="button" disabled={!zoomed} onClick={() => setZoom(null)}>Show all</button>
        <span className="pc-span" aria-live="polite">{`${spanHours >= 10 ? Math.round(spanHours) : spanHours.toFixed(1)} h shown`}</span>
      </div>
      {whole.days.length > 1 && <div className="pc-days" role="group" aria-label="Days shown">
        {whole.days.map(entry => <button key={entry.key} type="button" aria-pressed={day === entry.key}
          onClick={() => pickDay(entry.key)}>
          {entry.key === today ? 'Today' : entry.label}
        </button>)}
        <button type="button" aria-pressed={!picked} onClick={() => pickDay(null)}>All</button>
      </div>}
    </div>
    <div ref={frameRef} className="pc-frame">
      <svg ref={svgRef} viewBox={`0 0 ${width} ${height}`}
        role="img" tabIndex={0} style={onSelect ? {cursor: 'pointer'} : undefined}
        data-window-from={Math.round(view.from)} data-window-to={Math.round(view.to)}
        aria-label="Price, power flows, consumption, storage and temperature over the plan horizon. Arrow keys step through intervals, plus and minus zoom; exact values are in the interval inspector and the data table."
        onPointerMove={handleMove} onPointerDown={handleDown} onPointerLeave={handleLeave}
        onPointerUp={event => {
          if (drag.current?.moved) lastDrag.current = performance.now();
          drag.current = null;
          if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
        }}
        onKeyDown={handleKey}
        onClick={event => {
          // A touch has already been read as a tap, a drag or a pinch.
          if (performance.now() - lastTouch.current < 800) return;
          // The end of a drag is not a choice of interval.
          if (performance.now() - lastDrag.current < 300) return;
          const index = intervalAt(event.clientX) ?? hover;
          if (index !== null) onSelect?.(from + index);
        }}>
        {body}
        <g clipPath={`url(#${PLOT_CLIP})`} pointerEvents="none">
          {selected >= 0 && selected < n && plots.map(plot => <rect key={plot.top} x={x(selected)} y={plot.top}
            width={Math.max(2, x(selected + 1) - x(selected))} height={plot.height} className="pc-selected"/>)}
          {hover !== null && hover < n && <g data-reading={hover}>{plots.map(plot => <g key={plot.top}>
            <rect x={x(hover)} y={plot.top} width={Math.max(1.5, x(hover + 1) - x(hover))} height={plot.height} className="pc-hover"/>
            <line x1={x(hover + 0.5)} x2={x(hover + 0.5)} y1={plot.top} y2={plot.top + plot.height} className="pc-hover-line"/>
          </g>)}</g>}
        </g>
      </svg>
    </div>

    {hovered && pointer && <PlanTooltip
      row={hovered} label={`${clock.dayMonth(startOf(hovered))}, ${clock.time(startOf(hovered))}`}
      elapsed={endOf(hovered) <= now} currency={plan.currency}
      series={model.series.map(entry => ({...entry, value: entry.values[hover!] ?? 0}))}
      base={model.base[hover!]} homeSoc={model.homeSoc[hover!]} evSoc={model.evSoc[hover!]}
      evUsage={model.evSoc[hover!] !== null && model.evWithoutUse[hover!] !== null && model.evWithoutUse[hover!]! - model.evSoc[hover!]! >= EV_USAGE_SHOWN
        ? model.evWithoutUse[hover!]! - model.evSoc[hover!]! : null}
      temperatures={model.temperatures.map(entry => ({...entry, value: entry.values[hover!]}))}
      rooms={model.rooms.map(entry => ({key: entry.key, name: entry.name, colour: entry.colour, value: entry.values[hover!]}))}
      left={pointer.left} top={pointer.top} above={pointer.touch} bounds={wrapRef.current?.getBoundingClientRect() ?? null}
      onClose={pinned ? dismiss : undefined}/>}
  </div>;
}

/**
 * Only what the plan has happening in this interval, and in the colours it
 * was drawn in. A reader matching a band to a number should not have to count
 * bands, or read past a column of zeroes to find the two devices running.
 *
 * Pointed at, it follows the pointer and is out of the way of it. Tapped, it
 * stays where it is until it is closed, and dragging a finger along it moves
 * the reading without the finger covering the chart.
 */
function PlanTooltip({row, label, elapsed, currency, series, base, homeSoc, evSoc, evUsage, temperatures, rooms, left, top, above, bounds, onClose}: {
  row: Slot; label: string; elapsed: boolean; currency: string;
  series: {key: string; name: string; slot: number; value: number}[];
  base: number | null; homeSoc: number | null; evSoc: number | null;
  /** Percentage points the car is below its charge-only level because of estimated driving. */
  evUsage: number | null;
  temperatures: (Temperature & {colour: string; value: number | null})[];
  rooms: {key: string; name: string; colour: string; value: number | null}[];
  left: number; top: number; bounds: DOMRect | null;
  /** Asked for by a finger: the card goes above it, where a hand does not cover it. */
  above?: boolean;
  /** Present while the reading is pinned. */
  onClose?: () => void;
}) {
  const card = useRef<HTMLDivElement>(null);
  // Magnitudes, like the panel: "Battery in −3.59 kW" says the same thing
  // twice, once in the label and once in a minus sign.
  const magnitudes = powerFlowMagnitudes([{
    solarW: row.pv_w, gridImportW: row.grid_import_w, gridExportW: row.grid_export_w,
    batteryChargeW: row.battery_charge_w, batteryDischargeW: row.battery_discharge_w,
  }]);
  const flows: [string, number, string][] = [
    ['Solar to house', magnitudes.solarDirect[0] / 1_000, COLOURS.solar],
    ['Grid in', magnitudes.gridIn[0] / 1_000, COLOURS.grid],
    ['Grid out', magnitudes.gridOut[0] / 1_000, COLOURS.grid],
    ['Battery out', magnitudes.batteryOut[0] / 1_000, COLOURS.battery],
    ['Battery in', magnitudes.batteryIn[0] / 1_000, COLOURS.battery],
  ];
  const running = series.filter(entry => entry.value >= 10);
  const price = (value: number) => `${value.toFixed(2)} ${currency}/kWh`;
  const roomReadings = rooms.filter(entry => known(entry.value));

  const width = bounds ? Math.min(244, Math.max(184, bounds.width - 24)) : 244;
  // Beside a pointer, on the side with more room. Over a finger, centred on it.
  const beside = above ? left - width / 2 : !bounds || left + width + 24 <= bounds.width ? left + 16 : left - width - 16;
  const clampedLeft = Math.max(4, bounds ? Math.min(beside, bounds.width - width - 4) : beside);
  // The card's height is whatever its rows come to, so it is measured, not guessed.
  useLayoutEffect(() => {
    const element = card.current;
    if (!element) return;
    const height = element.offsetHeight;
    const floor = bounds ? Math.max(4, bounds.height - height - 4) : Infinity;
    if (!above || !bounds) { element.style.top = `${Math.min(Math.max(4, top - 40), floor)}px`; return; }
    // Above the finger while that keeps it on the screen, otherwise below it.
    const over = top - 28 - height;
    element.style.top = `${over >= 8 - bounds.top ? over : Math.min(top + 36, floor)}px`;
  });

  return <div ref={card} role="tooltip" className="pc-tooltip" data-pinned={onClose ? '' : undefined}
    style={{left: clampedLeft, top: Math.max(4, top - 40), width}}>
    <div className="pc-tooltip-title"><span>{label}</span><em>{elapsed ? 'elapsed forecast' : 'plan'}</em>
      {onClose && <button type="button" className="pc-tooltip-close" aria-label="Close reading" onClick={onClose}>×</button>}</div>
    {flows.filter(([, value]) => value >= 0.02).map(([name, value, colour]) =>
      <Reading key={name} name={name} colour={colour} value={`${value.toFixed(2)} kW`}/>)}
    <div className="pc-tooltip-group">
      <Reading name="House demand" value={row.load_w === null ? 'Unavailable' : `${(Math.abs(row.load_w) / 1_000).toFixed(2)} kW`}/>
      {running.map(entry =>
        <Reading key={entry.key} name={entry.name} colour={loadColour(entry.slot)} value={`${(entry.value / 1_000).toFixed(2)} kW`}/>)}
      <Reading name="Base load" colour={COLOURS.base} value={base === null ? 'Unavailable' : `${(base / 1_000).toFixed(2)} kW`}/>
    </div>
    <div className="pc-tooltip-group">
      {homeSoc !== null && <Reading name="Home battery" colour={COLOURS.battery} value={`${Math.round(homeSoc)} %`}/>}
      {evSoc !== null && <Reading name="Car battery" colour={COLOURS.ev} value={`${Math.round(evSoc)} %`}/>}
      {evUsage !== null && <Reading name="Estimated driving" swatch={hatchBackground(COLOURS.ev)} value={`−${Math.round(evUsage)} %`}/>}
      {row.shadow_import_sek_per_kwh !== null &&
        <Reading name={row.binding ? 'Buy' : 'Buy (estimated)'} value={price(row.shadow_import_sek_per_kwh)}/>}
      {row.shadow_export_sek_per_kwh !== null &&
        <Reading name={row.binding ? 'Sell' : 'Sell (estimated)'} value={price(row.shadow_export_sek_per_kwh)}/>}
      {temperatures.map(entry => <Reading key={entry.key} name={`${entry.name} temperature`} colour={entry.colour}
        value={entry.value === null ? 'Unavailable' : `${entry.value.toFixed(1)} °C`}/>)}
    </div>
    {roomReadings.length > 0 && <div className="pc-tooltip-group" data-readings="rooms">
      {roomReadings.map(entry => <Reading key={entry.key} name={entry.name} line swatch={dashBackground(entry.colour)}
        value={`${entry.value!.toFixed(1)} °C`}/>)}
    </div>}
  </div>;
}
