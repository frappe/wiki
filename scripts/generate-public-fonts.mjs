#!/usr/bin/env node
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

writeFileSync(outFile, css);

console.log(`font.css + ${files.size} fonts <- frappe-ui@${version}`);
