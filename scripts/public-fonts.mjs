import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = join(dirname(fileURLToPath(import.meta.url)), '..');
export const frappeUIFontsDir = join(
	root,
	'frontend/node_modules/frappe-ui/src/fonts/Inter',
);
export const publicFontsDir = join(root, 'wiki/public/fonts');

export function fontVersion(path) {
	return createHash('sha256')
		.update(readFileSync(path))
		.digest('hex')
		.slice(0, 8);
}
