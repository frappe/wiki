import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = join(dirname(fileURLToPath(import.meta.url)), '..');
export const frappeUIDir = join(root, 'frontend/node_modules/frappe-ui');
export const frappeUIFontsDir = join(frappeUIDir, 'src/fonts/Inter');
export const publicFontsDir = join(root, 'wiki/public/fonts');
export const publicFontCss = join(root, 'wiki/public/css/font.css');

const FONTS_URL = '/assets/wiki/fonts';
const URL_PATTERN = /url\((['"]?)([^'"?)]+)(?:\?[^'")]*)?\1\)/g;

function fontVersion(path) {
	return createHash('sha256')
		.update(readFileSync(path))
		.digest('hex')
		.slice(0, 8);
}

export function buildFontCss() {
	const source = readFileSync(join(frappeUIFontsDir, 'inter.css'), 'utf8');
	const files = new Set();
	const css = source.replace(URL_PATTERN, (_, quote, file) => {
		files.add(file);
		const version = fontVersion(join(frappeUIFontsDir, file));
		return `url(${quote}${FONTS_URL}/${file}?v=${version}${quote})`;
	});

	const urls = css.match(/url\(/g)?.length ?? 0;
	const rewritten = css.split(`${FONTS_URL}/`).length - 1;
	if (!files.size || urls !== rewritten) {
		throw new Error(
			`Rewrote ${rewritten} of ${urls} font URLs in frappe-ui's inter.css`,
		);
	}
	return { css, files: [...files] };
}
