const URGENT_DAYS = 3;

function endsInTitle(daysLeft) {
	if (daysLeft <= 0) return __('Your trial ends today');
	if (daysLeft === 1) return __('Your trial ends tomorrow');
	return __('Your trial ends in {0} days', [String(daysLeft)]);
}

function deletionNotice(deletesOn) {
	if (!deletesOn) return __('Choose a plan to keep using your site.');
	// A date-only string parses as UTC midnight, so format it in UTC to keep the same day.
	const date = new Date(deletesOn).toLocaleDateString(undefined, {
		day: 'numeric',
		month: 'short',
		timeZone: 'UTC',
	});
	return __('Your site will be deleted on {0}. Choose a plan to keep it.', [
		date,
	]);
}

/** `trial` is the `BillingTrial` that `getBilling()` from `@frappe/cloud-sdk` returns. */
export function getTrialNotice(trial) {
	if (!trial) return null;
	if (trial.state === 'Ended') {
		return {
			theme: 'red',
			title: __('Your trial has ended'),
			description: deletionNotice(trial.deletes_on),
			actionLabel: __('Choose a plan'),
			dismissible: false,
		};
	}
	if (trial.held) {
		return {
			theme: 'amber',
			title: __('Your plan is over your spending limit'),
			description: __(
				'Raise the limit or choose a smaller plan to end your trial.',
			),
			actionLabel: __('Manage billing'),
			dismissible: true,
		};
	}
	return {
		theme: trial.days_left <= URGENT_DAYS ? 'amber' : 'gray',
		title: endsInTitle(trial.days_left),
		description: __('Choose a plan to keep your site after the trial.'),
		actionLabel: __('Choose a plan'),
		dismissible: true,
	};
}
