import { describe, expect, it } from 'vitest';
import { assignedUsers } from './assignedUsers';

describe('assignedUsers', () => {
	it.each([
		['["b97iild7m3","Administrator"]', ['b97iild7m3', 'Administrator']],
		[['b97iild7m3'], ['b97iild7m3']],
		['', []],
		[null, []],
		['not json', []],
		['{"a":1}', []],
	])('reads %j as %j', (assign, users) => {
		expect(assignedUsers(assign)).toEqual(users);
	});
});
