import assert from 'node:assert/strict';
import { afterEach, beforeEach, test, vi } from 'vitest';
import { translate } from './translation.js';

const LRM = '\u200E';

function page(dir, translatedMessages = {}) {
	vi.stubGlobal('document', { dir });
	vi.stubGlobal('window', { translatedMessages });
}

beforeEach(() => page('ltr'));
afterEach(() => vi.unstubAllGlobals());

test('a right-to-left page marks untranslated English as left to right', () => {
	page('rtl');
	assert.equal(
		translate("This space doesn't have any pages yet."),
		`${LRM}This space doesn't have any pages yet.${LRM}`,
	);
	assert.equal(translate('{0} pages', ['12']), `${LRM}12 pages${LRM}`);
});

test('a template with no English words gets no marks', () => {
	page('rtl');
	assert.equal(translate('{0} — {1}', ['تعليق', 'أحمد']), 'تعليق — أحمد');
});

test('a translated string is left as it is', () => {
	page('rtl', { Cancel: 'إلغاء', '{0} pages': '{0} صفحات' });
	assert.equal(translate('Cancel'), 'إلغاء');
	assert.equal(translate('{0} pages', ['12']), '12 صفحات');
});

test('a left-to-right page gets no marks', () => {
	assert.equal(translate('{0} pages', ['12']), '12 pages');
});
