import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

import {
	buildFontCss,
	frappeUIFontsDir,
	publicFontCss,
	publicFontsDir,
} from '../../scripts/public-fonts.mjs';

const STALE = 'out of date with frappe-ui, run yarn theme:generate';
const { css, files } = buildFontCss();

describe('public reader fonts', () => {
	it('serves the @font-face rules generated from frappe-ui', () => {
		expect(readFileSync(publicFontCss, 'utf8'), `font.css is ${STALE}`).toBe(
			css,
		);
	});

	it.each(files)('ships the same %s as frappe-ui', (file) => {
		const shipped = readFileSync(join(publicFontsDir, file));
		const source = readFileSync(join(frappeUIFontsDir, file));
		expect(shipped.equals(source), `${file} is ${STALE}`).toBe(true);
	});
});
