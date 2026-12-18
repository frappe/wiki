#!/usr/bin/env node
import { copyFileSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import {
	buildFontCss,
	frappeUIDir,
	frappeUIFontsDir,
	publicFontCss,
	publicFontsDir,
} from './public-fonts.mjs';

const { css, files } = buildFontCss();
for (const file of files) {
	copyFileSync(join(frappeUIFontsDir, file), join(publicFontsDir, file));
}
writeFileSync(publicFontCss, css);

const { version } = JSON.parse(
	readFileSync(join(frappeUIDir, 'package.json'), 'utf8'),
);
console.log(`font.css + ${files.length} fonts <- frappe-ui@${version}`);
