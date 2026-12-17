import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

import {
	fontVersion,
	frappeUIFontsDir,
	publicFontsDir,
	root,
} from '../../scripts/public-fonts.mjs';

const fontCss = readFileSync(join(root, 'wiki/public/css/font.css'), 'utf8');
const fontUrls = [
	...fontCss.matchAll(/url\('\/assets\/wiki\/fonts\/([^'?]+)\?v=([^']+)'\)/g),
];

describe('public reader fonts', () => {
	it('loads every font from /assets/wiki/fonts', () => {
		expect(fontUrls.length).toBeGreaterThan(0);
		expect(fontCss.match(/url\(/g)).toHaveLength(fontUrls.length);
	});

	it.each(['Inter.var.woff2', 'Inter-Italic.var.woff2'])(
		'ships the same %s as frappe-ui',
		(file) => {
			const shipped = readFileSync(join(publicFontsDir, file));
			expect(shipped.equals(readFileSync(join(frappeUIFontsDir, file)))).toBe(
				true,
			);
		},
	);

	it('versions each font URL with a hash of the file it serves', () => {
		for (const [, file, version] of fontUrls) {
			expect(version).toBe(fontVersion(join(publicFontsDir, file)));
		}
	});
});
