// A panel's heading and key, laid out inside the chart itself.
//
// The website names every series in a column beside its panels. A phone has no
// room for a column, and a key outside the drawing scrolls away from what it
// names, so here each panel carries its key under its own heading, wrapped to
// whatever width the chart has. SVG cannot measure text before it is drawn, so
// widths are estimated from character counts, on the generous side.

/** How a series is drawn, so its key looks the same. */
export type KeyMark = 'area' | 'faint' | 'line' | 'dashed' | 'dotted' | 'hatch' | 'ramp';

export interface KeyItem {
  id: string;
  name: string;
  /** The reading a line ends on, or the energy a band holds. */
  value?: string;
  colour: string;
  mark: KeyMark;
}

export interface PlacedKeyItem extends KeyItem { x: number; row: number; nameWidth: number; width: number }

export const KEY_ROW = 16;
const SWATCH = 15;
const NAME_CHAR = 6.2;
const VALUE_CHAR = 6.05;
const ITEM_GAP = 14;
/** The price ramp: its two bounds and seven steps. */
export const RAMP_WIDTH = 170;
const KEY_NAME_MAX = 24;

export const shortenKeyName = (name: string): string =>
  name.length <= KEY_NAME_MAX ? name : `${name.slice(0, KEY_NAME_MAX - 1)}…`;

export const layoutKey = (items: readonly KeyItem[], maxWidth: number): {rows: number; placed: PlacedKeyItem[]} => {
  const placed: PlacedKeyItem[] = [];
  let x = 0;
  let row = 0;
  for (const item of items) {
    const nameWidth = shortenKeyName(item.name).length * NAME_CHAR;
    const width = item.mark === 'ramp' ? RAMP_WIDTH
      : SWATCH + nameWidth + (item.value ? 5 + item.value.length * VALUE_CHAR : 0);
    if (x > 0 && x + width > maxWidth) { x = 0; row += 1; }
    placed.push({...item, x, row, nameWidth, width});
    x += width + ITEM_GAP;
  }
  return {rows: placed.length ? row + 1 : 0, placed};
};

const TITLE_CHAR = 6.6;
export const titleWidth = (title: string): number => title.length * TITLE_CHAR + 10;

/**
 * A heading's note, broken where it has to be.
 *
 * The first line shares its row with the title. A note is a list of remarks
 * joined by " · ", and it breaks between remarks before it breaks inside one,
 * so "dashed = estimated" is never split across two lines.
 */
export const headingLines = (title: string, note: string, maxWidth: number): string[] => {
  const room = (line: number) => Math.max(8, Math.floor((maxWidth - (line === 0 ? titleWidth(title) : 0)) / VALUE_CHAR));
  const lines: string[] = [''];
  const add = (text: string, joiner: string) => {
    const at = lines.length - 1;
    const candidate = lines[at] ? `${lines[at]}${joiner}${text}` : text;
    if (candidate.length <= room(at)) { lines[at] = candidate; return true; }
    return false;
  };
  for (const remark of note.split(' · ')) {
    if (add(remark, ' · ')) continue;
    if (remark.length <= room(lines.length)) { lines.push(remark); continue; }
    // A remark longer than a whole line breaks between its words.
    if (lines[lines.length - 1]) lines.push('');
    for (const word of remark.split(' ')) if (!add(word, ' ')) lines.push(word);
  }
  return lines;
};
