#!/usr/bin/env node
/**
 * Copy frappe-ui's Inter into the public reader.
 *
 * The SPA gets Inter from frappe-ui/style.css. The reader is server-rendered
 * and self-hosts its fonts from /assets/wiki/fonts, so it needs its own copy.
 * A hand-kept copy drifted to Inter 3, which has no optical-size axis, so the
 * reader's `'opsz' 24` did nothing and its text looked unlike Espresso.
 *
 * The font URLs carry a hash of the file, because /assets is cached for long:
 * a fixed `?v=` would keep serving a stale font after an upgrade.
 *
 * Input:  frontend/node_modules/frappe-ui/src/fonts/Inter/
 * Output: wiki/public/fonts/*.woff2, wiki/public/css/font.css
 */
import { copyFileSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import {
	fontVersion,
	frappeUIFontsDir,
	publicFontsDir,
	root,
} from './public-fonts.mjs';

const fontsUrl = '/assets/wiki/fonts';
const outFile = join(root, 'wiki/public/css/font.css');
const { version } = JSON.parse(
	readFileSync(join(frappeUIFontsDir, '../../../package.json'), 'utf8'),
);

const source = readFileSync(join(frappeUIFontsDir, 'inter.css'), 'utf8');
const files = new Set();
const css = source.replace(/url\('([^'?]+)(?:\?[^']*)?'\)/g, (_, file) => {
	files.add(file);
	return `url('${fontsUrl}/${file}?v=${fontVersion(join(frappeUIFontsDir, file))}')`;
});

for (const file of files) {
	copyFileSync(join(frappeUIFontsDir, file), join(publicFontsDir, file));
}

const header = `/* GENERATED FILE: DO NOT EDIT.
 * Source: frappe-ui@${version} src/fonts/Inter/inter.css. Regenerate with:
 *   node scripts/generate-public-fonts.mjs
 * (runs automatically as part of \`yarn tailwind:build\`)
 */
`;
writeFileSync(outFile, header + css);

console.log(`font.css + ${files.size} fonts <- frappe-ui@${version}`);
