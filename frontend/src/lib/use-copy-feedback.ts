"use client";

import { useCallback, useEffect, useRef, useState } from "react";

export async function copyToClipboard(text: string): Promise<boolean> {
	if (!text || !navigator.clipboard?.writeText) {
		return false;
	}
	try {
		await navigator.clipboard.writeText(text);
		return true;
	} catch {
		return false;
	}
}

export function useCopyFeedback(timeoutMs = 2000) {
	const [copied, setCopied] = useState<string | null>(null);
	const timerRef = useRef<number | null>(null);

	const clearTimer = useCallback(() => {
		if (timerRef.current !== null) {
			window.clearTimeout(timerRef.current);
			timerRef.current = null;
		}
	}, []);

	useEffect(() => clearTimer, [clearTimer]);

	const scheduleClear = useCallback(() => {
		clearTimer();
		timerRef.current = window.setTimeout(() => {
			setCopied(null);
			timerRef.current = null;
		}, timeoutMs);
	}, [clearTimer, timeoutMs]);

	const copy = useCallback(
		(text: string, key = "default") => {
			if (!text) return;
			if (!navigator.clipboard?.writeText) {
				setCopied(`error:${key}`);
				scheduleClear();
				return;
			}
			navigator.clipboard
				.writeText(text)
				.then(() => {
					setCopied(key);
					scheduleClear();
				})
				.catch(() => {
					setCopied(`error:${key}`);
					scheduleClear();
				});
		},
		[scheduleClear],
	);

	const label = useCallback(
		(key: string, idleText: string, copiedText = "✓ Copied") => {
			if (copied === key) return copiedText;
			if (copied === `error:${key}`) return "Copy failed";
			return idleText;
		},
		[copied],
	);

	const reset = useCallback(() => {
		clearTimer();
		setCopied(null);
	}, [clearTimer]);

	return { copied, copy, label, reset };
}
