"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ConfirmButton } from "@/components/confirm-dialog";
import {
	Badge,
	Button,
	Card,
	ErrorBox,
	Input,
	Label,
	Select,
	SuccessBox,
} from "@/components/ui";
import { api } from "@/lib/api";
import { fetchCached, readCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";
import { useToast } from "@/components/toasts";
import { getCachedMe } from "@/lib/workspace";
import type { NotificationChannel, WorkspaceMemberRow } from "@/lib/types";

export function NotificationChannelsPanel({
	workspaceId,
}: {
	workspaceId: string;
}) {
	const toast = useToast();
	const initialChannels = readCache<NotificationChannel[]>(cacheKeys.channels(workspaceId))?.data;
	const [channels, setChannels] = useState<NotificationChannel[]>(initialChannels ?? []);
	const [canManage, setCanManage] = useState<boolean>(false);
	const [type, setType] = useState<"email" | "slack" | "discord">("email");
	const [address, setAddress] = useState("");
	const [error, setError] = useState<string | null>(null);
	const [loading, setLoading] = useState(!initialChannels);
	const [busyId, setBusyId] = useState<string | null>(null);
	const [testingId, setTestingId] = useState<string | null>(null);
	const [adding, setAdding] = useState(false);
	const [testMsg, setTestMsg] = useState<string | null>(null);

	const [prevWorkspaceId, setPrevWorkspaceId] = useState(workspaceId);
	if (workspaceId !== prevWorkspaceId) {
		setPrevWorkspaceId(workspaceId);
		const nextCached = readCache<NotificationChannel[]>(cacheKeys.channels(workspaceId))?.data;
		setChannels(nextCached ?? []);
		setCanManage(false);
		setError(null);
		setTestMsg(null);
		setBusyId(null);
		setTestingId(null);
		setLoading(!nextCached);
	}

	const load = useCallback(async (force = false, isCancelled?: () => boolean) => {
		const list = await fetchCached(
			cacheKeys.channels(workspaceId),
			() => api.listNotificationChannels(workspaceId),
			{ force, maxAgeMs: force ? 0 : 5_000 },
		);
		if (!isCancelled?.()) setChannels(list);
	}, [workspaceId]);

	useEffect(() => {
		let cancelled = false;
		(async () => {
			try {
				await load(false, () => cancelled);
			} catch (e) {
				if (!cancelled)
					setError(e instanceof Error ? e.message : "Failed to load channels");
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		if (typeof api.listMembers === "function") {
			Promise.all([getCachedMe({ maxAgeMs: 30_000 }), fetchCached<WorkspaceMemberRow[]>(cacheKeys.members(workspaceId), () => api.listMembers(workspaceId), { maxAgeMs: 30_000 })])
				.then(([me, members]) => {
					if (cancelled) return;
					if (me?.is_internal) {
						setCanManage(true);
						return;
					}
					const role = members.find((m) => m.user_id === me?.id)?.role;
					setCanManage(role === "owner" || role === "admin");
				})
				.catch(() => {
					if (!cancelled) setCanManage(false);
				});
		}
		return () => {
			cancelled = true;
		};
	}, [load, workspaceId]);
	async function onAdd(e: FormEvent) {
		e.preventDefault();
		setAdding(true);
		setError(null);
		try {
			await api.createNotificationChannel(workspaceId, { type, address });
			setAddress("");
			await load(true);
		} catch (err) {
			setError(err instanceof Error ? err.message : "Failed to add channel");
		} finally {
			setAdding(false);
		}
	}
	async function toggle(channel: NotificationChannel) {
		setBusyId(channel.id);
		setError(null);
		try {
			await api.updateNotificationChannel(workspaceId, channel.id, {
				enabled: !channel.enabled,
			});
			await load(true);
		} catch (err) {
			setError(err instanceof Error ? err.message : "Failed to update channel");
		} finally {
			setBusyId(null);
		}
	}

	async function test(channel: NotificationChannel) {
		setBusyId(channel.id);
		setTestingId(channel.id);
		setError(null);
		setTestMsg(null);
		try {
			const res = await api.testNotificationChannel(workspaceId, channel.id);
			if (!res.ok) {
				setError(res.detail);
				toast.error("Test failed", res.detail);
				return;
			}
			setTestMsg(res.detail);
			toast.success("Test sent", res.detail);
		} catch (err) {
			const msg = err instanceof Error ? err.message : "Failed to send test";
			setError(msg);
			toast.error("Failed to send test", msg);
		} finally {
			setBusyId(null);
			setTestingId(null);
		}
	}

	async function remove(channel: NotificationChannel) {
		setBusyId(channel.id);
		setError(null);
		try {
			await api.deleteNotificationChannel(workspaceId, channel.id);
			await load(true);
		} catch (err) {
			setError(err instanceof Error ? err.message : "Failed to delete channel");
			throw err;
		} finally {
			setBusyId(null);
		}
	}

	return (
		<div className="space-y-4">
			{error ? <ErrorBox message={error} /> : null}
			{testMsg ? <SuccessBox message={testMsg} /> : null}

			<Card>
				<p className="mb-4 text-sm text-[var(--ink-muted)]">
					Enabled channels receive change alerts (and digests when configured).
					Use a Slack or Discord <strong>incoming webhook</strong> URL for team
					chat.
				</p>
				<div className="space-y-2">
					{channels.map((c) => (
						<div
							key={c.id}
							className="flex flex-wrap items-center justify-between gap-3 rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-2)] px-3.5 py-3"
						>
							<div className="min-w-0">
								<p className="truncate text-sm font-medium text-[var(--fg)]">
									{c.address}
								</p>
								<p className="mt-0.5 text-xs capitalize text-[var(--ink-subtle)]">
									{c.type}
								</p>
							</div>
							<div className="flex items-center gap-2">
								<Badge tone={c.enabled ? "success" : "warn"}>
									{c.enabled ? "enabled" : "disabled"}
								</Badge>
								{canManage ? (
									<>
										<Button
											type="button"
											variant="secondary"
											size="sm"
											disabled={busyId === c.id}
											onClick={() => toggle(c)}
										>
											{c.enabled ? "Disable" : "Enable"}
										</Button>
										<Button
											type="button"
											variant="ghost"
											size="sm"
											disabled={busyId === c.id}
											onClick={() => test(c)}
										>
											{testingId === c.id ? "Sending…" : "Send test"}
										</Button>
										<ConfirmButton
											variant="danger"
											size="sm"
											busy={busyId === c.id}
											onConfirm={() => remove(c)}
											title={`Remove ${c.type} channel?`}
											body="This channel will immediately stop receiving change alerts."
										>
											Remove
										</ConfirmButton>
									</>
								) : null}
							</div>
						</div>
					))}
					{channels.length === 0 ? (
						<p className="rounded-[8px] border border-dashed border-[var(--hairline-strong)] px-3 py-6 text-center text-sm text-[var(--ink-subtle)]">
							{loading ? "Loading channels…" : "No channels yet."}
						</p>
					) : null}
				</div>
			</Card>

			{canManage ? (
				<Card>
					<form onSubmit={onAdd} className="space-y-4">
						<div>
							<Label htmlFor="ctype">Channel type</Label>
							<Select
								id="ctype"
								name="channel_type"
								value={type}
								onChange={(e) =>
									setType(e.target.value as "email" | "slack" | "discord")
								}
							>
								<option value="email">Email</option>
								<option value="slack">Slack webhook</option>
								<option value="discord">Discord webhook</option>
							</Select>
						</div>
						<div>
							<Label htmlFor="addr">
								{type === "email" ? "Email address" : "Webhook URL (https)"}
							</Label>
							<Input
								id="addr"
								name="channel_address"
								required
								type={type === "email" ? "email" : "url"}
								autoComplete={type === "email" ? "email" : "off"}
								spellCheck={false}
								value={address}
								onChange={(e) => setAddress(e.target.value)}
								placeholder={
									type === "email"
										? "alerts@company.com…"
										: "https://hooks.slack.com/services/…"
								}
							/>
						</div>
						<Button type="submit" disabled={adding}>
							{adding ? "Adding…" : "Add channel"}
						</Button>
					</form>
				</Card>
			) : null}
		</div>
	);
}
