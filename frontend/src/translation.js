export default function translationPlugin(app) {
	app.config.globalProperties.__ = translate;
	window.__ = translate;
}

const LRM = '\u200E';

function format(message, replace) {
	return message.replace(/{(\d+)}/g, (match, number) =>
		typeof replace[number] !== 'undefined' ? replace[number] : match,
	);
}

export function translate(message, replace, context = null) {
	const translatedMessages = window.translatedMessages || {};
	let translatedMessage = '';

	if (context) {
		const key = `${message}:${context}`;
		if (translatedMessages[key]) {
			translatedMessage = translatedMessages[key];
		}
	}

	if (!translatedMessage) {
		translatedMessage = translatedMessages[message] || message;
	}

	const hasPlaceholders = /{\d+}/.test(message);
	const text = hasPlaceholders
		? format(translatedMessage, replace)
		: translatedMessage;

	// An untranslated string is English. In a right-to-left page the bidi
	// algorithm would move its edge punctuation and numbers to the wrong side.
	const untranslated = translatedMessage === message;
	return untranslated && document.dir === 'rtl' ? `${LRM}${text}${LRM}` : text;
}
